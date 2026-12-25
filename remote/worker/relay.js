// UnderCover Remote's relay: one Relay Durable Object per PC. It holds the PC's WebSocket and its visitors' WebSockets
// and passes sealed messages between them by session number. It can't read them, and it keeps no tokens, keys or
// content: only when the PC was last seen ("seen"), its connection's number ("gen") and two counts ("left").
//
// Who may connect was settled before this object is reached: the door checks a signed ticket (door.js), and the
// Ledger has already charged for the connection. What this object adds:
//   - a visitor's session is "waiting" until the PC vouches for it ({"t":"auth","s":N} on the PC's own socket). While
//     waiting it gets PRE_MSGS messages, PRE_BYTES bytes and PRE_SECONDS seconds, and the PC gets PRE_PC_MSGS about it.
//     All of that was paid for as it connected, so a stranger can't spend a PC's share of the day;
//   - every message after that is counted: the Relay asks the Ledger for BLOCK messages at a time;
//   - a vouch may carry how many messages that page may still send ({"t":"auth","s":N,"left":M}, a guest's share as
//     the PC reckons it): the page's message after its M-th ends it as if the PC had dropped it, and isn't passed on.
//     No "left" is no such limit (the owner, and a PC from before it); a "left" that isn't a whole number from 0 is 0.
//     The PC may set the figure again for a page let in with one ({"t":"left","s":N,"left":M}, M the whole count since
//     the vouch, raised or lowered, so a guest's share goes out a slice at a time and a repeat changes nothing); a
//     figure that isn't a whole number from 0 is ignored there, and a page let in with none never gets one (the owner);
//   - at most SESSIONS vouched-for sessions; waiting ones in three lanes, as the Ledger answered each at connect (the
//     PC's owner, an account the PC knows, a stranger), each with PRE_PER_PC places and PRE_PER_IP of them from one
//     address, so strangers waiting can't keep the owner or the PC's people out. The "open" note tells the PC the
//     lane ({"t":"open","s":N} and "own": true or "known": true), for its own waiting places;
//   - the PC's public key, as its own connection says it ({"t":"key","k":"<base64url>"}), goes to the Ledger once per
//     connection, for a new browser of its owner's to take as a hint (the Ledger's pcs); any other spelling is ignored;
//   - the Ledger is told promptly what it needs to keep the day fair: the PC's vouches (every REPORT_AFTER of them,
//     and as the PC goes), that the PC has gone (so the next visitors are told "offline" by the Ledger, cheaply), and
//     any visitor it had let through that this object turned away (so that visitor's prepaid cost comes back).
//
// Everything this object must remember between messages lives on the sockets themselves (their attachments), so it
// can sleep (WebSocket Hibernation) between messages at no cost and lose nothing. When the PC's connection ends,
// what it had paid for and not used is kept ("left") for its next connection.
//   the PC's socket:     { r: "pc", pcid, own, allow, next, vouched, gen [, k] }   (own: the owner's account; vouched:
//                        {sub: n}; gen: the Ledger's number for this connection of the PC; k: its key note was told)
//   a visitor's socket:  { r: "c", s, sub, ip, n, l, auth, t0, pm, pb, pp, u [, left, sent] }   (n: 16 hex of its wide
//                        address's hash, for the owner's count; l: its lane, own, known or pre; left/sent: only when
//                        its vouch carried "left"; sent counts what was passed on, while u is zeroed each time it is told)

import { CLOSE, BLOCK, MAX_RELAY, MAX_NOTE, PRE_MSGS, PRE_PC_MSGS, PRE_BYTES, PRE_SECONDS, PRE_PER_IP, PRE_PER_PC, SESSIONS, REPORT_AFTER } from "./config.js";
import { KEY } from "./ledger.js";

const REASON = {
  [CLOSE.replaced]: "another connection took over", [CLOSE.offline]: "the PC went dark", [CLOSE.preauth]: "not let in",
  [CLOSE.dropped]: "ended by the PC", [CLOSE.full]: "the PC is full", [CLOSE.resting]: "the relay is resting until 00:00 UTC",
  [CLOSE.pcShare]: "this PC has used its share of today", [CLOSE.subShare]: "this account has used its share of today",
  [CLOSE.unknown]: "this PC isn't registered", [CLOSE.busy]: "too many are waiting",
  [CLOSE.waits]: "too many tries today that no PC let in: back at 00:00 UTC",
};

// Cloudflare's plumbing, in one place (the checks swap it for a stand-in).
export const glue = {
  pair() { const p = new WebSocketPair(); return [p[0], p[1]]; },
  answer(client) { return new Response(null, { status: 101, webSocket: client, headers: { "Sec-WebSocket-Protocol": "undercover.v1" } }); },
};

// A refusal a browser can read: the WebSocket is answered and closed at once with a code (a browser's WebSocket
// never sees the status or the body of a refused upgrade).
export function turnedAway(code, reason = REASON[code] || "") {
  const [client, server] = glue.pair();
  server.accept();
  server.close(code, reason);
  return glue.answer(client);
}

const att = ws => { try { return ws.deserializeAttachment() || null; } catch { return null; } };
const note = (ws, body) => { try { ws.send(JSON.stringify(body)); } catch { /* it has gone: its close will follow */ } };
// Per-account counts, added together ({sub: n}); anything that isn't one is dropped.
const merge = (...maps) => {
  const out = {};
  for (const m of maps) for (const [k, n] of Object.entries(m && typeof m === "object" ? m : {})) if (Number.isInteger(n) && n > 0) out[k] = (out[k] || 0) + n;
  return out;
};
const total = m => Object.values(m || {}).reduce((a, n) => a + n, 0);
// A page's figure from the PC: a whole number from 0, anything else 0 (never no limit).
const figure = v => Number.isInteger(v) && v >= 0 ? v : 0;
const LANES = ["own", "known", "pre"];
const laneOf = a => LANES.includes(a && a.l) ? a.l : "pre";   // (a socket from before lanes: a stranger)
const netOf = v => /^[0-9a-f]{16}$/.test(v || "") ? v : "-";   // (none given: the Ledger's "-")

export class Relay {
  constructor(state, env, clock = () => Date.now()) {
    this.ctx = state;
    this.env = env;
    this.clock = clock;
    this.asking = null;   // the one ask of the Ledger in flight, if any
    this.keeping = null;  // the last write of what a PC's connection left, if any
  }

  // The door has checked the ticket and says who this is in X-UC-* headers of its own (for a PC, sub is its owner).
  async fetch(request) {
    const h = request.headers;
    const who = { role: h.get("X-UC-Role"), pcid: h.get("X-UC-Pcid") || "", sub: h.get("X-UC-Sub") || "", ip: h.get("X-UC-IP") || "", net: netOf(h.get("X-UC-Net")), gen: Number(h.get("X-UC-Gen")) || 0, lane: laneOf({ l: h.get("X-UC-Lane") }) };
    if (who.role === "kick") {   // the PC was unlinked: its connection and its sessions end now
      this.closeAll(CLOSE.unknown, false);
      await this.keeping;
      await this.ctx.storage.delete("left");
      return new Response(null, { status: 204 });
    }
    const no = await this.admit(who);
    if (no) return turnedAway(no.code, no.reason);
    const [client, server] = glue.pair();
    await this.attach(server, who);
    return glue.answer(client);
  }

  live(tag) { return this.ctx.getWebSockets(tag).filter(ws => { const a = att(ws); return a && !a.done; }); }
  pc() { return this.live("pc")[0] || null; }
  session(s) { return this.live("s" + s)[0] || null; }

  // May this connection be attached? Returns null (yes) or { code, reason } to close it with.
  async admit(who) {
    if (who.role === "pc") return null;
    if (who.role !== "c") return { code: 1008 };
    if (!this.pc()) {   // the Ledger thought the PC was here: it is told otherwise, and gives the visitor's prepaid cost back
      await this.tell({ op: "away", pcid: who.pcid, sub: who.sub, lane: who.lane, offline: true, gen: (await this.ctx.storage.get("gen")) || 0 });
      const seen = await this.ctx.storage.get("seen");
      return { code: CLOSE.offline, reason: seen ? "last seen " + seen : "never seen" };
    }
    this.sweep();
    const waiting = this.live("c").map(att).filter(a => !a.auth && laneOf(a) === who.lane);   // (its own lane's places)
    if (waiting.length >= PRE_PER_PC || waiting.filter(a => a.ip === who.ip).length >= PRE_PER_IP) {
      await this.tell({ op: "away", pcid: who.pcid, sub: who.sub, lane: who.lane });
      return { code: CLOSE.busy };
    }
    return null;
  }

  // One call to the Ledger. -> its answer, or null when there was none.
  async tell(ask) {
    try {
      const stub = this.env.LEDGER.get(this.env.LEDGER.idFromName("ledger"));
      return await (await stub.fetch("https://ledger/", { method: "POST", body: JSON.stringify(ask) })).json();
    } catch { return null; }
  }

  // Take what this object hasn't told the Ledger yet: the messages each visitor's account sent (from the visitors'
  // sockets) and the PC's vouches (from the PC's socket, when given). Taken first, so nothing is told twice.
  untold(pc = null) {
    const subs = {};
    for (const c of this.live("c")) {
      const a = att(c);
      if (a.u > 0) { subs[a.sub] = (subs[a.sub] || 0) + a.u; a.u = 0; c.serializeAttachment(a); }
    }
    let vouched = {};
    if (pc) { const pa = att(pc); vouched = merge(pa.vouched); pa.vouched = {}; pc.serializeAttachment(pa); }
    return { subs, vouched };
  }

  // A few vouches untold: tell the Ledger now (each moves its connection out of "pre"), without asking for messages.
  async report(pc) {
    const pa = att(pc);
    const { subs, vouched } = this.untold(pc);
    const got = await this.tell({ op: "report", pcid: pa.pcid, owner: pa.own, subs, vouched });
    if (!got || !got.ok) {   // not told: they wait for the next time (on whichever connection the PC has then)
      const now = this.pc();
      if (now) { const na = att(now); na.vouched = merge(na.vouched, vouched); now.serializeAttachment(na); } else await this.keep({ allow: 0, vouched });
    }
  }

  async attach(ws, who) {
    const now = this.clock();
    if (who.role === "pc") {
      // what the connection before this one had paid for and not used, and the vouches it hadn't reported yet
      let allow = 0, vouched = {};
      for (const old of this.live("pc")) { const o = att(old); allow += o.allow; vouched = merge(vouched, o.vouched); this.end(old, CLOSE.replaced); }
      await this.keeping;
      const left = await this.ctx.storage.get("left");
      if (left) { allow += left.allow || 0; vouched = merge(vouched, left.vouched); await this.ctx.storage.delete("left"); }
      this.closeVisitors(CLOSE.offline);   // their sessions belonged to the connection that just went
      this.ctx.acceptWebSocket(ws, ["pc"]);
      ws.serializeAttachment({ r: "pc", pcid: who.pcid, own: who.sub, allow: Math.min(allow, BLOCK), next: 1, vouched, gen: who.gen });
      this.ctx.storage.put("seen", now);
      this.ctx.storage.put("gen", who.gen);
      note(ws, { t: "ready" });
      return;
    }
    const pc = this.pc(), pa = att(pc);
    const s = pa.next;
    pa.next = s >= 0xFFFFFFFF ? 1 : s + 1;
    pc.serializeAttachment(pa);
    this.ctx.acceptWebSocket(ws, ["c", "s" + s]);
    ws.serializeAttachment({ r: "c", s, sub: who.sub, ip: who.ip, n: netOf(who.net), l: who.lane, auth: false, t0: now, pm: 0, pb: 0, pp: 0, u: 0 });
    note(pc, who.lane === "own" ? { t: "open", s, own: true } : who.lane === "known" ? { t: "open", s, known: true } : { t: "open", s });
  }

  // End one socket ourselves. A visitor's end is told to the PC unless the PC asked for it; a PC's leaves what it
  // hadn't used for its next connection unless it was replaced (it hands its counts straight over) or unlinked.
  end(ws, code, tellPc = true, keep = true) {
    const a = att(ws);
    if (!a || a.done) return;
    a.done = true;
    try { ws.serializeAttachment(a); } catch { /* already gone */ }
    try { ws.close(code, REASON[code] || ""); } catch { /* already gone */ }
    if (a.r === "c" && tellPc) { const pc = this.pc(); if (pc) note(pc, { t: "close", s: a.s }); }
    if (a.r === "pc" && code !== CLOSE.replaced && keep) this.keep(a);
  }

  // The PC's connection has ended: what it paid for and didn't use, and the vouches not yet told, wait for the next
  // one (added to anything already waiting). One at a time, in order (this.keeping), so none is lost.
  keep(a) {
    const vouched = merge(a.vouched), allow = Math.max(0, a.allow || 0);
    this.keeping = (this.keeping || Promise.resolve()).then(async () => {
      if (!allow && !total(vouched)) return;
      const left = (await this.ctx.storage.get("left")) || {};
      await this.ctx.storage.put("left", { allow: Math.min((left.allow || 0) + allow, BLOCK), vouched: merge(left.vouched, vouched) });
    }).catch(() => { /* storage refused: the counts are lost, which costs only fairness */ });
    return this.keeping;
  }

  closeVisitors(code) { for (const c of this.live("c")) this.end(c, code, false); }

  closeAll(code, keep = true) {
    this.closeVisitors(code);
    for (const pc of this.live("pc")) this.end(pc, code, true, keep);
    this.ctx.storage.put("seen", this.clock());
  }

  // Waiting sessions past their time are let go (checked whenever someone new arrives).
  sweep() {
    const now = this.clock();
    for (const c of this.live("c")) { const a = att(c); if (!a.auth && now - a.t0 > PRE_SECONDS * 1000) this.end(c, CLOSE.preauth); }
  }

  // One counted message. The PC's socket carries what's left of the block; at zero the Ledger is asked for the next.
  // Other messages arrive while that ask is on its way: they wait for the same answer, and go on in their order.
  async spend() {
    for (;;) {
      const pc = this.pc();
      if (!pc) return false;
      const pa = att(pc);
      if (pa.allow > 0) { pa.allow--; pc.serializeAttachment(pa); return true; }
      if (!this.asking) this.asking = this.ask(pa).finally(() => { this.asking = null; });
      if (!await this.asking) return false;
    }
  }

  // Ask the Ledger for a block, with what each account sent and how many sessions the PC vouched for since the last
  // ask. -> true when a block was granted (it is on the PC's socket, or kept for its next one).
  async ask(pa) {
    const { subs, vouched } = this.untold(this.pc());
    const got = await this.tell({ op: "grant", pcid: pa.pcid, owner: pa.own, subs, vouched });   // no answer is a no
    const pc = this.pc();   // (the PC's connection may have changed while the Ledger answered)
    if (!got || !got.ok || !Number.isInteger(got.block) || got.block < 2) {
      // (an answer, even a no, means the Ledger took the report; with none, the vouches are kept for the next time)
      if (!got && pc) { const na = att(pc); na.vouched = merge(na.vouched, vouched); pc.serializeAttachment(na); }
      else if (!got) this.keep({ allow: 0, vouched });
      this.closeAll(got && got.why === "pc" ? CLOSE.pcShare : CLOSE.resting);
      return false;
    }
    const block = got.block - 1;   // the ask itself was one
    if (!pc) { await this.keep({ allow: block, vouched: {} }); return true; }
    const now = att(pc);
    now.allow = Math.min(now.allow + block, BLOCK);
    pc.serializeAttachment(now);
    for (const c of this.live("c")) { if ((got.blocked || []).includes(att(c).sub)) this.end(c, CLOSE.subShare); }
    return true;
  }

  async webSocketMessage(ws, message) {
    const a = att(ws);
    if (!a || a.done) return;
    if (a.r === "pc") return typeof message === "string" ? this.fromPcNote(ws, message) : this.fromPc(ws, new Uint8Array(message));
    return this.fromVisitor(ws, a, message);
  }

  async fromVisitor(ws, a, message) {
    if (typeof message === "string") return this.end(ws, 1003);   // visitors send sealed bytes only
    const body = new Uint8Array(message);
    if (body.length === 0 || body.length > MAX_RELAY - 4) return this.end(ws, 1009);
    if (!a.auth) {
      a.pm++;
      a.pb += body.length;
      if (a.pm > PRE_MSGS || a.pb > PRE_BYTES || this.clock() - a.t0 > PRE_SECONDS * 1000) return this.end(ws, CLOSE.preauth);
      ws.serializeAttachment(a);
    } else {
      if (Number.isInteger(a.left)) {   // the page's own budget, from its vouch: spent, it ends here, with nothing passed on
        if (a.sent >= a.left) return this.end(ws, CLOSE.dropped);
        a.sent++;
      }
      a.u++;
      ws.serializeAttachment(a);
      if (!await this.spend()) return;
      if ((att(ws) || { done: true }).done) return;   // its account's share ran out on this very message
    }
    const pc = this.pc();
    if (!pc) return this.end(ws, CLOSE.offline);
    const out = new Uint8Array(4 + body.length);
    new DataView(out.buffer).setUint32(0, a.s, false);
    out.set(body, 4);
    try { pc.send(out); } catch { /* the PC has gone: its close will follow */ }
  }

  async fromPc(pc, message) {
    if (message.length <= 4 || message.length > MAX_RELAY) return this.end(pc, 1009);
    const s = new DataView(message.buffer, message.byteOffset, 4).getUint32(0, false);
    const c = this.session(s);
    if (!c) return note(pc, { t: "close", s });
    const a = att(c);
    if (!a.auth) {
      a.pp++;
      if (a.pp > PRE_PC_MSGS) return this.end(c, CLOSE.preauth);
      c.serializeAttachment(a);
    } else {
      if (!await this.spend()) return;
      if ((att(c) || { done: true }).done) return;
    }
    try { c.send(message.subarray(4)); } catch { /* the visitor has gone: its close will follow */ }
  }

  // The PC's own word about a session: {"t":"auth","s":N} vouches for it (with "left": M, a budget of M messages from
  // the page; a second vouch changes nothing), {"t":"left","s":N,"left":M} sets a let-in page's budget again (M the
  // whole count it may reach), {"t":"drop","s":N} ends it. {"t":"key","k":K} is about the PC itself (keyNote).
  async fromPcNote(pc, text) {
    if (text.length > MAX_NOTE) return this.end(pc, 1009);
    let n;
    try { n = JSON.parse(text); } catch { n = null; }
    if (n && n.t === "key") return (await this.spend()) ? this.keyNote(pc, n.k) : undefined;
    const c = n && Number.isInteger(n.s) ? this.session(n.s) : null;
    const a = c ? att(c) : null;
    if (a && !a.auth) {   // about a waiting session: paid for as it connected
      a.pp++;
      if (a.pp > PRE_PC_MSGS) return this.end(c, CLOSE.preauth);
      c.serializeAttachment(a);
    } else if (!await this.spend()) return;
    if (!c || (att(c) || { done: true }).done) return;
    if (n.t === "drop") return this.end(c, CLOSE.dropped, false);
    if (n.t === "left") {
      const now = att(c);   // read again: the visitor's own messages may have moved its counts while this was charged
      // only a page let in with a figure (a waiting one's comes with its vouch; one let in without is the owner's), and
      // only a whole number from 0: anything else leaves the figure it has
      if (!now.auth || !Number.isInteger(now.left) || !Number.isInteger(n.left) || n.left < 0) return;
      now.left = n.left;
      c.serializeAttachment(now);
      return;
    }
    if (n.t === "auth" && !a.auth) {
      if (this.live("c").map(att).filter(x => x.auth).length >= SESSIONS) return this.end(c, CLOSE.full);
      a.auth = true;
      if ("left" in n) { a.left = figure(n.left); a.sent = 0; }
      c.serializeAttachment(a);
      const pa = att(pc);
      // (a known one's cost is the PC's already; the owner's own gives its address's unvouched place back)
      const lane = laneOf(a);
      pa.vouched = merge(pa.vouched, { [lane === "known" ? "k:" + a.sub : lane === "own" ? a.sub + "@" + netOf(a.n) : a.sub]: 1 });
      pc.serializeAttachment(pa);
      if (total(pa.vouched) >= REPORT_AFTER) await this.report(pc);
    }
  }

  // The PC's public key, from its own connection: told to the Ledger the first time this connection says it (a repeat
  // is ignored, so a PC can't make the Ledger busy), in the one spelling only. The Ledger keeps it if the connection
  // is still the PC's current one; no answer and it can be said again.
  async keyNote(pc, k) {
    const pa = att(pc);
    if (!pa || pa.done || pa.k || typeof k !== "string" || !KEY.test(k)) return;
    pa.k = true;
    pc.serializeAttachment(pa);
    const got = await this.tell({ op: "key", pcid: pa.pcid, owner: pa.own, gen: pa.gen || 0, k });
    if (!got) { const now = att(pc); if (now && !now.done) { now.k = false; pc.serializeAttachment(now); } }
  }

  async webSocketClose(ws, code) {
    const a = att(ws);
    try { ws.close(code === 1005 || code === 1006 ? 1000 : code); } catch { /* already closed */ }
    if (!a || a.done) return;
    a.done = true;
    try { ws.serializeAttachment(a); } catch { /* already gone */ }
    if (a.r === "pc") {
      if (this.pc()) return this.keep(a);   // (a newer connection is already here: the visitors are its own)
      const { subs } = this.untold();   // what the visitors sent, before they go
      this.closeVisitors(CLOSE.offline);
      this.ctx.storage.put("seen", this.clock());
      // The Ledger is told the PC has gone (the next visitors hear "offline" from it, for one call) and what was untold.
      const got = await this.tell({ op: "report", pcid: a.pcid, owner: a.own, subs, vouched: merge(a.vouched), gone: true, gen: a.gen || 0 });
      await this.keep({ allow: a.allow, vouched: got ? {} : a.vouched });
    } else {
      const pc = this.pc();
      if (pc) note(pc, { t: "close", s: a.s });
    }
  }

  async webSocketError(ws) { return this.webSocketClose(ws, 1011); }
}
