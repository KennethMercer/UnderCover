// UnderCover Remote's relay (goundercover.app/relay/*) passes sealed bytes between a PC and the browsers
// allowed to reach it; it can't read them. This file is the door (worker.js hands every request to handle()):
//
// No cookies: the relay never sets one and never reads the Cookie header (the tests check both).
//
//   GET  /relay/health                     "ok"
//   GET  /relay/sites                      the sites that may use this relay, signed (a compact JWS, typ uc-sites)
//
// Until the host opens it (the variable RELAY_OPEN = "1" in wrangler.jsonc), only those two answer; everything else is
// 503 {"error":"resting"}. A first deploy can so make its key and publish its list before anyone can connect.
//   POST /relay/ticket   {token, pcid}     a visitor's login (a Supabase token, in the body) -> {ticket}
//   POST /relay/ticket   {pcid, secret}    a PC's own secret (in the body) -> {ticket, pass}
//   POST /relay/ticket   {pcid, pass}      a PC's pass (in the body) -> {ticket}
//   POST /relay/register {token, pcid, secret_hash}   the owner's login registers their PC
//   POST /relay/unregister {token, pcid, secret_hash} | {pcid, secret}   (a login alone: only a PC long gone, the Ledger's unregister)
//   POST /relay/assert   {token, pcid, cnf}   an enrolment assertion: this login, for that PC and that device key only
//   POST /relay/pcs      {token}           this login's own PCs -> {pcs: [{pcid, on, seen, key}]} (the Ledger's pcs), for a
//                                          browser of theirs that isn't added yet; LOOKS_PER_HOUR an hour
//   GET  /relay/c/<pcid>   WebSocket, Sec-WebSocket-Protocol: undercover.v1, ticket.<ticket>   (a visitor)
//   GET  /relay/pc/<pcid>  WebSocket, the same                                                 (the PC)
//
// Logins, secrets and passes arrive only in POST bodies, which no request log records. A ticket lasts a minute and
// opens one kind of connection to one PC from one address; every connection it opens is charged by the Ledger, so
// using one twice buys nothing. Nothing here prints a body, a token, a secret, a pass or a ticket.
//
// What reaches a Durable Object: a connection with a ticket this door signed (so: a checked login, or a PC's pass),
// a logged-in register or unregister, and a PC showing its secret, which has a small allowance per address and a
// daily ceiling of its own. A refused login, a bad ticket or a bad pass costs none. When the Ledger says something is
// used up for a while (the day, or an address's hour), the door remembers until then and stops asking.

import { SITES, SITES_V, JWKS_URL, TICKET_SECONDS, ASSERT_SECONDS, PASS_DAYS, MAX_BODY, IP_BURST, IP_WINDOW_MS, CLOSE } from "./config.js";
import { Jwks, verifyLogin, signer, sign, verify, sha256hex, AuthError } from "./auth.js";
import { turnedAway } from "./relay.js";

const PCID = /^[0-9a-f]{32}$/, HEX64 = /^[0-9a-f]{64}$/, SECRET = /^[0-9a-f]{32,64}$/, CNF = /^[A-Za-z0-9_-]{43}$/, SUB = /^[0-9a-f-]{36}$/;
const BAD = { error: "bad" }, REFUSED = { error: "refused" };

export const jwks = new Jwks(async () => (await fetch(JWKS_URL, { headers: { Accept: "application/json" } })).json());
const seen = new Map();          // address -> [window start, count], in this isolate
// What the Ledger said is used up -> until when: "resting", "anon", "sub:<sub>" (for what a login does but connect),
// "pc:<sub>", "looks:<sub>", "ip:<address hash>" (tries at a PC's secret), "ipc:<address hash>" (connections to
// made-up PCs), per visitor and PC "pre:<sub>:<pcid>", "wait:<sub>:<pcid>" and "sub:<sub>:<pcid>" (the Ledger never
// says those to a PC's own owner, so a refusal elsewhere never keeps an owner from their own PC), and
// "own:<sub>:<pcid>:<wide address hash>", an owner's own unvouched connections from one address (that address only).
const shut = new Map();
let key = null;

export function reply(status, body) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" } });
}

// The address the limits go by: an IPv6 address counts as its /64 (one line, however many addresses it hands out).
export function addr(ip) {
  if (!ip.includes(":")) return ip;
  const [head, tail = ""] = ip.toLowerCase().split("::");
  const h = head ? head.split(":") : [], t = tail ? tail.split(":") : [];
  const all = ip.includes("::") ? [...h, ...Array(Math.max(0, 8 - h.length - t.length)).fill("0"), ...t] : h;
  return all.slice(0, 4).map(x => x.replace(/^0+(?=.)/, "")).join(":") + "::/64";
}
// Tries at a PC's secret go by a wider net: an IPv6 /64 counts as its /48 (what one site is routed), so a block of
// addresses can't spread its tries across many /64s. Tickets stay bound to the /64.
export function wide(a) { return a.endsWith("::/64") ? a.split(":").slice(0, 3).join(":") + "::/48" : a; }

// Requests from one address, before anything is checked.
export function tooFast(ip, now, table = seen) {
  if (table.size > 5000) for (const [k, v] of table) if (now - v[0] > IP_WINDOW_MS) table.delete(k);
  const e = table.get(ip);
  if (!e || now - e[0] > IP_WINDOW_MS) { table.set(ip, [now, 1]); return false; }
  e[1]++;
  return e[1] > IP_BURST;
}

async function body(request) {
  const type = request.headers.get("Content-Type") || "";
  if (!type.startsWith("application/json")) return null;
  const length = request.headers.get("Content-Length");   // when given, checked before anything is read
  if (length !== null && (!/^\d{1,9}$/.test(length) || Number(length) > MAX_BODY)) return null;
  let text;
  if (request.body && typeof request.body.getReader === "function") {   // read no more than MAX_BODY, with or without a length
    const reader = request.body.getReader(), parts = [];
    let n = 0;
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      n += value.byteLength;
      if (n > MAX_BODY) { try { await reader.cancel(); } catch { /* gone */ } return null; }
      parts.push(value);
    }
    const all = new Uint8Array(n);
    let at = 0;
    for (const p of parts) { all.set(p, at); at += p.byteLength; }
    text = new TextDecoder().decode(all);
  } else text = await request.text();
  if (text.length > MAX_BODY) return null;
  try { const b = JSON.parse(text); return b && typeof b === "object" && !Array.isArray(b) ? b : null; } catch { return null; }
}

// Is any of these used up for today? -> { why, until } or null.
function closed(now, ...names) {
  for (const name of names) {
    const until = shut.get(name);
    if (until > now) return { why: name.split(":")[0], until };
    if (until) shut.delete(name);
  }
  return null;
}

// Ask the Ledger (one Durable Object request). A refusal that lasts a while is remembered until it ends (an
// account's or a PC's under "who", an address's under "ip"); no answer is a no.
async function ledger(env, ask, who = "", ip = "") {
  let got = null;
  try {
    const stub = env.LEDGER.get(env.LEDGER.idFromName("ledger"));
    got = await (await stub.fetch("https://ledger/", { method: "POST", body: JSON.stringify(ask) })).json();
  } catch { /* over the account's limit, or gone */ }
  if (!got) return { ok: false, why: "resting" };
  if (!got.ok && got.until) {
    const pair = ask.sub + ":" + ask.pcid;
    const at = ask.op === "connect";   // (a connection's: per visitor and PC, and per address for made-up PCs)
    const name = { resting: "resting", pre: "pre:" + pair, anon: "anon", sub: "sub:" + (at ? pair : who), pc: "pc:" + who, wait: "wait:" + pair, own: ask.ip && "own:" + pair + ":" + ask.ip, looks: "looks:" + who, slow: ip && (at ? "ipc:" : "ip:") + ip }[got.why];
    if (name) { if (shut.size > 5000) shut.clear(); shut.set(name, got.until); }
  }
  return got;
}

function refusal(no) {
  if (["resting", "anon"].includes(no.why)) return reply(503, { error: "resting", until: no.until });
  // (pre: this PC's strangers have had their day, which the page says as an account's unvouched tries do)
  if (["sub", "pc", "wait", "pre", "ip", "slow", "looks", "own"].includes(no.why)) return reply(503, { error: { ip: "slow", pre: "wait", looks: "slow", own: "wait" }[no.why] || no.why, until: no.until });
  if (no.why === "unknown") return reply(403, REFUSED);
  if (no.why === "taken" || no.why === "many") return reply(409, { error: no.why });
  return reply(400, BAD);
}

const closeCode = why => ({ resting: CLOSE.resting, pre: CLOSE.waits, own: CLOSE.waits, slow: CLOSE.waits, ipc: CLOSE.waits, anon: CLOSE.resting, sub: CLOSE.subShare, pc: CLOSE.pcShare, wait: CLOSE.waits, unknown: CLOSE.unknown, offline: CLOSE.offline })[why] || 1011;

export async function handle(request, env) {
  const url = new URL(request.url), now = Date.now();
  const path = url.pathname;
  if (path === "/relay/health") return new Response("ok", { headers: { "Content-Type": "text/plain", "Cache-Control": "no-store" } });
  const ip = addr(request.headers.get("CF-Connecting-IP") || "");
  if (tooFast(ip, now) || (env.CONNECT_LIMIT && !(await env.CONNECT_LIMIT.limit({ key: ip })).success)) return reply(429, { error: "slow down" });
  try {
    if (path === "/relay/sites" && request.method === "GET") return await sites(env, now);
    if (env.RELAY_OPEN !== "1") return reply(503, { error: "resting" });
    if (request.method === "POST") return await post(request, env, path, ip, now);
    if (request.method === "GET") return await connect(request, env, path, ip, now);
  } catch (e) {
    if (e instanceof AuthError) return reply(403, REFUSED);
    throw e;
  }
  return reply(405, BAD);
}

// For the tests: forget what this isolate remembers (the per-address counts, what's used up, the key).
export function forget() { seen.clear(); shut.clear(); key = null; listed = null; }

// The site list, signed with the relay's key (typ uc-sites, so it can pass for nothing else). No Durable Object is
// asked. A PC asks at most every few hours; one signature is kept a minute per isolate.
let listed = null;   // [when, jws]
async function sites(env, now) {
  if (!listed || now - listed[0] > 60e3) {
    key = key || await signer(env.ENROL_SIGNING_KEY);
    listed = [now, await sign(key, "uc-sites", { sites: SITES, v: SITES_V, iat: Math.floor(now / 1000) })];
  }
  return new Response(listed[1], { headers: { "Content-Type": "application/jose", "Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff" } });
}

async function post(request, env, path, ip, now) {
  const origin = request.headers.get("Origin");
  if (origin !== null && !SITES.includes(origin)) return reply(403, REFUSED);   // a browser, but not the shell
  const b = await body(request);
  if (path === "/relay/pcs") return await pcs(env, b, origin, now);
  if (!b || !PCID.test(b.pcid || "")) return reply(400, BAD);
  key = key || await signer(env.ENROL_SIGNING_KEY);
  const exp = Math.floor(now / 1000) + TICKET_SECONDS, at = await sha256hex(ip);
  const pcTicket = (sub, h) => sign(key, "uc-ticket", { role: "pc", pcid: b.pcid, sub, h, ip: at, exp });

  if (typeof b.pass === "string") {   // a PC with its pass: checked here, no Durable Object asked
    if (origin !== null || path !== "/relay/ticket") return reply(400, BAD);
    const p = await verify(key, "uc-pc", b.pass, now);
    if (p.pcid !== b.pcid || !SUB.test(p.sub || "") || !HEX64.test(p.h || "")) return reply(403, REFUSED);
    const no = closed(now, "resting", "pc:" + p.sub);
    return no ? refusal(no) : reply(200, { ticket: await pcTicket(p.sub, p.h) });
  }

  if (typeof b.secret === "string") {   // a PC with its secret (no browser, so no Origin): only the Ledger knows its hash
    if (origin !== null || !SECRET.test(b.secret)) return reply(400, BAD);
    const net = await sha256hex(wide(ip));
    const no = closed(now, "resting", "anon", "ip:" + net, "pc:" + b.pcid);
    if (no) return refusal(no);
    const hash = await sha256hex(b.secret);
    if (path === "/relay/ticket") {
      const got = await ledger(env, { op: "pcCheck", pcid: b.pcid, hash, ip: net }, b.pcid, net);
      if (!got.ok) return refusal(got);
      const pass = await sign(key, "uc-pc", { pcid: b.pcid, sub: got.sub, h: hash, exp: Math.floor(now / 1000) + PASS_DAYS * 86400 });
      return reply(200, { ticket: await pcTicket(got.sub, hash), pass });
    }
    if (path === "/relay/unregister") {
      const got = await ledger(env, { op: "unregister", pcid: b.pcid, hash, ip: net }, b.pcid, net);
      if (!got.ok) return refusal(got);
      await kick(env, b.pcid);
      return reply(200, { ok: true });
    }
    return reply(404, BAD);
  }

  if (!SITES.includes(origin)) return reply(403, REFUSED);   // everything with a login comes from the shell
  const who = await verifyLogin(b.token, jwks, now);
  if (path === "/relay/ticket") {   // no Durable Object asked: the connection itself is what's charged
    const pair = who.sub + ":" + b.pcid, net = await sha256hex(wide(ip));
    const no = closed(now, "resting", "pre:" + pair, "sub:" + pair, "wait:" + pair, "own:" + pair + ":" + net);
    return no ? refusal(no) : reply(200, { ticket: await sign(key, "uc-ticket", { role: "c", pcid: b.pcid, sub: who.sub, ip: at, exp }) });
  }
  if (path === "/relay/assert") {
    if (!CNF.test(b.cnf || "")) return reply(400, BAD);
    const iat = Math.floor(now / 1000);
    return reply(200, { assertion: await sign(key, "uc-enrol", { sub: who.sub, name: who.name, aud: b.pcid, cnf: b.cnf, iat, exp: iat + ASSERT_SECONDS }) });
  }
  const ask = path === "/relay/register" ? (HEX64.test(b.secret_hash || "") ? { op: "register", sub: who.sub, pcid: b.pcid, hash: b.secret_hash } : null)
    : path === "/relay/unregister" ? (b.secret_hash === undefined ? { op: "unregister", sub: who.sub, pcid: b.pcid }
      : HEX64.test(b.secret_hash) ? { op: "unregister", sub: who.sub, pcid: b.pcid, hash: b.secret_hash } : null) : undefined;
  if (ask === undefined) return reply(404, BAD);
  if (ask === null) return reply(400, BAD);
  const no = closed(now, "resting", "sub:" + who.sub);
  if (no) return refusal(no);
  const got = await ledger(env, ask, who.sub);
  if (!got.ok) return refusal(got);
  if (ask.op === "unregister") await kick(env, b.pcid);
  return reply(200, { ok: true });
}

// A login's own PCs (one Ledger call, charged to its PCs' share and held to LOOKS_PER_HOUR). Only from the shell.
async function pcs(env, b, origin, now) {
  if (!b) return reply(400, BAD);
  if (!SITES.includes(origin)) return reply(403, REFUSED);
  const who = await verifyLogin(b.token, jwks, now);
  const no = closed(now, "resting", "pc:" + who.sub, "looks:" + who.sub);
  if (no) return refusal(no);
  const got = await ledger(env, { op: "pcs", sub: who.sub }, who.sub);
  if (!got.ok || !Array.isArray(got.pcs)) return refusal(got);
  return reply(200, { pcs: got.pcs });
}

// A PC that was just unlinked: its Relay closes its connection and its sessions (the Ledger counted this request).
async function kick(env, pcid) {
  try { await env.RELAY.get(env.RELAY.idFromName(pcid)).fetch("https://relay/", { method: "POST", headers: { "X-UC-Role": "kick" } }); } catch { /* its next connection is refused anyway */ }
}

async function connect(request, env, path, ip, now) {
  const m = /^\/relay\/(c|pc)\/([0-9a-f]{32})$/.exec(path);
  if (!m || (request.headers.get("Upgrade") || "").toLowerCase() !== "websocket") return reply(404, BAD);
  const [, role, pcid] = m;
  const origin = request.headers.get("Origin");
  if (role === "c" ? !SITES.includes(origin) : origin !== null) return reply(403, REFUSED);
  const offered = (request.headers.get("Sec-WebSocket-Protocol") || "").split(",").map(s => s.trim());
  const ticket = offered.find(p => p.startsWith("ticket."));
  if (!offered.includes("undercover.v1") || !ticket) return reply(403, REFUSED);
  key = key || await signer(env.ENROL_SIGNING_KEY);
  const t = await verify(key, "uc-ticket", ticket.slice(7), now);
  if (t.role !== role || t.pcid !== pcid || !SUB.test(t.sub || "") || t.ip !== await sha256hex(ip)) return reply(403, REFUSED);
  // The ticket is good. From here a refusal is a WebSocket closed with a code, which a browser can read.
  const net = role === "c" ? await sha256hex(wide(ip)) : "";   // (an owner's own unvouched connections are counted per address)
  const no = closed(now, "resting", ...(role === "c" ? ["pre:" + t.sub + ":" + pcid, "sub:" + t.sub + ":" + pcid, "wait:" + t.sub + ":" + pcid, "own:" + t.sub + ":" + pcid + ":" + net, "ipc:" + net] : ["pc:" + t.sub]));
  if (no) return turnedAway(closeCode(no.why));
  const got = await ledger(env, { op: "connect", role, pcid, sub: t.sub, hash: t.h, ...(net ? { ip: net } : {}) }, t.sub, net);
  if (got.why === "offline") return turnedAway(CLOSE.offline, Number.isInteger(got.seen) && got.seen > 0 ? "last seen " + got.seen : "never seen");
  if (!got.ok) return turnedAway(closeCode(got.why));
  const headers = new Headers(request.headers);
  for (const name of [...headers.keys()]) if (name.toLowerCase().startsWith("x-uc-")) headers.delete(name);
  headers.set("Sec-WebSocket-Protocol", "undercover.v1");   // the ticket goes no further
  headers.set("X-UC-Role", role);
  headers.set("X-UC-Pcid", pcid);
  headers.set("X-UC-Sub", t.sub);
  headers.set("X-UC-IP", t.ip);
  if (role === "pc") headers.set("X-UC-Gen", String(Number.isInteger(got.gen) ? got.gen : 0));   // which connection of this PC
  else {
    headers.set("X-UC-Lane", ["own", "known"].includes(got.lane) ? got.lane : "pre");   // the owner, someone it knows, or a stranger
    headers.set("X-UC-Net", net.slice(0, 16));   // where from, as the Ledger counts an owner's unvouched connections
  }
  return env.RELAY.get(env.RELAY.idFromName(pcid)).fetch(request.url, { method: "GET", headers });
}
