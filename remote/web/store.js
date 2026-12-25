// What this browser keeps for UnderCover Remote, in IndexedDB on this site only: the device's key pair (X25519,
// non-extractable: the private half can be used here and never read out), the PCs it has been linked to, and each PC's
// saved page settings (its localStorage, kept per PC). No cookies, nothing sent anywhere.
//
// Nothing here runs off the real site (the maintainers' notes, Remote, CI-97): a copy of these files served anywhere
// else (the old address, a preview, a mirror) has none of our headers, and a key or a store made there would live
// under that other origin.

import { SITE } from "./config.js";
export { SITE };
const DB = "undercover-remote", VERSION = 1;
const MAX_PCS = 16, MAX_SAVED = 256 * 1024, MAX_LABEL = 60;

export function onSite(loc = globalThis.location) { return !!loc && loc.origin === SITE; }

export function hasX25519() {
  return !!(globalThis.crypto && crypto.subtle && typeof crypto.subtle.generateKey === "function");
}

let dbp = null;
function db() {
  if (!onSite()) return Promise.reject(new Error("UnderCover Remote runs only at " + SITE));
  if (!dbp) dbp = new Promise((res, rej) => {
    const r = indexedDB.open(DB, VERSION);
    r.onupgradeneeded = () => {
      const d = r.result;
      if (!d.objectStoreNames.contains("keys")) d.createObjectStore("keys");
      if (!d.objectStoreNames.contains("pcs")) d.createObjectStore("pcs", { keyPath: "pcid" });
      if (!d.objectStoreNames.contains("saved")) d.createObjectStore("saved");
    };
    r.onsuccess = () => res(r.result);
    r.onerror = () => rej(r.error);
    r.onblocked = () => rej(new Error("Another tab is holding this site's storage. Close it and try again."));
  });
  return dbp;
}

function tx(store, mode, fn) {
  return db().then(d => new Promise((res, rej) => {
    const t = d.transaction(store, mode);
    let out;
    Promise.resolve(fn(t.objectStore(store))).then(v => { out = v; });
    t.oncomplete = () => res(out);
    t.onerror = () => rej(t.error);
    t.onabort = () => rej(t.error || new Error("aborted"));
  }));
}
const req = r => new Promise((res, rej) => { r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });

// ---- the device key

// This browser's key pair, made the first time. Returns {priv: CryptoKey, pub: Uint8Array(32)}.
export async function deviceKey() {
  const have = await tx("keys", "readonly", s => req(s.get("device")));
  if (have && have.priv && have.pub instanceof Uint8Array && have.pub.length === 32) return have;
  let kp;
  try { kp = await crypto.subtle.generateKey({ name: "X25519" }, false, ["deriveBits"]); }
  catch { throw new Error("This browser can't do the encryption Remote needs (X25519). Try a current Chrome, Edge, Firefox or Safari."); }
  const key = { priv: kp.privateKey, pub: new Uint8Array(await crypto.subtle.exportKey("raw", kp.publicKey)) };
  await tx("keys", "readwrite", s => req(s.put(key, "device")));
  return key;
}

// ---- the PCs this browser knows

const PCID = /^[0-9a-f]{32}$/;   // as the relay pins it (worker/door.js)

export function cleanPc(p) {
  if (!p || typeof p !== "object" || !PCID.test(p.pcid || "")) return null;
  if (!(p.key instanceof Uint8Array) || p.key.length !== 32) return null;
  // label: the name the person gave it here (Rename); pcName: the name the PC gives itself in its hello, shown only
  // as the PC's own words (the maintainers' notes, CounterIntelligence, CI-106)
  return { pcid: p.pcid, key: p.key, label: typeof p.label === "string" ? p.label.slice(0, MAX_LABEL) : "",
           pcName: typeof p.pcName === "string" ? p.pcName.replace(/\p{Cf}/gu, "").slice(0, 40) : "",   // (no direction marks or other invisible format characters)
           person: typeof p.person === "string" ? p.person.slice(0, MAX_LABEL) : "", owner: p.owner === true,
           added: Number.isFinite(p.added) ? p.added : Date.now(), seen: Number.isFinite(p.seen) ? p.seen : 0,
           registered: p.registered === true,   // registered: this browser linked it to the Discord account
           hash: /^[0-9a-f]{64}$/.test(p.hash || "") ? p.hash : null };   // ... and the hash of the PC's secret from that link, which Unlink shows the relay
}

export async function pcs() {
  const all = await tx("pcs", "readonly", s => req(s.getAll()));
  return all.map(cleanPc).filter(Boolean).sort((a, b) => (b.seen - a.seen) || a.label.localeCompare(b.label));
}

export async function pc(pcid) { return cleanPc(await tx("pcs", "readonly", s => req(s.get(pcid)))); }

export async function savePc(p) {
  const c = cleanPc(p);
  if (!c) throw new Error("not a PC this page can keep");
  const known = await pcs();
  if (!known.some(k => k.pcid === c.pcid) && known.length >= MAX_PCS) throw new Error("This browser already knows " + MAX_PCS + " PCs. Forget one first.");
  await tx("pcs", "readwrite", s => req(s.put(c)));
  return c;
}

export async function forgetPc(pcid) {
  await tx("pcs", "readwrite", s => req(s.delete(pcid)));
  await tx("saved", "readwrite", s => req(s.delete(pcid)));
}

// ---- each PC's saved page settings (the frame's localStorage): strings only, capped (C9)

export function cleanSaved(data, cap = MAX_SAVED) {
  const out = {};
  let size = 0;
  if (!data || typeof data !== "object" || Array.isArray(data)) return out;
  for (const [k, v] of Object.entries(data)) {
    if (typeof k !== "string" || typeof v !== "string") continue;
    const n = (k.length + v.length) * 2;   // bytes, as the frame's shim counts them
    if (size + n > cap) continue;          // one that doesn't fit is left out, never the ones after it
    size += n;
    out[k] = v;
  }
  return out;
}

export async function saved(pcid) { return cleanSaved(await tx("saved", "readonly", s => req(s.get(pcid)))); }
export async function save(pcid, data) { await tx("saved", "readwrite", s => req(s.put(cleanSaved(data), pcid))); }

// ---- forget this browser: the key, the PCs, their settings. The PCs still list this device until removed there.

export async function forgetAll() {
  const d = await db();
  d.close();
  dbp = null;
  await new Promise((res, rej) => { const r = indexedDB.deleteDatabase(DB); r.onsuccess = res; r.onerror = () => rej(r.error); r.onblocked = res; });
}
