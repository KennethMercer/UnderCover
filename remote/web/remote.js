// UnderCover Remote's shell: the page at https://goundercover.app once someone signs in. It shows the PCs this
// browser is linked to, links a new one from a /link# address, and opens one: a session through the relay
// (session.js), then the PC's own page in a sealed frame (host.js), with a thin bar above it.
//
// Off the real site it does nothing but say so (CI-97). Everything a PC or the relay says reaches the screen as text
// (textContent), never as markup.

import * as store from "./store.js";
import * as auth from "./auth.js";
import * as door from "./door.js";
import { Session } from "./session.js";
import { SealedFrame, FrameError, pickFolder } from "./host.js";

// The sign-in is offered on the public page (false: only /link addresses, which only a PC with Remote can make, and a
// browser that already knows a PC get past the landing page).
const LIVE = true;
const LINK_KEY = "uc-remote-link";
const LINK_WAIT_MS = 30000;   // a just-linked PC that isn't on the relay yet is asked again after 30 s, then 60, then 90
// the link the person chose Continue for, before a sign-in: only that carries a link out afterwards, never a plain
// Sign in (the maintainers' notes, CounterIntelligence, CI-105)
const LINK_GO = "uc-remote-link-go";
const $ = id => document.getElementById(id);
const say = (el, text) => { el.textContent = text; };

function show(id, on = true) { const el = $(id); if (el) el.hidden = !on; }

// ---- the /link# address: {pcid}.{PC key, base64url}.{code}[.{sha256 of the PC's secret, hex}]

export function parseLink(fragment) {
  const m = /^#?([0-9a-f]{32})\.([A-Za-z0-9_-]{43})\.([A-Za-z0-9_-]{16,64})(?:\.([0-9a-f]{64}))?$/.exec(fragment || "");
  if (!m) return null;
  const raw = atob(m[2].replace(/-/g, "+").replace(/_/g, "/") + "=");
  const key = Uint8Array.from(raw, c => c.charCodeAt(0));
  if (key.length !== 32 || key.every(b => b === 0)) return null;
  return { pcid: m[1], key, code: m[3], hash: m[4] || null, fragment: m[0].replace(/^#/, "") };
}

function pendingLink() {
  const l = parseLink(sessionStorage.getItem(LINK_KEY) || "");
  return l;
}

function deviceName() {
  const ua = navigator.userAgent;
  const os = /Android/.test(ua) ? "Android" : /iPhone|iPad|iPod/.test(ua) ? "iPhone" : /Mac OS X/.test(ua) ? "Mac"
           : /Windows/.test(ua) ? "Windows" : /Linux/.test(ua) ? "Linux" : "a browser";
  const br = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome" : /Safari\//.test(ua) ? "Safari" : "";
  return br ? `${br} on ${os}` : os;
}

function ago(ms) {
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 90) return "just now";
  if (s < 5400) return `${Math.round(s / 60)} minutes ago`;
  if (s < 129600) return `${Math.round(s / 3600)} hours ago`;
  return `${Math.round(s / 86400)} days ago`;
}

// What a refusal means to the person looking at the screen.
function plain(err) {
  const k = err && err.kind;
  if (k === "offline") {
    const seen = err.detail && Number.isFinite(err.detail.seen) && err.detail.seen > 0 ? ` It was last online ${ago(err.detail.seen)}.` : "";
    return "This PC is off, asleep or not running UnderCover." + seen;
  }
  return ({
    unknown: "The relay doesn't know this PC any more. It may have been unlinked at the PC.",
    full: "This PC has as many visitors as it takes right now. Try again in a moment.",
    busy: "This PC is busy with another connection from you. Close it first.",
    replaced: "This PC was opened somewhere else.",
    dropped: "The PC ended the session.",
    timeout: "The PC didn't answer in time.",
    resting: "Remote is resting for today: the relay's free allowance is used up.",
    "owner-share": "This PC's owner has used their share of Remote for today.",
    "visitor-share": "You've used your share of Remote for today.",
    tries: "Too many connections that didn't finish today. Remote opens again after midnight UTC.",
    door: "The relay didn't let this connection in. Try again.",
    version: err.message,
    refused: err.message,
  })[k] || (err && err.message) || "Something went wrong.";
}

// ---- the screens

const ui = { frame: null, current: null, saveTimer: null, wait: {},   // wait: pcid -> {at, backoff}, a dark PC not asked again at once
             mine: null, ask: null,     // mine: {who, at, pcs, late}, the account's own PCs as the relay listed them (late: said when it couldn't); ask: the one ask in hand
             look: null, looks: 0 };    // look: the wait before the list is asked for again (lookAgain); looks: how many of those this page has made
const MINE_MS = 60000;
const LOOKS = [4, 8, 15, 30, 60];   // seconds before each look while a PC is still being linked; then no more (the relay answers 30 an hour)

async function renderList() {
  const who = auth.who();
  const pcs = await store.pcs();
  const link = pendingLink();
  const anything = LIVE || who || pcs.length || link;
  show("app", !!anything);
  document.body.classList.toggle("has-pcs", pcs.length > 0);
  if (!anything) return;
  show("signed-out", !who);
  show("signed-in", !!who);
  show("linking", !!link);
  if (link) say($("linking-what"), (link.hash ? "Link this PC to your Discord account. This makes you its owner." : "Add this browser as one of your devices.") +
                 " Continue only if you made this link at your own PC just now.");
  if (!who) return;
  say($("who"), who.name || "your Discord account");
  const list = $("pcs");
  list.replaceChildren();
  show("asking", !!ui.ask);
  for (const p of pcs) {
    const li = document.createElement("li");
    li.className = "pc";
    const name = document.createElement("b");
    name.textContent = pcTitle(p);
    const meta = document.createElement("span");
    meta.className = "pc-meta";
    meta.textContent = [p.owner ? "Yours" : p.person ? `Shared with you as ${p.person}` : "", !p.label && p.pcName ? "named by the PC" : "",
                        p.seen ? `opened ${ago(p.seen)}` : ""].filter(Boolean).join(" · ");
    const open = document.createElement("button");
    open.className = "btn primary";
    open.textContent = "Open";
    open.addEventListener("click", () => openPc(p));
    const more = document.createElement("details");
    more.className = "pc-more";
    const sum = document.createElement("summary");
    sum.textContent = "More";
    const rename = document.createElement("button");
    rename.className = "btn";
    rename.textContent = "Rename here";
    rename.addEventListener("click", async () => {
      const n = prompt("A name for this PC, on this browser only:", p.label || "");   // (never the PC's own words as a default)
      if (n !== null) { await store.savePc({ ...p, label: n.trim().slice(0, 60) }); renderList(); }
    });
    const forget = document.createElement("button");
    forget.className = "btn";
    const unlinks = p.registered && !!p.hash;   // linked from here, and this browser can show the relay the PC's word for it
    forget.textContent = unlinks ? "Unlink from Discord" : "Forget on this browser";
    forget.addEventListener("click", async () => {
      if (!unlinks) {
        const still = p.registered ? " It stays linked to your Discord account: unlink it at the PC, in SafeHouse, Settings." : "";
        // (the PC still lists this browser after a Forget here, and takes no ask from one it lists)
        const back = p.owner ? "To add this browser again, remove it at the PC first (SafeHouse, Settings, UnderCover Remote), then ask from here."
          : "To come back you'll need a new link from the PC.";
        if (confirm(`Forget this PC on this browser? ${back}${still}`)) { await store.forgetPc(p.pcid); renderList(); }
        return;
      }
      // linked to the Discord account from here: unlinked at the relay too, so it doesn't keep one of the account's places
      if (!confirm("Forget this PC and unlink it from your Discord account? To use it again, choose Link to Discord on the PC.")) return;
      try {
        const token = await auth.token();
        if (!token) throw new Error("You're signed out.");
        await door.unregister(token, p.pcid, p.hash);
        ui.mine = null;
      } catch (e) {
        // refused: the relay takes no unlink from this browser (its hash isn't that PC's any more), so it is the PC's to do
        const why = e.kind === "refused" ? "Unlink it at the PC: SafeHouse, Settings, UnderCover Remote." : `The relay couldn't unlink it. (${e.message})`;
        if (!confirm(`${why} Forget it on this browser anyway?`)) return;
      }
      await store.forgetPc(p.pcid);
      renderList();
    });
    more.append(sum, rename, forget);
    li.append(name, meta, open, more);
    list.appendChild(li);
  }
  // the account's own PCs that this browser isn't added to. Until the relay has answered (or couldn't), nothing is said
  // of having none
  const turn = ui.turn = {};
  if (!pcs.length) show("no-pcs", false);
  const mine = await myPcs(who);
  if (ui.turn !== turn) return;   // (the list was drawn again meanwhile)
  const others = mine.filter(m => !pcs.some(p => p.pcid === m.pcid));
  for (const m of others) list.appendChild(notAdded(m));
  document.body.classList.toggle("has-pcs", pcs.length + others.length > 0);
  show("no-pcs", pcs.length + others.length === 0);
  say($("list-late"), ui.mine.late);
  show("list-late", !!ui.mine.late);
  show("own-none", pcs.length > 0 && !others.length && !pcs.some(p => p.owner));   // only friends' PCs here
  lookAgain(others);
}

// The PCs this account linked, from the relay: asked at most once a minute. A list that can't be had is no list.
async function myPcs(who) {
  if (ui.mine && ui.mine.who === who.sub && Date.now() - ui.mine.at < MINE_MS) return ui.mine.pcs;
  let pcs = [], late = "";
  try { const token = await auth.token(); if (token) pcs = await door.pcs(token); } catch (e) { late = listLate(e); }   // (the list goes without)
  ui.mine = { who: who.sub, at: Date.now(), pcs, late };
  return pcs;
}

const listLate = e => e.kind === "refused" ? e.message : "The relay can't list your other PCs right now. Try again in a while.";
const SHUT = ["slow", "resting", "sub", "pc"];   // the relay's allowances: asking again soon gets the same answer

// A PC the relay knows only since a moment ago: no key said, and never yet gone offline (the relay notes the day when a PC
// goes). Its Link is most likely still finishing. An older UnderCover says no key either, but has mostly been offline once.
const beingLinked = m => !m.key && !m.seen;

// While a listed PC is being linked, the list is asked for again by itself, a few times (LOOKS), so its button appears
// without a reload. It only lists: every ask and every open is still a press.
function lookAgain(others) {
  const me = ui.look = {}, from = ui.mine;
  if (ui.looks >= LOOKS.length || !others.some(beingLinked)) return;
  const stale = () => ui.look !== me || ui.mine !== from || !!ui.ask || document.body.classList.contains("in-pc");   // (drawn again since, signed out, or busy: the next drawing looks)
  const look = async () => {
    if (stale()) return;
    if (document.hidden) return document.addEventListener("visibilitychange", look, { once: true });
    ui.looks++;
    let pcs = null, late = "";
    try { const token = await auth.token(); if (token) pcs = await door.pcs(token); }
    catch (e) { late = listLate(e); if (SHUT.includes(e.kind)) ui.looks = LOOKS.length; }   // (the list on screen stays)
    if (stale()) return;
    const told = l => JSON.stringify(l.map(m => [m.pcid, m.on, !!m.key, m.seen]));
    const same = !pcs || told(pcs) === told(from.pcs);
    ui.mine = { ...from, at: Date.now(), pcs: pcs || from.pcs, late };
    if (!late) show("list-late", false);   // (drawn after a look that failed: answered now, also when nothing else changed)
    if (same && ui.looks < LOOKS.length) lookAgain(others);
    else renderList();
  };
  setTimeout(look, LOOKS[ui.looks] * 1000);
}

function notAdded(m) {
  const li = document.createElement("li");
  li.className = "pc not-added";
  const name = document.createElement("b"), meta = document.createElement("span");
  name.textContent = m.on ? "Your PC (online)" : "Your PC (offline)";
  meta.className = "pc-meta";
  meta.textContent = "This browser isn't added yet." + (beingLinked(m) && ui.looks < LOOKS.length
    ? ` Linking that PC right now? This changes by itself in a moment. If not, ${m.on ? "update" : "start"} UnderCover on it.`
    : !m.on ? " Start UnderCover on that PC, then look here again."
    : m.key ? "" : " Update UnderCover on that PC, or choose Link to Discord there.");
  li.append(name, meta);
  if (m.on && m.key && !ui.ask) {   // (one ask at a time: Start over ends it)
    const b = document.createElement("button");
    b.className = "btn primary";
    b.textContent = "Ask to add this browser";
    b.addEventListener("click", () => askPc(m));
    li.append(b);
  }
  return li;
}

// ---- asking to be added (the maintainers' notes, Remote, Approving a new browser). The PC's key came from the relay, so it
// is only a hint: it stays in ui.ask, never in the store, until the owner has typed the number on a device that is in,
// that device has said so, and the person here presses Open it. Every ask and every open is a press: nothing is tried again.

function endAsk() {
  if (ui.ask) clearInterval(ui.ask.tick);
  ui.ask = null;
  say($("ask-number"), "");
  show("asking", false);
}

function askSays(text, number = null) {
  say($("ask-say"), text);
  say($("ask-open-say"), "");
  say($("ask-number"), number ? `${number.slice(0, 3)} ${number.slice(3)}` : "");
  show("ask-number", !!number);
  show("ask-how", !!number);
  show("ask-open", !!number);
  if (!number) say($("ask-left"), "");
}

async function askPc(m) {
  endAsk();   // (an earlier number leaves the screen before anything else)
  const a = ui.ask = { pcid: m.pcid, key: m.key, tick: null, until: 0 };
  show("asking", true);
  askSays("Asking your PC…");
  renderList();
  $("asking").scrollIntoView({ block: "nearest" });
  let s = null;
  try {
    const token = await auth.token();
    if (!token) throw new Error("You're signed out. Sign in and ask again.");
    const device = await store.deviceKey();
    const proof = await door.assertion(token, m.pcid, device.pub);
    const got = await connect(m.pcid, m.key);
    s = got.s;
    if (ui.ask !== a) return s.close();   // (Start over was pressed meanwhile: nothing is asked)
    if (!got.hello.enrol) throw new Error("That PC says it has this browser already. Remove it there first (SafeHouse, Settings, UnderCover Remote), then ask again.");
    if (!got.hello.ask) throw new Error("That PC isn't taking new browsers this way right now. On the PC, open SafeHouse, Settings, UnderCover Remote.");
    const { number, left } = await s.ask({ proof, name: deviceName() });
    if (ui.ask !== a) return;
    a.until = Date.now() + left * 1000;
    askSays("On your PC, or on a device you've already added, open UnderCover and type this number:", number);
    const count = () => {
      const t = Math.ceil((a.until - Date.now()) / 1000);
      if (t <= 0) { clearInterval(a.tick); a.key = null; return askSays("That number has run out. Start over to ask again."); }
      say($("ask-left"), `Good for another ${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}.`);
    };
    count();
    a.tick = setInterval(count, 1000);
  } catch (e) {
    if (s) s.close();
    if (ui.ask === a) { a.key = null; askSays(`This browser wasn't added. ${plain(e)}`); }
  }
}

const NOT_REACHED = ["offline", "door", "down", "slow", "timeout"];   // the relay's or the network's endings before any handshake
async function openAsked() {
  const a = ui.ask;
  if (!a || !a.key || a.opening) return;
  a.opening = true;
  $("ask-open-go").disabled = true;
  say($("ask-open-say"), "");
  let s = null;
  try {
    const got = await connect(a.pcid, a.key);
    s = got.s;
    if (ui.ask !== a) return s.close();
    if (got.hello.enrol) {   // (the number on the screen still stands for this key and no other)
      s.close();
      say($("ask-open-say"), "Not added yet. Type the number there first, then press Open it.");
      return;
    }
    if (!got.hello.owner) throw new Error("That PC answered as somebody else's.");
    const pc = await store.savePc({ pcid: a.pcid, key: a.key, pcName: got.hello.pc, person: got.hello.person, owner: true, seen: Date.now() });
    endAsk();
    s = null;   // openPc owns the session now
    await openPc(pc, { s: got.s, hello: got.hello });
  } catch (e) {
    if (s) s.close();
    if (ui.ask !== a || !a.key) return;
    // nothing answered with the hinted key: the number still stands for it, so Open it may be pressed again within its time
    if (NOT_REACHED.includes(e.kind)) return say($("ask-open-say"), `It didn't open. ${plain(e)} The number still counts: press Open it again in a moment.`);
    clearInterval(a.tick);
    a.key = null;
    askSays(`It didn't open. ${plain(e)} Start over to ask again.`);
  } finally {
    a.opening = false;
    $("ask-open-go").disabled = false;
  }
}

function status(text, state = "busy") {
  say($("pc-state"), text);
  $("pc-bar").dataset.state = state;
  if (state === "ended") say($("pc-gone-why"), text);   // the panel under the bar says it in full
}

// A PC's name as the shell shows it: the person's own name for it, or the PC's name for itself, quoted as its words
function pcTitle(p) {
  const own = typeof p.pcName === "string" ? p.pcName.replace(/\p{Cf}/gu, "").slice(0, 40) : "";
  return p.label || (own ? `“${own}”` : "UnderCover PC");
}

// Try again, in the bar and in the ended panel: offered together or not at all
function retryable(on) {
  show("pc-retry", on);
  show("pc-gone-retry", on);
}

function enterPc(label) {
  document.body.classList.add("in-pc");
  show("pc", true);
  say($("pc-name"), label || "UnderCover PC");
  retryable(false);
  show("pc-link", false);
}

function leavePc() {
  if (ui.frame) { const f = ui.frame; ui.frame = null; f.end(new Error("closed"), true); }
  ui.current = null;
  document.body.classList.remove("in-pc");
  show("pc", false);
  renderList();
}

// A session to a PC: a ticket, the socket, the handshake. A refusal at the door (often a ticket from the other
// address family) gets one retry with a new ticket. wait: keep trying while the PC is offline (just linked).
async function connect(pcid, pcKey, { wait = false } = {}) {
  const device = await store.deviceKey();
  let doorTries = 0, offlineTries = 0;
  for (;;) {
    const token = await auth.token();
    if (!token) throw Object.assign(new Error("Sign in again."), { kind: "signin" });
    const t = await door.ticket(token, pcid);
    const s = Session.open({ relay: door.RELAY_WS, pcid, ticket: t, pcKey, device });
    try { return { s, hello: await s.hello, device, token }; }
    catch (e) {
      if (e.kind === "door" && doorTries++ < 1) continue;
      // just linked, the PC may not be on the relay yet; each offline try costs the account one request at the relay,
      // so the waits start at 30 s and grow (30, 60, 90 s)
      if (e.kind === "offline" && wait && offlineTries < 3) { offlineTries++; status("Waiting for your PC to come online…"); await new Promise(r => setTimeout(r, LINK_WAIT_MS * offlineTries)); continue; }
      throw e;
    }
  }
}

async function openPc(p, ready = null) {
  enterPc(pcTitle(p));
  ui.current = p;
  // A dark PC isn't asked again at once (CI-98): within its wait, Open and Try again say so instead of connecting.
  const w = ui.wait[p.pcid];
  if (!ready && w && Date.now() < w.at) {
    status(`Your PC was offline a moment ago. Try again in ${Math.ceil((w.at - Date.now()) / 1000)} s.`, "ended");
    retryable(true);
    return;
  }
  status("Connecting…");
  let s = null, owned = false;   // owned: the frame took the session; until then a failure closes it here
  try {
    const got = ready || await connect(p.pcid, p.key);
    s = got.s;
    const hello = got.hello;
    if (hello.enrol) {
      throw Object.assign(new Error("This PC doesn't know this browser any more. Ask the PC for a new link."), { kind: "refused" });
    }
    await store.savePc({ ...p, pcName: hello.pc, person: hello.person, owner: hello.owner, seen: Date.now() });
    say($("pc-name"), pcTitle({ ...p, pcName: hello.pc }));
    status("Loading the page…");
    const vr = await fetch("/versions.json", { cache: "no-store", credentials: "omit" });
    const hash = pickFolder(vr.ok ? await vr.json() : null, hello.app);
    const pr = await fetch(`/v/${hash}/page.txt`, { credentials: "omit" });
    if (!pr.ok) throw new FrameError("The page for this version didn't load. Try again.");
    const page = await pr.text();
    const saved = await store.saved(p.pcid);
    if (ui.current !== p) { s.close(); return; }
    delete ui.wait[p.pcid];
    status(hello.owner ? "Connected" : `Connected as ${hello.person}`, "open");
    ui.frame = new SealedFrame({ parent: $("pc-frame"), session: s, hash, page, hello, saved, on: {
      store(data) { clearTimeout(ui.saveTimer); ui.saveTimer = setTimeout(() => store.save(p.pcid, data).catch(() => {}), 500); },
      open(url) { offerLink(url); },
      end(err) {
        ui.frame = null;
        if (ui.current !== p) return;
        status(err && err.message !== "closed" ? plain(err) : "The session ended.", "ended");
        retryable(true);
      },
    } });
    owned = true;
  } catch (e) {
    if (s && !owned) s.close();
    if (e.kind === "offline") {   // longer each time, per PC
      const backoff = Math.min(((ui.wait[p.pcid] || {}).backoff || 5000) * 2, 120000);
      ui.wait[p.pcid] = { at: Date.now() + backoff, backoff };
    }
    if (e.kind === "signin") return leavePc();
    if (ui.current !== p) return;
    status(plain(e), "ended");
    retryable(true);
  }
}

function offerLink(url) {
  let u;
  try { u = new URL(url); } catch { return; }
  say($("pc-link-host"), u.host);
  $("pc-link-go").href = u.href;
  show("pc-link", true);
}

// ---- linking: register (Link to Discord only), the relay's assertion, a session, ENROL, then straight in

async function finishLink(link) {
  enterPc("Linking…");
  ui.current = link;
  status("Linking this browser to the PC…");
  let got = null;
  try {
    const token = await auth.token();
    if (!token) { leavePc(); return; }
    const had = await store.pc(link.pcid);
    if (link.hash) await door.register(token, link.pcid, link.hash);
    const device = await store.deviceKey();
    const proof = await door.assertion(token, link.pcid, device.pub);
    got = await connect(link.pcid, link.key, { wait: true });
    sessionStorage.removeItem(LINK_KEY);
    let hello = got.hello;
    if (hello.enrol) hello = await got.s.enrol({ code: link.code, proof, name: deviceName() });
    const pc = await store.savePc({ pcid: link.pcid, key: link.key, label: (had && had.label) || "", pcName: hello.pc, person: hello.person, owner: hello.owner, seen: Date.now(),
                                    registered: !!link.hash || !!(had && had.registered), hash: link.hash || (had && had.hash) || null });
    ui.mine = null;
    ui.current = null;
    const ready = { s: got.s, hello };
    got = null;   // openPc owns the session now
    await openPc(pc, ready);
  } catch (e) {
    if (got) got.s.close();
    if (e.kind === "refused") sessionStorage.removeItem(LINK_KEY);   // the code is used up whatever the reason
    status(plain(e), "ended");
    retryable(false);
  }
}

// ---- start

async function start() {
  if (!store.onSite()) { show("offsite", true); return; }
  if (location.pathname === "/link" && location.hash.length > 1) {
    const l = parseLink(location.hash);
    if (l) sessionStorage.setItem(LINK_KEY, l.fragment);
    history.replaceState(null, "", "/");   // the code leaves the address bar and the history at once
  }
  let justSignedIn = false;
  try { justSignedIn = (await auth.finish()) !== null; } catch (e) { say($("auth-error"), e.message); show("auth-error", true); }

  $("sign-in").addEventListener("click", () => { sessionStorage.removeItem(LINK_GO); auth.signIn("/"); });
  $("sign-out").addEventListener("click", async () => { endAsk(); ui.mine = null; await auth.signOut(); renderList(); });
  $("ask-open-go").addEventListener("click", openAsked);
  $("ask-over").addEventListener("click", () => { endAsk(); ui.mine = null; renderList(); });
  $("forget-browser").addEventListener("click", async () => {
    if (!confirm("Forget this browser? Its key and every PC it knows are removed here, and the PCs you linked to Discord from here are unlinked. The PCs still list this browser until you remove it there.")) return;
    endAsk();
    ui.mine = null;
    const token = await auth.token().catch(() => null);
    if (token) for (const p of await store.pcs()) if (p.registered && p.hash) await door.unregister(token, p.pcid, p.hash).catch(() => {});   // best effort
    await store.forgetAll();
    await auth.signOut();
    sessionStorage.removeItem(LINK_KEY);
    renderList();
  });
  $("pc-back").addEventListener("click", leavePc);
  $("pc-gone-back").addEventListener("click", leavePc);
  const retry = () => { if (ui.current && ui.current.key && !ui.current.fragment) { const p = ui.current; ui.frame = null; openPc(p); } };
  $("pc-retry").addEventListener("click", retry);
  $("pc-gone-retry").addEventListener("click", retry);
  $("pc-link-go").addEventListener("click", () => show("pc-link", false));
  $("pc-link-no").addEventListener("click", () => show("pc-link", false));
  $("link-go").addEventListener("click", () => {
    const l = pendingLink();
    if (!l) return;
    if (auth.who()) return finishLink(l);
    sessionStorage.setItem(LINK_GO, l.fragment);
    auth.signIn("/");
  });
  $("link-cancel").addEventListener("click", () => { sessionStorage.removeItem(LINK_KEY); sessionStorage.removeItem(LINK_GO); renderList(); });

  if (!store.hasX25519()) { say($("auth-error"), "This browser can't do the encryption Remote needs. Try a current Chrome, Edge, Firefox or Safari."); show("auth-error", true); }
  await renderList();
  // back from Discord with a link waiting: carry on with it (the person chose Continue before signing in)
  const l = pendingLink(), go = sessionStorage.getItem(LINK_GO);
  sessionStorage.removeItem(LINK_GO);
  if (justSignedIn && l && go === l.fragment && auth.who()) finishLink(l);
}

start();
