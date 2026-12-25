// The relay's front door, from the shell: one-minute tickets to connect, registering a PC to this Discord account, and
// the enrolment assertion a new device shows its PC (remote/worker/door.js is the other side). Logins go only in POST
// bodies; the relay's words are untrusted and only its error codes are read, never shown as markup.

import { RELAY_HTTP, RELAY_WS } from "./config.js";
export { RELAY_WS };

export class DoorError extends Error {
  constructor(message, kind, until = null) { super(message); this.kind = kind; this.until = until; }
}

const SAY = {
  resting: "Remote is resting for today: the relay's free allowance is used up.",
  sub: "Your account has used its share of Remote for today.",
  pc: "This PC's owner has used their share of Remote for today.",
  refused: "The relay didn't accept that sign-in. Sign in again.",
  taken: "That PC is linked to another account.",
  many: "Your account already has the most PCs it may link.",
  slow: "Too many tries at once. Wait a moment.",
  wait: "Too many connections that didn't finish today. Remote opens again after midnight UTC.",   // the relay's per-account unvouched allowance (as close 4293)
  bad: "The relay couldn't read that request.",
  down: "The relay can't be reached right now.",
};

async function post(path, body) {
  let r;
  try {
    r = await fetch(RELAY_HTTP + path, { method: "POST", credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer",
                                         headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch { throw new DoorError(SAY.down, "down"); }
  let data = null;
  try { data = JSON.parse((await r.text()).slice(0, 4096)); } catch { data = null; }
  if (r.ok && data && typeof data === "object") return data;
  const code = data && typeof data.error === "string" ? data.error : "";
  const until = data && Number.isFinite(data.until) ? data.until : null;
  if (r.status === 429) throw new DoorError(SAY.slow, "slow");
  if (r.status === 503) { const k = SAY[code] ? code : "resting"; throw new DoorError(SAY[k], k, until); }
  if (r.status === 409 && SAY[code]) throw new DoorError(SAY[code], code);
  if (r.status === 403) throw new DoorError(SAY.refused, "refused");
  if (r.status >= 500) throw new DoorError(SAY.down, "down");
  throw new DoorError(SAY.bad, "bad");
}

const b64u = bytes => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const JWS = /^[A-Za-z0-9_-]{2,2048}\.[A-Za-z0-9_-]{2,4096}\.[A-Za-z0-9_-]{2,1024}$/;

export async function ticket(token, pcid) {
  const d = await post("/ticket", { token, pcid });
  if (typeof d.ticket !== "string" || !JWS.test(d.ticket)) throw new DoorError(SAY.bad, "bad");
  return d.ticket;
}

export async function register(token, pcid, secretHash) { await post("/register", { token, pcid, secret_hash: secretHash }); }
// secretHash: what the PC's Link said of its secret, kept by the browser that opened it (store.js): a login alone unlinks nothing
export async function unregister(token, pcid, secretHash) { await post("/unregister", { token, pcid, secret_hash: secretHash }); }

// The PCs this account has linked (never a friend's): [{pcid, on, seen, key}]. seen: ms, to the day, 0 for never. key: the
// PC's public key as the relay heard it, a HINT only: it is kept nowhere until the number has shown it is the PC's (remote.js).
export async function pcs(token) {
  const d = await post("/pcs", { token });
  if (!Array.isArray(d.pcs)) throw new DoorError(SAY.bad, "bad");
  const out = [];
  for (const p of d.pcs.slice(0, 16)) {
    if (!p || typeof p !== "object" || !/^[0-9a-f]{32}$/.test(p.pcid || "") || out.some(o => o.pcid === p.pcid)) continue;
    let key = null;
    if (typeof p.key === "string" && /^[A-Za-z0-9_-]{43}$/.test(p.key)) {
      key = Uint8Array.from(atob(p.key.replace(/-/g, "+").replace(/_/g, "/") + "="), c => c.charCodeAt(0));
      if (key.length !== 32 || key.every(b => b === 0)) key = null;
    }
    out.push({ pcid: p.pcid, on: p.on === true, seen: Number.isFinite(p.seen) && p.seen > 0 ? p.seen : 0, key });
  }
  return out;
}

// The relay vouches that this Discord account holds this device key, for this PC, for five minutes. cnf is the key's
// SHA-256, as the PC checks it (core/remote.verify_assertion), never the key itself.
export async function assertion(token, pcid, devicePub) {
  const cnf = b64u(new Uint8Array(await crypto.subtle.digest("SHA-256", devicePub)));
  const d = await post("/assert", { token, pcid, cnf });
  if (typeof d.assertion !== "string" || !JWS.test(d.assertion)) throw new DoorError(SAY.bad, "bad");
  return d.assertion;
}
