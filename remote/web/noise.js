// Noise_IK_25519_AESGCM_SHA256, written from the Noise Protocol Framework spec (revision 34), for UnderCover Remote's
// tunnel: the browser's end (undercover/core/noise.py is the PC's; the two are checked against each other and against
// the published cacophony vectors). WebCrypto only: X25519 deriveBits works with a non-extractable private key, so the
// device's static key never leaves the browser's key store.
//
// IK: the initiator (the browser) already knows the responder's (the PC's) static key.
//     <- s
//     ...
//     -> e, es, s, ss
//     <- e, ee, se
// A key here is { priv: CryptoKey (X25519, "deriveBits"), pub: Uint8Array(32) }.

const subtle = globalThis.crypto.subtle;
const enc = new TextEncoder();

export const NAME = "Noise_IK_25519_AESGCM_SHA256";
export const DHLEN = 32, HASHLEN = 32, TAG = 16, MAX_MSG = 65535;
const MAX_NONCE = 2n ** 64n - 1n;

export class NoiseError extends Error {}

const cat = (...parts) => {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let i = 0;
  for (const p of parts) { out.set(p, i); i += p.length; }
  return out;
};

async function sha256(data) { return new Uint8Array(await subtle.digest("SHA-256", data)); }

async function hmac(key, data) {
  const k = await subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await subtle.sign("HMAC", k, data));
}

export async function hkdf(ck, ikm, n) {
  const temp = await hmac(ck, ikm);
  const out = [];
  let prev = new Uint8Array(0);
  for (let i = 1; i <= n; i++) { prev = await hmac(temp, cat(prev, Uint8Array.of(i))); out.push(prev); }
  return out;
}

function nonce(n) {
  const iv = new Uint8Array(12);
  new DataView(iv.buffer).setBigUint64(4, n, false);
  return iv;
}

export class CipherState {
  constructor(k = null) { this.k = k; this.n = 0n; this._key = null; }
  hasKey() { return this.k !== null; }
  async _aes() {
    if (!this._key) this._key = await subtle.importKey("raw", this.k, "AES-GCM", false, ["encrypt", "decrypt"]);
    return this._key;
  }
  async encrypt(ad, p) {
    if (this.k === null) return p;
    if (this.n >= MAX_NONCE) throw new NoiseError("nonce exhausted");
    const iv = nonce(this.n);
    this.n += 1n;   // taken before the first await: two calls in flight never share a nonce
    return new Uint8Array(await subtle.encrypt({ name: "AES-GCM", iv, additionalData: ad, tagLength: 128 }, await this._aes(), p));
  }
  async decrypt(ad, c) {
    if (this.k === null) return c;
    if (this.n >= MAX_NONCE) throw new NoiseError("nonce exhausted");
    let p;
    try {
      p = new Uint8Array(await subtle.decrypt({ name: "AES-GCM", iv: nonce(this.n), additionalData: ad, tagLength: 128 }, await this._aes(), c));
    } catch { throw new NoiseError("a message that doesn't decrypt"); }
    this.n += 1n;   // only after success, as the spec says
    return p;
  }
}

class Symmetric {
  constructor() {
    const name = enc.encode(NAME);
    this.h = cat(name, new Uint8Array(HASHLEN - name.length));
    this.ck = this.h;
    this.cs = new CipherState();
  }
  async mixKey(ikm) { const [ck, k] = await hkdf(this.ck, ikm, 2); this.ck = ck; this.cs = new CipherState(k); }
  async mixHash(data) { this.h = await sha256(cat(this.h, data)); }
  async encryptAndHash(p) { const c = await this.cs.encrypt(this.h, p); await this.mixHash(c); return c; }
  async decryptAndHash(c) { const p = await this.cs.decrypt(this.h, c); await this.mixHash(c); return p; }
  async split() { const [k1, k2] = await hkdf(this.ck, new Uint8Array(0), 2); return [new CipherState(k1), new CipherState(k2)]; }
}

async function dh(priv, pub) {
  let out;
  try {
    const p = await subtle.importKey("raw", pub, { name: "X25519" }, false, []);
    out = new Uint8Array(await subtle.deriveBits({ name: "X25519", public: p }, priv, 256));
  } catch { throw new NoiseError("a bad public key"); }   // Chromium and Deno refuse a low-order point here
  // not every browser does: an all-zero secret means a low-order point, refused here whatever the engine did
  if (out.every(b => b === 0)) throw new NoiseError("a bad public key");
  return out;
}

// A new key pair: the device's static key (non-extractable, kept in IndexedDB by the shell) or an ephemeral one.
export async function generateKey(extractable = false) {
  const kp = await subtle.generateKey({ name: "X25519" }, extractable, ["deriveBits"]);
  return { priv: kp.privateKey, pub: new Uint8Array(await subtle.exportKey("raw", kp.publicKey)) };
}

// A key from fixed bytes: only the tests' vectors use this (a real device key is generated and never exported).
export async function importKey(privRaw, pubRaw) {
  const b64u = b => btoa(String.fromCharCode(...b)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const priv = await subtle.importKey("jwk", { kty: "OKP", crv: "X25519", d: b64u(privRaw), x: b64u(pubRaw) }, { name: "X25519" }, false, ["deriveBits"]);
  return { priv, pub: new Uint8Array(pubRaw) };
}

// The version and the PC, bound into every handshake (the maintainers' notes, Remote).
export function prologue(pcid) { return cat(enc.encode("undercover-remote/1"), enc.encode(pcid)); }

export class Handshake {
  // initiator: the browser (needs rs, the PC's static public key). e: a fixed ephemeral key, for the tests only.
  static async create({ initiator, s, prologue, rs = null, e = null }) {
    if (initiator && (!rs || rs.length !== DHLEN)) throw new Error("the initiator needs the responder's static key");
    const hs = new Handshake();
    Object.assign(hs, { initiator, s, rs, _e: e, re: null, e: null, step: 0, sym: new Symmetric() });
    await hs.sym.mixHash(prologue);
    await hs.sym.mixHash(initiator ? rs : s.pub);   // the pre-message: <- s
    return hs;
  }
  get remoteStatic() { return this.rs; }
  get handshakeHash() { return this.sym.h; }
  async _newE() { const e = this._e || await generateKey(); this._e = null; return e; }

  async writeMessage(payload = new Uint8Array(0)) {
    const sym = this.sym;
    let out;
    if (this.initiator && this.step === 0) {   // -> e, es, s, ss
      this.e = await this._newE();
      out = this.e.pub;
      await sym.mixHash(out);
      await sym.mixKey(await dh(this.e.priv, this.rs));
      out = cat(out, await sym.encryptAndHash(this.s.pub));
      await sym.mixKey(await dh(this.s.priv, this.rs));
    } else if (!this.initiator && this.step === 1) {   // <- e, ee, se
      this.e = await this._newE();
      out = this.e.pub;
      await sym.mixHash(out);
      await sym.mixKey(await dh(this.e.priv, this.re));
      await sym.mixKey(await dh(this.e.priv, this.rs));
    } else throw new NoiseError("not this side's turn to write");
    out = cat(out, await sym.encryptAndHash(payload));
    if (out.length > MAX_MSG) throw new NoiseError("message too large");
    this.step++;
    return out;
  }

  async readMessage(msg) {
    const sym = this.sym;
    if (msg.length > MAX_MSG) throw new NoiseError("message too large");
    let rest;
    if (!this.initiator && this.step === 0) {   // -> e, es, s, ss
      if (msg.length < DHLEN * 2 + TAG * 2) throw new NoiseError("a short first message");
      this.re = msg.slice(0, DHLEN);
      await sym.mixHash(this.re);
      await sym.mixKey(await dh(this.s.priv, this.re));
      this.rs = await sym.decryptAndHash(msg.slice(DHLEN, DHLEN * 2 + TAG));
      await sym.mixKey(await dh(this.s.priv, this.rs));
      rest = msg.slice(DHLEN * 2 + TAG);
    } else if (this.initiator && this.step === 1) {   // <- e, ee, se
      if (msg.length < DHLEN + TAG) throw new NoiseError("a short second message");
      this.re = msg.slice(0, DHLEN);
      await sym.mixHash(this.re);
      await sym.mixKey(await dh(this.e.priv, this.re));
      await sym.mixKey(await dh(this.s.priv, this.re));
      rest = msg.slice(DHLEN);
    } else throw new NoiseError("not this side's turn to read");
    const payload = await sym.decryptAndHash(rest);
    this.step++;
    return payload;
  }

  // [send, receive] for this side, once both messages have passed.
  async split() {
    if (this.step !== 2) throw new NoiseError("the handshake isn't finished");
    const [c1, c2] = await this.sym.split();
    this.e = null;
    return this.initiator ? [c1, c2] : [c2, c1];
  }
}

// The session after the handshake. Any failure ends it: a dropped, replayed or reordered message can't be read.
// seal() and open() may be called without waiting for the one before: each direction runs its calls one at a time, in
// the order they were made, so ciphertexts come out in nonce order and messages are opened in the order given.
export class Transport {
  constructor(send, recv) { this.send = send; this.recv = recv; this.dead = false; this._out = Promise.resolve(); this._in = Promise.resolve(); }
  seal(p) {
    const run = this._out.then(() => this._seal(p));
    this._out = run.catch(() => {});
    return run;
  }
  open(c) {
    const run = this._in.then(() => this._open(c));
    this._in = run.catch(() => {});
    return run;
  }
  async _seal(p) {
    if (this.dead) throw new NoiseError("the session has ended");
    if (p.length > MAX_MSG - TAG) throw new NoiseError("message too large");
    return this.send.encrypt(new Uint8Array(0), p);
  }
  async _open(c) {
    if (this.dead) throw new NoiseError("the session has ended");
    try {
      if (c.length > MAX_MSG || c.length < TAG) throw new NoiseError("a message of the wrong size");
      return await this.recv.decrypt(new Uint8Array(0), c);
    } catch (err) { this.dead = true; throw err; }
  }
}
