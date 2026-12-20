// UnderCover Remote's relay: one Relay Durable Object per PC. It holds the PC's WebSocket and its visitors' WebSockets
// and passes sealed messages between them by session number. It can't read them, and it keeps no tokens, keys or
// content: only when the PC was last seen ("seen") and two counts ("left").
//
// Who may connect was settled before this object is reached: the door checks a signed ticket (door.js), and the
// Ledger has already charged for the connection. What this object adds:
//   - a visitor's session is "waiting" until the PC vouches for it ({"t":"auth","s":N} on the PC's own socket). While
//     waiting it gets PRE_MSGS messages, PRE_BYTES bytes and PRE_SECONDS seconds, and the PC gets PRE_PC_MSGS about it.
//     All of that was paid for as it connected, so a stranger can't spend a PC's share of the day;
//   - every message after that is counted: the Relay asks the Ledger for BLOCK messages at a time;
//   - at most SESSIONS vouched-for sessions, PRE_PER_PC waiting ones, PRE_PER_IP of them from one address.
//
// Everything this object must remember between messages lives on the sockets themselves (their attachments), so it
// can sleep (WebSocket Hibernation) between messages at no cost and lose nothing. When the PC's connection ends,
// what it had paid for and not used is kept ("left") for its next connection.
//   the PC's socket:     { r: "pc", pcid, own, allow, next, vouched }   (own: the owner's account)
//   a visitor's socket:  { r: "c", s, sub, ip, auth, t0, pm, pb, pp, u }

import { CLOSE, BLOCK, MAX_RELAY, MAX_NOTE, PRE_MSGS, PRE_PC_MSGS, PRE_BYTES, PRE_SECONDS, PRE_PER_IP, PRE_PER_PC, SESSIONS } from "./config.js";

const REASON = {
  [CLOSE.replaced]: "another connection took over", [CLOSE.offline]: "the PC went dark", [CLOSE.preauth]: "not let in",
  [CLOSE.dropped]: "ended by the PC", [CLOSE.full]: "the PC is full", [CLOSE.resting]: "the relay is resting until 00:00 UTC",
  [CLOSE.pcShare]: "this PC has used its share of today", [CLOSE.subShare]: "this account has used its share of today",
  [CLOSE.unknown]: "this PC isn't registered", [CLOSE.busy]: "too many are waiting",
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

export class Relay {
  constructor(state, env, clock = () => Date.now()) {
    this.ctx = state;
    this.env = env;
    this.clock = clock;
    this.asking = null;   // the one ask of the Ledger in flight, if any
  }

  // The door has checked the ticket and says who this is in X-UC-* headers of its own (for a PC, sub is its owner).
  async fetch(request) {
    const h = request.headers;
    const who = { role: h.get("X-UC-Role"), pcid: h.get("X-UC-Pcid") || "", sub: h.get("X-UC-Sub") || "", ip: h.get("X-UC-IP") || "" };
    if (who.role === "kick") {   // the PC was unlinked: its connection and its sessions end now
      this.closeAll(CLOSE.unknown);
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
    if (!this.pc()) { const seen = await this.ctx.storage.get("seen"); return { code: CLOSE.offline, reason: seen ? "last seen " + seen : "never seen" }; }
    this.sweep();
    const waiting = this.live("c").map(att).filter(a => !a.auth);
    if (waiting.length >= PRE_PER_PC || waiting.filter(a => a.ip === who.ip).length >= PRE_PER_IP) return { code: CLOSE.busy };
    return null;
  }

  async attach(ws, who) {
    const now = this.clock();
    if (who.role === "pc") {
      // what the connection before this one had paid for and not used, and the vouches it hadn't reported yet
      let allow = 0, vouched = 0;
      for (const old of this.live("pc")) { const o = att(old); allow += o.allow; vouched += o.vouched; this.end(old, CLOSE.replaced); }
      const left = await this.ctx.storage.get("left");
      if (left) { allow += left.allow; vouched += left.vouched; await this.ctx.storage.delete("left"); }
      this.closeVisitors(CLOSE.offline);   // their sessions belonged to the connection that just went
      this.ctx.acceptWebSocket(ws, ["pc"]);
      ws.serializeAttachment({ r: "pc", pcid: who.pcid, own: who.sub, allow: Math.min(allow, BLOCK), next: 1, vouched: Math.min(vouched, BLOCK) });
      this.ctx.storage.put("seen", now);
      note(ws, { t: "ready" });
      return;
    }
    const pc = this.pc(), pa = att(pc);
    const s = pa.next;
    pa.next = s >= 0xFFFFFFFF ? 1 : s + 1;
    pc.serializeAttachment(pa);
    this.ctx.acceptWebSocket(ws, ["c", "s" + s]);
    ws.serializeAttachment({ r: "c", s, sub: who.sub, ip: who.ip, auth: false, t0: now, pm: 0, pb: 0, pp: 0, u: 0 });
    note(pc, { t: "open", s });
  }

  // End one socket ourselves. A visitor's end is told to the PC unless the PC asked for it.
  end(ws, code, tellPc = true) {
    const a = att(ws);
    if (!a || a.done) return;
    a.done = true;
    try { ws.serializeAttachment(a); } catch { /* already gone */ }
    try { ws.close(code, REASON[code] || ""); } catch { /* already gone */ }
    if (a.r === "c" && tellPc) { const pc = this.pc(); if (pc) note(pc, { t: "close", s: a.s }); }
    if (a.r === "pc" && code !== CLOSE.replaced) this.keep(a);   // (a replaced one hands its counts straight over)
  }

  // The PC's connection has ended: what it paid for and didn't use waits for the next one.
  keep(a) { if (a.allow > 0 || a.vouched > 0) this.ctx.storage.put("left", { allow: a.allow, vouched: a.vouched }); }

  closeVisitors(code) { for (const c of this.live("c")) this.end(c, code, false); }

  closeAll(code) {
    this.closeVisitors(code);
    for (const pc of this.live("pc")) this.end(pc, code);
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
    const subs = {}, reported = pa.vouched;
    for (const c of this.live("c")) {
      const a = att(c);
      if (a.u > 0) { subs[a.sub] = (subs[a.sub] || 0) + a.u; a.u = 0; c.serializeAttachment(a); }
    }
    let got;
    try {
      const stub = this.env.LEDGER.get(this.env.LEDGER.idFromName("ledger"));
      got = await (await stub.fetch("https://ledger/", { method: "POST", body: JSON.stringify({ op: "grant", pcid: pa.pcid, owner: pa.own, subs, vouched: reported }) })).json();
    } catch { got = { ok: false, why: "resting" }; }   // no answer is a no
    if (!got || !got.ok) { this.closeAll(got && got.why === "pc" ? CLOSE.pcShare : CLOSE.resting); return false; }
    if (!Number.isInteger(got.block) || got.block < 2) { this.closeAll(CLOSE.resting); return false; }
    const block = got.block - 1;   // the ask itself was one
    const pc = this.pc();   // (the PC's connection may have changed while the Ledger answered)
    if (!pc) { this.keep({ allow: block, vouched: 0 }); return true; }
    const now = att(pc);
    now.allow = Math.min(now.allow + block, BLOCK);
    now.vouched = Math.max(0, now.vouched - reported);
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

  // The PC's own word about a session: {"t":"auth","s":N} vouches for it, {"t":"drop","s":N} ends it.
  async fromPcNote(pc, text) {
    if (text.length > MAX_NOTE) return this.end(pc, 1009);
    let n;
    try { n = JSON.parse(text); } catch { n = null; }
    const c = n && Number.isInteger(n.s) ? this.session(n.s) : null;
    const a = c ? att(c) : null;
    if (a && !a.auth) {   // about a waiting session: paid for as it connected
      a.pp++;
      if (a.pp > PRE_PC_MSGS) return this.end(c, CLOSE.preauth);
      c.serializeAttachment(a);
    } else if (!await this.spend()) return;
    if (!c || (att(c) || { done: true }).done) return;
    if (n.t === "drop") return this.end(c, CLOSE.dropped, false);
    if (n.t === "auth" && !a.auth) {
      if (this.live("c").map(att).filter(x => x.auth).length >= SESSIONS) return this.end(c, CLOSE.full);
      a.auth = true;
      c.serializeAttachment(a);
      const pa = att(pc);
      pa.vouched++;
      pc.serializeAttachment(pa);
    }
  }

  async webSocketClose(ws, code) {
    const a = att(ws);
    try { ws.close(code === 1005 || code === 1006 ? 1000 : code); } catch { /* already closed */ }
    if (!a || a.done) return;
    a.done = true;
    try { ws.serializeAttachment(a); } catch { /* already gone */ }
    if (a.r === "pc") {
      this.closeVisitors(CLOSE.offline);
      this.ctx.storage.put("seen", this.clock());
      this.keep(a);
    } else {
      const pc = this.pc();
      if (pc) note(pc, { t: "close", s: a.s });
    }
  }

  async webSocketError(ws) { return this.webSocketClose(ws, 1011); }
}
