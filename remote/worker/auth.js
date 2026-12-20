// UnderCover Remote's relay: who is asking. Two kinds of signed thing, and nothing else:
//
//   - a Supabase access token (ES256), checked against the pinned project's public keys. It arrives only in a POST
//     body, never in a URL or a header, so no request log holds it; this file never prints one.
//   - the relay's own notes, signed with its one key (ENROL_SIGNING_KEY, Ed25519): a ticket (uc-ticket: 60 seconds,
//     to connect to one PC from one address), a PC's pass (uc-pc: 30 days, to get tickets without showing its secret
//     again) and an enrolment assertion (uc-enrol: 5 minutes, for one PC and one device key). Each says which it is
//     (typ), and one is never accepted as another.

import { ISSUER } from "./config.js";

const enc = new TextEncoder(), dec = new TextDecoder();

export class AuthError extends Error {}

export function b64u(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function unb64u(text) {
  if (typeof text !== "string" || !/^[A-Za-z0-9_-]*$/.test(text)) throw new AuthError("not base64url");
  let s;
  try { s = atob(text.replace(/-/g, "+").replace(/_/g, "/")); } catch { throw new AuthError("not base64url"); }   // (a length atob won't take)
  const out = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}

function parts(jws, maxLength) {
  if (typeof jws !== "string" || jws.length > maxLength) throw new AuthError("not a token");
  const p = jws.split(".");
  if (p.length !== 3) throw new AuthError("not a token");
  let header, claims;
  try {
    header = JSON.parse(dec.decode(unb64u(p[0])));
    claims = JSON.parse(dec.decode(unb64u(p[1])));
  } catch { throw new AuthError("not a token"); }
  if (!header || typeof header !== "object" || !claims || typeof claims !== "object" || Array.isArray(claims)) throw new AuthError("not a token");
  return { header, claims, signed: enc.encode(p[0] + "." + p[1]), signature: unb64u(p[2]) };
}

// ---------------------------------------------------------------------------------------------- Supabase logins

// The project's public keys, kept for an hour; an unknown key id fetches them again, at most once a minute.
export class Jwks {
  constructor(load) { this.load = load; this.keys = new Map(); this.at = 0; this.tried = 0; this.loading = null; }
  async key(kid, now) {
    const fresh = () => now - this.at < 3600e3;
    if (fresh() && this.keys.has(kid)) return this.keys.get(kid);
    if (!this.loading && now - this.tried >= 60e3) {
      this.tried = now;
      this.loading = this.refresh(now).finally(() => { this.loading = null; });
    }
    if (this.loading) await this.loading;   // one fetch at a time, and whoever arrives meanwhile waits for it
    return fresh() ? this.keys.get(kid) || null : null;
  }
  async refresh(now) {
    let doc = null;
    try { doc = await this.load(); } catch { /* the project can't be reached: the keys we hold stay until their hour is up */ }
    const keys = new Map();
    for (const k of (doc && Array.isArray(doc.keys) ? doc.keys : [])) {
      if (!k || k.kty !== "EC" || k.crv !== "P-256" || typeof k.kid !== "string" || (k.alg && k.alg !== "ES256") || (k.use && k.use !== "sig")) continue;
      try {
        keys.set(k.kid, await crypto.subtle.importKey("jwk", { kty: "EC", crv: "P-256", x: k.x, y: k.y }, { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"]));
      } catch { /* a key that doesn't load is a key we don't have */ }
    }
    if (keys.size) { this.keys = keys; this.at = now; }
  }
}

// A Discord login from the pinned project: who (sub) and a label. Anything else is refused with one plain error.
export async function verifyLogin(token, jwks, now = Date.now()) {
  const { header, claims, signed, signature } = parts(token, 8192);
  if (header.alg !== "ES256" || typeof header.kid !== "string") throw new AuthError("not a login");   // never none, never HS*
  const key = await jwks.key(header.kid, now);
  if (!key) throw new AuthError("not a login");
  if (signature.length !== 64 || !await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, key, signature, signed)) throw new AuthError("not a login");
  const secs = now / 1000;
  if (claims.iss !== ISSUER || claims.aud !== "authenticated" || claims.role !== "authenticated") throw new AuthError("not a login");
  if (typeof claims.exp !== "number" || claims.exp < secs || (typeof claims.nbf === "number" && claims.nbf > secs + 60)) throw new AuthError("not a login");
  if (claims.is_anonymous !== false) throw new AuthError("not a login");   // anonymous sign-ins also carry role "authenticated"
  const app = claims.app_metadata || {};
  if (app.provider !== "discord" && !(Array.isArray(app.providers) && app.providers.includes("discord"))) throw new AuthError("not a login");
  if (typeof claims.sub !== "string" || !/^[0-9a-f-]{36}$/.test(claims.sub)) throw new AuthError("not a login");
  return { sub: claims.sub, name: label(claims.user_metadata) };
}

// The name a person shows: theirs to edit, so never an identity. Plain text, short.
export function label(meta) {
  const m = meta && typeof meta === "object" ? meta : {};
  const c = m.custom_claims && typeof m.custom_claims === "object" ? m.custom_claims : {};
  for (const v of [c.global_name, m.full_name, m.name, m.user_name]) {
    if (typeof v === "string") {
      const s = v.replace(/[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]/g, "").trim().slice(0, 40);
      if (s) return s;
    }
  }
  return "";
}

// ---------------------------------------------------------------------------------------------- the relay's own notes

// The relay's key, from the ENROL_SIGNING_KEY secret (an Ed25519 private JWK with its kid). Never logged.
export async function signer(secret) {
  let jwk;
  try { jwk = JSON.parse(secret); } catch { throw new AuthError("the relay has no signing key"); }
  if (!jwk || jwk.kty !== "OKP" || jwk.crv !== "Ed25519" || typeof jwk.kid !== "string" || typeof jwk.x !== "string") throw new AuthError("the relay has no signing key");
  const priv = await crypto.subtle.importKey("jwk", { kty: "OKP", crv: "Ed25519", d: jwk.d, x: jwk.x }, { name: "Ed25519" }, false, ["sign"]);
  const pub = await crypto.subtle.importKey("jwk", { kty: "OKP", crv: "Ed25519", x: jwk.x }, { name: "Ed25519" }, false, ["verify"]);
  return { kid: jwk.kid, priv, pub };
}

export async function sign(key, typ, claims) {
  const head = b64u(enc.encode(JSON.stringify({ alg: "EdDSA", kid: key.kid, typ })));
  const body = b64u(enc.encode(JSON.stringify(claims)));
  const sig = new Uint8Array(await crypto.subtle.sign({ name: "Ed25519" }, key.priv, enc.encode(head + "." + body)));
  return head + "." + body + "." + b64u(sig);
}

// One of the relay's own notes, of the kind asked for and still in date.
export async function verify(key, typ, jws, now = Date.now()) {
  const { header, claims, signed, signature } = parts(jws, 2048);
  if (header.alg !== "EdDSA" || header.typ !== typ || header.kid !== key.kid) throw new AuthError("not a " + typ);
  if (signature.length !== 64 || !await crypto.subtle.verify({ name: "Ed25519" }, key.pub, signature, signed)) throw new AuthError("not a " + typ);
  if (typeof claims.exp !== "number" || claims.exp < now / 1000) throw new AuthError("not a " + typ);
  return claims;
}

export async function sha256hex(text) {
  const d = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(text)));
  return [...d].map(b => b.toString(16).padStart(2, "0")).join("");
}
