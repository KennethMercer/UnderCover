// UnderCover Remote's relay: the Ledger, one Durable Object for the whole relay. It keeps the day's budget and the list
// of registered PCs. It is asked once per connection and once per BLOCK of messages, never once per message.
//
// The day (UTC) holds:
//   total  every Durable Object request the relay has cost, a refused call to the Ledger included;
//   pre    what connections cost that no PC has vouched for yet;
//   anon   wrong tries at a PC's secret;
//   own    per account, what its PCs have cost (all of an account's PCs share one share);
//   sub    per account, what it has cost as a visitor.
// Every call is charged to someone: an account (as a visitor or as an owner) or one of the two ceilings, and each
// has a limit. Every answer that refuses says why; the ones that last until the day ends carry that time ("until"),
// and the door stops asking until then.
//
// Stored: "day" (the counts), "pc:<pcid>" ({sub, hash, at}) and "sub:<sub>" (that account's pcids). No tokens, no
// keys, no content.

import { DAY, PER_PC, PER_SUB, PRE_DAY, ANON_DAY, BLOCK, PCS_PER_SUB, CLIENT_COST, PC_COST } from "./config.js";

const PCID = /^[0-9a-f]{32}$/, HASH = /^[0-9a-f]{64}$/, SUB = /^[0-9a-f-]{36}$/;
const BAD = { ok: false, why: "bad" };

export function dayOf(now) { return new Date(now).toISOString().slice(0, 10); }
export function dayEnds(now) { const d = new Date(now); return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1); }

export class Ledger {
  constructor(state, env, clock = () => Date.now()) {
    this.storage = state.storage;
    this.clock = clock;
    this.day = null;
  }

  // The door and the Relays call this (never the internet: the Ledger has no route of its own).
  async fetch(request) {
    let ask;
    try { ask = await request.json(); } catch { ask = null; }
    const fn = { connect: this.connect, pcCheck: this.pcCheck, grant: this.grant, register: this.register, unregister: this.unregister }[ask && ask.op];
    const d = await this.load();
    d.total++;   // this call is a Durable Object request, whatever the answer
    const answer = !fn ? BAD : d.total > DAY ? this.rest("resting") : await fn.call(this, d, ask);
    await this.storage.put("day", d);
    return new Response(JSON.stringify(answer), { headers: { "Content-Type": "application/json" } });
  }

  async load() {
    const today = dayOf(this.clock());
    if (!this.day) this.day = await this.storage.get("day") || null;
    if (!this.day || this.day.date !== today) this.day = { date: today, total: 0, pre: 0, anon: 0, own: {}, sub: {} };
    return this.day;
  }

  rest(why) { return { ok: false, why, until: dayEnds(this.clock()) }; }

  // A connection is about to reach a Relay; the door has checked its ticket. A visitor's is charged here, in full,
  // for everything it can cost before the PC vouches for it. A PC's must still be registered with the secret its
  // pass was made for, and is charged to its owner.
  async connect(d, { role, pcid, sub, hash }) {
    if (!SUB.test(sub || "") || !PCID.test(pcid || "")) return BAD;
    const more = (role === "c" ? CLIENT_COST : PC_COST) - 1;
    if (role === "c") {
      if (d.total + more > DAY) return this.rest("resting");
      if (d.pre + CLIENT_COST > PRE_DAY) return this.rest("pre");
      if ((d.sub[sub] || 0) + CLIENT_COST > PER_SUB) return this.rest("sub");
      d.total += more;
      d.pre += CLIENT_COST;
      d.sub[sub] = (d.sub[sub] || 0) + CLIENT_COST;
      return { ok: true };
    }
    if (role !== "pc") return BAD;
    d.own[sub] = (d.own[sub] || 0) + 1;
    if (d.own[sub] + more + BLOCK > PER_PC) return this.rest("pc");   // no room left for even one block
    if (d.total + more > DAY) return this.rest("resting");
    const row = HASH.test(hash || "") ? await this.storage.get("pc:" + pcid) : null;
    if (!row || row.sub !== sub || !same(row.hash, hash)) return { ok: false, why: "unknown" };
    d.total += more;
    d.own[sub] += more;
    return { ok: true };
  }

  // A PC shows its secret (its hash, here) to get a pass. This is the one call anyone can cause without a login, so
  // wrong tries have a ceiling of their own; at the ceiling the door stops asking until the day ends.
  async pcCheck(d, { pcid, hash }) {
    const row = PCID.test(pcid || "") && HASH.test(hash || "") ? await this.storage.get("pc:" + pcid) : null;
    if (!row || !same(row.hash, hash)) return this.wrong(d);
    d.own[row.sub] = (d.own[row.sub] || 0) + 1;
    if (d.own[row.sub] > PER_PC) return this.rest("pc");
    return { ok: true, sub: row.sub };
  }

  wrong(d) {
    d.anon++;
    return d.anon >= ANON_DAY ? this.rest("anon") : { ok: false, why: "unknown" };
  }

  // A Relay asks for its next BLOCK of messages, and says what happened since it last asked: the messages each account
  // sent (subs), and how many waiting connections its PC vouched for (vouched: their cost moves from "pre" to the
  // PC's account).
  async grant(d, { pcid, owner, subs = {}, vouched = 0 }) {
    if (!PCID.test(pcid || "") || !SUB.test(owner || "")) return BAD;
    for (const [sub, n] of Object.entries(subs || {})) {
      if (SUB.test(sub) && Number.isInteger(n) && n > 0 && n <= BLOCK) d.sub[sub] = (d.sub[sub] || 0) + n;
    }
    if (Number.isInteger(vouched) && vouched > 0 && vouched <= BLOCK) {
      const moved = Math.min(d.pre, vouched * CLIENT_COST);
      d.pre -= moved;
      d.own[owner] = (d.own[owner] || 0) + moved;
    }
    const blocked = Object.keys(subs || {}).filter(sub => (d.sub[sub] || 0) >= PER_SUB);
    if (d.total + BLOCK - 1 > DAY) return { ...this.rest("resting"), blocked };
    if ((d.own[owner] || 0) + BLOCK > PER_PC) return { ...this.rest("pc"), blocked };
    d.total += BLOCK - 1;
    d.own[owner] = (d.own[owner] || 0) + BLOCK;
    return { ok: true, block: BLOCK, blocked };
  }

  // The owner's login registers a PC (at most PCS_PER_SUB to an account). Registering it again with the same account
  // replaces its secret; another account's pcid is refused.
  async register(d, { sub, pcid, hash }) {
    if (!SUB.test(sub || "") || !PCID.test(pcid || "") || !HASH.test(hash || "")) return BAD;
    if ((d.sub[sub] = (d.sub[sub] || 0) + 1) > PER_SUB) return this.rest("sub");
    const row = await this.storage.get("pc:" + pcid);
    if (row && row.sub !== sub) return { ok: false, why: "taken" };
    const mine = (await this.storage.get("sub:" + sub)) || [];
    if (!row && mine.length >= PCS_PER_SUB) return { ok: false, why: "many" };
    await this.storage.put("pc:" + pcid, { sub, hash, at: this.clock() });
    if (!mine.includes(pcid)) await this.storage.put("sub:" + sub, [...mine, pcid]);
    return { ok: true };
  }

  // Unlink: by the owner's login (sub), or by the PC itself (its secret's hash; a wrong one counts as a wrong try).
  async unregister(d, { sub = null, pcid, hash = null }) {
    if (!PCID.test(pcid || "") || (sub ? !SUB.test(sub) : !HASH.test(hash || ""))) return BAD;
    if (sub && (d.sub[sub] = (d.sub[sub] || 0) + 1) > PER_SUB) return this.rest("sub");
    const row = await this.storage.get("pc:" + pcid);
    if (!row || !(sub ? row.sub === sub : same(row.hash, hash))) return sub ? { ok: false, why: "unknown" } : this.wrong(d);
    await this.storage.delete("pc:" + pcid);
    d.total++;   // the door tells that PC's Relay to close: one more request
    const mine = ((await this.storage.get("sub:" + row.sub)) || []).filter(p => p !== pcid);
    if (mine.length) await this.storage.put("sub:" + row.sub, mine); else await this.storage.delete("sub:" + row.sub);
    return { ok: true };
  }
}

// Two hex strings, compared without stopping at the first difference.
function same(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}
