// UnderCover Remote's JS checks: the browser's end of the tunnel (remote/web) and the relay (remote/worker), run in a
// browser (index.html) or in Node (node.mjs; this is what CI runs). run(load) -> [{ name, ok, note }], where
// load(name) gives one of the repo's JSON vector files (tests/<name>).
//
// The relay's Durable Objects run here against stand-ins for Cloudflare's state, storage and sockets: every rule the
// relay keeps is exercised, short of Cloudflare's own plumbing (the WebSocket pair and the 101 answer: "glue" in
// worker/relay.js, swapped for a stand-in below).

import * as noise from "../web/noise.js";
import * as wire from "../web/wire.js";
import * as auth from "../worker/auth.js";
import * as cfg from "../worker/config.js";
import { Ledger, dayEnds, hourEnds } from "../worker/ledger.js";
import { Relay, glue } from "../worker/relay.js";
import * as door from "../worker/door.js";
import * as session from "../web/session.js";
import { SHELL_CHECKS } from "./shell-tests.js";

const enc = new TextEncoder();
const hex = b => [...b].map(x => x.toString(16).padStart(2, "0")).join("");
const unhex = s => Uint8Array.from(s.match(/../g) || [], x => parseInt(x, 16));
const ok = (cond, what) => { if (!cond) throw new Error(what || "check failed"); };
const eq = (a, b, what) => { const x = String(JSON.stringify(a)), y = String(JSON.stringify(b)); if (x !== y) throw new Error(`${what || "not equal"}: ${x.slice(0, 200)} != ${y.slice(0, 200)}`); };
const refused = async (fn, kind = Error) => { try { await fn(); } catch (e) { return e instanceof kind; } return false; };
const rand = n => crypto.getRandomValues(new Uint8Array(n));
const total = m => Object.values(m || {}).reduce((a, n) => a + n, 0);

// ---------------------------------------------------------------------------------------------- Noise

async function fixed(v, who) { return noise.importKey(unhex(v[who]), unhex(v[who + "_public"])); }

async function noiseCacophony(load) {
  const v = (await load("noise_vectors.json")).vectors[0];
  eq(v.protocol_name, noise.NAME);
  // the vector gives private keys only: the public halves come from X25519 over the base point
  const base = new Uint8Array(32); base[0] = 9;
  const pub = async d => {
    const pkcs8 = new Uint8Array([...unhex("302e020100300506032b656e04220420"), ...unhex(d)]);
    const k = await crypto.subtle.importKey("pkcs8", pkcs8, { name: "X25519" }, false, ["deriveBits"]);
    const b = await crypto.subtle.importKey("raw", base, { name: "X25519" }, false, []);
    return new Uint8Array(await crypto.subtle.deriveBits({ name: "X25519", public: b }, k, 256));
  };
  const k = {};
  for (const n of ["init_static", "init_ephemeral", "resp_static", "resp_ephemeral"]) k[n] = await noise.importKey(unhex(v[n]), await pub(v[n]));
  eq(hex(k.resp_static.pub), v.init_remote_static, "the responder's public key");
  const i = await noise.Handshake.create({ initiator: true, s: k.init_static, prologue: unhex(v.init_prologue), rs: unhex(v.init_remote_static), e: k.init_ephemeral });
  const r = await noise.Handshake.create({ initiator: false, s: k.resp_static, prologue: unhex(v.resp_prologue), e: k.resp_ephemeral });
  const m = v.messages;
  let c = await i.writeMessage(unhex(m[0].payload));
  eq(hex(c), m[0].ciphertext, "message 1"); eq(hex(await r.readMessage(c)), m[0].payload);
  c = await r.writeMessage(unhex(m[1].payload));
  eq(hex(c), m[1].ciphertext, "message 2"); eq(hex(await i.readMessage(c)), m[1].payload);
  eq(hex(i.handshakeHash), v.handshake_hash); eq(hex(r.handshakeHash), v.handshake_hash);
  const ti = new noise.Transport(...await i.split()), tr = new noise.Transport(...await r.split());
  for (let n = 2; n < m.length; n++) {
    const [a, b] = n % 2 === 0 ? [ti, tr] : [tr, ti];
    c = await a.seal(unhex(m[n].payload));
    eq(hex(c), m[n].ciphertext, "message " + (n + 1)); eq(hex(await b.open(c)), m[n].payload);
  }
  return `${m.length} messages, byte for byte`;
}

async function noiseCross(load) {
  const v = await load("noise_cross.json");
  eq(hex(noise.prologue(v.pcid)), v.prologue, "the prologue");
  const i = await noise.Handshake.create({ initiator: true, s: await fixed(v, "init_static"), prologue: noise.prologue(v.pcid), rs: unhex(v.resp_static_public), e: await fixed(v, "init_ephemeral") });
  const r = await noise.Handshake.create({ initiator: false, s: await fixed(v, "resp_static"), prologue: noise.prologue(v.pcid), e: await fixed(v, "resp_ephemeral") });
  const m1 = await i.writeMessage();
  eq(hex(m1), v.m1, "m1 (this end as the browser)");
  eq((await r.readMessage(unhex(v.m1))).length, 0); eq(hex(r.remoteStatic), v.init_static_public, "the device key the PC learns");
  const m2 = await r.writeMessage(unhex(v.m2_payload));
  eq(hex(m2), v.m2, "m2 (this end as the PC)");
  eq(hex(await i.readMessage(unhex(v.m2))), v.m2_payload); eq(hex(i.handshakeHash), v.handshake_hash);
  const ti = new noise.Transport(...await i.split()), tr = new noise.Transport(...await r.split());
  for (const t of v.transport) {
    const [a, b] = t.from === "i" ? [ti, tr] : [tr, ti];
    eq(hex(await a.seal(unhex(t.payload))), t.ciphertext, "transport, from " + t.from);
    eq(hex(await b.open(unhex(t.ciphertext))), t.payload);
  }
  const big = new Uint8Array(v.big.size).fill(v.big.byte);
  const c = await tr.seal(big);
  eq(c.length, noise.MAX_MSG); eq(hex(new Uint8Array(await crypto.subtle.digest("SHA-256", c))), v.big.ciphertext_sha256, "the largest message");
  eq(hex(await ti.open(c)), hex(big));
  return `m1, m2, ${v.transport.length} transport messages and the largest one match the Python end`;
}

async function noiseRefusals() {
  const pair = async (o = {}) => {
    const si = await noise.generateKey(), sr = await noise.generateKey();   // non-extractable, as a real device key is
    const a = await noise.Handshake.create({ initiator: true, s: si, prologue: o.pi || enc.encode("p"), rs: o.rs || sr.pub });
    const b = await noise.Handshake.create({ initiator: false, s: sr, prologue: o.pr || enc.encode("p") });
    return [a, b, si];
  };
  const session = async () => {
    const [a, b] = await pair();
    await b.readMessage(await a.writeMessage()); await a.readMessage(await b.writeMessage());
    return [new noise.Transport(...await a.split()), new noise.Transport(...await b.split())];
  };
  const N = noise.NoiseError;
  let [a, b, si] = await pair();
  let m1 = await a.writeMessage();
  eq((await b.readMessage(m1)).length, 0); eq(hex(b.remoteStatic), hex(si.pub));
  ok(si.priv.extractable === false, "the device key can be exported");
  ok(await refused(() => a.writeMessage(), N) && await refused(() => b.readMessage(m1), N) && await refused(() => a.split(), N), "out of turn");
  [a, b] = await pair({ rs: (await noise.generateKey()).pub });
  ok(await refused(async () => b.readMessage(await a.writeMessage()), N), "another PC's key");
  [a, b] = await pair({ pr: enc.encode("q") });
  ok(await refused(async () => b.readMessage(await a.writeMessage()), N), "another prologue");
  [a, b] = await pair();
  m1 = await a.writeMessage(); m1[40] ^= 1;
  ok(await refused(() => b.readMessage(m1), N), "a changed first message");
  [a, b] = await pair();
  ok(await refused(async () => b.readMessage((await a.writeMessage()).slice(0, 95)), N), "a short first message");
  [, b] = await pair();
  ok(await refused(() => b.readMessage(new Uint8Array(96)), N), "a low-order key");
  ok(await refused(async () => noise.Handshake.create({ initiator: true, s: si, prologue: enc.encode("p") })), "an initiator without the PC's key");
  let [ta, tb] = await session();
  const c1 = await ta.seal(enc.encode("one")), c2 = await ta.seal(enc.encode("two"));
  ok(await refused(() => tb.open(c2), N) && tb.dead && await refused(() => tb.open(c1), N), "reordered");
  [ta, tb] = await session();
  let c = await ta.seal(enc.encode("one"));
  eq(hex(await tb.open(c)), hex(enc.encode("one")));
  ok(await refused(() => tb.open(c), N) && tb.dead, "replayed");
  [ta, tb] = await session();
  c = await ta.seal(enc.encode("one")); c[c.length - 1] ^= 1;
  ok(await refused(() => tb.open(c), N), "changed");
  [ta, tb] = await session();
  ok(await refused(async () => tb.open((await ta.seal(enc.encode("one"))).slice(0, 10)), N), "cut");
  ok(await refused(() => ta.seal(new Uint8Array(noise.MAX_MSG - noise.TAG + 1)), N), "too large");
  ok(await refused(async () => ta.open(await ta.seal(enc.encode("mine"))), N), "its own message");
  // calls made without waiting for the one before: no two share a nonce, and each direction keeps its order
  [ta, tb] = await session();
  const same = enc.encode("the same words"), burst = await Promise.all([ta.seal(same), ta.seal(same), ta.seal(same), ta.seal(new Uint8Array(60000)), ta.seal(same)]);
  eq(new Set(burst.map(hex)).size, 5, "ciphertexts under one nonce");
  eq((await Promise.all(burst.map(x => tb.open(x)))).map(x => x.length), [14, 14, 14, 60000, 14]);
  const cs = new noise.CipherState(rand(32)), two = await Promise.all([cs.encrypt(new Uint8Array(0), same), cs.encrypt(new Uint8Array(0), same)]);
  ok(hex(two[0]) !== hex(two[1]) && cs.n === 2n, "two encryptions in flight shared a nonce");
  [ta, tb] = await session();
  const late = ta.seal(new Uint8Array(noise.MAX_MSG)), after = await ta.seal(same);   // a refused call doesn't hold up the next
  ok(await refused(() => late, N) && (await tb.open(after)).length === 14);
  return "13 refusals; device keys are non-extractable; calls in flight keep their nonces and their order";
}

// ---------------------------------------------------------------------------------------------- the relay's framing

async function wireChecks() {
  const msgs = [1, 16, 255, 256, 65535, 4096].map(rand);
  const b = wire.pack(msgs);
  eq(wire.unpack(b).map(hex), msgs.map(hex)); eq(b.length, msgs.reduce((n, m) => n + 2 + m.length, 0));
  const [s, back] = wire.splitSession(wire.withSession(7, b));
  eq(s, 7); eq(hex(back), hex(b)); eq(hex(wire.withSession(0xFFFFFFFF, Uint8Array.of(0, 1, 97)).slice(0, 4)), "ffffffff");
  const W = wire.WireError, big = new Uint8Array(65535);
  const bad = [() => wire.pack([]), () => wire.pack([new Uint8Array(0)]), () => wire.pack([new Uint8Array(65536)]), () => wire.pack(Array(17).fill(big)),
    () => wire.unpack(new Uint8Array(0)), () => wire.unpack(Uint8Array.of(0)), () => wire.unpack(Uint8Array.of(0, 0)), () => wire.unpack(Uint8Array.of(0, 5, 97, 98, 99)),
    () => wire.unpack(Uint8Array.of(0, 1, 97, 98)), () => wire.unpack(new Uint8Array(1200000)), () => wire.withSession(0, b), () => wire.withSession(2 ** 32, b),
    () => wire.splitSession(Uint8Array.of(0, 0, 0, 1)), () => wire.splitSession(Uint8Array.of(0, 0, 0, 0, 0, 1, 97))];
  for (const [n, fn] of bad.entries()) ok(await refused(fn, W), "refusal " + n);
  const full = Array(40).fill(big), parts = wire.batches(full);
  eq(parts.length, 3); ok(parts.every(p => p.length <= wire.MAX_BATCH)); eq(parts.flatMap(p => wire.unpack(p)).length, 40); eq(wire.batches([]), []);
  // the same bytes as the Python end: a batch of "a" and "bc" for session 258
  eq(hex(wire.withSession(258, wire.pack([enc.encode("a"), enc.encode("bc")]))), "000001020001610002" + "6263");
  return `pack / unpack, the cap, ${bad.length} refusals`;
}

// ---------------------------------------------------------------------------------------------- logins and the relay's notes

const b64uJson = o => auth.b64u(enc.encode(JSON.stringify(o)));

async function loginKit() {
  const kp = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const jwk = await crypto.subtle.exportKey("jwk", kp.publicKey);
  const doc = { keys: [{ ...jwk, kid: "k1", alg: "ES256", use: "sig" }] };
  let loads = 0;
  const jwks = new auth.Jwks(async () => { loads++; return doc; });
  const token = async (claims = {}, header = {}, key = kp.privateKey) => {
    const now = Math.floor(Date.now() / 1000);
    const h = b64uJson({ alg: "ES256", kid: "k1", typ: "JWT", ...header });
    const c = b64uJson({ iss: cfg.ISSUER, aud: "authenticated", role: "authenticated", exp: now + 3600, sub: "11111111-2222-3333-4444-555555555555", is_anonymous: false,
      app_metadata: { provider: "discord", providers: ["discord"] }, user_metadata: { full_name: "Chen" }, ...claims });
    const sig = new Uint8Array(await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key, enc.encode(h + "." + c)));
    return h + "." + c + "." + auth.b64u(sig);
  };
  return { jwks, token, loads: () => loads, kp };
}

async function loginChecks() {
  const { jwks, token, loads } = await loginKit();
  const A = auth.AuthError;
  eq(await auth.verifyLogin(await token(), jwks), { sub: "11111111-2222-3333-4444-555555555555", name: "Chen" });
  eq(loads(), 1);
  const other = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const none = b64uJson({ alg: "none", kid: "k1" }) + "." + (await token()).split(".")[1] + ".";
  const hs = async () => {   // HS256 "signed" with the public key's bytes: the classic confusion
    const h = b64uJson({ alg: "HS256", kid: "k1" }), c = (await token()).split(".")[1];
    const k = await crypto.subtle.importKey("raw", enc.encode("public"), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    return h + "." + c + "." + auth.b64u(new Uint8Array(await crypto.subtle.sign("HMAC", k, enc.encode(h + "." + c))));
  };
  const bad = {
    "alg none": none, "HS256": await hs(), "another key's signature": await token({}, {}, other.privateKey), "an unknown key id": await token({}, { kid: "k2" }),
    "another issuer": await token({ iss: "https://evil.supabase.co/auth/v1" }), "another audience": await token({ aud: "anon" }), "role anon": await token({ role: "anon" }),
    "expired": await token({ exp: Math.floor(Date.now() / 1000) - 5 }), "no exp": await token({ exp: undefined }), "anonymous": await token({ is_anonymous: true }),
    "is_anonymous missing": await token({ is_anonymous: undefined }), "an email login": await token({ app_metadata: { provider: "email", providers: ["email"] } }),
    "no sub": await token({ sub: undefined }), "a strange sub": await token({ sub: "../../x" }), "not a token": "abc", "too long": "a".repeat(9000), "a number": 5,
    "a signature that isn't base64": (await token()).split(".").slice(0, 2).join(".") + ".x",
    "a changed claim": (t => { const p = t.split("."); p[1] = b64uJson({ ...JSON.parse(atob(p[1].replace(/-/g, "+").replace(/_/g, "/"))), sub: "99999999-2222-3333-4444-555555555555" }); return p.join("."); })(await token()),
  };
  for (const [what, t] of Object.entries(bad)) ok(await refused(() => auth.verifyLogin(t, jwks), A), "accepted: " + what);
  ok(loads() <= 2, "the keys were fetched again for every unknown key id: " + loads());   // once at first, once for k2, then not within the minute
  // the name is a label: control and direction characters go, 40 characters at most, nothing but text
  eq(auth.label({ custom_claims: { global_name: "Ch\u202Een\u0000" }, full_name: "x" }), "Chen");
  eq(auth.label({ full_name: "a".repeat(60) }).length, 40); eq(auth.label({ full_name: 5 }), ""); eq(auth.label(null), "");
  ok(await refused(() => auth.unb64u("x"), A) && await refused(() => auth.unb64u("a+b"), A) && auth.unb64u("YQ")[0] === 97);
  // two logins at once while the keys are still being fetched: both wait for the one fetch
  const slow = await loginKit(), quick = slow.jwks.load;
  slow.jwks.load = async () => { await new Promise(r => setTimeout(r, 20)); return quick(); };
  const both = await Promise.all([auth.verifyLogin(await slow.token(), slow.jwks), auth.verifyLogin(await slow.token({ sub: "22222222-2222-3333-4444-555555555555" }), slow.jwks)]);
  eq([both[0].sub.slice(0, 8), both[1].sub.slice(0, 8), slow.loads()], ["11111111", "22222222", 1]);
  // a project that can't be reached: the keys held stay good for their hour, and no longer
  const kit = await loginKit();
  await auth.verifyLogin(await kit.token(), kit.jwks, Date.now());
  kit.jwks.load = async () => { throw new Error("down"); };
  ok(await refused(() => auth.verifyLogin(kit.token(), kit.jwks, Date.now() + 3601e3), A), "stale keys used past their hour");
  return `${Object.keys(bad).length} refusals`;
}

async function signingKit(kid = "uc-enrol-test") {
  const kp = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
  const jwk = await crypto.subtle.exportKey("jwk", kp.privateKey);
  return JSON.stringify({ kty: "OKP", crv: "Ed25519", d: jwk.d, x: jwk.x, kid, alg: "EdDSA" });
}

async function noteChecks() {
  const A = auth.AuthError, now = Date.now();
  const key = await auth.signer(await signingKit()), other = await auth.signer(await signingKit("uc-enrol-other"));
  const exp = Math.floor(now / 1000) + 60;
  const ticket = await auth.sign(key, "uc-ticket", { role: "c", pcid: "ab".repeat(16), exp });
  eq((await auth.verify(key, "uc-ticket", ticket, now)).role, "c");
  ok(await refused(() => auth.verify(key, "uc-enrol", ticket, now), A), "a ticket taken as an enrolment assertion");
  ok(await refused(async () => auth.verify(key, "uc-ticket", await auth.sign(key, "uc-enrol", { exp }), now), A), "an assertion taken as a ticket");
  ok(await refused(() => auth.verify(key, "uc-ticket", ticket, now + 61e3), A), "an expired ticket");
  ok(await refused(() => auth.verify(other, "uc-ticket", ticket, now), A), "another key's ticket");
  ok(await refused(async () => auth.verify(key, "uc-ticket", await auth.sign({ ...other, kid: key.kid }, "uc-ticket", { exp }), now), A), "a forged signature under our key id");
  const p = ticket.split("."); p[1] = b64uJson({ role: "pc", pcid: "ab".repeat(16), exp });
  ok(await refused(() => auth.verify(key, "uc-ticket", p.join("."), now), A), "a changed ticket");
  ok(await refused(() => auth.signer("{}"), A) && await refused(() => auth.signer("nope"), A), "a missing key");
  eq(await auth.sha256hex("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
  return "tickets and assertions are not interchangeable; 7 refusals";
}

// ---------------------------------------------------------------------------------------------- stand-ins for Cloudflare

class Storage {
  constructor() { this.m = new Map(); this.writes = 0; }
  async get(k) { const v = this.m.get(k); return v === undefined ? undefined : structuredClone(v); }
  async put(k, v) { this.writes++; this.m.set(k, structuredClone(v)); }
  async delete(k) { this.writes++; this.m.delete(k); }
}

class Socket {
  constructor(name) { this.name = name; this.sent = []; this.closed = null; this.a = null; this.tags = []; }
  accept() { this.accepted = true; }
  send(x) { if (this.closed) throw new Error("closed"); this.sent.push(typeof x === "string" ? JSON.parse(x) : new Uint8Array(x)); }
  close(code, reason) { if (!this.closed) this.closed = { code, reason }; }
  serializeAttachment(a) { this.a = structuredClone(a); }
  deserializeAttachment() { return this.a === null ? null : structuredClone(this.a); }
  notes() { return this.sent.filter(x => !(x instanceof Uint8Array)); }
  data() { return this.sent.filter(x => x instanceof Uint8Array); }
}

class State {
  constructor() { this.storage = new Storage(); this.sockets = []; }
  acceptWebSocket(ws, tags) { ws.tags = tags; this.sockets.push(ws); }
  getWebSockets(tag) { return this.sockets.filter(s => !tag || s.tags.includes(tag)); }
}

class Head {
  constructor(o = {}) { this.m = new Map(Object.entries(o).map(([k, v]) => [k.toLowerCase(), v])); }
  get(k) { return this.m.has(k.toLowerCase()) ? this.m.get(k.toLowerCase()) : null; }
  keys() { return this.m.keys(); }
  [Symbol.iterator]() { return this.m[Symbol.iterator](); }
}

// Cloudflare's WebSocket pair and its 101 answer: [client, server] pairs are kept in "made", newest last.
const made = [];
glue.pair = () => { const p = [new Socket("client"), new Socket("server")]; made.push(p); return p; };
glue.answer = client => ({ status: 101, client });

const SUB = n => `${String(n).padStart(8, "0")}-2222-3333-4444-555555555555`;
const PC = n => String(n).padStart(32, "0");
const HASH = n => String(n).padStart(64, "0");
const DEC20 = Date.UTC(2026, 11, 20, 12, 0, 0), DEC21 = Date.UTC(2026, 11, 21);
const blankDay = (more = {}) => ({ date: "2026-12-20", total: 0, pre: 0, prepc: {}, anon: 0, own: {}, sub: {}, wait: {}, ...more });

function world() {
  const clock = { now: DEC20 };
  const tick = () => clock.now;
  const ledgerState = new State();
  let ledger = new Ledger(ledgerState, {}, tick);
  const calls = [];
  const ask = async a => { calls.push(a.op); return (await ledger.fetch({ json: async () => structuredClone(a) })).json(); };
  const env = { LEDGER: { idFromName: n => n, get: () => ({ fetch: async (url, init) => { const a = JSON.parse(init.body); calls.push(a.op); return ledger.fetch({ json: async () => a }); } }) } };
  const setDay = more => { ledgerState.storage.m.set("day", blankDay(more)); ledger = new Ledger(ledgerState, {}, tick); };
  return { clock, tick, ledgerState, ask, env, calls, setDay, wakeLedger: () => { ledger = new Ledger(ledgerState, {}, tick); }, day: () => ledgerState.storage.m.get("day") };
}

// ---------------------------------------------------------------------------------------------- the Ledger

async function ledgerChecks() {
  const w = world();
  const own = n => w.day().own[SUB(n)] || 0, sub = n => w.day().sub[SUB(n)] || 0;
  const pcIn = (pc, s, h) => w.ask({ op: "connect", role: "pc", pcid: PC(pc), sub: SUB(s), hash: HASH(h) });
  eq(await w.ask({ op: "pcCheck", pcid: PC(1), hash: HASH(1) }), { ok: false, why: "unknown" });   // a stranger's PC: refused, and counted
  eq([w.day().total, w.day().anon, w.day().pre], [1, 1, 0]);
  eq(await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) }), { ok: true });
  eq((await w.ask({ op: "register", sub: SUB(2), pcid: PC(1), hash: HASH(9) })).why, "taken");   // someone else's pcid
  for (const n of [2, 3]) eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(n), hash: HASH(n) })).ok, true);
  eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(4), hash: HASH(4) })).why, "many");   // three PCs to an account
  eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(7) })).why, "taken");   // the same PC with another secret: only its own Link registers it again
  eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) })).ok, true);   // ...which shows the same secret
  eq((await w.ask({ op: "pcCheck", pcid: PC(1), hash: HASH(7) })).why, "unknown");
  eq(await w.ask({ op: "pcCheck", pcid: PC(1), hash: HASH(1) }), { ok: true, sub: SUB(1) });
  // a PC's connection: still registered, with the secret its pass was made for, under its owner
  eq(await pcIn(1, 1, 1), { ok: true, gen: 1 });
  eq((await pcIn(1, 1, 7)).why, "unknown");   // a pass made for another secret
  eq((await pcIn(1, 2, 1)).why, "unknown");
  eq((await pcIn(9, 1, 1)).why, "unknown");
  eq((await w.ask({ op: "unregister", pcid: PC(2), hash: HASH(9) })).why, "unknown");
  eq((await w.ask({ op: "unregister", sub: SUB(2), pcid: PC(2), hash: HASH(2) })).why, "unknown");   // not the owner
  eq((await w.ask({ op: "unregister", pcid: PC(2), hash: HASH(2) })).ok, true);   // the PC itself
  // the owner's login: with the PC's secret's hash; alone, only for a PC offline and unseen for UNLINK_IDLE_DAYS
  eq((await w.ask({ op: "unregister", sub: SUB(1), pcid: PC(3) })).why, "unknown");
  eq((await w.ask({ op: "unregister", sub: SUB(1), pcid: PC(3), hash: HASH(9) })).why, "unknown");
  eq((await w.ask({ op: "unregister", sub: SUB(1), pcid: PC(3), hash: "x" })).why, "bad");
  eq((await w.ask({ op: "unregister", sub: SUB(1), pcid: PC(3), hash: HASH(3) })).ok, true);   // the owner, with the hash
  {
    const v = world(), day = 86400e3;
    await v.ask({ op: "register", sub: SUB(1), pcid: PC(5), hash: HASH(5) });
    const alone = () => v.ask({ op: "unregister", sub: SUB(1), pcid: PC(5) });
    v.clock.now += cfg.UNLINK_IDLE_DAYS * day - 1000;
    eq((await alone()).why, "unknown");   // registered, never seen: idle from when it was registered
    await v.ask({ op: "connect", role: "pc", pcid: PC(5), sub: SUB(1), hash: HASH(5) });
    v.clock.now += 2 * cfg.UNLINK_IDLE_DAYS * day;
    eq((await alone()).why, "unknown");   // online, however long ago it connected
    await v.ask({ op: "report", pcid: PC(5), owner: SUB(1), gone: true, gen: 1 });
    v.clock.now += cfg.UNLINK_IDLE_DAYS * day - 1000;
    eq((await alone()).why, "unknown");   // offline, seen within the time
    v.clock.now += 2000;
    eq((await v.ask({ op: "unregister", sub: SUB(2), pcid: PC(5) })).why, "unknown");   // (only its owner)
    eq((await alone()).ok, true);
  }
  eq(w.ledgerState.storage.m.get("sub:" + SUB(1)), [PC(1)]);
  const bad = [{ op: "connect", role: "c", sub: "x", pcid: PC(1) }, { op: "connect", role: "c", sub: SUB(1), pcid: "x" }, { op: "connect", role: "x", sub: SUB(1), pcid: PC(1) },
    { op: "register", sub: SUB(1), pcid: PC(1), hash: "x" }, { op: "grant", pcid: "../x", owner: SUB(1) }, { op: "grant", pcid: PC(1), owner: "x" }, { op: "unregister", pcid: PC(1) }, { op: "nope" }, {}];
  for (const b of bad) eq((await w.ask(b)).why, "bad");
  eq(w.day().total, w.calls.length + cfg.PC_COST - 1 + 2, "every call is counted, refused or not");   // (+2: each unlinking also has a Relay told)
  eq(w.day().anon, 3);
  // a visitor's connection pays for everything it can cost before the PC vouches for it, and not from the PC's share
  let before = w.day();
  eq(await w.ask({ op: "connect", role: "c", sub: SUB(5), pcid: PC(1) }), { ok: true, lane: "pre" });
  eq([w.day().total - before.total, w.day().pre - before.pre, sub(5), own(1)], [cfg.CLIENT_COST, cfg.CLIENT_COST, cfg.CLIENT_COST, before.own[SUB(1)]]);
  // a grant: the vouched-for connection's cost moves from "pre" to the PC's account; the block is that account's
  before = w.day();
  eq(await w.ask({ op: "grant", pcid: PC(1), owner: SUB(1), subs: { [SUB(5)]: 40 }, vouched: { [SUB(5)]: 1 } }), { ok: true, block: cfg.BLOCK, blocked: [] });
  eq([w.day().pre, own(1), sub(5), w.day().total], [before.pre - cfg.CLIENT_COST, before.own[SUB(1)] + cfg.CLIENT_COST + cfg.BLOCK, cfg.CLIENT_COST + 40, before.total + cfg.BLOCK]);
  // it survives being put to sleep: a new object over the same storage carries on
  w.wakeLedger();
  eq((await w.ask({ op: "grant", pcid: PC(1), owner: SUB(1) })).ok, true);
  eq(w.day().total, before.total + 2 * cfg.BLOCK);
  // an account's PCs share one share
  eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(6), hash: HASH(6) })).ok, true);
  let n = 0;
  while ((await w.ask({ op: "grant", pcid: PC(n % 2 ? 1 : 6), owner: SUB(1) })).ok) n++;
  const last = await w.ask({ op: "grant", pcid: PC(6), owner: SUB(1) });
  eq([last.ok, last.why, last.until], [false, "pc", DEC21]);
  ok(own(1) <= cfg.PER_PC && own(1) > cfg.PER_PC - cfg.BLOCK, "the PCs' share: " + own(1));
  eq((await pcIn(1, 1, 7)).why, "pc"); eq((await pcIn(6, 1, 6)).why, "pc");
  // an account's share as a visitor: its connections stop, Relays are told to let it go, and it registers nothing
  await w.ask({ op: "register", sub: SUB(2), pcid: PC(7), hash: HASH(7) });
  for (let i = 0; i < 40; i++) await w.ask({ op: "grant", pcid: PC(7), owner: SUB(2), subs: { [SUB(5)]: 200 } });
  ok(sub(5) >= cfg.PER_SUB);
  eq((await w.ask({ op: "grant", pcid: PC(7), owner: SUB(2), subs: { [SUB(5)]: 1 } })).blocked, [SUB(5)]);
  eq((await w.ask({ op: "connect", role: "c", sub: SUB(5), pcid: PC(7) })).why, "sub");
  eq((await w.ask({ op: "register", sub: SUB(5), pcid: PC(8), hash: HASH(8) })).why, "sub");
  eq((await w.ask({ op: "grant", pcid: PC(7), owner: SUB(2), subs: { [SUB(7)]: 100000, "x": 5 }, vouched: { [SUB(7)]: 99999, "x": 1 } })).blocked, []);   // nonsense reports change nothing
  const sum = JSON.stringify([w.day().pre, w.day().sub, w.day().wait]);
  eq((await w.ask({ op: "grant", pcid: PC(7), owner: SUB(2), subs: [5], vouched: 3 })).blocked, []);
  eq(JSON.stringify([w.day().pre, w.day().sub, w.day().wait]), sum);
  ok(!(SUB(7) in w.day().sub) && !("x" in w.day().sub));
  // the day: when it's used up everything rests until 00:00 UTC, and a new day starts clean
  const w2 = world();
  for (let i = 0; i < 4; i++) await w2.ask({ op: "register", sub: SUB(11 + i), pcid: PC(11 + i), hash: HASH(1) });
  let grants = 0;
  for (let i = 0; i < 200; i++) { const g = await w2.ask({ op: "grant", pcid: PC(11 + i % 4), owner: SUB(11 + i % 4) }); if (g.ok) grants++; else if (g.why === "resting") break; }
  ok(w2.day().total <= cfg.DAY && w2.day().total > cfg.DAY - cfg.BLOCK, "the day's total: " + w2.day().total);
  while (w2.day().total < cfg.DAY) await w2.ask({ op: "nope" });
  for (const a of [{ op: "connect", role: "c", sub: SUB(3), pcid: PC(11) }, { op: "connect", role: "pc", pcid: PC(11), sub: SUB(11), hash: HASH(1) }, { op: "grant", pcid: PC(11), owner: SUB(11) },
    { op: "pcCheck", pcid: PC(11), hash: HASH(1) }, { op: "register", sub: SUB(3), pcid: PC(3), hash: HASH(3) }]) {
    const r = await w2.ask(a);
    eq([r.ok, r.why, r.until], [false, "resting", DEC21], a.op);
  }
  w2.clock.now = DEC21 + 1000;
  eq((await w2.ask({ op: "connect", role: "pc", pcid: PC(11), sub: SUB(11), hash: HASH(1) })).ok, true);
  eq((await w2.ask({ op: "connect", role: "c", sub: SUB(3), pcid: PC(11) })).ok, true);
  eq([w2.day().date, w2.day().total], ["2026-12-21", cfg.PC_COST + cfg.CLIENT_COST]);
  // strangers' connections nobody vouches for have a ceiling per PC (here from many accounts); PCs still get in,
  // and strangers at another PC aren't touched
  const w3 = world();
  await w3.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  eq((await w3.ask({ op: "connect", role: "pc", pcid: PC(1), sub: SUB(1), hash: HASH(1) })).ok, true);
  let waiting = 0, r;
  while ((r = await w3.ask({ op: "connect", role: "c", sub: SUB(100 + waiting), pcid: PC(1) })).ok) waiting++;
  eq([waiting, r.why, r.until], [Math.floor(cfg.PRE_PC_DAY / cfg.CLIENT_COST), "pre", DEC21]);
  eq((await w3.ask({ op: "connect", role: "pc", pcid: PC(1), sub: SUB(1), hash: HASH(1) })).ok, true);
  await w3.ask({ op: "register", sub: SUB(2), pcid: PC(2), hash: HASH(2) });
  eq((await w3.ask({ op: "connect", role: "pc", pcid: PC(2), sub: SUB(2), hash: HASH(2) })).ok, true);
  eq(await w3.ask({ op: "connect", role: "c", sub: SUB(100), pcid: PC(2) }), { ok: true, lane: "pre" });
  eq([w3.day().prepc[PC(1)], w3.day().prepc[PC(2)]], [waiting * cfg.CLIENT_COST, cfg.CLIENT_COST]);
  // wrong tries at a PC's secret have theirs; the right secret is still answered
  let wrong = 0;
  while ((r = await w3.ask({ op: "pcCheck", pcid: PC(1), hash: HASH(2) })).why === "unknown") wrong++;
  eq([wrong, r.why, r.until], [cfg.ANON_DAY - 1, "anon", DEC21]);
  eq((await w3.ask({ op: "unregister", pcid: PC(1), hash: HASH(2) })).why, "anon");
  eq((await w3.ask({ op: "pcCheck", pcid: PC(1), hash: HASH(1) })).ok, true);
  ok(w3.ledgerState.storage.writes <= w3.calls.length + 7, "more than one write per call");   // (+7: two registerings of two writes each, three PC connections)
  return `the day ${cfg.DAY}, an account's PCs ${cfg.PER_PC}, an account ${cfg.PER_SUB}, a PC's strangers ${cfg.PRE_PC_DAY}, wrong secrets ${cfg.ANON_DAY}; ${grants} grants filled a day`;
}

// ---------------------------------------------------------------------------------------------- fairness (the Ledger)

// No single account, and no ordinary use, closes the relay to other accounts; tries at a PC's secret are held per address.
async function fairnessChecks() {
  const w = world();
  await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  // a PC nobody registered, and one that is offline: one call each, charged to the account, nothing to "pre"
  eq(await w.ask({ op: "connect", role: "c", sub: SUB(2), pcid: PC(9) }), { ok: false, why: "unknown" });
  eq(await w.ask({ op: "connect", role: "c", sub: SUB(2), pcid: PC(1) }), { ok: false, why: "offline", seen: 0 });
  eq([w.day().pre, w.day().sub[SUB(2)], w.day().total], [0, 2, 3]);
  // a tab retrying a dark PC every 30 seconds all day: a little of its own account's share, nothing of anyone else's
  for (let i = 0; i < 2880; i++) await w.ask({ op: "connect", role: "c", sub: SUB(3), pcid: PC(1) });
  eq([w.day().pre, w.day().sub[SUB(3)]], [0, 2880]);
  // the PC is online. One account opens connections nobody vouches for: WAIT_PER_SUB of them, then it waits (until
  // 00:00 UTC); other accounts still get in, and "pre" holds no more than that account's few
  await w.ask({ op: "connect", role: "pc", pcid: PC(1), sub: SUB(1), hash: HASH(1) });
  let n = 0, r;
  while ((r = await w.ask({ op: "connect", role: "c", sub: SUB(2), pcid: PC(1) })).ok) n++;
  eq([n, r.why, r.until, w.day().pre], [cfg.WAIT_PER_SUB, "wait", DEC21, cfg.WAIT_PER_SUB * cfg.CLIENT_COST]);
  eq((await w.ask({ op: "connect", role: "c", sub: SUB(4), pcid: PC(1) })).ok, true);
  // connections the PC vouches for don't count: an account that gets in can come and go all day. Once in, it is
  // known at that PC: from its next visit it is charged to the PC's share, as its vouch would have charged it, and
  // never to "pre" (its Relay reports its vouches as "k:" and the account)
  for (let i = 0; i < 3 * cfg.WAIT_PER_SUB; i++) {
    const o = w.day().own[SUB(1)] || 0, pre = w.day().pre;
    eq(await w.ask({ op: "connect", role: "c", sub: SUB(5), pcid: PC(1) }), { ok: true, lane: i ? "known" : "pre" }, "visit " + i);
    if (i) eq([w.day().own[SUB(1)] - o, w.day().pre], [cfg.CLIENT_COST, pre]);
    eq((await w.ask({ op: "report", pcid: PC(1), owner: SUB(1), vouched: { [(i ? "k:" : "") + SUB(5)]: 1 } })).ok, true);
  }
  eq([w.day().wait[SUB(5)], w.day().pre, w.day().prepc[PC(1)]], [undefined, (cfg.WAIT_PER_SUB + 1) * cfg.CLIENT_COST, (cfg.WAIT_PER_SUB + 1) * cfg.CLIENT_COST]);
  // the PC's strangers have had their day: a stranger is refused there...
  {
    const prepc = w.day().prepc;
    w.setDay({ ...w.day(), prepc: { [PC(1)]: cfg.PRE_PC_DAY } });
    eq((await w.ask({ op: "connect", role: "c", sub: SUB(4), pcid: PC(1) })).why, "pre");
    // ...but an account the PC has let in still gets in, charged to the PC's share; turned away by its Relay, that
    // comes back to the PC's share, and its wait with it
    const o = w.day().own[SUB(1)];
    eq(await w.ask({ op: "connect", role: "c", sub: SUB(5), pcid: PC(1) }), { ok: true, lane: "known" });
    eq([w.day().prepc[PC(1)], w.day().own[SUB(1)] - o, w.day().wait[SUB(5)]], [cfg.PRE_PC_DAY, cfg.CLIENT_COST, 1]);
    await w.ask({ op: "away", pcid: PC(1), sub: SUB(5), lane: "known" });
    eq([w.day().prepc[PC(1)], w.day().own[SUB(1)] - o, w.day().wait[SUB(5)]], [cfg.PRE_PC_DAY, 0, undefined]);
    // ...the PC's share used up: a known account is refused without a time (the door mustn't remember "pc" against
    // that account, which may own a PC itself)
    w.setDay({ ...w.day(), own: { ...w.day().own, [SUB(1)]: cfg.PER_PC } });
    eq(await w.ask({ op: "connect", role: "c", sub: SUB(5), pcid: PC(1) }), { ok: false, why: "pc" });
    w.setDay({ ...w.day(), own: { ...w.day().own, [SUB(1)]: o } });
    // ...and strangers at another PC aren't touched
    await w.ask({ op: "register", sub: SUB(7), pcid: PC(2), hash: HASH(2) });
    await w.ask({ op: "connect", role: "pc", pcid: PC(2), sub: SUB(7), hash: HASH(2) });
    eq(await w.ask({ op: "connect", role: "c", sub: SUB(4), pcid: PC(2) }), { ok: true, lane: "pre" });
    await w.ask({ op: "away", pcid: PC(2), sub: SUB(4) });
    eq(w.day().prepc[PC(2)], undefined);
    w.setDay({ ...w.day(), prepc });
  }
  // the owner at their own PC: charged to the PC's share, never to "pre" or anyone else's waits, so others' unvouched
  // tries (here: "pre" full) can't keep them out; their vouches and their turned-away visits leave "pre" alone too.
  // Their own unvouched connections there are held to OWN_WAIT_PER_SUB a day from each address (a login alone can list
  // its PCs, so this is what someone signed in to their Discord can spend, from where they are), each given back by
  // its vouch; their devices elsewhere aren't shut out
  {
    const pre = w.day().pre, own = w.day().own[SUB(1)];
    const IPA = "a".repeat(64), IPB = "b".repeat(64), A = SUB(1) + "@" + IPA.slice(0, 16), B = SUB(1) + "@" + IPB.slice(0, 16);
    const visit = (ip = IPA) => w.ask({ op: "connect", role: "c", sub: SUB(1), pcid: PC(1), ip });
    const count = k => w.day().ownwait[k];
    w.setDay({ ...w.day(), prepc: { [PC(1)]: cfg.PRE_PC_DAY } });
    eq((await w.ask({ op: "connect", role: "c", sub: SUB(4), pcid: PC(1) })).why, "pre");
    for (let i = 0; i < cfg.OWN_WAIT_PER_SUB; i++) eq((await visit()).ok, true, "owner visit " + i);
    eq(await visit(), { ok: false, why: "own", until: DEC21 });   // (it cost the PCs' share nothing)
    eq([w.day().prepc[PC(1)], w.day().wait[SUB(1)], count(A), w.day().own[SUB(1)] - own], [cfg.PRE_PC_DAY, undefined, cfg.OWN_WAIT_PER_SUB, cfg.OWN_WAIT_PER_SUB * (cfg.CLIENT_COST - 1)]);
    eq(await visit(IPB), { ok: true, lane: "own" });   // the same owner from another address
    eq(count(B), 1);
    await w.ask({ op: "report", pcid: PC(1), owner: SUB(1), vouched: { [A]: 2 } });
    eq([w.day().prepc[PC(1)], count(A), count(B)], [cfg.PRE_PC_DAY, cfg.OWN_WAIT_PER_SUB - 2, 1]);
    eq([(await visit()).ok, (await visit()).ok, (await visit()).why], [true, true, "own"]);
    // nothing else gives back: a known spelling, no address, a made-up address, another account's
    await w.ask({ op: "report", pcid: PC(1), owner: SUB(1), vouched: { ["k:" + A]: 3, [SUB(1)]: 3, [SUB(1) + "@x"]: 3, [SUB(4) + "@" + IPA.slice(0, 16)]: 1 } });
    eq([count(A), w.day().prepc[PC(1)]], [cfg.OWN_WAIT_PER_SUB, cfg.PRE_PC_DAY]);
    // no address given (an older door): one count of its own, "-"
    eq((await w.ask({ op: "connect", role: "c", sub: SUB(1), pcid: PC(1), ip: "not an address" })).ok, true);
    eq((await w.ask({ op: "connect", role: "c", sub: SUB(1), pcid: PC(1) })).ok, true);
    eq(count(SUB(1) + "@-"), 2);
    const before = { own: w.day().own[SUB(1)], sub: w.day().sub[SUB(1)] || 0 };
    await w.ask({ op: "away", pcid: PC(1), sub: SUB(1) });   // turned away by the Relay: its cost back, but not its place in the count
    eq([w.day().prepc[PC(1)], w.day().own[SUB(1)], w.day().sub[SUB(1)], count(A)], [cfg.PRE_PC_DAY, before.own - (cfg.CLIENT_COST - 2), before.sub + 1, cfg.OWN_WAIT_PER_SUB]);
    w.setDay({ ...w.day(), ownwait: {}, pre, prepc: { [PC(1)]: pre }, own: { ...w.day().own, [SUB(1)]: cfg.PER_PC } });   // the PC's share used up: the owner waits too
    eq((await visit()).why, "pc");
    w.setDay({ ...w.day(), own: { ...w.day().own, [SUB(1)]: own } });
  }
  // the PC goes: the Relay's report says so, and the next visitor hears it from the Ledger
  w.clock.now += 1000;
  await w.ask({ op: "report", pcid: PC(1), owner: SUB(1), gone: true });   // (no number: not this connection's word)
  eq((await w.ask({ op: "connect", role: "c", sub: SUB(4), pcid: PC(1) })).ok, true);
  await w.ask({ op: "report", pcid: PC(1), owner: SUB(1), gone: true, gen: 1 });
  eq(await w.ask({ op: "connect", role: "c", sub: SUB(4), pcid: PC(1) }), { ok: false, why: "offline", seen: w.clock.now });
  eq((await w.ask({ op: "report", pcid: PC(1), owner: SUB(9), gone: true, gen: 1 })).ok, true);   // (another account's report changes no PC)
  // re-registering keeps a connected PC online
  await w.ask({ op: "connect", role: "pc", pcid: PC(1), sub: SUB(1), hash: HASH(1) });
  await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  eq(w.ledgerState.storage.m.get("pc:" + PC(1)).on, true);
  // reports, and visitors turned away, are taken even when the day is over; a refused grant still takes its report
  w.setDay({ total: cfg.DAY, pre: 3 * cfg.CLIENT_COST, prepc: { [PC(1)]: 3 * cfg.CLIENT_COST }, wait: { [SUB(6)]: 3 }, sub: { [SUB(6)]: 3 * cfg.CLIENT_COST } });
  eq((await w.ask({ op: "report", pcid: PC(1), owner: SUB(1), vouched: { [SUB(6)]: 1 } })).ok, true);
  eq((await w.ask({ op: "away", pcid: PC(1), sub: SUB(6) })).ok, true);
  eq((await w.ask({ op: "grant", pcid: PC(1), owner: SUB(1), vouched: { [SUB(6)]: 1 } })).why, "resting");
  eq([w.day().pre, w.day().prepc, w.day().wait], [0, {}, {}]);
  for (const b of [{ op: "away", pcid: PC(1), sub: "x" }, { op: "report", pcid: PC(1), owner: "x" }, { op: "away", pcid: "x", sub: SUB(1) }]) eq((await w.ask(b)).why, "bad");

  // tries at a PC's secret, per address: a few wrong ones an hour at a registered PC...
  const v = world();
  await v.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  const ipA = "a".repeat(64), ipB = "b".repeat(64), ipC = "c".repeat(64), hour = DEC20 + 3600e3;
  const tryAt = (pcid, hash, ip) => v.ask({ op: "pcCheck", pcid, hash, ip });
  for (let i = 0; i < cfg.WRONG_PER_IP_HOUR; i++) eq(await tryAt(PC(1), HASH(2), ipA), { ok: false, why: "unknown" });
  const anonThen = v.day().anon;
  for (let i = 0; i < 200; i++) eq(await tryAt(PC(1), HASH(2), ipA), { ok: false, why: "slow", until: hour });
  eq((await v.ask({ op: "unregister", pcid: PC(1), hash: HASH(2), ip: ipA })).why, "slow");   // unlinking by secret is the same door
  eq(v.day().anon, anonThen);   // tries past an address's allowance don't count towards everyone's ceiling
  eq((await tryAt(PC(1), HASH(2), ipB)).why, "unknown");   // another address isn't held up
  eq((await tryAt(PC(1), HASH(1), ipA)).ok, true);   // the right secret is answered
  v.clock.now = hour;
  eq((await tryAt(PC(1), HASH(2), ipA)).why, "unknown");   // the next hour
  // ...and room for a PC waiting to be linked (it asks about its own pcid every few seconds), per hour and per day
  v.clock.now = DEC20;
  let early = 0, held = [];
  for (let h = 0; h < 24; h++) {
    v.clock.now = DEC20 - 12 * 3600e3 + h * 3600e3 + 1;   // (the whole of the 20th, hour by hour)
    while ((r = await tryAt(PC(5), HASH(5), ipC)).why === "unknown") early++;
    held.push(r.until === DEC21 ? "day" : r.until === v.clock.now - 1 + 3600e3 ? "hour" : r.until);
    if (r.until === DEC21) break;
  }
  eq([early, held.slice(-2)], [cfg.EARLY_PER_IP_DAY, ["hour", "day"]]);
  ok(cfg.EARLY_PER_IP_HOUR >= 48 && cfg.EARLY_PER_IP_DAY >= 3 * 48, "a PC asks about 48 times while a Link code is out");
  ok(v.day().anon < cfg.ANON_DAY);
  // the ceiling still holds for everyone together
  v.setDay({ anon: cfg.ANON_DAY - 1 });
  eq((await tryAt(PC(1), HASH(3), "d".repeat(64))).why, "anon");
  return `an account's unvouched ${cfg.WAIT_PER_SUB}, offline and unknown PCs cost 1 and nothing to "pre"; per address ${cfg.WRONG_PER_IP_HOUR} wrong an hour, ${cfg.EARLY_PER_IP_HOUR} an hour and ${cfg.EARLY_PER_IP_DAY} a day for a PC waiting to be linked`;
}

// ---------------------------------------------------------------------------------------------- lanes

// Who is waiting at a PC: its owner, an account it has let in lately ("known", learnt from its vouches), or a stranger.
// Strangers can't keep the other two out, at the Relay (each lane has its own waiting places) or at the Ledger (only
// strangers are counted in the PC's "pre"); the PC hears the lane in its "open" note.
async function laneChecks() {
  const k = await relayKit();
  const pc = await k.pc();
  const row = () => k.w.ledgerState.storage.m.get("pc:" + PC(1));
  // an account let in once is known at this PC once its vouch is reported; the Ledger keeps a tag, never the account
  const first = await k.vouched(pc, SUB(5));
  eq([first.a.l, pc.a.vouched], ["pre", { [SUB(5)]: 1 }]);
  await k.relay.webSocketClose(first, 1000);
  for (let i = 0; i < cfg.REPORT_AFTER - 1; i++) await k.relay.webSocketClose(await k.vouched(pc, SUB(60 + i)), 1000);
  eq([Object.keys(row().known).length, pc.a.vouched], [cfg.REPORT_AFTER, {}]);
  ok([5, 60, 61, 62].every(n => !JSON.stringify(row()).includes(SUB(n).slice(0, 8))), "an account kept as itself");
  // four strangers wait, from two addresses: the next stranger is turned away...
  const strangers = [];
  for (const [s, ip] of [[6, "ipA"], [6, "ipA"], [7, "ipB"], [7, "ipB"]]) strangers.push(await k.visitor(SUB(s), ip));
  ok(strangers.every(c => c instanceof Socket && c.a.l === "pre"), "a stranger wasn't let wait");
  eq(pc.notes().at(-1), { t: "open", s: strangers[3].a.s });   // (a stranger's note says no more)
  eq(await k.visitor(SUB(8), "ipC"), { code: cfg.CLOSE.busy });
  // ...but the owner and an account the PC knows have places of their own, and the PC is told which they are
  const mine = await k.visitor(SUB(1), "ipA");
  ok(mine instanceof Socket, "the owner was turned away");
  eq([mine.a.l, pc.notes().at(-1)], ["own", { t: "open", s: mine.a.s, own: true }]);
  const known = await k.visitor(SUB(5), "ipB");
  ok(known instanceof Socket, "a known account was turned away");
  eq([known.a.l, pc.notes().at(-1)], ["known", { t: "open", s: known.a.s, known: true }]);
  // each lane has its own PRE_PER_PC places, PRE_PER_IP of them from one address
  ok((await k.visitor(SUB(1), "ipA")) instanceof Socket);
  eq(await k.visitor(SUB(1), "ipA"), { code: cfg.CLOSE.busy });
  for (const ip of ["ipC", "ipD"]) ok((await k.visitor(SUB(1), ip)) instanceof Socket);
  eq(await k.visitor(SUB(1), "ipE"), { code: cfg.CLOSE.busy });
  // a known account let in: reported as "k:" and the account, so nothing leaves the PC's "pre" (its cost is already the
  // PC's), and its wait is over
  const pre = k.w.day().prepc[PC(1)];
  await k.relay.webSocketMessage(pc, JSON.stringify({ t: "auth", s: known.a.s }));
  eq(pc.a.vouched, { ["k:" + SUB(5)]: 1 });
  await k.relay.webSocketClose(pc, 1006);   // (the PC goes: what it hadn't told is told)
  eq([k.w.day().prepc[PC(1)], k.w.day().wait[SUB(5)], k.w.calls.at(-1)], [pre, undefined, "report"]);
  // the list: at most KNOWN_PER_PC, the latest; forgotten KNOWN_DAYS after the PC last let them in; only the owner's
  // reports teach it
  const w = world(), day = 86400e3;
  await w.ask({ op: "register", sub: SUB(1), pcid: PC(3), hash: HASH(3) });
  const online = () => w.ask({ op: "connect", role: "pc", pcid: PC(3), sub: SUB(1), hash: HASH(3) });
  const lane = async n => (await w.ask({ op: "connect", role: "c", sub: SUB(n), pcid: PC(3) })).lane;
  await online();
  await w.ask({ op: "report", pcid: PC(3), owner: SUB(9), vouched: { [SUB(300)]: 1 } });   // not the owner's word
  eq([await lane(300), w.ledgerState.storage.m.get("pc:" + PC(3)).known], ["pre", undefined]);
  await w.ask({ op: "report", pcid: PC(3), owner: SUB(1), vouched: { [SUB(300)]: 1, ["k:" + SUB(301)]: 1, "k:x": 1, [SUB(1)]: 1 } });
  eq([await lane(300), await lane(301), await lane(1)], ["known", "known", "own"]);
  eq(Object.keys(w.ledgerState.storage.m.get("pc:" + PC(3)).known).length, 2);   // (nonsense and the owner aren't kept)
  w.clock.now += (cfg.KNOWN_DAYS - 1) * day; await online();
  await w.ask({ op: "report", pcid: PC(3), owner: SUB(1), vouched: { ["k:" + SUB(301)]: 1 } });   // let in again: kept on
  eq(await lane(300), "known");
  w.clock.now += day; await online();
  eq([await lane(300), await lane(301)], ["pre", "known"]);   // KNOWN_DAYS since 300 was last let in
  w.clock.now += day; await online();
  const many = {};
  for (let i = 0; i < cfg.KNOWN_PER_PC; i++) many[SUB(400 + i)] = 1;
  await w.ask({ op: "report", pcid: PC(3), owner: SUB(1), vouched: many });
  eq([Object.keys(w.ledgerState.storage.m.get("pc:" + PC(3)).known).length, await lane(301), await lane(400)], [cfg.KNOWN_PER_PC, "pre", "known"]);
  // linked again by its owner (its own Link): the people it knows stay known; unlinked and linked again: no one is
  eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(3), hash: HASH(3) })).ok, true);
  eq(await lane(400), "known");
  await w.ask({ op: "unregister", sub: SUB(1), pcid: PC(3), hash: HASH(3) });
  await w.ask({ op: "register", sub: SUB(1), pcid: PC(3), hash: HASH(3) }); await online();
  eq(await lane(400), "pre");
  return `three lanes of ${cfg.PRE_PER_PC} waiting places; a PC's strangers ${cfg.PRE_PC_DAY} a day; ${cfg.KNOWN_PER_PC} known for ${cfg.KNOWN_DAYS} days`;
}

// ---------------------------------------------------------------------------------------------- a login's own PCs

const KEYS = n => String.fromCharCode(97 + n).repeat(42) + "A";   // a PC's public key as the relay spells it (base64url, 43)

// What a browser of the owner's that isn't added yet may learn from its login (the Ledger's pcs, the Relay's key note).
async function pcsChecks() {
  const w = world();
  const list = (s = SUB(1)) => w.ask({ op: "pcs", sub: s });
  const row = n => w.ledgerState.storage.m.get("pc:" + PC(n));
  eq(await list(), { ok: true, pcs: [] });
  for (const [s, n] of [[1, 1], [1, 2], [2, 3]]) await w.ask({ op: "register", sub: SUB(s), pcid: PC(n), hash: HASH(n) });
  eq(await list(), { ok: true, pcs: [{ pcid: PC(1), on: false, seen: 0, key: null }, { pcid: PC(2), on: false, seen: 0, key: null }] });   // its own, never another account's (seen 0: never)
  eq((await list(SUB(2))).pcs.map(p => p.pcid), [PC(3)]);
  eq((await list("x")).why, "bad");
  // its key: said by its current connection, under its owner, in the one spelling, and written only when it changes
  const g = (await w.ask({ op: "connect", role: "pc", pcid: PC(1), sub: SUB(1), hash: HASH(1) })).gen;
  const say = (k, owner = SUB(1), gen = g) => w.ask({ op: "key", pcid: PC(1), owner, gen, k });
  for (const k of ["x", KEYS(0).slice(1), KEYS(0).slice(0, 42) + "B", KEYS(0) + "=", KEYS(0).replace("a", "+"), 5, null]) eq((await say(k)).why, "bad", String(k));
  eq([(await say(KEYS(0), SUB(2))).why, (await say(KEYS(0), SUB(1), g - 1)).why, row(1).key], ["unknown", "unknown", undefined]);   // not its owner; an older connection
  const writes = w.ledgerState.storage.writes;
  eq([await say(KEYS(0)), await say(KEYS(0))], [{ ok: true }, { ok: true }]);
  eq([row(1).key, w.ledgerState.storage.writes - writes], [KEYS(0), 3]);   // (each call writes the day; the PC once)
  eq((await list()).pcs[0], { pcid: PC(1), on: true, seen: 0, key: KEYS(0) });
  // when it was last seen, cut to its UTC day
  w.clock.now += 3600e3;
  await w.ask({ op: "report", pcid: PC(1), owner: SUB(1), gone: true, gen: g });
  eq((await list()).pcs[0], { pcid: PC(1), on: false, seen: Date.UTC(2026, 11, 20), key: KEYS(0) });
  // linked again (its own Link, the same secret): the same PC, its key kept; another secret changes nothing; unlinked:
  // gone with the PC
  eq((await say(KEYS(1))).ok, true);
  eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) })).ok, true);
  eq([row(1).key, (await list()).pcs[0].key], [KEYS(1), KEYS(1)]);
  eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(9) })).why, "taken");
  eq(row(1).key, KEYS(1));
  await w.ask({ op: "unregister", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  eq((await list()).pcs.find(p => p.pcid === PC(1)).key, null);
  // LOOKS_PER_HOUR an hour, each charged to the account; the next hour, again
  const v = world();
  await v.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  let n = 0, r;
  while ((r = await v.ask({ op: "pcs", sub: SUB(1) })).ok) n++;
  eq([n, r.why, r.until, v.day().sub[SUB(1)], v.day().own[SUB(1)]], [cfg.LOOKS_PER_HOUR, "looks", hourEnds(DEC20), 2, cfg.LOOKS_PER_HOUR]);   // (an answered list: its PCs' share; a refused one: its own)
  for (let i = 0; i < 500; i++) await v.ask({ op: "pcs", sub: SUB(1) });   // asking past the limit never touches its PCs' share
  eq([v.day().sub[SUB(1)], v.day().own[SUB(1)]], [502, cfg.LOOKS_PER_HOUR]);
  v.clock.now = hourEnds(DEC20);
  eq((await v.ask({ op: "pcs", sub: SUB(1) })).ok, true);

  // the Relay: the PC's key note goes to the Ledger once per connection, charged as a message, in the one spelling only
  const k = await relayKit();
  const pc = await k.pc();
  const kept = () => k.w.ledgerState.storage.m.get("pc:" + PC(1)).key;
  const note = (ws, key) => k.relay.webSocketMessage(ws, JSON.stringify({ t: "key", k: key }));
  for (const bad of ["x", KEYS(0) + "A", 7]) await note(pc, bad);
  eq([k.told("key"), kept(), k.grants()], [0, undefined, 1]);   // nothing told; still charged (the first note asked for a block)
  await note(pc, KEYS(2));
  eq([k.told("key"), kept(), pc.a.k], [1, KEYS(2), true]);
  await note(pc, KEYS(3));
  k.sleep();
  await note(pc, KEYS(3));   // (asleep and woken: still this connection's one note)
  eq([k.told("key"), kept()], [1, KEYS(2)]);
  const pc2 = await k.pc();   // its next connection says it again
  await note(pc2, KEYS(3));
  eq([k.told("key"), kept()], [2, KEYS(3)]);
  await note(pc, KEYS(4));   // (the old connection is gone: nothing)
  eq([k.told("key"), kept()], [2, KEYS(3)]);
  // an owner's own session, vouched: reported with its address, which gets its place back
  const net = "0123456789abcdef";
  eq((await k.w.ask({ op: "connect", role: "c", sub: SUB(1), pcid: PC(1), ip: net + "0".repeat(48) })).lane, "own");
  eq(k.w.day().ownwait[SUB(1) + "@" + net], 1);
  const who = { role: "c", pcid: PC(1), sub: SUB(1), ip: "ipZ", net, lane: "own" }, mine = new Socket("cz");
  eq(await k.relay.admit(who), null); await k.relay.attach(mine, who);
  eq(mine.a.n, net);
  await k.relay.webSocketMessage(pc2, JSON.stringify({ t: "auth", s: mine.a.s }));
  eq(pc2.a.vouched, { [SUB(1) + "@" + net]: 1 });
  await k.relay.webSocketClose(pc2, 1006);   // (the PC goes: what it hadn't told is told)
  eq(k.w.day().ownwait[SUB(1) + "@" + net], undefined);
  return `own PCs only, seen cut to the day, key from the PC's current connection; ${cfg.LOOKS_PER_HOUR} lists an hour; an owner's unvouched ${cfg.OWN_WAIT_PER_SUB} a day from each address`;
}

// ---------------------------------------------------------------------------------------------- the Relay

async function relayKit() {
  const w = world();
  await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  const state = new State();
  let relay = new Relay(state, w.env, w.tick);
  const kit = {
    w, state, n: 0,
    get relay() { return relay; },
    sleep() { relay = new Relay(state, w.env, w.tick); },   // hibernation: a new object, the same sockets
    async pc() {
      const got = await w.ask({ op: "connect", role: "pc", pcid: PC(1), sub: SUB(1), hash: HASH(1) });
      eq(got.ok, true);
      const who = { role: "pc", pcid: PC(1), sub: SUB(1), gen: got.gen }, ws = new Socket("pc");
      eq(await relay.admit(who), null); await relay.attach(ws, who); return ws;
    },
    async visitor(sub = SUB(5), ip = "ip1") {   // as the door does it: the Ledger charges the connection, then the Relay is asked
      const who = { role: "c", pcid: PC(1), sub, ip };
      const got = await w.ask({ op: "connect", role: "c", sub, pcid: PC(1) });
      who.lane = got.lane || "pre";   // (the door's X-UC-Lane)
      if (got.why === "offline") return { code: cfg.CLOSE.offline, reason: got.seen ? "last seen " + got.seen : "never seen" };
      if (!got.ok) return got;
      const no = await relay.admit(who);
      if (no) return no;
      const ws = new Socket("c" + (++kit.n));
      await relay.attach(ws, who);
      return ws;
    },
    async vouched(pc, sub = SUB(5), ip = "ip" + Math.random()) {
      const c = await kit.visitor(sub, ip);
      await relay.webSocketMessage(pc, JSON.stringify({ t: "auth", s: c.a.s }));
      return c;
    },
    grants: () => w.calls.filter(op => op === "grant").length,
    told: op => w.calls.filter(o => o === op).length,
  };
  return kit;
}

const withS = (s, bytes) => wire.withSession(s, bytes);

async function relayChecks() {
  let k = await relayKit();
  // nobody home: the visitor is told so, with a code
  eq(await k.visitor(), { code: cfg.CLOSE.offline, reason: "never seen" });
  const pc = await k.pc();
  eq(pc.notes(), [{ t: "ready" }]); eq(pc.a, { r: "pc", pcid: PC(1), own: SUB(1), allow: 0, next: 1, vouched: {}, gen: 1 });
  eq(await k.relay.admit({ role: "x" }), { code: 1008 });
  // a waiting session: the PC is told, sealed bytes pass both ways with the session number added and removed
  const c = await k.visitor();
  eq(c.a.s, 1); eq(pc.notes().at(-1), { t: "open", s: 1 });
  await k.relay.webSocketMessage(c, Uint8Array.of(1, 2, 3).buffer);
  eq(hex(pc.data().at(-1)), "00000001010203");
  await k.relay.webSocketMessage(pc, withS(1, Uint8Array.of(9, 8)).buffer);
  eq(hex(c.data().at(-1)), "0908");
  eq(k.grants(), 0);   // all paid for as it connected: the PC's share isn't touched
  // ...within its allowance: PRE_MSGS messages, PRE_BYTES bytes, PRE_SECONDS seconds, PRE_PC_MSGS from the PC
  for (let i = 0; i < cfg.PRE_MSGS - 1; i++) await k.relay.webSocketMessage(c, Uint8Array.of(1).buffer);
  ok(!c.closed);
  await k.relay.webSocketMessage(c, Uint8Array.of(1).buffer);
  eq(c.closed.code, cfg.CLOSE.preauth); eq(pc.notes().at(-1), { t: "close", s: 1 });
  let c2 = await k.visitor();
  await k.relay.webSocketMessage(c2, new Uint8Array(cfg.PRE_BYTES + 1).buffer);
  eq(c2.closed.code, cfg.CLOSE.preauth);
  c2 = await k.visitor();
  for (let i = 0; i < cfg.PRE_PC_MSGS; i++) await k.relay.webSocketMessage(pc, withS(c2.a.s, Uint8Array.of(1)).buffer);
  ok(!c2.closed);
  await k.relay.webSocketMessage(pc, withS(c2.a.s, Uint8Array.of(1)).buffer);
  eq(c2.closed.code, cfg.CLOSE.preauth);
  c2 = await k.visitor();
  k.w.clock.now += cfg.PRE_SECONDS * 1000 + 1;
  await k.relay.webSocketMessage(c2, Uint8Array.of(1).buffer);
  eq(c2.closed.code, cfg.CLOSE.preauth);
  // waiting places: PRE_PER_IP from one address, PRE_PER_PC in all; old ones are let go when someone new arrives
  const a1 = await k.visitor(SUB(5), "ipA"), a2 = await k.visitor(SUB(5), "ipA");
  let pre0 = k.w.day().pre, sub0 = k.w.day().sub[SUB(6)] || 0;
  eq(await k.visitor(SUB(6), "ipA"), { code: cfg.CLOSE.busy });
  eq([k.w.day().pre, k.w.day().sub[SUB(6)] - sub0, k.w.day().wait[SUB(6)]], [pre0, 3, undefined]);   // turned away: its prepaid cost came back
  await k.visitor(SUB(6), "ipB"); await k.visitor(SUB(6), "ipC");
  eq(await k.visitor(SUB(7), "ipD"), { code: cfg.CLOSE.busy });
  k.w.clock.now += cfg.PRE_SECONDS * 1000 + 1;
  const fresh = await k.visitor(SUB(7), "ipD");
  ok(fresh instanceof Socket && a1.closed.code === cfg.CLOSE.preauth && a2.closed.code === cfg.CLOSE.preauth, "stale waiting sessions weren't swept");
  eq(k.grants(), 0);
  // visitors send sealed bytes only, of a sane size; the PC's messages too
  await k.relay.webSocketMessage(fresh, "text"); eq(fresh.closed.code, 1003);
  let v = await k.vouched(pc);
  await k.relay.webSocketMessage(v, new Uint8Array(cfg.MAX_RELAY - 3).buffer); eq(v.closed.code, 1009);
  v = await k.vouched(pc);
  await k.relay.webSocketMessage(v, new ArrayBuffer(0)); eq(v.closed.code, 1009);
  await k.relay.webSocketMessage(pc, withS(4242, Uint8Array.of(1)).buffer);
  eq(pc.notes().at(-1), { t: "close", s: 4242 });   // a session that isn't there

  // vouched-for sessions: every message counted, the Ledger asked once per block, never per message
  k = await relayKit();
  const p = await k.pc();
  v = await k.vouched(p, SUB(5));
  eq(v.a.auth, true); eq(p.a.vouched, { [SUB(5)]: 1 }); eq(k.grants(), 0); eq(k.w.day().wait[SUB(5)], 1);
  await k.relay.webSocketMessage(v, Uint8Array.of(7).buffer);
  eq(k.grants(), 1); eq(p.a.allow, cfg.BLOCK - 2); eq(p.a.vouched, {});
  eq([k.w.day().own[SUB(1)], k.w.day().pre, k.w.day().wait[SUB(5)]], [cfg.PC_COST + cfg.CLIENT_COST + cfg.BLOCK, 0, undefined]);   // the vouched connection's cost moved to the PC's account, with the block
  for (let i = 0; i < 100; i++) await k.relay.webSocketMessage(v, Uint8Array.of(7).buffer);
  for (let i = 0; i < 100; i++) await k.relay.webSocketMessage(p, withS(v.a.s, Uint8Array.of(7)).buffer);
  eq(k.grants(), 1); eq(p.a.allow, cfg.BLOCK - 2 - 200); eq(v.data().length, 100); eq(p.data().length, 101);
  k.sleep();   // put to sleep and woken: nothing is lost, nothing is asked again
  for (let i = 0; i < 48; i++) await k.relay.webSocketMessage(v, Uint8Array.of(7).buffer);
  eq(k.grants(), 1); eq(p.a.allow, 0);
  await k.relay.webSocketMessage(v, Uint8Array.of(7).buffer);
  eq(k.grants(), 2); eq(k.w.day().sub[SUB(5)], cfg.CLIENT_COST + 150);   // what the account sent was reported with the ask
  const msgs = 1 + 100 + 100 + 48 + 1;
  ok(k.grants() === Math.ceil(msgs / (cfg.BLOCK - 1)), "Ledger calls for " + msgs + " messages: " + k.grants());   // a block pays for its own ask too
  eq(k.w.day().total, 1 + cfg.PC_COST + cfg.CLIENT_COST + 2 * cfg.BLOCK);   // the registering, the two connections, two blocks: nothing uncounted
  // the PC's word: drop ends a session without an echo; SESSIONS vouched-for at most
  await k.relay.webSocketMessage(p, JSON.stringify({ t: "drop", s: v.a.s }));
  eq(v.closed.code, cfg.CLOSE.dropped); ok(!p.notes().some(n => n.t === "close" && n.s === v.a.s));
  const held = [], reports = k.told("report");
  for (let i = 0; i < cfg.SESSIONS; i++) held.push(await k.vouched(p, SUB(20 + i)));
  ok(held.every(h => h.a.auth && !h.closed));
  // vouches are told promptly, without waiting for a block to run out
  eq([k.told("report") - reports, total(p.a.vouched), k.w.day().pre], [Math.floor(cfg.SESSIONS / cfg.REPORT_AFTER), cfg.SESSIONS % cfg.REPORT_AFTER, (cfg.SESSIONS % cfg.REPORT_AFTER) * cfg.CLIENT_COST]);
  const ninth = await k.vouched(p, SUB(40));
  eq(ninth.closed.code, cfg.CLOSE.full);
  await k.relay.webSocketMessage(p, "x".repeat(cfg.MAX_NOTE + 1)); eq(p.closed.code, 1009);   // the PC's notes are small

  // endings
  k = await relayKit();
  let p1 = await k.pc(), s1 = await k.vouched(p1);
  await k.relay.webSocketClose(s1, 1000);   // a visitor leaves: the PC is told
  eq(p1.notes().at(-1), { t: "close", s: s1.a.s });
  s1 = await k.vouched(p1);
  const p2 = await k.pc();   // the PC connects again: the old connection and its sessions go
  eq(p1.closed.code, cfg.CLOSE.replaced); eq(s1.closed.code, cfg.CLOSE.offline); ok(!p2.closed);
  await k.relay.webSocketClose(p1, cfg.CLOSE.replaced);   // the old socket's own close, arriving late, changes nothing
  ok(!p2.closed);
  const s2 = await k.vouched(p2);
  k.w.clock.now += 5000;
  eq(k.w.day().pre, 3 * cfg.CLIENT_COST);   // three vouches untold (two came over from the replaced connection)
  await k.relay.webSocketClose(p2, 1006);   // the PC goes dark: its vouches are told, and the Ledger now says "offline"
  eq(s2.closed.code, cfg.CLOSE.offline);
  eq([k.w.day().pre, k.w.day().wait, k.w.calls.at(-1)], [0, {}, "report"]);
  let total1 = k.w.day().total, sub1 = k.w.day().sub[SUB(5)];
  eq(await k.visitor(), { code: cfg.CLOSE.offline, reason: "last seen " + k.w.clock.now });
  eq([k.w.day().total - total1, k.w.day().sub[SUB(5)] - sub1, k.w.day().pre], [1, 1, 0]);   // one call, the account's, nothing to "pre"
  // the Ledger thought the PC was there (it went without a word): the Relay turns the visitor away and tells it, and
  // the visitor's prepaid cost comes back
  const row = k.w.ledgerState.storage.m.get("pc:" + PC(1));
  k.w.ledgerState.storage.m.set("pc:" + PC(1), { ...row, on: true });
  total1 = k.w.day().total; sub1 = k.w.day().sub[SUB(5)];
  eq(await k.visitor(), { code: cfg.CLOSE.offline, reason: "last seen " + k.w.clock.now });
  eq([k.w.day().total - total1, k.w.day().sub[SUB(5)] - sub1, k.w.day().pre, k.w.ledgerState.storage.m.get("pc:" + PC(1)).on], [3, 3, 0, false]);
  // ...but never about a newer connection of the PC, charged by the Ledger and not yet here (each has its number)
  eq((await k.w.ask({ op: "connect", role: "pc", pcid: PC(1), sub: SUB(1), hash: HASH(1) })).gen, 3);
  eq(await k.visitor(), { code: cfg.CLOSE.offline, reason: "last seen " + k.w.clock.now });
  eq(k.w.ledgerState.storage.m.get("pc:" + PC(1)).on, true);
  await k.w.ask({ op: "report", pcid: PC(1), owner: SUB(1), gone: true, gen: 2 });   // the old connection's late word
  eq(k.w.ledgerState.storage.m.get("pc:" + PC(1)).on, true);
  const p3 = await k.pc();
  eq(p3.a.gen, 4);
  await k.relay.webSocketClose(p3, 1006);
  eq(k.w.ledgerState.storage.m.get("pc:" + PC(1)).on, false);

  // the day's budget, the PC's account's share, a visitor's account's share
  k = await relayKit();
  let pp = await k.pc(), vv = await k.vouched(pp);
  k.w.setDay({ total: cfg.DAY });
  await k.relay.webSocketMessage(vv, Uint8Array.of(1).buffer);
  eq([vv.closed.code, pp.closed.code, vv.closed.reason], [cfg.CLOSE.resting, cfg.CLOSE.resting, "the relay is resting until 00:00 UTC"]);
  eq(pp.data().length, 0);   // and the message went nowhere
  k = await relayKit();
  pp = await k.pc(); vv = await k.vouched(pp);
  k.w.setDay({ own: { [SUB(1)]: cfg.PER_PC } });
  await k.relay.webSocketMessage(vv, Uint8Array.of(1).buffer);
  eq([vv.closed.code, pp.closed.code], [cfg.CLOSE.pcShare, cfg.CLOSE.pcShare]);
  k = await relayKit();
  pp = await k.pc(); vv = await k.vouched(pp, SUB(5)); const other = await k.vouched(pp, SUB(6));
  k.w.setDay({ sub: { [SUB(5)]: cfg.PER_SUB } });
  await k.relay.webSocketMessage(vv, Uint8Array.of(1).buffer);
  eq(vv.closed.code, cfg.CLOSE.subShare); ok(!other.closed && !pp.closed); eq(pp.data().length, 0);
  k = await relayKit();
  pp = await k.pc(); vv = await k.vouched(pp);
  k.w.env.LEDGER.get = () => ({ fetch: async () => { throw new Error("no answer"); } });
  await k.relay.webSocketMessage(vv, Uint8Array.of(1).buffer);
  eq(vv.closed.code, cfg.CLOSE.resting);   // no answer from the Ledger is a no

  // messages that arrive while the Ledger is being asked wait for that one answer, and keep their order
  k = await relayKit();
  pp = await k.pc(); vv = await k.vouched(pp);
  const answer = k.w.env.LEDGER.get;
  k.w.env.LEDGER.get = () => ({ fetch: async (u, i) => { await new Promise(r => setTimeout(r, 10)); return answer().fetch(u, i); } });
  await Promise.all([1, 2, 3, 4, 5].map(n => k.relay.webSocketMessage(vv, Uint8Array.of(n).buffer)));
  eq([k.grants(), pp.data().map(d => d[4]), pp.a.allow], [1, [1, 2, 3, 4, 5], cfg.BLOCK - 1 - 5]);
  k.w.env.LEDGER.get = () => ({ fetch: async () => new Response(JSON.stringify({ ok: true, block: "lots" })) });   // an answer that makes no sense is a no
  const kk = await relayKit(), qp = await kk.pc(), qv = await kk.vouched(qp);
  kk.w.env.LEDGER.get = k.w.env.LEDGER.get;
  await kk.relay.webSocketMessage(qv, Uint8Array.of(1).buffer);
  eq(qv.closed.code, cfg.CLOSE.resting);
  // what a PC paid for and didn't use, and the vouches it hadn't reported, outlive its connection
  k = await relayKit();
  pp = await k.pc(); vv = await k.vouched(pp);
  await k.relay.webSocketMessage(vv, Uint8Array.of(1).buffer);   // one block bought, one message of it used
  await k.vouched(pp, SUB(6));   // vouched for, not yet told
  eq([pp.a.allow, pp.a.vouched], [cfg.BLOCK - 2, { [SUB(6)]: 1 }]);
  await k.relay.webSocketClose(pp, 1006);   // the PC drops: the vouch is told as it goes; the unused block is kept
  eq([k.state.storage.m.get("left"), k.w.day().wait[SUB(6)]], [{ allow: cfg.BLOCK - 2, vouched: {} }, undefined]);
  k.sleep();
  let back = await k.pc();   // ...and is back
  eq([back.a.allow, back.a.vouched, k.state.storage.m.has("left")], [cfg.BLOCK - 2, {}, false]);
  // with no answer from the Ledger as it goes, the untold vouches wait for the next connection
  await k.vouched(back, SUB(7));
  const working = k.w.env.LEDGER.get;
  k.w.env.LEDGER.get = () => ({ fetch: async () => { throw new Error("no answer"); } });
  await k.relay.webSocketClose(back, 1006);
  k.w.env.LEDGER.get = working;
  eq(k.state.storage.m.get("left"), { allow: cfg.BLOCK - 2, vouched: { [SUB(7)]: 1 } });
  back = await k.pc();
  eq([back.a.allow, back.a.vouched], [cfg.BLOCK - 2, { [SUB(7)]: 1 }]);
  const again = await k.pc();   // or connects again while the old connection is still up
  eq([again.a.allow, again.a.vouched, back.closed.code, k.grants()], [cfg.BLOCK - 2, { [SUB(7)]: 1 }, cfg.CLOSE.replaced, 1]);
  // the Ledger doesn't answer an ask, and the PC goes meanwhile: the untold vouches are still kept
  {
    const k2 = await relayKit(), q = await k2.pc();
    const qv = await k2.vouched(q, SUB(8));
    let release;
    const gate = new Promise(r => { release = r; });
    k2.w.env.LEDGER.get = () => ({ fetch: async () => { await gate; throw new Error("no answer"); } });
    const sending = k2.relay.webSocketMessage(qv, Uint8Array.of(1).buffer);   // the block runs out: an ask, held
    await new Promise(r => setTimeout(r, 0));
    const closing = k2.relay.webSocketClose(q, 1006);
    release();
    await sending; await closing; await k2.relay.keeping;
    eq(k2.state.storage.m.get("left"), { allow: 0, vouched: { [SUB(8)]: 1 } });
  }
  // a late close from an old PC connection never touches the newer one's visitors
  {
    const k3 = await relayKit(), old = await k3.pc(), fresh = await k3.pc(), guest3 = await k3.vouched(fresh);
    old.a = { ...old.a, done: false };   // (as if its end hadn't been recorded)
    await k3.relay.webSocketClose(old, 1006);
    ok(!guest3.closed && !fresh.closed, "the newer connection's visitor was closed");
  }
  // unlinked: the PC's connection and its sessions end at once, and nothing is kept
  const guest = await k.vouched(again);
  const gone = await k.relay.fetch({ headers: new Head({ "X-UC-Role": "kick" }) });
  eq([gone.status, again.closed.code, guest.closed.code, k.state.storage.m.has("left")], [204, cfg.CLOSE.unknown, cfg.CLOSE.unknown, false]);

  // through fetch, as the door calls it: a refusal is a WebSocket answered and closed with a code
  k = await relayKit();
  const from = (role, sub) => ({ headers: new Head({ "X-UC-Role": role, "X-UC-Pcid": PC(1), "X-UC-Sub": sub, "X-UC-IP": "ipZ" }) });
  let res = await k.relay.fetch(from("c", SUB(5)));   // (the Ledger let it through: the Relay knows better)
  eq([res.status, res.client === made.at(-1)[0], made.at(-1)[1].accepted, made.at(-1)[1].closed], [101, true, true, { code: cfg.CLOSE.offline, reason: "never seen" }]);
  res = await k.relay.fetch(from("pc", SUB(1)));
  eq([res.status, made.at(-1)[1].a.own, made.at(-1)[1].closed], [101, SUB(1), null]);
  await k.relay.fetch(from("c", SUB(5)));
  eq([made.at(-1)[1].a.s, made.at(-1)[1].a.sub, made.at(-1)[1].a.ip, made.at(-1)[1].closed], [1, SUB(5), "ipZ", null]);
  return "waiting allowances, counted blocks, sleep, endings, the three budgets, and refusals a browser can read";
}

// A guest's page budget: a vouch with "left": M lets M messages from the page through; the next one ends it as if the
// PC had dropped it (the PC told), with nothing passed on and nothing spent. No "left" is no limit.
// a new browser asks to be added (web/session.js), through the real Relay: the PC's handshake and HELLO in one message and
// its answer in another are the two it may send about a page it hasn't let in, and the largest ASK fits the page's bytes
async function askBudget() {
  const k = await relayKit(), pc = await k.pc();
  const pcKey = await noise.generateKey(), device = await noise.generateKey(), part = rand(32), proofKey = await auth.signer(await signingKit());
  const proof = await auth.sign(proofKey, "uc-enrol", { sub: SUB(1), name: "\u6f22".repeat(200), aud: PC(1), cnf: auth.b64u(rand(32)), iat: 1800000000, exp: 1800000120 });
  const plain = (type, o) => { const p = enc.encode(JSON.stringify(o)), out = new Uint8Array(5 + p.length); out[0] = type; out.set(p, 5); return out; };
  let c = null, bytes = 0, up = 0, down = 0, hash = null, t = null;
  // the PC's end, as core/remotelink.py sends it
  const toPc = async raw => {
    const s = new DataView(raw.buffer, raw.byteOffset, 4).getUint32(0, false);
    for (const m of wire.unpack(raw.slice(4))) {
      if (!t) {
        const hs = await noise.Handshake.create({ initiator: false, s: pcKey, prologue: noise.prologue(PC(1)) });
        await hs.readMessage(m);
        const m2 = await hs.writeMessage();
        hash = hs.handshakeHash;
        t = new noise.Transport(...await hs.split());
        const hello = await t.seal(plain(session.HELLO, { v: 1, enrol: true, ask: await session.askCommit(part) }));
        down++;
        await k.relay.webSocketMessage(pc, withS(s, wire.pack([m2, hello])).buffer);
      } else {
        const p = await t.open(m);
        ok(p[0] === session.ASK, "an ASK");
        const sent = JSON.parse(new TextDecoder().decode(p.slice(5)));
        t.theirs = Uint8Array.from(atob(sent.r.replace(/-/g, "+").replace(/_/g, "/") + "="), x => x.charCodeAt(0));
        down++;
        await k.relay.webSocketMessage(pc, withS(s, wire.pack([await t.seal(plain(session.ASKED, { r: auth.b64u(part), left: 600 }))])).buffer);
        await k.relay.webSocketMessage(pc, JSON.stringify({ t: "drop", s }));
      }
    }
  };
  class ThroughRelay {   // the page's socket: what it sends goes to the Relay, what the Relay sends or ends comes back
    constructor() { this.start(); }
    async start() {
      c = await k.visitor(SUB(1));
      const send = c.send.bind(c), close = c.close.bind(c);
      c.send = x => { send(x); this.onmessage({ data: x.slice().buffer }); };
      c.close = (code, reason) => { close(code, reason); this.onclose({ code, reason }); };
      this.onopen();
    }
    send(data) {
      const b = new Uint8Array(data);
      up++; bytes += b.length;
      this.q = (this.q || Promise.resolve()).then(async () => { const n = pc.data().length; await k.relay.webSocketMessage(c, b.slice().buffer); for (const m of pc.data().slice(n)) await toPc(m); });
    }
    close() {}
  }
  const s = session.Session.open({ relay: "wss://r/relay", pcid: PC(1), ticket: "t", pcKey: pcKey.pub, device, WebSocketImpl: ThroughRelay });
  eq(await s.hello, { enrol: true, ask: true });
  const got = await s.ask({ proof, name: "\u6f22".repeat(40) });
  eq(got.number, await session.askNumber(hash, t.theirs, part), "one number at both ends");
  eq([up, down], [2, 2], "messages each way");
  ok(up <= cfg.PRE_MSGS && down <= cfg.PRE_PC_MSGS && bytes <= cfg.PRE_BYTES, `${bytes} bytes from the page`);
  ok(c.closed, "and the page's place is free again");
  eq(pc.closed, null, "the PC stays");
  return `${up} messages and ${bytes} of ${cfg.PRE_BYTES} bytes from the page, ${down} from the PC`;
}

async function budgetChecks() {
  const k = await relayKit();
  const p = await k.pc();
  const budgeted = async (left, sub = SUB(5)) => {
    const c = await k.visitor(sub, "ip" + Math.random());
    await k.relay.webSocketMessage(p, JSON.stringify(left === undefined ? { t: "auth", s: c.a.s } : { t: "auth", s: c.a.s, left }));
    return c;
  };
  const send = async (c, n) => { for (let i = 0; i < n; i++) await k.relay.webSocketMessage(c, Uint8Array.of(i).buffer); };
  // M = 3: three pass, the PC answers the third, the fourth ends the page with "dropped" and doesn't reach the PC
  let c = await budgeted(3);
  eq([c.a.auth, c.a.left, c.a.sent], [true, 3, 0]);
  const before = p.data().length;
  for (let i = 0; i < 3; i++) await k.relay.webSocketMessage(c, Uint8Array.of(i).buffer);
  eq([p.data().length - before, c.a.sent, c.closed], [3, 3, null]);
  await k.relay.webSocketMessage(p, withS(c.a.s, Uint8Array.of(9)).buffer);
  eq(hex(c.data().at(-1)), "09");   // the answer to the M-th still reaches the page
  const allow = p.a.allow, granted = k.grants();
  await k.relay.webSocketMessage(c, Uint8Array.of(4).buffer);
  eq([c.closed.code, p.data().length - before, p.a.allow, k.grants()], [cfg.CLOSE.dropped, 3, allow, granted]);
  eq(p.notes().at(-1), { t: "close", s: c.a.s });   // the PC is told, as for any page that ends
  await k.relay.webSocketMessage(c, Uint8Array.of(5).buffer);
  eq(p.data().length - before, 3);   // an ended page's later messages go nowhere
  // left: 0 passes nothing
  c = await budgeted(0);
  const b0 = p.data().length;
  await k.relay.webSocketMessage(c, Uint8Array.of(1).buffer);
  eq([c.closed.code, p.data().length - b0], [cfg.CLOSE.dropped, 0]);
  // a "left" that isn't a whole number from 0 is 0, never no limit
  for (const bad of [-1, 1.5, "5", null, true, [3], { n: 3 }]) {
    c = await budgeted(bad);
    eq(c.a.left, 0, "left " + JSON.stringify(bad));
    await k.relay.webSocketMessage(c, Uint8Array.of(1).buffer);
    eq(c.closed.code, cfg.CLOSE.dropped, "left " + JSON.stringify(bad));
  }
  // no "left": no limit (the owner, and a PC from before it); a second vouch with "left" changes nothing
  c = await budgeted(undefined);
  eq([c.a.left, c.a.sent], [undefined, undefined]);
  await k.relay.webSocketMessage(p, JSON.stringify({ t: "auth", s: c.a.s, left: 0 }));
  eq(c.a.left, undefined);
  const b1 = p.data().length;
  for (let i = 0; i < 50; i++) await k.relay.webSocketMessage(c, Uint8Array.of(i).buffer);
  eq([c.closed, p.data().length - b1], [null, 50]);
  // nor can a second vouch raise a budget mid-page
  c = await budgeted(1);
  await k.relay.webSocketMessage(p, JSON.stringify({ t: "auth", s: c.a.s, left: 100 }));
  eq(c.a.left, 1);
  await send(c, 2);
  eq(c.closed.code, cfg.CLOSE.dropped);
  // the budget lives on the socket: put to sleep and woken, it is still counted
  c = await budgeted(2);
  await k.relay.webSocketMessage(c, Uint8Array.of(1).buffer);
  k.sleep();
  await k.relay.webSocketMessage(c, Uint8Array.of(2).buffer);
  ok(!c.closed);
  await k.relay.webSocketMessage(c, Uint8Array.of(3).buffer);
  eq([c.a.sent, c.closed.code], [2, cfg.CLOSE.dropped]);
  // the PC's own messages to the page aren't counted against it
  c = await budgeted(1);
  for (let i = 0; i < 20; i++) await k.relay.webSocketMessage(p, withS(c.a.s, Uint8Array.of(i)).buffer);
  eq([c.data().length, c.a.sent, c.closed], [20, 0, null]);
  // the PC sets the figure again (slices): M is the whole count the page may reach, raised or lowered
  const setLeft = (c, left) => k.relay.webSocketMessage(p, JSON.stringify({ t: "left", s: c.a.s, left }));
  c = await budgeted(2);
  await send(c, 2);
  await setLeft(c, 4);
  eq([c.a.left, c.a.sent, c.closed], [4, 2, null]);
  await send(c, 2);
  ok(!c.closed);
  await k.relay.webSocketMessage(c, Uint8Array.of(1).buffer);
  eq([c.a.sent, c.closed.code], [4, cfg.CLOSE.dropped]);
  for (const low of [3, 1, 0]) {   // lowered to what it has sent, or below: its next message ends it, nothing passed
    c = await budgeted(10);
    await send(c, 3);
    await setLeft(c, low);
    const bl = p.data().length;
    await k.relay.webSocketMessage(c, Uint8Array.of(1).buffer);
    eq([c.closed.code, p.data().length - bl], [cfg.CLOSE.dropped, 0], "lowered to " + low);
  }
  // a bad figure is ignored: the page keeps the one it has (never no limit)
  for (const bad of [-1, 2.5, "9", null, undefined, [3]]) {
    c = await budgeted(1);
    await setLeft(c, bad);
    eq(c.a.left, 1, "left note " + JSON.stringify(bad));
    await send(c, 2);
    eq(c.closed.code, cfg.CLOSE.dropped, "left note " + JSON.stringify(bad));
  }
  // the same total twice changes nothing
  c = await budgeted(1);
  await setLeft(c, 3); await setLeft(c, 3);
  await send(c, 3); ok(!c.closed);
  await send(c, 1); eq(c.closed.code, cfg.CLOSE.dropped);
  // a page let in with no figure (the owner's) never gets one from a note
  c = await budgeted(undefined);
  await setLeft(c, 1);
  eq([c.a.left, c.a.sent], [undefined, undefined]);
  await send(c, 10); eq(c.closed, null);
  // about a page still waiting: nothing is set (its figure comes with its vouch), and it counts as a note about it
  const w = await k.visitor(SUB(6), "ipW");
  await k.relay.webSocketMessage(p, JSON.stringify({ t: "left", s: w.a.s, left: 7 }));
  eq([w.a.auth, w.a.left, w.a.pp], [false, undefined, 1]);
  // about a session that isn't there: charged and nothing else, as any such note
  const allow0 = p.a.allow, closes0 = p.notes().length;
  await k.relay.webSocketMessage(p, JSON.stringify({ t: "left", s: 4242, left: 9 }));
  eq([p.a.allow, p.notes().length, p.closed], [allow0 - 1, closes0, null]);
  // charged like any note about a let-in page: the block goes down by one
  c = await budgeted(5);
  await k.relay.webSocketMessage(c, Uint8Array.of(1).buffer);
  const allow1 = p.a.allow;
  await setLeft(c, 9);
  eq(p.a.allow, allow1 - 1);
  // kept through sleep
  k.sleep();
  eq([c.a.left, c.a.sent], [9, 1]);
  return "a vouch's left: M messages pass, the next ends the page as dropped (the PC told), nothing passed or spent; bad values are 0; none is no limit; a second vouch changes nothing; the PC's later {t:left} sets the whole count again (raised, lowered, bad is ignored, a repeat changes nothing, never to a page let in without one nor a waiting one, charged); kept through sleep";
}

// ---------------------------------------------------------------------------------------------- the door (door.js)

const req = (method, path, { headers = {}, body = null } = {}) => {
  const text = body === null ? "" : typeof body === "string" ? body : JSON.stringify(body);
  const length = body === null ? {} : { "Content-Length": String(enc.encode(text).length) };
  return { method, url: "https://goundercover.app" + path, headers: new Head({ "CF-Connecting-IP": "203.0.113.5", ...length, ...headers }), text: async () => text };
};
const post = (path, body, origin = cfg.ORIGIN, extra = {}) => req("POST", path, { headers: { "Content-Type": "application/json", ...(origin ? { Origin: origin } : {}), ...extra }, body });
const ws = (path, t, h = {}) => req("GET", path, { headers: { Upgrade: "websocket", "Sec-WebSocket-Protocol": "undercover.v1, ticket." + t, ...h } });

async function doorChecks() {
  const w = world(), kit = await loginKit();
  door.forget();
  door.jwks.load = kit.jwks.load; door.jwks.keys = new Map(); door.jwks.at = 0; door.jwks.tried = 0;
  const relayCalls = [];
  const env = { ...w.env, RELAY_OPEN: "1", ENROL_SIGNING_KEY: await signingKit(), RELAY: { idFromName: n => n, get: id => ({ fetch: async (url, init) => { relayCalls.push({ id, url, headers: new Head(init.headers instanceof Headers ? Object.fromEntries(init.headers) : init.headers) }); return new Response("relayed"); } }) } };
  const key = await auth.signer(env.ENROL_SIGNING_KEY);
  // -> [status, body]; for a WebSocket answered and closed at once: [101, { code, reason }]
  const go = async (r, e = env) => {
    const res = await door.handle(r, e);
    if (!(res instanceof Response)) return [res.status, made.at(-1)[1].closed];
    ok(res.headers.get("Set-Cookie") === null, "the relay set a cookie");   // Remote sets and reads no cookies
    let b = null; try { b = await res.clone().json(); } catch { b = await res.text(); }
    return [res.status, b];
  };
  const no403 = [403, { error: "refused" }], no400 = [400, { error: "bad" }];
  const shell = { Origin: cfg.ORIGIN };
  eq(await go(req("GET", "/relay/health")), [200, "ok"]);
  // the site list: signed with the relay's key as uc-sites (so it passes for nothing else), no Durable Object asked
  {
    const asked0 = w.calls.length, res = await door.handle(req("GET", "/relay/sites"), env), jws = await res.text();
    eq([res.status, res.headers.get("Content-Type"), res.headers.get("Cache-Control"), w.calls.length - asked0], [200, "application/jose", "public, max-age=300", 0]);
    const [h, c, sig] = jws.split(".");
    const head = JSON.parse(new TextDecoder().decode(auth.unb64u(h))), claims = JSON.parse(new TextDecoder().decode(auth.unb64u(c)));
    eq([head, claims.sites, claims.v, Math.abs(claims.iat - Date.now() / 1000) < 5], [{ alg: "EdDSA", kid: key.kid, typ: "uc-sites" }, cfg.SITES, cfg.SITES_V, true]);
    ok(await crypto.subtle.verify({ name: "Ed25519" }, key.pub, auth.unb64u(sig), enc.encode(h + "." + c)), "the site list's signature");
    // what a PC takes (the maintainers' notes, Remote): 1 to 8 https origins, each at most 100 characters, none twice; v a
    // whole number from 1 to 2^31-1; the JWS at most 2048 bytes
    ok(jws.length <= 2048 && cfg.SITES.length >= 1 && cfg.SITES.length <= 8 && new Set(cfg.SITES).size === cfg.SITES.length
      && cfg.SITES.every(o => o.length <= 100 && /^https:\/\/[a-z0-9.-]+(:[0-9]{1,5})?$/.test(o) && new URL(o).origin === o)
      && Number.isInteger(cfg.SITES_V) && cfg.SITES_V >= 1 && cfg.SITES_V <= 2 ** 31 - 1, "the site list's shape");
    // the PC's own vector (a test key, Ed25519 seed 00..1f): the relay's signer makes the same bytes
    const seed = Uint8Array.from({ length: 32 }, (_, i) => i);
    const tk = await auth.signer(JSON.stringify({ kty: "OKP", crv: "Ed25519", kid: "uc-test-vector", x: "A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg", d: auth.b64u(seed) }));
    eq(await auth.sign(tk, "uc-sites", { sites: ["https://goundercover.app", "https://two.example"], v: 7, iat: 1797000000 }),
      "eyJhbGciOiJFZERTQSIsImtpZCI6InVjLXRlc3QtdmVjdG9yIiwidHlwIjoidWMtc2l0ZXMifQ.eyJzaXRlcyI6WyJodHRwczovL2dvdW5kZXJjb3Zlci5hcHAiLCJodHRwczovL3R3by5leGFtcGxlIl0sInYiOjcsImlhdCI6MTc5NzAwMDAwMH0.pZr_nFa2HtFyGFAvp3zUX3BM3u3eRLAXVKJFjG1Xm2jX6lJnGbi_tbMcAle7-AqMWOs-AeexUQ8QCIFSAvHPBQ");
    for (const typ of ["uc-ticket", "uc-pc", "uc-enrol"]) ok(await refused(() => auth.verify(key, typ, jws), auth.AuthError), "the site list passed for " + typ);
    eq((await door.handle(req("POST", "/relay/sites"), env)).status, 400);
    // a relay not opened yet: its health and its list, nothing else, and no Durable Object asked
    door.forget();
    const shut = { ...env, RELAY_OPEN: "0" }, asked1 = w.calls.length;
    eq([(await door.handle(req("GET", "/relay/health"), shut)).status, (await door.handle(req("GET", "/relay/sites"), shut)).status], [200, 200]);
    eq(await go(post("/relay/ticket", { token: "junk", pcid: PC(1) }), shut), [503, { error: "resting" }]);
    eq(await go(post("/relay/ticket", { pcid: PC(1), secret: "6".repeat(32) }, null), shut), [503, { error: "resting" }]);
    eq((await door.handle(req("GET", "/relay/pc/" + PC(1)), shut)).status, 503);
    eq((await door.handle(req("GET", "/relay/sites"), { ...env, RELAY_OPEN: undefined })).status, 200);
    eq((await door.handle(req("POST", "/relay/register"), { ...env, RELAY_OPEN: undefined })).status, 503);
    eq(w.calls.length, asked1);
    door.forget();
  }
  const token = await kit.token({ sub: SUB(1) });
  const secret = "5".repeat(32), hash = await auth.sha256hex(secret);

  // registering a PC needs the owner's login, from the shell
  eq((await go(post("/relay/register", { token, pcid: PC(1), secret_hash: hash })))[0], 200);
  eq(await go(post("/relay/register", { token, pcid: PC(1), secret_hash: hash }, "https://evil.example")), no403);
  eq(await go(post("/relay/register", { token, pcid: PC(1), secret_hash: hash }, null)), no403);
  eq(await go(post("/relay/register", { token: await kit.token({ is_anonymous: true }), pcid: PC(2), secret_hash: hash })), no403);
  eq(await go(post("/relay/register", { token, pcid: PC(1), secret_hash: "x" })), no400);
  eq(await go(post("/relay/register", { token, pcid: "nope", secret_hash: hash })), no400);
  eq(await go(post("/relay/ticket", "x".repeat(cfg.MAX_BODY + 1))), no400);
  eq(await go(post("/relay/ticket", { token, pcid: PC(1) }, cfg.ORIGIN, { "Content-Length": String(cfg.MAX_BODY + 1) })), no400);   // refused before it is read
  eq(await go(post("/relay/ticket", { token, pcid: PC(1) }, cfg.ORIGIN, { "Content-Length": "-1" })), no400);
  { const r = post("/relay/ticket", { token, pcid: PC(1) }); r.headers.m.delete("content-length"); eq((await go(r))[0], 200); }   // no length given: read, within the cap
  {   // a body that comes as a stream, with no length: read no further than the cap
    const r = post("/relay/ticket", "x"), pulled = { n: 0, cancelled: false };
    r.headers.m.delete("content-length");
    r.body = new ReadableStream({ pull(c) { pulled.n++; c.enqueue(new Uint8Array(4096).fill(32)); }, cancel() { pulled.cancelled = true; } });
    eq(await go(r), no400);
    ok(pulled.cancelled && pulled.n <= Math.ceil(cfg.MAX_BODY / 4096) + 2, "read past the cap: " + pulled.n);
    const small = post("/relay/ticket", "x"), bytes = enc.encode(JSON.stringify({ token, pcid: PC(1) }));
    small.headers.m.delete("content-length");
    small.body = new ReadableStream({ start(c) { c.enqueue(bytes.slice(0, 10)); c.enqueue(bytes.slice(10)); c.close(); } });
    eq((await go(small))[0], 200);
  }
  eq(await go(req("POST", "/relay/ticket", { headers: { ...shell, "Content-Type": "text/plain" }, body: { token, pcid: PC(1) } })), no400);
  eq(await go(post("/relay/nowhere", { token, pcid: PC(1) })), [404, { error: "bad" }]);
  eq(w.calls, ["register"]);   // only what was worth asking reached the Ledger
  // a login's own PCs: from the shell only, one Ledger call each, LOOKS_PER_HOUR an hour, then remembered by the door
  {
    const from = i => ({ "CF-Connecting-IP": "198.51.100." + (100 + i) });   // (no one address's burst)
    eq(await go(post("/relay/pcs", { token })), [200, { pcs: [{ pcid: PC(1), on: false, seen: 0, key: null }] }]);
    eq(await go(post("/relay/pcs", { token }, "https://evil.example")), no403);
    eq(await go(post("/relay/pcs", { token }, null)), no403);
    eq(await go(post("/relay/pcs", { token: "junk" })), no403);
    eq(await go(post("/relay/pcs", "x")), no400);
    let n = 1, r;
    while ((r = await go(post("/relay/pcs", { token }, cfg.ORIGIN, from(n))))[0] === 200) n++;
    eq([n, r[0], r[1].error, Number.isFinite(r[1].until)], [cfg.LOOKS_PER_HOUR, 503, "slow", true]);
    eq((await go(post("/relay/pcs", { token: await kit.token({ sub: SUB(2) }) }, cfg.ORIGIN, from(98)))), [200, { pcs: [] }]);   // another account isn't held up
  }

  // the PC's ticket, by its secret (in the body): a wrong secret and an unknown PC are refused the same way
  door.forget();
  eq(await go(post("/relay/ticket", { pcid: PC(1), secret: "6".repeat(32) }, null)), no403);
  eq(await go(post("/relay/ticket", { pcid: PC(9), secret }, null)), no403);
  eq(await go(post("/relay/ticket", { pcid: PC(1), secret })), no400);   // a browser has no business with a PC's secret
  let [status, b] = await go(post("/relay/ticket", { pcid: PC(1), secret }, null));
  eq(status, 200);
  const pcTicket = b.ticket, pass = b.pass;
  let t = await auth.verify(key, "uc-ticket", pcTicket);
  eq([t.role, t.pcid, t.sub, t.h], ["pc", PC(1), SUB(1), hash]);
  const ps = await auth.verify(key, "uc-pc", pass);
  eq([ps.pcid, ps.sub, ps.h, Math.round((ps.exp - Date.now() / 1000) / 86400)], [PC(1), SUB(1), hash, cfg.PASS_DAYS]);
  eq(w.day().anon, 2);
  // ...and by its pass after that: checked at the door, no Durable Object asked
  let asked = w.calls.length;
  [status, b] = await go(post("/relay/ticket", { pcid: PC(1), pass }, null));
  eq(status, 200); eq((await auth.verify(key, "uc-ticket", b.ticket)).h, hash);
  eq(await go(post("/relay/ticket", { pcid: PC(2), pass }, null)), no403);   // another PC's
  eq(await go(post("/relay/ticket", { pcid: PC(1), pass: pcTicket }, null)), no403);   // a ticket is not a pass
  const sig = pass.lastIndexOf(".") + 3;   // one character of the signature, changed
  eq(await go(post("/relay/ticket", { pcid: PC(1), pass: pass.slice(0, sig) + (pass[sig] === "A" ? "B" : "A") + pass.slice(sig + 1) }, null)), no403);
  eq(await go(post("/relay/ticket", { pcid: PC(1), pass })), no400);
  eq(await go(post("/relay/unregister", { pcid: PC(1), pass }, null)), no400);
  // a visitor's ticket: a login in the body; nothing is charged until it connects
  [status, b] = await go(post("/relay/ticket", { token: await kit.token({ sub: SUB(5) }), pcid: PC(1) }));
  eq(status, 200);
  const ticket = b.ticket, claims = await auth.verify(key, "uc-ticket", ticket);
  eq([claims.role, claims.pcid, claims.sub, claims.ip], ["c", PC(1), SUB(5), await auth.sha256hex("203.0.113.5")]);
  ok(claims.exp - Date.now() / 1000 <= cfg.TICKET_SECONDS + 1);
  eq(await go(post("/relay/ticket", { token: "junk", pcid: PC(1) })), no403);
  // an enrolment assertion: for that PC and that device key only; not a ticket
  const cnf = auth.b64u(rand(32));
  [status, b] = await go(post("/relay/assert", { token: await kit.token({ sub: SUB(5), user_metadata: { full_name: "Chen" } }), pcid: PC(1), cnf }));
  eq(status, 200);
  const assertion = b.assertion, as = await auth.verify(key, "uc-enrol", assertion);
  eq([as.sub, as.name, as.aud, as.cnf, as.exp - as.iat], [SUB(5), "Chen", PC(1), cnf, cfg.ASSERT_SECONDS]);
  ok(await refused(() => auth.verify(key, "uc-ticket", assertion), auth.AuthError), "an assertion opened a connection");
  eq((await go(post("/relay/assert", { token, pcid: PC(1), cnf: "short" })))[0], 400);
  eq(w.calls.length, asked, "the Ledger was asked for a ticket, a pass or an assertion");

  // connecting: the ticket must be for this kind of connection, this PC and this address
  door.forget();
  eq((await go(req("GET", "/relay/c/" + PC(1), { headers: shell })))[0], 404);   // not a WebSocket
  eq(await go(ws("/relay/c/" + PC(1), ticket)), no403);   // not from the shell
  eq(await go(ws("/relay/c/" + PC(1), ticket, { Origin: "https://evil.example" })), no403);
  eq(await go(ws("/relay/c/" + PC(2), ticket, shell)), no403);   // another PC
  eq(await go(ws("/relay/pc/" + PC(1), ticket)), no403);   // a visitor's ticket as the PC
  eq(await go(ws("/relay/c/" + PC(1), pcTicket, shell)), no403);   // the PC's ticket as a visitor
  eq(await go(ws("/relay/c/" + PC(1), ticket, { ...shell, "CF-Connecting-IP": "198.51.100.7" })), no403);   // another address
  eq(await go(ws("/relay/c/" + PC(1), assertion, shell)), no403);
  eq(await go(ws("/relay/pc/" + PC(1), pass)), no403);   // a pass is not a ticket
  eq(await go(req("GET", "/relay/c/" + PC(1), { headers: { ...shell, Upgrade: "websocket", "Sec-WebSocket-Protocol": "undercover.v1" } })), no403);   // no ticket
  eq(await go(ws("/relay/c/" + PC(1), ticket.split(".").slice(0, 2).join(".") + ".x", shell)), no403);   // a signature that isn't base64
  eq(await go(ws("/relay/pc/" + PC(1), pcTicket, shell)), no403);   // a browser as the PC
  eq([relayCalls.length, w.calls.length], [0, asked]);   // none of that reached a Durable Object
  // ...a PC that isn't connected: the Ledger says so, for one call charged to the account and nothing to "pre"
  eq(await go(ws("/relay/c/" + PC(1), ticket, shell)), [101, { code: cfg.CLOSE.offline, reason: "never seen" }]);
  eq([relayCalls.length, w.day().pre, w.day().sub[SUB(5)], w.day().wait[SUB(5)]], [0, 0, 1, undefined]);
  // the PC connects, charged to its owner...
  let owned = w.day().own[SUB(1)] || 0;
  eq(await go(ws("/relay/pc/" + PC(1), pcTicket)), [200, "relayed"]);
  let seenBy = relayCalls.at(-1);
  eq([seenBy.headers.get("X-UC-Role"), seenBy.headers.get("X-UC-Sub"), seenBy.headers.get("X-UC-Gen"), w.day().own[SUB(1)] - owned], ["pc", SUB(1), "1", cfg.PC_COST]);
  // ...then the Ledger charges a visitor's connection and the Relay is told who it is
  eq(await go(ws("/relay/c/" + PC(1), ticket, { ...shell, "X-UC-Sub": SUB(1), "X-UC-Role": "pc", "X-UC-Gen": "7", "X-UC-Lane": "own" })), [200, "relayed"]);
  seenBy = relayCalls.at(-1);
  eq([seenBy.headers.get("X-UC-Gen"), seenBy.headers.get("X-UC-Lane")], [null, "pre"]);   // a visitor's own X-UC-* headers never reach the Relay: a stranger
  eq([seenBy.id, seenBy.headers.get("X-UC-Role"), seenBy.headers.get("X-UC-Sub"), seenBy.headers.get("X-UC-Pcid"), seenBy.headers.get("X-UC-IP")], [PC(1), "c", SUB(5), PC(1), claims.ip]);
  eq(seenBy.headers.get("Sec-WebSocket-Protocol"), "undercover.v1");   // the ticket goes no further
  eq([w.calls.at(-1), w.day().pre, w.day().sub[SUB(5)], w.day().wait[SUB(5)]], ["connect", cfg.CLIENT_COST, 1 + cfg.CLIENT_COST, 1]);
  eq(await go(ws("/relay/c/" + PC(1), ticket, shell)), [200, "relayed"]);   // the same ticket again: charged again
  eq([w.day().pre, w.day().sub[SUB(5)]], [2 * cfg.CLIENT_COST, 1 + 2 * cfg.CLIENT_COST]);
  eq((await go(req("PUT", "/relay/ticket")))[0], 405);
  // a registered PC takes no other secret, from its own owner's login either; its own (its Link's) is fine
  door.forget();
  const secret2 = "7".repeat(32), hash2 = await auth.sha256hex(secret2);
  eq(await go(post("/relay/register", { token, pcid: PC(1), secret_hash: hash2 })), [409, { error: "taken" }]);
  eq((await go(post("/relay/ticket", { pcid: PC(1), pass }, null)))[0], 200);   // (the PC is as it was)
  eq((await go(post("/relay/register", { token, pcid: PC(1), secret_hash: hash })))[0], 200);
  // unlinked by the PC and linked again with a new secret: the old pass still gets a ticket, and the ticket gets nowhere
  eq((await go(post("/relay/unregister", { pcid: PC(1), secret }, null)))[0], 200);
  eq((await go(post("/relay/register", { token, pcid: PC(1), secret_hash: hash2 })))[0], 200);
  [status, b] = await go(post("/relay/ticket", { pcid: PC(1), pass }, null));
  eq(status, 200);
  const calls = relayCalls.length;
  eq(await go(ws("/relay/pc/" + PC(1), b.ticket)), [101, { code: cfg.CLOSE.unknown, reason: "this PC isn't registered" }]);
  eq(relayCalls.length, calls);
  // unlinking: the owner's login with the secret's hash (a login alone: only for a PC long gone), or the PC's own secret
  eq(await go(post("/relay/unregister", { token: await kit.token({ sub: SUB(5) }), pcid: PC(1), secret_hash: hash2 })), no403);
  eq(await go(post("/relay/unregister", { token, pcid: PC(1) })), no403);   // the owner's login alone
  eq(await go(post("/relay/unregister", { token, pcid: PC(1), secret_hash: hash })), no403);   // the old secret's hash
  eq(await go(post("/relay/unregister", { token, pcid: PC(1), secret_hash: "x" })), no400);
  eq(await go(post("/relay/unregister", { pcid: PC(1), secret }, null)), no403);   // the old secret
  eq(relayCalls.length, calls);   // a refused unlinking tells nobody
  eq((await go(post("/relay/unregister", { pcid: PC(1), secret: secret2 }, null)))[0], 200);
  eq([relayCalls.length, relayCalls.at(-1).id, relayCalls.at(-1).headers.get("X-UC-Role")], [calls + 1, PC(1), "kick"]);   // its Relay closes its connection
  eq((await go(post("/relay/register", { token, pcid: PC(1), secret_hash: hash })))[0], 200);
  eq((await go(post("/relay/unregister", { token, pcid: PC(1), secret_hash: hash })))[0], 200);   // and by the owner's login with its hash, the same
  eq([relayCalls.length, relayCalls.at(-1).headers.get("X-UC-Role")], [calls + 2, "kick"]);
  eq(await go(post("/relay/ticket", { pcid: PC(1), secret: secret2 }, null)), no403);
  eq((await go(post("/relay/register", { token, pcid: PC(1), secret_hash: hash })))[0], 200);   // linked again...
  eq(await go(ws("/relay/pc/" + PC(1), (await go(post("/relay/ticket", { pcid: PC(1), secret }, null)))[1].ticket)), [200, "relayed"]);   // ...and connected

  // addresses: an IPv6 address counts as its /64, for the limits and for the ticket
  eq([door.addr("203.0.113.5"), door.addr("2001:db8:1:2:3:4:5:6"), door.addr("2001:DB8::1"), door.addr("2001:0db8:0:0:ffff::1"), door.addr("::1")],
    ["203.0.113.5", "2001:db8:1:2::/64", "2001:db8:0:0::/64", "2001:db8:0:0::/64", "0:0:0:0::/64"]);
  eq([door.wide(door.addr("203.0.113.5")), door.wide(door.addr("2001:db8:1:2:3:4:5:6")), door.wide(door.addr("::1"))], ["203.0.113.5", "2001:db8:1::/48", "0:0:0::/48"]);
  door.forget();
  [status, b] = await go(post("/relay/ticket", { token: await kit.token({ sub: SUB(6) }), pcid: PC(1) }, cfg.ORIGIN, { "CF-Connecting-IP": "2001:db8:1:2::aa" }));
  eq(await go(ws("/relay/c/" + PC(1), b.ticket, { ...shell, "CF-Connecting-IP": "2001:db8:1:3::aa" })), no403);
  eq(await go(ws("/relay/c/" + PC(1), b.ticket, { ...shell, "CF-Connecting-IP": "2001:db8:1:2:ffff::bb" })), [200, "relayed"]);

  // one address can't hammer the door: past IP_BURST in the window it's turned away before anything is checked
  door.forget();
  asked = w.calls.length;
  let turned = 0;
  for (let i = 0; i < cfg.IP_BURST + 10; i++) if ((await go(post("/relay/ticket", { token: "junk", pcid: PC(1) }, cfg.ORIGIN, { "CF-Connecting-IP": i % 2 ? "2001:db8:9:9::1" : "2001:db8:9:9:8::2" })))[0] === 429) turned++;
  eq([turned, w.calls.length], [10, asked]);
  eq((await go(req("GET", "/relay/health")))[0], 200);
  {   // Cloudflare's own limit, when bound: keyed by the address the door goes by; a no is a 429 before anything else
    door.forget();
    const keys = [], limited = { ...env, CONNECT_LIMIT: { limit: async ({ key }) => { keys.push(key); return { success: keys.length < 2 }; } } };
    const at = w.calls.length;
    eq((await go(post("/relay/ticket", { token: "junk", pcid: PC(1) }, cfg.ORIGIN, { "CF-Connecting-IP": "2001:db8:5:6::1" }), limited))[0], 403);
    eq(await go(post("/relay/ticket", { token: "junk", pcid: PC(1) }, cfg.ORIGIN, { "CF-Connecting-IP": "2001:db8:5:6::2" }), limited), [429, { error: "slow down" }]);
    eq([keys, w.calls.length], [["2001:db8:5:6::/64", "2001:db8:5:6::/64"], at]);
    door.forget();
  }
  const table = new Map();
  ok(!door.tooFast("a", 0, table) && !door.tooFast("b", 0, table) && !door.tooFast("a", cfg.IP_WINDOW_MS + 1, table));

  // used up: the Ledger says so once; the door remembers until 00:00 UTC and stops asking
  const realNow = Date.now;
  Date.now = () => w.clock.now;
  try {
    const login = (n, at = w.clock.now) => kit.token({ sub: SUB(n), exp: Math.floor(at / 1000) + 600 });
    const visit = async n => (await go(post("/relay/ticket", { token: await login(n), pcid: PC(1) })));
    const resting = [503, { error: "resting", until: DEC21 }], closedResting = [101, { code: cfg.CLOSE.resting, reason: "the relay is resting until 00:00 UTC" }];
    // the day
    door.forget(); w.setDay({ total: cfg.DAY });
    [status, b] = await visit(5);
    eq(status, 200);   // the door doesn't know yet
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), closedResting);
    asked = w.calls.length;
    eq(await visit(5), resting);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), closedResting);
    eq(await go(post("/relay/ticket", { pcid: PC(1), secret }, null)), resting);
    eq(await go(post("/relay/ticket", { pcid: PC(1), pass }, null)), resting);
    eq(await go(post("/relay/register", { token: await login(1), pcid: PC(1), secret_hash: hash })), resting);
    eq(w.calls.length, asked, "the Ledger was asked again while resting");
    w.clock.now = DEC21 + 1000;   // the next day: open again
    eq((await go(post("/relay/ticket", { token: await login(5), pcid: PC(1) })))[0], 200);
    w.clock.now = DEC20;
    // an account's lists of its own PCs: that account only, until the hour ends
    door.forget(); w.setDay({ looks: { [SUB(5)]: [Math.floor(DEC20 / 3600e3), cfg.LOOKS_PER_HOUR] } });
    const slow = [503, { error: "slow", until: hourEnds(DEC20) }];
    eq(await go(post("/relay/pcs", { token: await login(5) })), slow);
    asked = w.calls.length;
    eq(await go(post("/relay/pcs", { token: await login(5) })), slow);
    eq(w.calls.length, asked, "the Ledger was asked again for an account's PCs");
    eq((await go(post("/relay/pcs", { token: await login(6) })))[0], 200);
    // an account's share as a visitor: that account only
    door.forget(); w.setDay({ sub: { [SUB(5)]: cfg.PER_SUB } });
    [status, b] = await visit(5);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [101, { code: cfg.CLOSE.subShare, reason: "this account has used its share of today" }]);
    asked = w.calls.length;
    eq(await visit(5), [503, { error: "sub", until: DEC21 }]);
    eq((await visit(6))[0], 200); eq(w.calls.length, asked);
    // ...but never at a PC of its own: the owner's share spent (and remembered from another refusal) leaves their
    // tickets and connections there alone
    door.forget(); w.setDay({ sub: { [SUB(1)]: cfg.PER_SUB } });
    eq(await go(post("/relay/register", { token: await login(1), pcid: PC(9), secret_hash: hash })), [503, { error: "sub", until: DEC21 }]);
    [status, b] = await visit(1);
    eq(status, 200);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [200, "relayed"]);
    // connections to made-up PCs from one address (an IPv6 site: its /48): a few an hour, then it waits (the door
    // remembers it), others don't
    {
      door.forget(); w.setDay();
      const made = i => PC(0xabc000 + i), site = i => ({ "CF-Connecting-IP": `2001:db8:5:${(i + 1).toString(16)}::9` });
      const tryAt = async (i, from = site(i)) => {
        const [st, t] = await go(post("/relay/ticket", { token: await login(1), pcid: made(i) }, cfg.ORIGIN, from));
        eq(st, 200);
        return go(ws("/relay/c/" + made(i), t.ticket, { ...shell, ...from }));
      };
      for (let i = 0; i < cfg.EARLY_PER_IP_HOUR; i++) eq(await tryAt(i), [101, { code: cfg.CLOSE.unknown, reason: "this PC isn't registered" }]);
      const waits = [101, { code: cfg.CLOSE.waits, reason: "too many tries today that no PC let in: back at 00:00 UTC" }];
      eq(await tryAt(cfg.EARLY_PER_IP_HOUR), waits);
      asked = w.calls.length;
      eq(await tryAt(cfg.EARLY_PER_IP_HOUR + 1), waits);
      eq(w.calls.length, asked);
      eq(await tryAt(0, { "CF-Connecting-IP": "2001:db8:6::9" }), [101, { code: cfg.CLOSE.unknown, reason: "this PC isn't registered" }]);
      eq(w.day().anon, 0);
    }
    // connections nobody vouched for: visitors wait for tomorrow, a PC's pass still works
    door.forget(); w.setDay({ prepc: { [PC(1)]: cfg.PRE_PC_DAY } });
    [status, b] = await visit(6);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [101, { code: cfg.CLOSE.waits, reason: "too many tries today that no PC let in: back at 00:00 UTC" }]);
    eq(await visit(6), [503, { error: "wait", until: DEC21 }]);
    // ...remembered per visitor and PC: the PC's own owner is never told "pre", so another account's refusal can't
    // keep the owner from their own PC
    eq(w.ledgerState.storage.m.get("pc:" + PC(1)).sub, SUB(1));
    [status, b] = await visit(1);
    eq(status, 200);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [200, "relayed"]);
    eq(relayCalls.at(-1).headers.get("X-UC-Lane"), "own");
    eq((await go(post("/relay/ticket", { pcid: PC(1), pass }, null)))[0], 200);
    // wrong secrets: at the ceiling the door stops asking about secrets, right or wrong; a pass still works
    door.forget(); w.setDay({ anon: cfg.ANON_DAY - 1 });
    eq(await go(post("/relay/ticket", { pcid: PC(1), secret: "6".repeat(32) }, null)), resting);
    asked = w.calls.length;
    eq(await go(post("/relay/ticket", { pcid: PC(1), secret }, null)), resting);
    eq(await go(post("/relay/unregister", { pcid: PC(1), secret }, null)), resting);
    eq(w.calls.length, asked);
    eq((await go(post("/relay/ticket", { pcid: PC(1), pass }, null)))[0], 200);
    eq((await visit(6))[0], 200);
    // an account with too many connections no PC let in: that account waits until 00:00 UTC, others don't
    door.forget(); w.setDay({ wait: { [SUB(6)]: cfg.WAIT_PER_SUB } });
    [status, b] = await visit(6);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [101, { code: cfg.CLOSE.waits, reason: "too many tries today that no PC let in: back at 00:00 UTC" }]);
    asked = w.calls.length;
    eq(await visit(6), [503, { error: "wait", until: DEC21 }]);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [101, { code: cfg.CLOSE.waits, reason: "too many tries today that no PC let in: back at 00:00 UTC" }]);
    eq(w.calls.length, asked);
    eq((await visit(7))[0], 200);
    // the owner's own connections no PC let in, from one address: that address waits at that PC until 00:00 UTC, and
    // the door says so there without asking again; the owner from another address gets in, and the Relay hears where from
    {
      door.forget();
      const here = (await auth.sha256hex(door.wide(door.addr("203.0.113.5")))).slice(0, 16), there = { "CF-Connecting-IP": "198.51.100.30" };
      w.setDay({ ownwait: { [SUB(1) + "@" + here]: cfg.OWN_WAIT_PER_SUB } });
      [status, b] = await visit(1);
      eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [101, { code: cfg.CLOSE.waits, reason: "too many tries today that no PC let in: back at 00:00 UTC" }]);
      asked = w.calls.length;
      eq(await visit(1), [503, { error: "wait", until: DEC21 }]);
      eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [101, { code: cfg.CLOSE.waits, reason: "too many tries today that no PC let in: back at 00:00 UTC" }]);
      eq(w.calls.length, asked);
      [status, b] = await go(post("/relay/ticket", { token: await login(1), pcid: PC(1) }, cfg.ORIGIN, there));
      eq(status, 200);
      eq(await go(ws("/relay/c/" + PC(1), b.ticket, { ...shell, ...there, "X-UC-Net": "f".repeat(16) })), [200, "relayed"]);
      eq([relayCalls.at(-1).headers.get("X-UC-Lane"), relayCalls.at(-1).headers.get("X-UC-Net")], ["own", (await auth.sha256hex("198.51.100.30")).slice(0, 16)]);
      eq(w.day().ownwait[SUB(1) + "@" + (await auth.sha256hex("198.51.100.30")).slice(0, 16)], 1);
      eq((await visit(6))[0], 200);   // (nobody else is held)
    }
    // wrong secrets from one address: a few an hour, then the door holds that address (and only it) until the hour ends
    door.forget(); w.setDay();
    const from = ip => ({ "CF-Connecting-IP": ip });
    for (let i = 0; i < cfg.WRONG_PER_IP_HOUR; i++) eq(await go(post("/relay/ticket", { pcid: PC(1), secret: "6".repeat(32) }, null, from("198.51.100.20"))), no403);
    eq(await go(post("/relay/ticket", { pcid: PC(1), secret: "6".repeat(32) }, null, from("198.51.100.20"))), [503, { error: "slow", until: DEC20 + 3600e3 }]);
    asked = w.calls.length;
    eq(await go(post("/relay/ticket", { pcid: PC(1), secret }, null, from("198.51.100.20"))), [503, { error: "slow", until: DEC20 + 3600e3 }]);
    eq(await go(post("/relay/unregister", { pcid: PC(1), secret }, null, from("198.51.100.20"))), [503, { error: "slow", until: DEC20 + 3600e3 }]);
    eq(w.calls.length, asked);
    eq((await go(post("/relay/ticket", { pcid: PC(1), secret }, null, from("198.51.100.21"))))[0], 200);
    eq((await go(post("/relay/ticket", { pcid: PC(1), pass }, null, from("198.51.100.20"))))[0], 200);   // a pass isn't held
    // an IPv6 site counts as its /48 here: wrong secrets spread over its /64s share one allowance, and another site isn't held
    door.forget(); w.setDay();
    for (let i = 0; i < cfg.WRONG_PER_IP_HOUR; i++) eq(await go(post("/relay/ticket", { pcid: PC(1), secret: "6".repeat(32) }, null, from(`2001:db8:7:${i + 1}::9`))), no403);
    eq(await go(post("/relay/ticket", { pcid: PC(1), secret: "6".repeat(32) }, null, from("2001:db8:7:ff::9"))), [503, { error: "slow", until: DEC20 + 3600e3 }]);
    door.forget();   // (another isolate: the Ledger holds it too)
    eq(await go(post("/relay/ticket", { pcid: PC(1), secret: "6".repeat(32) }, null, from("2001:db8:7:fe::9"))), [503, { error: "slow", until: DEC20 + 3600e3 }]);
    eq((await go(post("/relay/ticket", { pcid: PC(1), secret }, null, from("2001:db8:8:1::9"))))[0], 200);
    {   // ...while the ticket it gets is still bound to its /64
      const [st6, b6] = await go(post("/relay/ticket", { pcid: PC(1), secret }, null, from("2001:db8:8:1::9")));
      eq(st6, 200);
      eq(await go(ws("/relay/pc/" + PC(1), b6.ticket, from("2001:db8:8:2::9"))), no403);
      eq(await go(ws("/relay/pc/" + PC(1), b6.ticket, from("2001:db8:8:1::77"))), [200, "relayed"]);
    }
    // an account's PCs' share: its pass gets no more tickets today
    door.forget(); w.setDay({ own: { [SUB(1)]: cfg.PER_PC } });
    [status, b] = await go(post("/relay/ticket", { pcid: PC(1), pass }, null));
    eq(await go(ws("/relay/pc/" + PC(1), b.ticket)), [101, { code: cfg.CLOSE.pcShare, reason: "this PC has used its share of today" }]);
    eq(await go(post("/relay/ticket", { pcid: PC(1), pass }, null)), [503, { error: "pc", until: DEC21 }]);
    // no answer from the Ledger (the account's own limit, say) is a no, and nothing is remembered
    door.forget(); w.setDay();
    const dead = { ...env, LEDGER: { idFromName: n => n, get: () => ({ fetch: async () => { throw new Error("over the limit"); } }) } };
    [status, b] = await visit(6);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell), dead), [101, { code: cfg.CLOSE.resting, reason: "the relay is resting until 00:00 UTC" }]);
    eq(await go(ws("/relay/c/" + PC(1), b.ticket, shell)), [200, "relayed"]);
  } finally { Date.now = realNow; door.forget(); }
  return "tickets, passes, assertions, the connect checks, addresses, and what's remembered when something is used up";
}

// An owner's login can spend the account's share as a visitor from anywhere (made-up pcids, registering): that never
// keeps the owner from their own PC, nor ends their sessions there; made-up pcids are counted per address too.
async function ownerShareChecks() {
  const w = world();
  await w.ask({ op: "register", sub: SUB(1), pcid: PC(1), hash: HASH(1) });
  await w.ask({ op: "register", sub: SUB(3), pcid: PC(3), hash: HASH(3) });
  for (const n of [1, 3]) await w.ask({ op: "connect", role: "pc", pcid: PC(n), sub: SUB(n), hash: HASH(n) });
  const here = "c".repeat(64), visit = (sub, pcid = PC(1), ip = here) => w.ask({ op: "connect", role: "c", sub, pcid, ip });
  // made-up pcids: unknown, a few an hour from one address (as tries at a PC waiting to be linked), never the ceiling's
  for (let i = 0; i < cfg.EARLY_PER_IP_HOUR; i++) eq((await visit(SUB(1), PC(1000 + i))).why, "unknown", "made-up " + i);
  eq(await visit(SUB(1), PC(999)), { ok: false, why: "slow", until: hourEnds(w.clock.now) });
  eq((await visit(SUB(1), PC(999), "d".repeat(64))).why, "unknown");   // another address
  eq([w.day().anon, w.day().sub[SUB(1)]], [0, cfg.EARLY_PER_IP_HOUR + 3]);   // (charged to the account, with its register)
  eq(await visit(SUB(1)), { ok: true, lane: "own" });   // its own PC, from that address too
  // the account's share spent: the owner still gets in at their own PC, from anywhere; elsewhere it waits
  w.setDay({ ...w.day(), sub: { [SUB(1)]: cfg.PER_SUB, [SUB(2)]: cfg.PER_SUB } });
  eq([await visit(SUB(1)), await visit(SUB(1), PC(1), "e".repeat(64))], [{ ok: true, lane: "own" }, { ok: true, lane: "own" }]);
  eq([(await visit(SUB(1), PC(3))).why, (await visit(SUB(2))).why], ["sub", "sub"]);
  eq((await w.ask({ op: "register", sub: SUB(1), pcid: PC(2), hash: HASH(2) })).why, "sub");   // (what else its login does waits...)
  const own = w.day().own[SUB(1)];
  eq([(await w.ask({ op: "pcs", sub: SUB(1) })).pcs.length, w.day().own[SUB(1)] - own], [1, 1]);   // (...but its PCs' list: the PCs' share's)
  w.setDay({ ...w.day(), own: { ...w.day().own, [SUB(1)]: cfg.PER_PC } });
  eq((await w.ask({ op: "pcs", sub: SUB(1) })).why, "pc");
  w.setDay({ ...w.day(), own: { ...w.day().own, [SUB(1)]: own + 1 } });
  // ...and its sessions there aren't ended: a grant blocks other accounts only
  eq((await w.ask({ op: "grant", pcid: PC(1), owner: SUB(1), subs: { [SUB(1)]: 5, [SUB(2)]: 5 } })).blocked, [SUB(2)]);
  eq([w.day().sub[SUB(1)], w.day().sub[SUB(2)]], [cfg.PER_SUB + 4, cfg.PER_SUB + 6]);   // (its own messages at its PC: the PCs' share's, not its own)
  eq((await w.ask({ op: "grant", pcid: PC(3), owner: SUB(3), subs: { [SUB(1)]: 5 } })).blocked, [SUB(1)]);   // (as a visitor elsewhere it is)
  return "the owner at their own PC: not refused for the account's share, nor ended by a grant; made-up pcids per address";
}

// ---------------------------------------------------------------------------------------------- run

const CHECKS = [
  ["Noise IK (web/noise.js): the published cacophony vector", noiseCacophony],
  ["Noise IK: the cross-vectors, as the browser and as the PC, match the Python end", noiseCross],
  ["Noise IK: what's refused; sessions end on a changed, replayed, reordered or cut message", noiseRefusals],
  ["the relay's framing (web/wire.js)", wireChecks],
  ["logins (worker/auth.js): a Discord login from the pinned project, and nothing else", loginChecks],
  ["the relay's own notes: tickets and enrolment assertions", noteChecks],
  ["the Ledger: the day's budget, the shares, registered PCs", ledgerChecks],
  ["the Ledger: no one account closes the relay to others; tries at a PC's secret, per address", fairnessChecks],
  ["the Relay: waiting sessions, counted messages, sleep, endings", relayChecks],
  ["the Relay and the Ledger: the owner, the PC's people and strangers wait apart", laneChecks],
  ["the Relay: a guest page's budget from its vouch", budgetChecks],
  ["the Relay: a new browser asks to be added within a waiting page's allowance (web/session.js)", askBudget],
  ["a login's own PCs (the Ledger's pcs), the PC's key note, an owner's unvouched connections", pcsChecks],
  ["the Ledger: an owner's spent share as a visitor never keeps them from their own PC; made-up PCs per address", ownerShareChecks],
  ["the door (worker/door.js): what gets a ticket, what may connect", doorChecks],
  ...SHELL_CHECKS,
];

export async function run(load) {
  const out = [];
  for (const [name, fn] of CHECKS) {
    const t0 = Date.now();
    try { out.push({ name, ok: true, note: await fn(load), ms: Date.now() - t0 }); }
    catch (e) { out.push({ name, ok: false, note: String(e && e.stack || e).split("\n").slice(0, 3).join(" | "), ms: Date.now() - t0 }); }
  }
  return out;
}
