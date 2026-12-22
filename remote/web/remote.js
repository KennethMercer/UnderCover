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

const ui = { frame: null, current: null, saveTimer: null, wait: {} };   // wait: pcid -> {at, backoff}, a dark PC not asked again at once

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
  show("no-pcs", pcs.length === 0);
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
    forget.textContent = p.registered ? "Unlink from Discord" : "Forget on this browser";   // registered here: it unlinks at the relay too
    forget.addEventListener("click", async () => {
      if (!p.registered) {
        if (confirm("Forget this PC on this browser? To come back you'll need a new link from the PC.")) { await store.forgetPc(p.pcid); renderList(); }
        return;
      }
      // linked to the Discord account from here: unlinked at the relay too, so it doesn't keep one of the account's places
      if (!confirm("Forget this PC and unlink it from your Discord account? To use it again, choose Link to Discord on the PC.")) return;
      try {
        const token = await auth.token();
        if (!token) throw new Error("You're signed out.");
        await door.unregister(token, p.pcid);
      } catch (e) {
        if (!confirm(`The relay couldn't unlink it (${e.message}) Forget it on this browser anyway?`)) return;
      }
      await store.forgetPc(p.pcid);
      renderList();
    });
    more.append(sum, rename, forget);
    li.append(name, meta, open, more);
    list.appendChild(li);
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
                                    registered: !!link.hash || !!(had && had.registered) });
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
  $("sign-out").addEventListener("click", async () => { await auth.signOut(); renderList(); });
  $("forget-browser").addEventListener("click", async () => {
    if (!confirm("Forget this browser? Its key and every PC it knows are removed here, and the PCs you linked to Discord from here are unlinked. The PCs still list this browser until you remove it there.")) return;
    const token = await auth.token().catch(() => null);
    if (token) for (const p of await store.pcs()) if (p.registered) await door.unregister(token, p.pcid).catch(() => {});   // best effort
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
