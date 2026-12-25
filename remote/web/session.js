// One session with one PC, through the relay: the browser's end of the session protocol (the maintainers' notes,
// Remote, "Step 2a as built"; undercover/core/remotelink.py is the PC's end and the reference).
//
// The relay is told nothing but a one-minute ticket. Everything else is sealed (Noise IK, noise.js) and batched
// (wire.js): the handshake's two messages, then frames [type u8][stream u32 BE][payload]:
//   HELLO 0x01 (PC, JSON)   ENROL 0x02 (us, JSON, stream 0)   ERROR 0x03 (PC, JSON {error}, then the session ends)
//   ASK 0x05 (us, JSON {proof, name, r}, stream 0, in place of ENROL: a browser with no code asks the owner to add it; only
//   to a PC whose HELLO carried "ask")   ASKED 0x06 (PC, JSON {r, left}: its random part, then the session ends)
//   READY 0x04 (us, stream 0, empty: a known device's first frame, sent the moment it reads HELLO and before the page
//   is fetched; an older PC ignores it)
//   WATCH 0x20 (us, stream 0, JSON {on, hidden}: tell me when my status or jobs change; only to a PC whose HELLO
//   carried "watch")   STATE 0x21 (PC, stream 0, JSON {status, jobs, ask, off}: what changed; see SealedFrame)
//   REQ 0x10 (us, JSON {m, p, h, n})   BODY 0x11   END 0x12   RES 0x13 (PC, JSON {s, h})   CANCEL 0x14   CREDIT 0x15 (u32)
// Streams are ours, start at 1 and only go up. We may send 1 MiB of a body before the PC grants more; the PC may send
// 2 MiB of an answer before we grant more, so the caller must grant (stream.grant) as it consumes.
//
// Whatever the PC sends is untrusted: sizes are capped, JSON is parsed defensively, and anything malformed ends the
// session. Nothing here touches the page: the shell decides what passes on (headers, types) to a frame.

import * as noise from "./noise.js";
import * as wire from "./wire.js";

export const HELLO = 0x01, ENROL = 0x02, ERROR = 0x03, READY = 0x04, ASK = 0x05, ASKED = 0x06, REQ = 0x10, BODY = 0x11, END = 0x12, RES = 0x13, CANCEL = 0x14, CREDIT = 0x15;
export const WATCH = 0x20, STATE = 0x21;
const WATCH_MAX = 3600;   // the longest silence a PC may promise (HELLO's "watch", in seconds); more is read as none
const HEAD = 5;
const MAX_PLAIN = noise.MAX_MSG - noise.TAG;
export const MAX_CHUNK = MAX_PLAIN - HEAD;   // body bytes in one frame
export const OUT_WINDOW = 1 << 20;           // what we may send before the PC grants more
export const IN_WINDOW = 2 << 20;            // what the PC may send before we grant more
const MAX_JSON = 16384, MAX_PATH = 2048, MAX_STREAMS = 16;
const FAST_MS = 20, FLUSH_AT = 512 * 1024;
const HANDSHAKE_MS = 10000;
export const METHODS = ["GET", "POST", "DELETE"];
const HEADERS_OUT = ["content-type", "range", "if-none-match", "x-filename", "x-name"];

// The relay's close codes (remote/worker/relay.js), as the shell says them.
export const CLOSED = {
  4000: "replaced", 4001: "offline", 4002: "timeout", 4003: "dropped", 4004: "unknown", 4008: "full", 4009: "busy",
  4290: "resting", 4291: "owner-share", 4292: "visitor-share", 4293: "tries",
};

export class SessionError extends Error {
  constructor(message, kind = "error", detail = null) { super(message); this.kind = kind; this.detail = detail; }
}

const enc = new TextEncoder(), dec = new TextDecoder("utf-8", { fatal: true });

export function frame(type, stream, payload = new Uint8Array(0)) {
  const out = new Uint8Array(HEAD + payload.length);
  const dv = new DataView(out.buffer);
  dv.setUint8(0, type);
  dv.setUint32(1, stream, false);
  out.set(payload, HEAD);
  return out;
}

function json(bytes, max = MAX_JSON) {
  if (bytes.length > max) return null;
  try { const v = JSON.parse(dec.decode(bytes)); return v && typeof v === "object" && !Array.isArray(v) ? v : null; }
  catch { return null; }
}

// A stream: one request and its answer. on.res(status, headers), on.body(Uint8Array), on.end(), on.err(SessionError).
class Stream {
  constructor(session, id, length, on) {
    Object.assign(this, { session, id, length, on, sent: 0, credit: OUT_WINDOW, waiting: [], window: IN_WINDOW, unpaid: 0, answered: false, done: false });
  }
  // Body bytes for the request (at most what was said in REQ). Resolves once they're queued; waits for credit.
  async write(bytes) {
    let view = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
    if (this.sent + view.length > this.length) throw new SessionError("more body than the request said");
    while (view.length) {
      if (this.done) throw new SessionError("the request has ended", "cancelled");
      if (this.credit <= 0) { await new Promise(r => this.waiting.push(r)); continue; }
      const n = Math.min(view.length, MAX_CHUNK, this.credit);
      this.credit -= n;
      this.sent += n;
      this.session._send(BODY, this.id, view.subarray(0, n));
      view = view.subarray(n);
    }
  }
  finish() {
    if (this.sent !== this.length) throw new SessionError("the body is shorter than the request said");
    this.session._send(END, this.id);
  }
  // The caller has consumed n answer bytes: the PC may send that many more.
  grant(n) {
    if (this.done || !(n > 0)) return;
    this.unpaid += n;
    if (this.unpaid >= 64 * 1024) {
      const b = new Uint8Array(4); new DataView(b.buffer).setUint32(0, this.unpaid, false);
      this.window += this.unpaid;
      this.unpaid = 0;
      this.session._send(CREDIT, this.id, b);
    }
  }
  cancel() {
    if (this.done) return;
    this._end();
    this.session._send(CANCEL, this.id);
  }
  _credit(n) { this.credit = Math.min(this.credit + n, OUT_WINDOW); this.waiting.splice(0).forEach(r => r()); }
  _end() { this.done = true; this.waiting.splice(0).forEach(r => r()); this.session.streams.delete(this.id); }
}

// ---- approving a new browser: the number both ends work out (undercover/core/remote.py ask_commit, ask_number; the two
// are checked against tests/ask_number.json). 32 bytes each: the handshake's hash, this browser's random part, the PC's.
const b64u = bytes => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const digest = async (...parts) => new Uint8Array(await crypto.subtle.digest("SHA-256", await new Blob(parts).arrayBuffer()));
function part32(text) {   // 32 bytes from base64url, or null
  if (typeof text !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(text)) return null;
  const b = Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/") + "="), c => c.charCodeAt(0));
  return b.length === 32 ? b : null;
}
export async function askCommit(pcPart) { return b64u(await digest(enc.encode("uc-ask"), pcPart)); }
export async function askNumber(handshake, ours, pcPart) {
  if (handshake.length !== 32 || ours.length !== 32 || pcPart.length !== 32) throw new SessionError("32 bytes each.");
  const h = await digest(enc.encode("uc-ask-number"), handshake, ours, pcPart);
  return String(new DataView(h.buffer).getBigUint64(0, false) % 1000000n).padStart(6, "0");
}

export class Session {
  // relay: "wss://goundercover.app/relay"; ticket: from POST /relay/ticket; pcKey: the PC's static key (32 bytes, from
  // its link); device: {priv, pub} (non-extractable). WebSocketImpl is for the tests.
  static open({ relay, pcid, ticket, pcKey, device, WebSocketImpl = WebSocket }) {
    const s = new Session();
    s.pcid = pcid;
    s.streams = new Map();
    s.next = 1;
    s.out = [];
    s.outBytes = 0;
    s.timer = null;
    s.state = "connecting";
    s.closed = new Promise(r => { s._closedR = r; });
    s.hello = new Promise((res, rej) => { s._helloR = res; s._helloJ = rej; });
    s.hello.catch(() => {});
    s.listeners = new Set();
    s.ws = new WebSocketImpl(`${relay}/c/${pcid}`, ["undercover.v1", `ticket.${ticket}`]);
    s.ws.binaryType = "arraybuffer";
    s.deadline = setTimeout(() => s._fail(new SessionError("The PC didn't answer in time.", "timeout")), HANDSHAKE_MS);
    s.ws.onopen = () => { s.opened = true; s._start(pcKey, device).catch(e => s._fail(e)); };
    s.ws.onmessage = ev => s._message(ev.data);
    // (an ask's answer and the end come together: what has arrived is read before the end is)
    s.ws.onclose = ev => s.asking ? (s._in || Promise.resolve()).then(() => s._closedBy(ev.code, ev.reason)) : s._closedBy(ev.code, ev.reason);
    s.ws.onerror = () => {};
    return s;
  }

  async _start(pcKey, device) {
    this.hs = await noise.Handshake.create({ initiator: true, s: device, prologue: noise.prologue(this.pcid), rs: pcKey });
    const m1 = await this.hs.writeMessage();
    this.state = "handshake";
    this.ws.send(wire.pack([m1]));
  }

  _message(data) {
    if (typeof data === "string") return;   // the relay's own notes: nothing we act on (close codes say what matters)
    let msgs;
    try { msgs = wire.unpack(new Uint8Array(data)); } catch (e) { return this._fail(new SessionError("The relay sent something unreadable.")); }
    // Handled strictly in order: each message waits for the one before (the transport opens them in order too).
    this._in = (this._in || Promise.resolve()).then(async () => { for (const m of msgs) await this._one(m); }).catch(e => this._fail(e));
  }

  async _one(msg) {
    if (this.state === "closed") return;
    if (this.state === "handshake") {
      if ((await this.hs.readMessage(msg)).length) throw new SessionError("The PC's handshake carried something unexpected.");
      this.transport = new noise.Transport(...await this.hs.split());
      this.hash = this.hs.handshakeHash;
      this.hs = null;
      this.state = "hello";
      return;
    }
    if (!this.transport) throw new SessionError("A message before the handshake.");
    const plain = await this.transport.open(msg);
    if (plain.length < HEAD) throw new SessionError("A frame too short to read.");
    const dv = new DataView(plain.buffer, plain.byteOffset, HEAD);
    const type = dv.getUint8(0), id = dv.getUint32(1, false), body = plain.subarray(HEAD);
    if (type === HELLO && id === 0) return this._helloFrame(body);
    if (type === ERROR && id === 0) {
      const e = json(body);
      // the PC's own words, marked as its own (the maintainers' notes, CounterIntelligence, CI-106)
      const said = e && typeof e.error === "string" && e.error.trim() ? "The PC said: " + e.error.trim().slice(0, 300) : "The PC ended the session.";
      return this._fail(new SessionError(said, "refused"));
    }
    if (type === ASKED && id === 0 && this.asking) return this._askedFrame(body);
    if (this.state !== "open") throw new SessionError("A frame before the PC said hello.");
    if (type === STATE && id === 0) return this._stateFrame(body);
    const st = this.streams.get(id);
    if (!st) return;   // a late frame for a stream that has ended: harmless
    if (type === RES) {
      const r = json(body);
      if (!r || st.answered || !Number.isInteger(r.s) || r.s < 100 || r.s > 599 || (r.h && typeof r.h !== "object")) throw new SessionError("An answer this browser couldn't read.");
      st.answered = true;
      const h = {};
      for (const [k, v] of Object.entries(r.h || {})) if (typeof v === "string" && k.length < 64 && v.length <= 1024) h[k.toLowerCase()] = v;
      st.on.res && st.on.res(r.s, h);
    } else if (type === BODY) {
      if (!st.answered) throw new SessionError("A body before its answer.");
      st.window -= body.length;
      if (st.window < 0) throw new SessionError("The PC sent more than this browser allowed.");
      st.on.body && st.on.body(body.slice());
    } else if (type === END) {
      st._end();
      st.on.end && st.on.end();
    } else if (type === CANCEL) {
      st._end();
      st.on.err && st.on.err(new SessionError("The PC stopped answering that.", "cancelled"));
    } else if (type === CREDIT && body.length === 4) {
      st._credit(new DataView(body.buffer, body.byteOffset, 4).getUint32(0, false));
    } else throw new SessionError("A frame this browser doesn't know.");
  }

  _helloFrame(body) {
    const h = json(body);
    if (!h || h.v !== 1) throw new SessionError("The PC said hello in a way this page doesn't understand. It may need an update.", "version");
    if (h.enrol === true) {
      if (this.state !== "hello") throw new SessionError("An unexpected hello.");
      this.state = "enrol";
      clearTimeout(this.deadline);
      this.commit = part32(h.ask) ? h.ask : null;   // (the PC takes asks: its commitment to its random part)
      return this._helloR(this.commit ? { enrol: true, ask: true } : { enrol: true });
    }
    if (this.state !== "hello" && this.state !== "enrol") throw new SessionError("An unexpected hello.");
    const clean = v => typeof v === "string" ? v.slice(0, 120) : "";
    const info = { app: clean(h.app), pc: clean(h.pc).slice(0, 40), person: clean(h.person), device: clean(h.device), owner: h.owner === true, full: h.full === true,
                   groups: Array.isArray(h.groups) ? h.groups.filter(g => typeof g === "string").slice(0, 16).map(clean) : [],
                   watch: Number.isInteger(h.watch) && h.watch >= 1 && h.watch <= WATCH_MAX ? h.watch : 0 };
    const first = this.state === "hello";   // (after ENROL, the ENROL itself was the first frame)
    this.state = "open";
    clearTimeout(this.deadline);
    if (first) { this._send(READY, 0); this._flush(); }
    this.info = info;
    this._helloR(info);
  }

  // Pushed status: ask the PC to tell us when the status or jobs change ({} = watch, shown), or to stop ({on: false}).
  // Only for a PC whose HELLO said "watch" (an older one doesn't know the frame).
  watch({ on = true, hidden = false } = {}) {
    if (this.state !== "open" || !this.info || !this.info.watch) return false;
    const w = {};
    if (on !== true) w.on = false;
    else if (hidden === true) w.hidden = true;
    this._send(WATCH, 0, enc.encode(JSON.stringify(w)));
    return true;
  }

  // A STATE: what changed, handed to onState as {status?, jobs?, ask?: [...], off?: true}, or null if it couldn't be
  // read (the caller stops trusting pushes; the session itself goes on). A key that is absent means "as before".
  _stateFrame(body) {
    if (!this.onState) return;
    const v = json(body, MAX_PLAIN);   // (one frame at most: the PC asks for a GET of anything larger)
    let out = null;
    if (v && typeof v === "object" && !Array.isArray(v)) {
      out = {};
      if ("status" in v) out.status = v.status;
      if ("jobs" in v) out.jobs = v.jobs;
      if ("ask" in v) out.ask = Array.isArray(v.ask) && v.ask.length <= 2 && v.ask.every(a => a === "status" || a === "jobs") ? [...new Set(v.ask)] : null;
      if ("off" in v) out.off = v.off === true ? true : null;
      if (out.ask === null || out.off === null) out = null;
    }
    this.onState(out);
  }

  // A new device's one try: {code, proof, name}. Resolves with the HELLO that follows, or rejects (the PC said no).
  async enrol({ code, proof, name }) {
    if (this.state !== "enrol") throw new SessionError("This session isn't waiting to enrol.");
    this.hello = new Promise((res, rej) => { this._helloR = res; this._helloJ = rej; });
    this.hello.catch(() => {});
    this.deadline = setTimeout(() => this._fail(new SessionError("The PC didn't answer in time.", "timeout")), HANDSHAKE_MS);
    this._send(ENROL, 0, enc.encode(JSON.stringify({ code: String(code), proof: String(proof), name: String(name || "").slice(0, 60) })));
    return this.hello;
  }

  // Ask the PC's owner to add this browser: {proof, name}. Resolves with {number, left}: the six digits to show, and the
  // seconds they are good for. One ask a session, and the session is over with the answer. Nothing here tries again:
  // whoever carries the session could drop it each time and wait for a number of its choice, so a new ask is always a
  // person's press (the maintainers' notes, CounterIntelligence, report 95).
  async ask({ proof, name }) {
    if (this.state !== "enrol" || !this.commit || this.asking) throw new SessionError("This session can't ask.");
    const a = this.asking = { ours: crypto.getRandomValues(new Uint8Array(32)) };
    const answer = new Promise((res, rej) => { a.res = res; a.rej = rej; });
    answer.catch(() => {});
    this.deadline = setTimeout(() => this._fail(new SessionError("The PC didn't answer in time.", "timeout")), HANDSHAKE_MS);
    this._send(ASK, 0, enc.encode(JSON.stringify({ proof: String(proof), name: String(name || "").slice(0, 40), r: b64u(a.ours) })));
    return answer;
  }

  async _askedFrame(body) {
    const a = this.asking, v = json(body), theirs = v && part32(v.r);
    if (!a.res || !theirs || !Number.isInteger(v.left) || v.left < 1 || v.left > 3600) throw new SessionError("An answer this browser couldn't read.");
    if (await askCommit(theirs) !== this.commit) throw new SessionError("Something between this browser and the PC changed what was sent. Nothing was added.", "changed");
    const number = await askNumber(this.hash, a.ours, theirs), { res } = a;
    a.res = a.rej = null;
    res({ number, left: v.left });
    this.close();
  }

  // A request: {m, p, h, n}. Returns the stream; the answer arrives through on (res, body, end, err).
  request({ m, p, h = {}, n = 0 }, on) {
    if (this.state !== "open") throw new SessionError("The session isn't open.", "closed");
    if (!METHODS.includes(m)) throw new SessionError(`${m} isn't a method the PC takes.`);
    if (typeof p !== "string" || !p.startsWith("/") || p.length > MAX_PATH || /[\s\x00-\x1f\x7f]/.test(p)) throw new SessionError("A path the PC won't take.");
    if (!(Number.isInteger(n) && n >= 0)) throw new SessionError("A body length that isn't a count.");
    if (this.streams.size >= MAX_STREAMS) throw new SessionError("Too many requests at once.", "busy");
    const headers = {};
    for (const [k, v] of Object.entries(h)) if (HEADERS_OUT.includes(k.toLowerCase()) && typeof v === "string" && v.length <= 1024) headers[k.toLowerCase()] = v;
    const id = this.next++;
    const st = new Stream(this, id, n, on || {});
    this.streams.set(id, st);
    this._send(REQ, id, enc.encode(JSON.stringify({ m, p, h: headers, n })));
    return st;
  }

  // Frames are sealed in the order given, and wait 20 ms for company (or go at once past 512 KiB queued).
  _send(type, id, payload) {
    if (this.state === "closed" || !this.transport) return;
    const sealed = this.transport.seal(frame(type, id, payload));
    this.out.push(sealed);
    this.outBytes += payload ? payload.length + HEAD + noise.TAG : HEAD + noise.TAG;
    if (this.outBytes >= FLUSH_AT) this._flush();
    else if (!this.timer) this.timer = setTimeout(() => this._flush(), FAST_MS);
  }

  async _flush() {
    clearTimeout(this.timer);
    this.timer = null;
    const pending = this.out.splice(0);
    this.outBytes = 0;
    if (!pending.length) return;
    try {
      const msgs = await Promise.all(pending);
      if (this.state === "closed") return;
      for (const b of wire.batches(msgs)) this.ws.send(b);
    } catch (e) { this._fail(e instanceof SessionError ? e : new SessionError("The session's encryption failed.")); }
  }

  close() {
    if (this.state === "closed") return;
    this._flush();
    this._finish(new SessionError("Closed.", "closed"));
    try { this.ws.close(1000); } catch { /* already closed */ }
  }

  _fail(err) {
    if (this.state === "closed") return;
    this._finish(err instanceof SessionError ? err : new SessionError(String(err && err.message || err)));
    try { this.ws.close(1000); } catch { /* already closed */ }
  }

  _closedBy(code, reason) {
    if (this.state === "closed") return;
    // Never opened: the door said no before the upgrade (a ticket used, run out, or from another address: one retry
    // with a new ticket is worth it) or the relay can't be reached. A browser can't tell which.
    const kind = CLOSED[code] || (this.opened ? "closed" : "door");
    let detail = null;
    if (kind === "offline") {   // the relay's reason: "last seen <ms since 1970>" or "never seen"
      const m = /^last seen (\d{1,15})$/.exec(String(reason || ""));
      detail = m ? { seen: Number(m[1]) } : null;
    }
    this._finish(new SessionError(kind === "closed" ? "The connection ended." : kind === "door" ? "The relay didn't let this connection in." : kind, kind, detail));
  }

  _finish(err) {
    this.state = "closed";
    clearTimeout(this.deadline);
    clearTimeout(this.timer);
    this._helloJ(err);
    if (this.asking && this.asking.rej) this.asking.rej(err);
    for (const st of [...this.streams.values()]) { st._end(); st.on.err && st.on.err(err); }
    this._closedR(err);
  }
}
