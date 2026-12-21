// UnderCover Remote's relay: the Ledger, one Durable Object for the whole relay. It keeps the day's budget and the list
// of registered PCs. It is asked once per connection and once per BLOCK of messages, never once per message.
//
// The day (UTC) holds:
//   total  every Durable Object request the relay has cost, a refused call to the Ledger included;
//   pre    what connections cost that no PC has vouched for yet;
//   anon   tries at a PC's secret that opened nothing (a wrong secret, or a PC nobody has registered yet);
//   own    per account, what its PCs have cost (all of an account's PCs share one share);
//   sub    per account, what it has cost as a visitor;
//   wait   per account, its connections that reached a PC which hasn't vouched for them (yet).
// Every call is charged to someone: an account (as a visitor or as an owner) or one of the two ceilings, and each
// has a limit. Every answer that refuses says why; the ones that last a while carry the time they end ("until"),
// and the door stops asking until then.
//
// No single account, and no ordinary use, closes the relay to other accounts:
//   - a visitor is charged its prepaid cost (and counted in "pre") only when its PC can be reached: a PC nobody
//     registered, or one that is offline, costs the account the Ledger's call and nothing more;
//   - an account has WAIT_PER_SUB connections a day that no PC vouches for; past that only that account waits;
//   - Relays report vouches promptly (every REPORT_AFTER, and when the PC goes), so "pre" empties as people get in.
// Tries at a PC's secret are also counted per address: a few wrong ones an hour at a registered PC, and room for a PC
// waiting to be linked (it asks every few seconds until its owner registers it).
//
// Stored: "day" (the counts), "ips" (the day's tries per address, by a short hash of it), "pc:<pcid>" ({sub, hash,
// at, on, seen, gen}) and "sub:<sub>" (that account's pcids). No tokens, no keys, no content.

import { DAY, PER_PC, PER_SUB, PRE_DAY, ANON_DAY, WAIT_PER_SUB, BLOCK, PCS_PER_SUB, CLIENT_COST, PC_COST, WRONG_PER_IP_HOUR, EARLY_PER_IP_HOUR, EARLY_PER_IP_DAY } from "./config.js";

const PCID = /^[0-9a-f]{32}$/, HASH = /^[0-9a-f]{64}$/, SUB = /^[0-9a-f-]{36}$/, IP = /^[0-9a-f]{16,64}$/;
const BAD = { ok: false, why: "bad" };
const HOUR = 3600e3;

export function dayOf(now) { return new Date(now).toISOString().slice(0, 10); }
export function dayEnds(now) { const d = new Date(now); return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1); }
export function hourEnds(now) { return (Math.floor(now / HOUR) + 1) * HOUR; }

const blank = date => ({ date, total: 0, pre: 0, anon: 0, own: {}, sub: {}, wait: {} });
const add = (map, key, n) => { map[key] = (map[key] || 0) + n; return map[key]; };
const counts = x => Object.entries(x && typeof x === "object" && !Array.isArray(x) ? x : {});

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
    const op = ask && typeof ask === "object" ? ask.op : null;
    const fn = { connect: this.connect, pcCheck: this.pcCheck, grant: this.grant, report: this.report, away: this.away, register: this.register, unregister: this.unregister }[op];
    const d = await this.load();
    d.total++;   // this call is a Durable Object request, whatever the answer
    // A report or a turned-away visitor only settles and gives back (nothing new gets in), so they are taken even when
    // the day is over.
    const late = d.total > DAY && op !== "report" && op !== "away";
    if (late && op === "grant" && SUB.test(ask.owner || "")) this.settle(d, ask.owner, ask.subs, ask.vouched);   // told, though refused
    const answer = !fn ? BAD : late ? this.rest("resting") : await fn.call(this, d, ask);
    await this.storage.put("day", d);
    return new Response(JSON.stringify(answer), { headers: { "Content-Type": "application/json" } });
  }

  async load() {
    const today = dayOf(this.clock());
    if (!this.day) this.day = await this.storage.get("day") || null;
    if (!this.day || this.day.date !== today) this.day = blank(today);
    for (const [k, v] of Object.entries(blank(today))) if (!(k in this.day)) this.day[k] = v;   // a day stored by an older build
    return this.day;
  }

  rest(why, until = dayEnds(this.clock())) { return { ok: false, why, until }; }

  // A connection is about to reach a Relay; the door has checked its ticket. A visitor's call is charged to its
  // account; when its PC can be reached, it is also charged there and then for everything it can cost before the PC
  // vouches for it. The PC's own owner is charged to the PC's share instead, never to "pre" or its waits, so other
  // accounts can't keep an owner from their own PC. A PC's must still be registered with the secret its pass was made
  // for, and is charged to its owner.
  async connect(d, { role, pcid, sub, hash }) {
    if (!SUB.test(sub || "") || !PCID.test(pcid || "")) return BAD;
    if (role === "c") {
      if (add(d.sub, sub, 1) > PER_SUB) return this.rest("sub");
      const row = await this.storage.get("pc:" + pcid);
      if (!row) return { ok: false, why: "unknown" };
      if (!row.on) return { ok: false, why: "offline", seen: row.seen || 0 };
      const more = CLIENT_COST - 1;
      if (row.sub === sub) {   // the owner, at their own PC
        if (d.total + more > DAY) return this.rest("resting");
        if ((d.own[sub] || 0) + more > PER_PC) return this.rest("pc");
        d.total += more;
        add(d.own, sub, more);
        return { ok: true };
      }
      if ((d.wait[sub] || 0) >= WAIT_PER_SUB) return this.rest("wait");
      if (d.total + more > DAY) return this.rest("resting");
      if (d.pre + CLIENT_COST > PRE_DAY) return this.rest("pre");
      if (d.sub[sub] + more > PER_SUB) return this.rest("sub");
      d.total += more;
      d.pre += CLIENT_COST;
      d.sub[sub] += more;
      add(d.wait, sub, 1);
      return { ok: true };
    }
    if (role !== "pc") return BAD;
    const more = PC_COST - 1;
    add(d.own, sub, 1);
    if (d.own[sub] + more + BLOCK > PER_PC) return this.rest("pc");   // no room left for even one block
    if (d.total + more > DAY) return this.rest("resting");
    const row = HASH.test(hash || "") ? await this.storage.get("pc:" + pcid) : null;
    if (!row || row.sub !== sub || !same(row.hash, hash)) return { ok: false, why: "unknown" };
    d.total += more;
    d.own[sub] += more;
    // Visitors may come now. Each PC connection gets the next number (gen), which its Relay is given: a word from a
    // Relay that the PC has gone counts only for the connection it saw, never for a newer one on its way.
    const gen = (row.gen || 0) + 1;
    await this.storage.put("pc:" + pcid, { ...row, on: true, gen });
    return { ok: true, gen };
  }

  // A PC shows its secret (its hash, here) to get a pass. This is the one call anyone can cause without a login, so
  // a try that opens nothing is counted per address and against a ceiling of its own.
  async pcCheck(d, { pcid, hash, ip }) {
    const row = PCID.test(pcid || "") && HASH.test(hash || "") ? await this.storage.get("pc:" + pcid) : null;
    if (!row || !same(row.hash, hash)) return this.wrong(d, ip, !row);
    add(d.own, row.sub, 1);
    if (d.own[row.sub] > PER_PC) return this.rest("pc");
    return { ok: true, sub: row.sub };
  }

  // A try that opened nothing. early: the PC isn't registered (a PC waiting for its owner to link it asks like this
  // every few seconds); otherwise a wrong secret at a registered PC, which nothing legitimate sends. Both count in
  // "anon"; each has its own allowance per address, and past it that address waits (to the hour's end, or the day's).
  // The address is looked at first: a try past its allowance is refused without counting in "anon", so one address
  // can't fill it by finding doors that haven't heard it is waiting.
  async wrong(d, ip, early) {
    if (IP.test(ip || "")) {
      const now = this.clock(), hour = Math.floor(now / HOUR);
      let ips = await this.storage.get("ips");
      if (!ips || ips.date !== d.date) ips = { date: d.date, m: {} };
      const key = ip.slice(0, 16), old = ips.m[key];
      const e = old && old[0] === hour ? old : [hour, 0, 0, old ? old[3] : 0];   // [hour, wrong, early this hour, early today]
      if (early && e[3] >= EARLY_PER_IP_DAY) return this.rest("slow");
      if (early ? e[2] >= EARLY_PER_IP_HOUR : e[1] >= WRONG_PER_IP_HOUR) return this.rest("slow", hourEnds(now));
      if (early) { e[2]++; e[3]++; } else e[1]++;
      ips.m[key] = e;
      await this.storage.put("ips", ips);
    }
    d.anon++;
    if (d.anon >= ANON_DAY) return this.rest("anon");
    return { ok: false, why: "unknown" };
  }

  // What a Relay says happened since it last told: the messages each account sent (subs), and the sessions its PC
  // vouched for, per account (vouched: their cost moves from "pre" to the PC's account, and they stop counting
  // against the visitor's WAIT_PER_SUB). Nonsense is ignored.
  settle(d, owner, subs, vouched) {
    for (const [sub, n] of counts(subs)) if (SUB.test(sub) && Number.isInteger(n) && n > 0 && n <= BLOCK) add(d.sub, sub, n);
    for (const [sub, n] of counts(vouched)) {
      if (!SUB.test(sub) || !Number.isInteger(n) || n <= 0 || n > BLOCK || sub === owner) continue;   // (the owner prepaid from its share)
      const moved = Math.min(d.pre, n * CLIENT_COST);
      d.pre -= moved;
      add(d.own, owner, moved);
      if ((d.wait[sub] = Math.max(0, (d.wait[sub] || 0) - n)) === 0) delete d.wait[sub];
    }
  }

  // A Relay asks for its next BLOCK of messages, and says what happened since it last told (settle).
  async grant(d, { pcid, owner, subs = {}, vouched = {} }) {
    if (!PCID.test(pcid || "") || !SUB.test(owner || "")) return BAD;
    this.settle(d, owner, subs, vouched);
    const blocked = counts(subs).map(([sub]) => sub).filter(sub => (d.sub[sub] || 0) >= PER_SUB);
    if (d.total + BLOCK - 1 > DAY) return { ...this.rest("resting"), blocked };
    if ((d.own[owner] || 0) + BLOCK > PER_PC) return { ...this.rest("pc"), blocked };
    d.total += BLOCK - 1;
    add(d.own, owner, BLOCK);
    return { ok: true, block: BLOCK, blocked };
  }

  // A Relay tells without asking for messages: when a few vouches are untold, and when its PC goes (gone: the PC is
  // offline, so the next visitors are told so here, for the cost of this one call). Charged to the PC's owner.
  async report(d, { pcid, owner, subs = {}, vouched = {}, gone = false, gen = 0 }) {
    if (!PCID.test(pcid || "") || !SUB.test(owner || "")) return BAD;
    add(d.own, owner, 1);
    this.settle(d, owner, subs, vouched);
    if (gone === true) {
      const row = await this.storage.get("pc:" + pcid);
      if (row && row.sub === owner && (row.gen || 0) === gen) await this.storage.put("pc:" + pcid, { ...row, on: false, seen: this.clock() });
    }
    return { ok: true };
  }

  // A Relay turned away a visitor this Ledger let through (its PC had gone without a word, or too many were waiting
  // there): what the visitor prepaid is given back, so it cost its account the three calls it made (this one
  // included) and nothing to "pre". The owner's prepaid share goes back to the PC's share.
  async away(d, { pcid, sub, offline = false, gen = 0 }) {
    if (!PCID.test(pcid || "") || !SUB.test(sub || "")) return BAD;
    const back = CLIENT_COST - 2, row = await this.storage.get("pc:" + pcid);
    d.total = Math.max(0, d.total - back);
    if (row && row.sub === sub) {
      d.own[sub] = Math.max(1, (d.own[sub] || 0) - back);
      add(d.sub, sub, 1);
    } else {
      d.pre = Math.max(0, d.pre - CLIENT_COST);
      d.sub[sub] = Math.max(1, (d.sub[sub] || 0) - back + 1);
      if ((d.wait[sub] = Math.max(0, (d.wait[sub] || 0) - 1)) === 0) delete d.wait[sub];
    }
    if (offline === true && row && row.on && (row.gen || 0) === gen) await this.storage.put("pc:" + pcid, { ...row, on: false });
    return { ok: true };
  }

  // The owner's login registers a PC (at most PCS_PER_SUB to an account). Registering it again with the same account
  // replaces its secret (a connection already up stays up); another account's pcid is refused. A new PC is offline
  // until it connects.
  async register(d, { sub, pcid, hash }) {
    if (!SUB.test(sub || "") || !PCID.test(pcid || "") || !HASH.test(hash || "")) return BAD;
    if (add(d.sub, sub, 1) > PER_SUB) return this.rest("sub");
    const row = await this.storage.get("pc:" + pcid);
    if (row && row.sub !== sub) return { ok: false, why: "taken" };
    const mine = (await this.storage.get("sub:" + sub)) || [];
    if (!row && mine.length >= PCS_PER_SUB) return { ok: false, why: "many" };
    await this.storage.put("pc:" + pcid, { sub, hash, at: this.clock(), on: row ? !!row.on : false, seen: row ? row.seen || 0 : 0, gen: row ? row.gen || 0 : 0 });
    if (!mine.includes(pcid)) await this.storage.put("sub:" + sub, [...mine, pcid]);
    return { ok: true };
  }

  // Unlink: by the owner's login (sub), or by the PC itself (its secret's hash; a wrong one counts as a wrong try).
  async unregister(d, { sub = null, pcid, hash = null, ip = "" }) {
    if (!PCID.test(pcid || "") || (sub ? !SUB.test(sub) : !HASH.test(hash || ""))) return BAD;
    if (sub && add(d.sub, sub, 1) > PER_SUB) return this.rest("sub");
    const row = await this.storage.get("pc:" + pcid);
    if (!row || !(sub ? row.sub === sub : same(row.hash, hash))) return sub ? { ok: false, why: "unknown" } : this.wrong(d, ip, !row);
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
