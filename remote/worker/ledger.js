// UnderCover Remote's relay: the Ledger, one Durable Object for the whole relay. It keeps the day's budget and the list
// of registered PCs. It is asked once per connection and once per BLOCK of messages, never once per message.
//
// The day (UTC) holds:
//   total  every Durable Object request the relay has cost, a refused call to the Ledger included;
//   pre    what strangers' connections cost that no PC has vouched for yet (all PCs: a count, not a limit);
//   prepc  the same per PC, each held to PRE_PC_DAY;
//   anon   tries at a PC's secret that opened nothing (a wrong secret, or a PC nobody has registered yet);
//   own    per account, what its PCs have cost (all of an account's PCs share one share);
//   sub    per account, what it has cost as a visitor;
//   wait   per account, its connections that reached a PC which hasn't vouched for them (yet);
//   ownwait  per account and address ("<sub>@<16 hex of the address's hash>"), the same at its own PCs
//          (OWN_WAIT_PER_SUB), so its login alone can't spend its PCs' share, nor shut its devices out elsewhere;
//   looks  per account, its lists of its own PCs this hour ([hour, n], LOOKS_PER_HOUR).
// Every call is charged to someone: an account (as a visitor or as an owner) or one of the two ceilings, and each
// has a limit. Every answer that refuses says why; the ones that last a while carry the time they end ("until"),
// and the door stops asking until then.
//
// No single account, and no ordinary use, closes the relay to other accounts:
//   - a visitor is charged its prepaid cost only when its PC can be reached: a PC nobody registered, or one that is
//     offline, costs the account the Ledger's call and nothing more;
//   - there are three kinds of visitor at a PC: its owner, an account the PC has let in within KNOWN_DAYS ("known",
//     learnt from its vouches, at most KNOWN_PER_PC of them), and a stranger. Only strangers are counted in "pre",
//     per PC: strangers at one PC can spend that PC's PRE_PC_DAY and nothing else, and never keep its owner or the
//     people it knows out (they are charged to the PC's share, as its vouches would have charged them);
//   - an account has WAIT_PER_SUB connections a day that no PC vouches for; past that only that account waits. At its
//     own PCs it has OWN_WAIT_PER_SUB of them from each address, apart (each given back by its vouch), and past that
//     it waits there, from that address;
//   - Relays report vouches promptly (every REPORT_AFTER, and when the PC goes), so "pre" empties as people get in.
// Tries at a PC's secret are also counted per address: a few wrong ones an hour at a registered PC, and room for a PC
// waiting to be linked (it asks every few seconds until its owner registers it).
//
// Stored: "day" (the counts), "ips" (the day's tries per address, by a short hash of it), "pc:<pcid>" ({sub, hash,
// at, on, seen, gen, known, key}; known: {tag: day}, tag a short hash of the pcid and the account, never the account;
// key: the PC's public key as its own connection said it, a public value that a new browser takes only as a hint its
// PC's number checks) and "sub:<sub>" (that account's pcids). No tokens, no secret keys, no content.

import { DAY, PER_PC, PER_SUB, PRE_PC_DAY, KNOWN_PER_PC, KNOWN_DAYS, ANON_DAY, WAIT_PER_SUB, OWN_WAIT_PER_SUB, LOOKS_PER_HOUR, BLOCK, PCS_PER_SUB, UNLINK_IDLE_DAYS, CLIENT_COST, PC_COST, WRONG_PER_IP_HOUR, EARLY_PER_IP_HOUR, EARLY_PER_IP_DAY } from "./config.js";

const PCID = /^[0-9a-f]{32}$/, HASH = /^[0-9a-f]{64}$/, SUB = /^[0-9a-f-]{36}$/, IP = /^[0-9a-f]{16,64}$/;
export const KEY = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/;   // 32 bytes in base64url, no padding, the one spelling
const NET = /^([0-9a-f]{16}|-)$/;   // an address as the owner's count holds it (16 hex of its hash; "-": none given)
const BAD = { ok: false, why: "bad" };
const HOUR = 3600e3, DAYMS = 86400e3;

export function dayOf(now) { return new Date(now).toISOString().slice(0, 10); }
export function dayEnds(now) { const d = new Date(now); return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1); }
export function hourEnds(now) { return (Math.floor(now / HOUR) + 1) * HOUR; }

const blank = date => ({ date, total: 0, pre: 0, prepc: {}, anon: 0, own: {}, sub: {}, wait: {}, ownwait: {}, looks: {} });
const add = (map, key, n) => { map[key] = (map[key] || 0) + n; return map[key]; };
const counts = x => Object.entries(x && typeof x === "object" && !Array.isArray(x) ? x : {});
// What a PC's "known" list holds for an account: 16 hex of SHA-256 over the pcid and the account.
async function tag(pcid, sub) {
  const h = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(pcid + ":" + sub)));
  return [...h.slice(0, 8)].map(b => b.toString(16).padStart(2, "0")).join("");
}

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
    const fn = { connect: this.connect, pcCheck: this.pcCheck, grant: this.grant, report: this.report, away: this.away, register: this.register, unregister: this.unregister, pcs: this.pcs, key: this.key }[op];
    const d = await this.load();
    d.total++;   // this call is a Durable Object request, whatever the answer
    // A report or a turned-away visitor only settles and gives back (nothing new gets in), so they are taken even when
    // the day is over.
    const late = d.total > DAY && op !== "report" && op !== "away";
    if (late && op === "grant" && SUB.test(ask.owner || "")) await this.settle(d, ask.owner, ask.pcid, ask.subs, ask.vouched);   // told, though refused
    const answer = !fn ? BAD : late ? this.rest("resting") : await fn.call(this, d, ask);
    await this.storage.put("day", d);
    return new Response(JSON.stringify(answer), { headers: { "Content-Type": "application/json" } });
  }

  async load() {
    const today = dayOf(this.clock());
    if (!this.day) this.day = await this.storage.get("day") || null;
    if (!this.day || this.day.date !== today) this.day = blank(today);
    for (const [k, v] of Object.entries(blank(today))) if (!(k in this.day)) this.day[k] = v;   // a day stored by an older build
    if (typeof this.day.pre !== "number") this.day.pre = 0;
    return this.day;
  }

  rest(why, until = dayEnds(this.clock())) { return { ok: false, why, until }; }

  // A connection is about to reach a Relay; the door has checked its ticket. A visitor's call is charged to its
  // account; when its PC can be reached, it is also charged there and then for everything it can cost before the PC
  // vouches for it. The PC's own owner is charged to the PC's share instead, never to "pre" or its waits, so other
  // accounts can't keep an owner from their own PC; an account the PC knows is charged to the PC's share too (what
  // its vouch would have moved there), and to its own waits; only a stranger is counted in that PC's "pre". The
  // answer's lane (own, known, pre) goes to the Relay, which keeps their waiting places apart. A PC's must still be
  // registered with the secret its pass was made for, and is charged to its owner. The owner's own connections that
  // no PC has vouched for are held to OWN_WAIT_PER_SUB a day from each address (ip: the door's hash of the wide
  // address), apart from everyone else's (a vouch gives one back): their login alone can list their PCs, so this is
  // what someone signed in to their Discord can spend there, and only from where they are.
  async connect(d, { role, pcid, sub, hash, ip }) {
    if (!SUB.test(sub || "") || !PCID.test(pcid || "")) return BAD;
    if (role === "c") {
      const row = await this.storage.get("pc:" + pcid);
      // a pcid nobody registered: charged to the account and counted per address too (as a try at a PC waiting to be
      // linked), so a login can't spend the day on made-up PCs from one place
      if (!row) { add(d.sub, sub, 1); return this.wrong(d, ip, true, false); }
      // The owner at their own PC is never refused for the account's share as a visitor: anything its login does
      // anywhere spends that share, so it would shut the owner out everywhere. Their own connections are held by
      // OWN_WAIT_PER_SUB per address and the PCs' share instead.
      if (add(d.sub, sub, 1) > PER_SUB && row.sub !== sub) return this.rest("sub");
      if (!row.on) return { ok: false, why: "offline", seen: row.seen || 0 };
      const more = CLIENT_COST - 1;
      if (row.sub === sub) {   // the owner, at their own PC
        const where = sub + "@" + (IP.test(ip || "") ? ip.slice(0, 16) : "-");
        if ((d.ownwait[where] || 0) >= OWN_WAIT_PER_SUB) return this.rest("own");
        if (d.total + more > DAY) return this.rest("resting");
        if ((d.own[sub] || 0) + more > PER_PC) return this.rest("pc");
        d.total += more;
        add(d.own, sub, more);
        add(d.ownwait, where, 1);
        return { ok: true, lane: "own" };
      }
      const known = await this.knows(row, pcid, sub);
      if ((d.wait[sub] || 0) >= WAIT_PER_SUB) return this.rest("wait");
      if (d.total + more > DAY) return this.rest("resting");
      // (the owner's share, full: refused without a time, so the door doesn't remember it against this visitor's
      // own account, which may own a PC of its own)
      if (known && (d.own[row.sub] || 0) + CLIENT_COST > PER_PC) return { ok: false, why: "pc" };
      if (!known && (d.prepc[pcid] || 0) + CLIENT_COST > PRE_PC_DAY) return this.rest("pre");
      if (d.sub[sub] + more > PER_SUB) return this.rest("sub");
      d.total += more;
      d.sub[sub] += more;
      add(d.wait, sub, 1);
      if (known) { add(d.own, row.sub, CLIENT_COST); return { ok: true, lane: "known" }; }
      d.pre += CLIENT_COST;
      add(d.prepc, pcid, CLIENT_COST);
      return { ok: true, lane: "pre" };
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

  // Has this PC let this account in within KNOWN_DAYS?
  async knows(row, pcid, sub) {
    const day = row && row.known && typeof row.known === "object" ? row.known[await tag(pcid, sub)] : undefined;
    return Number.isInteger(day) && day > Math.floor(this.clock() / DAYMS) - KNOWN_DAYS;
  }

  // The accounts a PC has just let in are known there from today (the latest KNOWN_PER_PC, none older than
  // KNOWN_DAYS). Only for the PC's own owner's word.
  async learn(pcid, owner, subs) {
    const row = await this.storage.get("pc:" + pcid);
    if (!row || row.sub !== owner) return;
    const today = Math.floor(this.clock() / DAYMS), old = row.known && typeof row.known === "object" ? row.known : {};
    const known = Object.fromEntries(Object.entries(old).filter(([, day]) => Number.isInteger(day) && day > today - KNOWN_DAYS));
    for (const sub of subs) known[await tag(pcid, sub)] = today;
    const kept = Object.entries(known).sort((a, b) => b[1] - a[1]).slice(0, KNOWN_PER_PC);
    if (JSON.stringify(Object.fromEntries(kept)) === JSON.stringify(old)) return;
    await this.storage.put("pc:" + pcid, { ...row, known: Object.fromEntries(kept) });
  }

  // A try that opened nothing. early: the PC isn't registered (a PC waiting for its owner to link it asks like this
  // every few seconds); otherwise a wrong secret at a registered PC, which nothing legitimate sends. Both count in
  // "anon"; each has its own allowance per address, and past it that address waits (to the hour's end, or the day's).
  // The address is looked at first: a try past its allowance is refused without counting in "anon", so one address
  // can't fill it by finding doors that haven't heard it is waiting.
  async wrong(d, ip, early, anon = true) {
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
    if (!anon) return { ok: false, why: "unknown" };   // (a login's: charged to its account, not to the ceiling)
    d.anon++;
    if (d.anon >= ANON_DAY) return this.rest("anon");
    return { ok: false, why: "unknown" };
  }

  // What a Relay says happened since it last told: the messages each account sent (subs), and the sessions its PC
  // vouched for, per account (vouched: a stranger's as its account, "k:" and the account for one that came in as
  // known, the account, "@" and its address for the owner's own). A stranger's cost moves from "pre" to the PC's
  // account (a known one's is there already); both stop counting against the visitor's WAIT_PER_SUB, and both are
  // known at this PC from today. The owner's own sessions (prepaid from its share) only give their connections back to
  // that address's OWN_WAIT_PER_SUB. Nonsense is ignored.
  async settle(d, owner, pcid, subs, vouched) {
    // (the owner's own messages at their PC are paid from the PCs' share, by the grants: not their share as a visitor)
    for (const [sub, n] of counts(subs)) if (sub !== owner && SUB.test(sub) && Number.isInteger(n) && n > 0 && n <= BLOCK) add(d.sub, sub, n);
    const learnt = [];
    for (const [key, n] of counts(vouched)) {
      const known = key.startsWith("k:"), [sub, net = null] = (known ? key.slice(2) : key).split("@");
      if (!SUB.test(sub) || !Number.isInteger(n) || n <= 0 || n > BLOCK) continue;
      if (sub === owner) {   // (prepaid from its share: only its address's unvouched count comes down)
        const where = sub + "@" + net;
        if (!known && NET.test(net || "") && (d.ownwait[where] = Math.max(0, (d.ownwait[where] || 0) - n)) === 0) delete d.ownwait[where];
        continue;
      }
      if (net !== null) continue;   // (only an owner's comes with an address)
      if (!known) {
        const moved = Math.min(d.pre, d.prepc[pcid] || 0, n * CLIENT_COST);
        const left = (d.prepc[pcid] || 0) - moved;
        d.pre -= moved;
        if (left > 0) d.prepc[pcid] = left; else delete d.prepc[pcid];
        add(d.own, owner, moved);
      }
      if ((d.wait[sub] = Math.max(0, (d.wait[sub] || 0) - n)) === 0) delete d.wait[sub];
      if (!learnt.includes(sub)) learnt.push(sub);
    }
    if (learnt.length && PCID.test(pcid || "")) await this.learn(pcid, owner, learnt);
  }

  // A Relay asks for its next BLOCK of messages, and says what happened since it last told (settle).
  async grant(d, { pcid, owner, subs = {}, vouched = {} }) {
    if (!PCID.test(pcid || "") || !SUB.test(owner || "")) return BAD;
    await this.settle(d, owner, pcid, subs, vouched);
    // (never the PC's owner: its sessions at its own PC are paid from the PCs' share, which this grant charges)
    const blocked = counts(subs).map(([sub]) => sub).filter(sub => sub !== owner && (d.sub[sub] || 0) >= PER_SUB);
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
    await this.settle(d, owner, pcid, subs, vouched);
    if (gone === true) {
      const row = await this.storage.get("pc:" + pcid);
      if (row && row.sub === owner && (row.gen || 0) === gen) await this.storage.put("pc:" + pcid, { ...row, on: false, seen: this.clock() });
    }
    return { ok: true };
  }

  // A Relay turned away a visitor this Ledger let through (its PC had gone without a word, or too many were waiting
  // there): what the visitor prepaid is given back, so it cost its account the three calls it made (this one
  // included) and nothing to "pre". The owner's prepaid share goes back to the PC's share, and so does a known
  // visitor's (lane: what the Ledger answered it at connect, carried by the Relay). An owner's unvouched count is not
  // given back: a connection turned away there (its own lane's places all taken) would otherwise cost nothing to repeat.
  async away(d, { pcid, sub, offline = false, gen = 0, lane = "pre" }) {
    if (!PCID.test(pcid || "") || !SUB.test(sub || "")) return BAD;
    const back = CLIENT_COST - 2, row = await this.storage.get("pc:" + pcid);
    d.total = Math.max(0, d.total - back);
    if (row && row.sub === sub) {
      d.own[sub] = Math.max(1, (d.own[sub] || 0) - back);
      add(d.sub, sub, 1);
    } else {
      if (lane === "known" && row) d.own[row.sub] = Math.max(0, (d.own[row.sub] || 0) - CLIENT_COST);
      else {
        d.pre = Math.max(0, d.pre - CLIENT_COST);
        if ((d.prepc[pcid] = Math.max(0, (d.prepc[pcid] || 0) - CLIENT_COST)) === 0) delete d.prepc[pcid];
      }
      d.sub[sub] = Math.max(1, (d.sub[sub] || 0) - back + 1);
      if ((d.wait[sub] = Math.max(0, (d.wait[sub] || 0) - 1)) === 0) delete d.wait[sub];
    }
    if (offline === true && row && row.on && (row.gen || 0) === gen) await this.storage.put("pc:" + pcid, { ...row, on: false });
    return { ok: true };
  }

  // The owner's login registers a PC (at most PCS_PER_SUB to an account). A pcid that is registered already takes
  // only the same account with the same secret (a PC's secret is made with its pcid and goes with it when it is
  // unlinked, so its own Link always shows the same one): that keeps the PC as it is, its key too (the same PC, and
  // its connection has said it already). Anything else is "taken". A new PC is offline until it connects.
  async register(d, { sub, pcid, hash }) {
    if (!SUB.test(sub || "") || !PCID.test(pcid || "") || !HASH.test(hash || "")) return BAD;
    if (add(d.sub, sub, 1) > PER_SUB) return this.rest("sub");
    const row = await this.storage.get("pc:" + pcid);
    if (row && (row.sub !== sub || !same(row.hash, hash))) return { ok: false, why: "taken" };
    const mine = (await this.storage.get("sub:" + sub)) || [];
    if (!row && mine.length >= PCS_PER_SUB) return { ok: false, why: "many" };
    await this.storage.put("pc:" + pcid, { sub, hash, at: this.clock(), on: row ? !!row.on : false, seen: row ? row.seen || 0 : 0, gen: row ? row.gen || 0 : 0, ...(row && row.known ? { known: row.known } : {}), ...(row && row.key ? { key: row.key } : {}) });   // (its people stay known)
    if (!mine.includes(pcid)) await this.storage.put("sub:" + sub, [...mine, pcid]);
    return { ok: true };
  }

  // An account's own PCs, for a browser of theirs that isn't added to them yet: [{pcid, on, seen, key}], seen when it
  // was last seen, in ms cut to its UTC day (0: never), key null when its connection hasn't said one (an older app).
  // LOOKS_PER_HOUR of them an hour. An answered list is charged to the account's PCs' share, not its share as a
  // visitor (which its login can spend anywhere: that mustn't keep a new browser of the owner's from its PCs); a
  // refused one to its share as a visitor, so asking past the limit can't spend what its PCs and its own connections
  // live on.
  async pcs(d, { sub }) {
    if (!SUB.test(sub || "")) return BAD;
    const now = this.clock(), hour = Math.floor(now / HOUR), e = d.looks[sub];
    const n = Array.isArray(e) && e[0] === hour ? e[1] : 0;
    if (n >= LOOKS_PER_HOUR) { add(d.sub, sub, 1); return this.rest("looks", hourEnds(now)); }
    if ((d.own[sub] || 0) + 1 > PER_PC) return this.rest("pc");
    add(d.own, sub, 1);
    d.looks[sub] = [hour, n + 1];
    const pcs = [];
    for (const pcid of (await this.storage.get("sub:" + sub)) || []) {
      const row = PCID.test(pcid) ? await this.storage.get("pc:" + pcid) : null;
      if (!row || row.sub !== sub) continue;
      pcs.push({ pcid, on: !!row.on, seen: row.seen > 0 ? Math.floor(row.seen / DAYMS) * DAYMS : 0, key: KEY.test(row.key || "") ? row.key : null });
    }
    return { ok: true, pcs };
  }

  // A PC's connection says its public key (its Relay tells, once per connection). Only the PC's current connection
  // (gen) under its owner; written only when it changes. Charged to the owner.
  async key(d, { pcid, owner, gen = 0, k }) {
    if (!PCID.test(pcid || "") || !SUB.test(owner || "") || !KEY.test(k || "")) return BAD;
    add(d.own, owner, 1);
    const row = await this.storage.get("pc:" + pcid);
    if (!row || row.sub !== owner || (row.gen || 0) !== gen) return { ok: false, why: "unknown" };
    if (row.key !== k) await this.storage.put("pc:" + pcid, { ...row, key: k });
    return { ok: true };
  }

  // Unlink: by the PC itself (its secret's hash; a wrong one counts as a wrong try), or by the owner's login with that
  // hash too (the browser that linked it keeps it). The login alone unlinks only a PC that has been offline and unseen
  // for UNLINK_IDLE_DAYS (a PC that is gone for good).
  async unregister(d, { sub = null, pcid, hash = null, ip = "" }) {
    if (!PCID.test(pcid || "") || (sub ? !SUB.test(sub) || (hash !== null && !HASH.test(hash)) : !HASH.test(hash || ""))) return BAD;
    if (sub && add(d.sub, sub, 1) > PER_SUB) return this.rest("sub");
    const row = await this.storage.get("pc:" + pcid);
    const idle = r => !r.on && Math.max(r.seen || 0, r.at || 0) < this.clock() - UNLINK_IDLE_DAYS * DAYMS;
    if (sub && (!row || row.sub !== sub || !(hash !== null ? same(row.hash, hash) : idle(row)))) return { ok: false, why: "unknown" };
    if (!sub && (!row || !same(row.hash, hash))) return this.wrong(d, ip, !row);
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
