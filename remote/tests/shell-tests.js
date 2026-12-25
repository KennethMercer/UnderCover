// The shell's checks (remote/web/session.js and friends), run by tests.js. A stand-in WebSocket carries the session to
// a stand-in PC that speaks the real protocol (Noise IK as the responder, frames as undercover/core/remotelink.py
// builds them), so everything the browser's end does is exercised short of a real relay.

import * as noise from "../web/noise.js";
import * as wire from "../web/wire.js";
import * as S from "../web/session.js";
import { cleanSaved, cleanPc } from "../web/store.js";
import { staticPath } from "../web/host.js";
import * as door from "../web/door.js";

const enc = new TextEncoder(), dec = new TextDecoder();
const ok = (cond, what) => { if (!cond) throw new Error(what || "check failed"); };
const eq = (a, b, what) => { const x = JSON.stringify(a), y = JSON.stringify(b); if (x !== y) throw new Error(`${what || "not equal"}: ${x} != ${y}`); };
const tick = (ms = 0) => new Promise(r => setTimeout(r, ms));
const until = async (cond, what, ms = 3000) => { const t = Date.now(); while (!cond()) { if (Date.now() - t > ms) throw new Error(`timed out: ${what}`); await tick(5); } };

function frame(type, id, payload = new Uint8Array(0)) {
  const out = new Uint8Array(5 + payload.length);
  new DataView(out.buffer).setUint8(0, type);
  new DataView(out.buffer).setUint32(1, id, false);
  out.set(payload, 5);
  return out;
}
const j = o => enc.encode(JSON.stringify(o));

// A PC: answers the handshake, says hello (or asks to enrol), and records every frame it gets.
async function pcKit({ enrol = false, hello = { v: 1, app: "1.2.1", pc: "DESK-7", person: "Sam", device: "Phone", owner: true, full: true, groups: [] } } = {}) {
  const pcid = "pc_" + "a".repeat(22);
  const pcKey = await noise.generateKey();
  const device = await noise.generateKey();
  const pc = { frames: [], sockets: [], transport: null, enrol, hello };
  class FakeWS {
    constructor(url, protocols) {
      Object.assign(this, { url, protocols, sent: [], closedWith: null });
      pc.sockets.push(this);
      pc.ws = this;
      setTimeout(() => this.onopen && this.onopen(), 0);
    }
    send(data) { this.sent.push(data); pc._in = (pc._in || Promise.resolve()).then(() => pc.take(data)).catch(e => { pc.error = e; }); }
    close(code) { this.closedWith = code; }
  }
  pc.take = async data => {
    for (const m of wire.unpack(new Uint8Array(data))) {
      if (!pc.transport) {
        const hs = await noise.Handshake.create({ initiator: false, s: pcKey, prologue: noise.prologue(pcid) });
        ok((await hs.readMessage(m)).length === 0, "an empty first payload");
        pc.deviceKey = hs.remoteStatic;
        const m2 = await hs.writeMessage();
        pc.hash = hs.handshakeHash;
        pc.transport = new noise.Transport(...await hs.split());
        pc.deliver([m2]);
        await pc.send(S.HELLO, 0, j(pc.enrol ? { v: 1, enrol: true, ...pc.enrol } : pc.hello));
        continue;
      }
      const p = await pc.transport.open(m);
      const dv = new DataView(p.buffer, p.byteOffset);
      pc.frames.push({ type: dv.getUint8(0), id: dv.getUint32(1, false), body: p.slice(5) });
    }
  };
  pc.deliver = msgs => { for (const b of wire.batches(msgs)) pc.ws.onmessage({ data: b.buffer.slice(b.byteOffset, b.byteOffset + b.length) }); };
  pc.send = async (type, id, payload) => pc.deliver([await pc.transport.seal(frame(type, id, payload))]);
  pc.sendMany = async list => pc.deliver(await Promise.all(list.map(([t, id, p]) => pc.transport.seal(frame(t, id, p)))));
  pc.of = (type, id) => pc.frames.filter(f => f.type === type && (id === undefined || f.id === id));
  const open = () => S.Session.open({ relay: "wss://relay.test/relay", pcid, ticket: "t.i.k", pcKey: pcKey.pub, device, WebSocketImpl: FakeWS });
  return { pc, pcid, device, open };
}

async function sessionBasics() {
  const { pc, pcid, device, open } = await pcKit();
  const s = open();
  eq(pc.ws.url, `wss://relay.test/relay/c/${pcid}`, "the relay address");
  eq(pc.ws.protocols, ["undercover.v1", "ticket.t.i.k"], "the ticket rides in the subprotocols");
  const who = await s.hello;
  eq(who, { app: "1.2.1", pc: "DESK-7", person: "Sam", device: "Phone", owner: true, full: true, groups: [], watch: 0 }, "the hello");
  eq([...pc.deviceKey], [...device.pub], "the PC learns this device's key");
  await until(() => pc.of(S.READY).length === 1, "READY");
  eq(pc.frames[0].type, S.READY, "READY is the first sealed frame, at once");
  eq([pc.frames[0].id, pc.frames[0].body.length], [0, 0], "READY: stream 0, empty");

  // a GET, answered in pieces
  const got = [];
  let res = null, ended = false;
  const st = s.request({ m: "GET", p: "/api/status", h: { Accept: "x", "If-None-Match": "\"e1\"", cookie: "no" } },
                       { res: (code, h) => { res = { code, h }; }, body: b => got.push(dec.decode(b)), end: () => { ended = true; } });
  eq(st.id, 1, "streams start at 1");
  await until(() => pc.of(S.REQ).length === 1, "the REQ");
  const req = JSON.parse(dec.decode(pc.of(S.REQ)[0].body));
  eq(req, { m: "GET", p: "/api/status", h: { "if-none-match": "\"e1\"" }, n: 0 }, "only the passed headers go");
  await pc.sendMany([[S.RES, 1, j({ s: 200, h: { "Content-Type": "application/json" } })], [S.BODY, 1, enc.encode('{"a"')], [S.BODY, 1, enc.encode(":1}")], [S.END, 1]]);
  await until(() => ended, "the END");
  eq(res, { code: 200, h: { "content-type": "application/json" } }, "the answer");
  eq(got.join(""), '{"a":1}', "the body");
  ok(!s.streams.has(1), "an ended stream is forgotten");

  // what the session refuses before it sends anything
  for (const bad of [{ m: "PUT", p: "/x" }, { m: "GET", p: "x" }, { m: "GET", p: "/a b" }, { m: "GET", p: "/" + "a".repeat(2048) }, { m: "GET", p: "/x", n: -1 }]) {
    let threw = false;
    try { s.request(bad, {}); } catch (e) { threw = e instanceof S.SessionError; }
    ok(threw, `refused locally: ${JSON.stringify(bad).slice(0, 60)}`);
  }
  eq(s.next, 2, "a refused request takes no stream number");

  // a cancel goes to the PC; late frames for it are dropped quietly
  const c = s.request({ m: "GET", p: "/api/jobs/1/events" }, {});
  c.cancel();
  await until(() => pc.of(S.CANCEL, 2).length === 1, "the CANCEL");
  await pc.sendMany([[S.RES, 2, j({ s: 200, h: {} })], [S.END, 2]]);
  await tick(20);
  eq(s.state, "open", "late frames for a cancelled stream are harmless");
  s.close();
  await s.closed;
  return "hello, a GET in pieces, headers filtered, local refusals, cancel";
}

async function sessionWindows() {
  const { pc, open } = await pcKit();
  const s = open();
  await s.hello;
  // an upload: 1 MiB goes, then it waits for the PC's credit
  const size = 2.5 * 1024 * 1024;
  const st = s.request({ m: "POST", p: "/api/upload", h: { "content-type": "audio/wav", "x-filename": "a.wav" }, n: size }, {});
  let done = false;
  const w = st.write(new Uint8Array(size)).then(() => { done = true; });
  const bodyBytes = () => pc.of(S.BODY, 1).reduce((a, f) => a + f.body.length, 0);
  await until(() => bodyBytes() === 1 << 20, "the first window");
  await tick(60);
  eq(bodyBytes(), 1 << 20, "no more than the window before credit");
  ok(Math.max(...pc.of(S.BODY, 1).map(f => f.body.length)) <= S.MAX_CHUNK, "each frame within one Noise message");
  const credit = n => { const b = new Uint8Array(4); new DataView(b.buffer).setUint32(0, n, false); return b; };
  await pc.send(S.CREDIT, 1, credit(1 << 20));
  await until(() => bodyBytes() === 2 << 20, "the second window");
  await pc.send(S.CREDIT, 1, credit(1 << 20));
  await w;
  ok(done, "the write finishes");
  st.finish();
  await until(() => pc.of(S.END, 1).length === 1, "the END");
  eq(bodyBytes(), size, "the whole body");
  let threw = false;
  try { await st.write(new Uint8Array(1)); } catch { threw = true; }
  ok(threw, "no more than the request said");

  // an answer: we grant as the caller consumes; past 2 MiB without a grant, the session ends
  const a = s.request({ m: "GET", p: "/files/big.wav" }, { body: b => a.grant(b.length) });
  await until(() => pc.of(S.REQ).length === 2, "the second REQ");
  const chunk = new Uint8Array(60000);
  const sends = [[S.RES, 2, j({ s: 200, h: { "content-type": "audio/wav" } })]];
  for (let i = 0; i < 70; i++) sends.push([S.BODY, 2, chunk]);   // 4.2 MB, paid for as it is read
  await pc.sendMany(sends);
  await until(() => pc.of(S.CREDIT, 2).length > 10, "credit for what was read");
  eq(s.state, "open", "a reader that grants keeps the session");
  const greedy = s.request({ m: "GET", p: "/files/other.wav" }, {});   // never grants
  await until(() => pc.of(S.REQ).length === 3, "the third REQ");
  const flood = [[S.RES, 3, j({ s: 200, h: {} })]];
  for (let i = 0; i < 36; i++) flood.push([S.BODY, 3, chunk]);   // 2.16 MB > 2 MiB
  let err = null;
  greedy.on.err = e => { err = e; };
  await pc.sendMany(flood);
  await until(() => s.state === "closed", "the session ends on a flood");
  ok(err && /more than/.test(err.message), "the stream hears why");
  return "1 MiB up before credit, credit releases the rest, answers paid as read, a flood ends the session";
}

async function sessionEnrolAndEndings() {
  // a new device: HELLO {enrol}, one ENROL, then the real HELLO
  {
    const { pc, open } = await pcKit({ enrol: true });
    const s = open();
    eq(await s.hello, { enrol: true }, "asked to enrol");
    let threw = false;
    try { s.request({ m: "GET", p: "/api/status" }, {}); } catch { threw = true; }
    ok(threw, "no requests before enrolment");
    const after = s.enrol({ code: "ABCD-1234", proof: "eyJ.x.y", name: "Sam's phone" });
    await until(() => pc.of(S.ENROL).length === 1, "the ENROL");
    const e = pc.of(S.ENROL)[0];
    eq(e.id, 0, "ENROL on stream 0");
    eq(JSON.parse(dec.decode(e.body)), { code: "ABCD-1234", proof: "eyJ.x.y", name: "Sam's phone" }, "what ENROL carries");
    await pc.send(S.HELLO, 0, j({ v: 1, app: "1.2.1", person: "Sam", device: "Sam's phone", owner: false, full: false, groups: ["covers"] }));
    eq((await after).groups, ["covers"], "the hello after enrolment");
    eq(s.state, "open", "open after enrolment");
    await tick(40);
    eq(pc.of(S.READY).length, 0, "no READY around an enrolment (the ENROL was the sealed frame)");
    s.close();
  }
  // the PC says no: ERROR, its words (capped), and the session ends
  {
    const { pc, open } = await pcKit({ enrol: true });
    const s = open();
    await s.hello;
    const after = s.enrol({ code: "x", proof: "y", name: "z" });
    await until(() => pc.of(S.ENROL).length === 1, "the ENROL");
    await pc.send(S.ERROR, 0, j({ error: "That code has been used. " + "x".repeat(500) }));
    let e = null;
    try { await after; } catch (err) { e = err; }
    ok(e && e.kind === "refused" && e.message.startsWith("The PC said: That code has been used.") && e.message.length <= 313, "the refusal, marked as the PC's words and capped: " + (e && e.message.slice(0, 40)));
    ok(s.state === "closed" && pc.ws.closedWith === 1000, "the session closes");
  }
  // a hello this page doesn't know
  {
    const { open } = await pcKit({ hello: { v: 2 } });
    const s = open();
    let e = null;
    try { await s.hello; } catch (err) { e = err; }
    ok(e && e.kind === "version", "a newer protocol says so");
  }
  // the relay ends it: a dark PC's close code and its last-seen note
  {
    const { pc, open } = await pcKit();
    const s = open();
    await s.hello;
    const st = s.request({ m: "GET", p: "/api/jobs" }, {});
    let heard = null;
    st.on.err = e => { heard = e.kind; };
    pc.ws.onclose({ code: 4001, reason: "last seen 1734700000123" });
    const e = await s.closed;
    eq([e.kind, e.detail], ["offline", { seen: 1734700000123 }], "offline, with when it was last seen (the relay's \"last seen <ms>\")");
    eq(heard, "offline", "open streams hear it");
    for (const [reason, want] of [["never seen", null], ['{"seen":5}', null], ["last seen 12x", null], ["last seen " + "9".repeat(16), null]]) {
      const { pc: pcN, open: openN } = await pcKit();
      const sN = openN();
      await sN.hello;
      pcN.ws.onclose({ code: 4001, reason });
      eq((await sN.closed).detail, want, "offline, no time read from: " + reason.slice(0, 20));
    }
    let e2 = null;
    pc.ws.onclose({ code: 4290, reason: "<b>markup</b>" });
    ok(s.state === "closed", "closed once");
    const { pc: pc2, open: open2 } = await pcKit();
    const s2 = open2();
    await s2.hello;
    pc2.ws.onclose({ code: 4290, reason: "<img src=x onerror=alert(1)>" });
    e2 = await s2.closed;
    eq([e2.kind, e2.detail], ["resting", null], "the relay's words aren't kept");
  }
  // a tampered message ends the session
  {
    const { pc, open } = await pcKit();
    const s = open();
    await s.hello;
    const sealed = await pc.transport.seal(frame(S.RES, 1, j({ s: 200, h: {} })));
    sealed[3] ^= 1;
    pc.deliver([sealed]);
    await until(() => s.state === "closed", "a tampered message ends it");
  }
  // frames the PC may not send
  for (const [t, id, p, what] of [[S.BODY, 1, new Uint8Array(1), "a body before its answer"], [0x7f, 1, new Uint8Array(0), "an unknown type"],
                                  [S.RES, 1, enc.encode("{"), "an unreadable answer"], [S.RES, 1, j({ s: 99, h: {} }), "a status out of range"]]) {
    const { pc, open } = await pcKit();
    const s = open();
    await s.hello;
    s.request({ m: "GET", p: "/x" }, {});
    await pc.send(t, id, p);
    await until(() => s.state === "closed", what);
  }
  return "enrolment, a refusal, a newer PC, the relay's endings, tampering, frames out of place";
}


// Pushed status: WATCH only to a PC that offers it, STATE read strictly and handed on, a bad one handed on as null
// (the session goes on; the shell stops trusting pushes)
// a new browser asks to be added: the PC's part is read only against its commitment, the number is the PC's own, one ask a
// session, and nothing is asked again by itself (CounterIntelligence, report 95: R1, R5)
async function sessionAsk(load) {
  const unhex = s => Uint8Array.from(s.match(/../g) || [], x => parseInt(x, 16));
  const v = await load("ask_number.json");
  for (const r of v.rows) eq([await S.askCommit(unhex(r.pc)), await S.askNumber(unhex(r.handshake), unhex(r.browser), unhex(r.pc))], [r.commit, r.number], r.name);
  const part = crypto.getRandomValues(new Uint8Array(32)), b64 = b => btoa(String.fromCharCode(...b)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const unb64 = t => Uint8Array.from(atob(t.replace(/-/g, "+").replace(/_/g, "/") + "="), c => c.charCodeAt(0));
  const asking = async (hello = { ask: null }) => {
    const { pc, open } = await pcKit({ enrol: { ask: hello.ask || await S.askCommit(part) } });
    const s = open();
    eq(await s.hello, { enrol: true, ask: true }, "an ask is on offer");
    const answer = s.ask({ proof: "eyJ.x.y", name: "Sam's phone" });
    await until(() => pc.of(S.ASK).length === 1, "the ASK");
    return { pc, s, answer, sent: JSON.parse(dec.decode(pc.of(S.ASK)[0].body)) };
  };
  {
    const { pc, s, answer, sent } = await asking();
    eq(Object.keys(sent), ["proof", "name", "r"], "what an ASK carries");
    let twice = false;
    try { await s.ask({ proof: "x", name: "y" }); } catch { twice = true; }
    ok(twice, "one ask a session");
    pc.send(S.ASKED, 0, j({ r: b64(part), left: 600 }));
    const real = pc.ws.onmessage;   // the answer and the relay's close arrive together: the answer is read first
    pc.ws.onmessage = ev => { real(ev); pc.ws.onclose({ code: 4002, reason: "" }); };
    eq(await answer, { number: await S.askNumber(pc.hash, unb64(sent.r), part), left: 600 }, "both ends' number");
    ok(s.state === "closed", "and the session is over");
  }
  {   // not the part the PC committed to
    const { pc, s, answer } = await asking();
    await pc.send(S.ASKED, 0, j({ r: b64(crypto.getRandomValues(new Uint8Array(32))), left: 600 }));
    let e = null;
    try { await answer; } catch (err) { e = err; }
    ok(e && e.kind === "changed" && s.state === "closed", "another part than the one committed to gives no number");
  }
  for (const bad of [{ r: b64(part) }, { r: b64(part), left: 0 }, { r: b64(part), left: 9999 }, { r: "x", left: 600 }, { left: 600 }]) {
    const { pc, answer } = await asking();
    await pc.send(S.ASKED, 0, j(bad));
    let e = null;
    try { await answer; } catch (err) { e = err; }
    ok(e, "an answer that can't be read: " + JSON.stringify(bad).slice(0, 40));
  }
  {   // dropped after the ASK: it ends there, and nothing more is sent
    const { pc, s, answer } = await asking();
    pc.ws.onclose({ code: 4003, reason: "" });
    let e = null;
    try { await answer; } catch (err) { e = err; }
    eq(e && e.kind, "dropped", "a dropped ask says so");
    await tick(60);
    eq([pc.sockets.length, pc.of(S.ASK).length, s.state], [1, 1, "closed"], "no second ask by itself");
  }
  {   // the PC says no
    const { pc, answer } = await asking();
    await pc.send(S.ERROR, 0, j({ error: "Two browsers are waiting." }));
    let e = null;
    try { await answer; } catch (err) { e = err; }
    ok(e && e.kind === "refused" && e.message.includes("Two browsers"), "the PC's no");
  }
  for (const odd of [undefined, "x", 7]) {   // no commitment: nothing to ask
    const { open } = await pcKit({ enrol: { ask: odd } });
    const s = open();
    eq(await s.hello, { enrol: true }, "no ask on offer");
    let e = null;
    try { await s.ask({ proof: "x", name: "y" }); } catch (err) { e = err; }
    ok(e, "and none is sent");
    s.close();
  }
  return `${v.rows.length} shared numbers; the commitment, one ask, no second by itself`;
}

// the account's own PCs, as the relay lists them: read strictly, the key only a hint; Unlink shows the secret's hash
async function ownPcs() {
  const was = globalThis.fetch, sent = [];
  let answer = null;
  globalThis.fetch = async (url, init) => { sent.push({ url: String(url), body: JSON.parse(init.body) });
    return new Response(JSON.stringify(answer), { status: 200, headers: { "Content-Type": "application/json" } }); };
  try {
    const id = c => c.repeat(32), key = "B".repeat(42) + "A";
    answer = { pcs: [{ pcid: id("a"), on: true, seen: 86400000, key }, { pcid: id("b"), on: 1, seen: "x", key: "short" }, { pcid: id("a"), on: true, key }, { pcid: "nope" }, null,
                     { pcid: id("c"), on: false, seen: 0, key: "A".repeat(43) }] };
    const got = await door.pcs("a-token");
    eq(got.map(p => [p.pcid[0], p.on, p.seen, p.key && p.key.length]), [["a", true, 86400000, 32], ["b", false, 0, null], ["c", false, 0, null]], "read strictly, once each");
    eq([sent[0].url.endsWith("/relay/pcs"), sent[0].body], [true, { token: "a-token" }], "what is asked");
    answer = { pcs: "x" };
    let e = null;
    try { await door.pcs("a-token"); } catch (err) { e = err; }
    ok(e, "not a list");
    answer = { ok: true };
    await door.unregister("a-token", id("a"), id("f") + id("f"));
    eq(sent.at(-1).body, { token: "a-token", pcid: id("a"), secret_hash: id("f") + id("f") }, "Unlink shows the hash the link carried");
  } finally { globalThis.fetch = was; }
  const base = { pcid: "a".repeat(32), key: new Uint8Array(32), registered: true };
  eq([cleanPc({ ...base, hash: "f".repeat(64) }).hash, cleanPc({ ...base, hash: "F".repeat(64) }).hash, cleanPc(base).hash], ["f".repeat(64), null, null], "the hash is kept with the PC, or not at all");
  return "the list, and Unlink";
}

async function sessionWatch() {
  const base = { v: 1, app: "1.2.2", pc: "DESK-7", person: "Sam", device: "Phone", owner: true, full: true, groups: [] };
  for (const [w, want] of [[undefined, 0], [0, 0], [60, 60], [3600, 3600], [3601, 0], ["60", 0], [1.5, 0], [-1, 0]]) {
    const { open } = await pcKit({ hello: { ...base, watch: w } });
    const s = open();
    eq((await s.hello).watch, want, `HELLO's watch ${JSON.stringify(w)}`);
    s.close();
  }
  {   // an older PC: nothing is sent
    const { pc, open } = await pcKit({ hello: base });
    const s = open();
    await s.hello;
    eq(s.watch(), false, "no WATCH to a PC that didn't offer it");
    await tick(40);
    eq(pc.of(S.WATCH).length, 0, "nothing went");
    s.close();
  }
  const { pc, open } = await pcKit({ hello: { ...base, watch: 60 } });
  const s = open();
  await s.hello;
  const states = [];
  s.onState = v => states.push(v);
  ok(s.watch() && s.watch({ hidden: true }) && s.watch({ on: false }) && s.watch({ on: false, hidden: true }), "WATCH sent");
  await until(() => pc.of(S.WATCH).length === 4, "four WATCHes");
  eq(pc.of(S.WATCH).map(f => [f.id, dec.decode(f.body)]), [[0, "{}"], [0, '{"hidden":true}'], [0, '{"on":false}'], [0, '{"on":false}']], "WATCH: stream 0, only what isn't the default");
  const big = "x".repeat(20000);   // larger than other JSON the session reads, still one frame
  await pc.sendMany([[S.STATE, 0, j({ status: { a: 1 }, jobs: [] })], [S.STATE, 0, j({})], [S.STATE, 0, j({ jobs: [{ id: big }], ask: ["status"] })],
                     [S.STATE, 0, j({ ask: ["jobs", "jobs"], extra: 1 })], [S.STATE, 0, j({ off: true })], [S.STATE, 0, j({ status: null })]]);
  await until(() => states.length === 6, "six STATEs");
  eq(states[0], { status: { a: 1 }, jobs: [] }, "a whole state");
  eq(states[1], {}, "still so");
  eq([states[2].jobs[0].id.length, states[2].ask], [20000, ["status"]], "a large part, and a part too large");
  eq(states[3], { ask: ["jobs"] }, "an ask, once each; an unknown key left out");
  eq(states[4], { off: true }, "off");
  eq(states[5], { status: null }, "a part that is null is still a part");
  for (const bad of [enc.encode("[]"), enc.encode("{"), j({ ask: "jobs" }), j({ ask: ["log"] }), j({ off: 1 }), j({ off: false }), enc.encode("7")]) {
    await pc.sendMany([[S.STATE, 0, bad]]);
    await until(() => states.length === 7, "a STATE that didn't read");
    eq(states.pop(), null, "unreadable: " + dec.decode(bad).slice(0, 30));
  }
  s.onState = null;
  await pc.sendMany([[S.STATE, 0, j({ jobs: [] })], [S.STATE, 3, j({})]]);
  await tick(20);
  eq([s.state, states.length], ["open", 6], "no listener: dropped; a STATE off stream 0 is dropped too, as a late frame");
  s.close();
  return "offered or not, WATCH's shape, STATE read strictly";
}

// The plaintext frames session.js builds, as bytes (tests/session_frames.json): the PC's end (core/remotelink.py) is
// checked against the same file, so both ends agree on the layout without trusting each other's code.
async function sessionFrames(load) {
  const v = await load("session_frames.json");
  const hex = b => [...b].map(x => x.toString(16).padStart(2, "0")).join("");
  const unhex = s => Uint8Array.from(s.match(/../g) || [], x => parseInt(x, 16));
  for (const f of v.frames) eq(hex(S.frame(f.type, f.stream, unhex(f.payload))), f.frame, f.name);
  eq([S.HELLO, S.ENROL, S.ERROR, S.READY, S.ASK, S.ASKED, S.REQ, S.BODY, S.END, S.RES, S.CANCEL, S.CREDIT, S.WATCH, S.STATE], v.types, "the type numbers");
  return `${v.frames.length} frames`;
}

// the enrolment proof's cnf: what the shell asks the relay to vouch for is the cnf the PC checks (tests/enrol_cross.json,
// checked on the PC's side by smoke's u_remote_cnf against core/remote.verify_assertion). Sent as a fetch would send it.
async function enrolProof(load) {
  const v = await load("enrol_cross.json");
  const unhex = s => Uint8Array.from(s.match(/../g) || [], x => parseInt(x, 16));
  const was = globalThis.fetch, sent = [];
  globalThis.fetch = async (url, init) => { sent.push({ url: String(url), body: JSON.parse(init.body) });
    return new Response(JSON.stringify({ assertion: "aa.bb.cc" }), { status: 200, headers: { "Content-Type": "application/json" } }); };
  try {
    eq(await door.assertion("a-token", v.pcid, unhex(v.device_public)), "aa.bb.cc", "the relay's assertion");
  } finally { globalThis.fetch = was; }
  eq(sent.length, 1, "one request");
  ok(sent[0].url.endsWith("/relay/assert"), "to the relay's /assert");
  eq(sent[0].body, { token: "a-token", pcid: v.pcid, cnf: v.cnf }, "what the relay is asked to vouch for");
  return "the cnf the PC checks";
}

// a PC's saved settings: counted as the frame's shim counts them (two bytes a character), one too big left out alone
function savedSettings() {
  const cap = 256 * 1024;
  const kept = cleanSaved({ "uc-theme-css": "x".repeat(60 * 1024), "uc-big": "y".repeat(100 * 1024), "uc-theme-id": "noir", n: 5 });
  eq(Object.keys(kept), ["uc-theme-css", "uc-theme-id"], "what is kept");
  eq(Object.keys(cleanSaved({ a: "x".repeat(cap / 2 - 1) })), ["a"], "a value that just fits");
  eq(Object.keys(cleanSaved({ a: "x".repeat(cap / 2) })), [], "one character over");
  eq(cleanSaved(["x"]), {}, "not an object");
  return "byte counts match the shim's";
}

// a PC's own name for itself: kept apart from the person's name for it, with no invisible format characters (CI-106)
function pcNames() {
  const base = { pcid: "a".repeat(32), key: new Uint8Array(32) };
  const p = cleanPc({ ...base, pcName: "DESK\u202Egnp.exe\u200B\u2066x" + "y".repeat(60), label: "" });
  eq([p.pcName, p.label], ["DESKgnp.exex" + "y".repeat(28), ""], "format characters dropped, 40 at most, no label from it");
  eq(cleanPc({ ...base, pcName: 7 }).pcName, "", "not a string");
  return "kept apart, cleaned";
}

// the frame's static files: its own version folder only, judged after the browser's own resolving (CI-104)
function staticPaths() {
  const dir = "/v/0123456789abcdef/";
  eq(staticPath(dir + "app.js", dir), dir + "app.js", "a file in the folder");
  eq(staticPath(dir + "fonts/a.woff2?v=2", dir), dir + "fonts/a.woff2?v=2", "a subfolder, a query");
  for (const bad of [dir + "../../remote.js", dir + "%2e%2e/%2e%2e/remote.js", dir + "%2E%2e/%2e%2E/relay/health",
                     dir + "%2e%2e/fedcba9876543210/page.txt", dir + ".%2e/x", dir + "a%2fb", dir + "a%5cb", dir + "%252e%252e/x", dir + "a%20b.css", dir + "a\\b",
                     "/v/fedcba9876543210/page.txt", "/remote.js", "//evil.example/v/0123456789abcdef/x", dir + "a b", dir + "x#y", 7, null])
    eq(staticPath(bad, dir), null, "refused: " + String(bad));
  return "only its own folder";
}

export const SHELL_CHECKS = [
  ["the frame's static files (web/host.js): its own version folder only, after resolving", staticPaths],
  ["a PC's saved settings (web/store.js): the shim's count, one too big left out alone", savedSettings],
  ["a PC's own name for itself (web/store.js): apart from the person's, no format characters", pcNames],
  ["the session's frames, byte for byte (tests/session_frames.json)", sessionFrames],
  ["the enrolment proof names the device key as the PC checks it (tests/enrol_cross.json)", enrolProof],
  ["the session (web/session.js): hello, requests, headers, cancel", sessionBasics],
  ["the session: windows both ways", sessionWindows],
  ["the session: enrolment, refusals and endings", sessionEnrolAndEndings],
  ["the session: pushed status (WATCH, STATE)", sessionWatch],
  ["the session: a new browser asks to be added (ASK, ASKED; tests/ask_number.json)", sessionAsk],
  ["the account's own PCs, and Unlink (web/door.js, web/store.js)", ownPcs],
];
