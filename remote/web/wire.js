// How UnderCover Remote's sealed bytes travel through the relay: the browser's end (undercover/core/relaywire.py is
// the PC's, with the same rules and the same tests).
//
// A relay message is one binary WebSocket message of at most MAX_RELAY bytes: a batch of sealed Noise messages, each
// with a 2-byte big-endian length in front. A browser's socket is one session, so its messages are the batch alone;
// on the PC's socket the relay puts the session number (4 bytes, big-endian) in front. Text messages are the relay's
// own small JSON notes and never carry content.

export const MAX_RELAY = 1 << 20, MAX_NOISE = 65535, SESSION = 4, MAX_BATCH = MAX_RELAY - SESSION;

export class WireError extends Error {}

export function pack(messages) {
  let size = 0;
  for (const m of messages) {
    if (!(m.length > 0 && m.length <= MAX_NOISE)) throw new WireError("a Noise message of the wrong size");
    size += 2 + m.length;
  }
  if (size === 0 || size > MAX_BATCH) throw new WireError("a batch of the wrong size");
  const out = new Uint8Array(size), view = new DataView(out.buffer);
  let i = 0;
  for (const m of messages) { view.setUint16(i, m.length, false); out.set(m, i + 2); i += 2 + m.length; }
  return out;
}

export function unpack(batch) {
  const n = batch.length;
  if (n === 0 || n > MAX_BATCH) throw new WireError("a batch of the wrong size");
  const view = new DataView(batch.buffer, batch.byteOffset, n), out = [];
  let i = 0;
  while (i < n) {
    if (n - i < 2) throw new WireError("a cut-off length");
    const size = view.getUint16(i, false);
    i += 2;
    if (size === 0 || n - i < size) throw new WireError("a cut-off message");
    out.push(batch.slice(i, i + size));
    i += size;
  }
  return out;
}

export function withSession(session, batch) {
  if (!(Number.isInteger(session) && session > 0 && session < 2 ** 32)) throw new WireError("a session number out of range");
  const out = new Uint8Array(SESSION + batch.length);
  new DataView(out.buffer).setUint32(0, session, false);
  out.set(batch, SESSION);
  return out;
}

export function splitSession(message) {
  if (message.length <= SESSION || message.length > MAX_RELAY) throw new WireError("a relay message of the wrong size");
  const session = new DataView(message.buffer, message.byteOffset, SESSION).getUint32(0, false);
  if (session === 0) throw new WireError("a session number out of range");
  return [session, message.slice(SESSION)];
}

export function batches(messages) {
  const out = [];
  let cur = [], size = 0;
  for (const m of messages) {
    const need = 2 + m.length;
    if (cur.length && size + need > MAX_BATCH) { out.push(pack(cur)); cur = []; size = 0; }
    cur.push(m);
    size += need;
  }
  if (cur.length) out.push(pack(cur));
  return out;
}
