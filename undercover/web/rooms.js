"use strict";
// SafeHouse rooms (phase 4b, rooms build): the room strip (Library · Running · Storage · Add-ons · System · Settings, deep links
// #safehouse/<room>), Your phone in Settings (phase 11, at the end), the Add-ons room (every part UnderCover is built from; optional add-ons are accepted and installed here)
// and the Storage room (where the three groups of files live, and moving them). The Library room is library.js, Running is
// work.js (renderRunRoom), System's rows come from app.js (sysStatus) and library.js (yt-dlp, Quit), Settings from app.js.
// Uses helpers from app.js ($, $$, esc, api, showError, store, leftText), jobs.js (watchJob, runningJobs, onJobs) and
// library.js (gb, confirmClick, loadSummary).

const ROOMS = ["library", "running", "storage", "addons", "system", "settings"];
const R = { room: null, addons: null, filter: store.get("uc-ad-filter", "all"), open: null, jobs: {}, storage: null,
            move: null, check: null, moving: null };
const MOD_NAMES = { frontman: "FrontMan", doubleagent: "DoubleAgent", speakeasy: "SpeakEasy", safehouse: "SafeHouse" };

function roomOf(hash) {
  const r = String(hash || "").split("/")[1];
  return ROOMS.includes(r) ? r : null;
}
function showRoom(room) {
  room = ROOMS.includes(room) ? room : "library";
  R.room = room;
  store.set("uc-sh-room", room);
  $$(".room").forEach(b => b.setAttribute("aria-selected", b.dataset.room === room));
  for (const r of ROOMS) $(`#room-${r}`).hidden = r !== room;
  roomInSight();
  if (room === "running") loadRunRoom();
  if (room === "addons") loadAddons();
  if (room === "storage") loadStorage();
  if (room === "system") { loadDoctor(); if (typeof loadUpdate === "function") loadUpdate(); }
  if (room === "settings") { loadPhone(); loadRemote(); }
  if (typeof findPlace === "function") findPlace();   // the one Find a setting box moves to this room, keeping what's typed (findset.js)
}
// on a phone the row scrolls: keep the open room in sight, again whenever a tab changes width (the font arriving, a count)
function roomInSight() {
  const tab = $('.room[aria-selected="true"]'), row = tab?.parentNode;
  if (!tab || !row.clientWidth) return;
  const x = tab.getBoundingClientRect().left - row.getBoundingClientRect().left;
  if (x < 0 || x + tab.offsetWidth > row.clientWidth) row.scrollLeft += x - 16;
}
const roomSizes = new ResizeObserver(roomInSight);
$$(".room").forEach(b => roomSizes.observe(b));
$$(".room").forEach(b => b.onclick = () => { location.hash = b.dataset.room === "library" ? "safehouse" : `safehouse/${b.dataset.room}`; });
document.addEventListener("uc:module", e => {
  if (e.detail !== "safehouse") return;
  const r = roomOf(location.hash.slice(1)) || store.get("uc-sh-room", "library");
  if (r !== "library" && !location.hash.includes("/")) history.replaceState(null, "", `#safehouse/${r}`);
  showRoom(r);
  roomCounts();
});
document.addEventListener("uc:subpage", e => { if (String(e.detail).startsWith("safehouse")) showRoom(roomOf(e.detail) || "library"); });

async function roomCounts() {
  try {
    if (!R.addons) R.addons = (await api("/api/addons")).addons;
    const opt = R.addons.filter(a => a.optional && a.installable);
    const inst = opt.filter(addonReady).length;
    $("#room-n-addons").textContent = inst ? `${inst} added` : `${opt.length} optional`;
  } catch (e) { /* the room shows its own error */ }
}

// ------------------------------------------------------------ Add-ons
const FILTERS = [["all", "All", () => true], ["included", "Included", a => a.included], ["optional", "Optional", a => a.optional],
                 ["installed", "Installed", a => addonReady(a)]];   // (defined below: called, not read, at load)

async function loadAddons() {
  try { R.addons = (await api("/api/addons")).addons; }
  catch (e) { $("#ad-list").innerHTML = `<p class="meta">${esc(e.message)}</p>`; return; }
  for (const j of runningJobs()) if (j.kind === "addon") {   // an install started before a reload (or in another tab)
    const a = R.addons.find(x => j.title === `Adding ${x.name}`);
    if (a && !R.jobs[a.id]) followInstall(a.id, j.id);
  }
  renderAddons();
  roomCounts();
}

// an optional add-on under a licence free for any use (the original Chatterbox, MIT): nothing to accept, it's there once installed. The server's
// `open` says so; the licence itself says it too (IA pass 12 B1: every optional add-on was tagged "personal use only")
const freeLicence = l => /^(MIT|Apache|BSD|Unlicense)\b/i.test(l || "");
const openAddon = a => a.optional && (a.open || freeLicence(a.licence));
// there and usable: an included part on disk, an open add-on on disk, or an optional one installed with its licence accepted. The card, the
// Installed filter and the room's count all use it (B1: an on-disk copy read "Not added" while counted under Installed)
const addonReady = a => a.installed && (a.included || openAddon(a) || !!a.accepted);
function licenceChip(a) {
  if (openAddon(a)) return `<span class="chip open">open source</span>`;
  if (a.optional) return `<span class="chip nc">personal use only</span>`;
  if (a.open_note && a.id === "separation") return `<span class="chip open">open-source code · models being checked</span>`;
  if (a.licence.startsWith("CC-BY-4")) return `<span class="chip open">open · credit the authors</span>`;
  return `<span class="chip open">open source</span>`;
}
function modChips(a) {
  return (a.modules || []).map(m => `<span class="chip mod" style="--mc:var(--c-${m})">${MOD_NAMES[m] || m}${a.wired ? "" : " (later)"}</span>`).join("");
}
const sizeText = a => gb(a.disk || a.size_mb * 1e6);
const day = s => s ? new Date(s.replace(" ", "T")).toLocaleDateString(undefined, { day: "numeric", month: "short" }) : "";

function addonSide(a) {
  const job = R.jobs[a.id];
  if (a.included) return `<span class="astate ${a.installed ? "ok" : ""}">${a.installed ? "Included ✓" : "Included · downloads when first used"}</span><a class="linkbtn" href="${esc(a.licence_url)}" target="_blank" rel="noopener">Licence</a>`;
  if (!a.installable) return `<span class="astate">Not available yet</span><a class="linkbtn" href="${esc(a.licence_url)}" target="_blank" rel="noopener">Read licence</a>`;
  if (job) return `<span class="astate">Installing…</span>`;
  if (addonReady(a)) {
    const use = a.engine ? `<label class="check" style="font-size:13.5px" data-deep data-pc><input type="checkbox" data-use="${a.id}" ${a.in_use ? "checked" : ""}><span>Use for cadence speech</span></label>` : "";
    return `<span class="astate ok">Installed ✓</span><span class="meta">added ${day(a.installed_on) || "earlier"}${a.accepted ? ` · licence accepted ${day(a.accepted)}` : ""}</span>${use}
            <button class="btn danger" type="button" data-rm="${a.id}" data-pc>Remove · frees ${gb(a.disk || a.size_mb * 1e6)}</button>`;
  }
  if (R.open === a.id) return `<span class="astate">Not added</span>`;
  return `<span class="astate">Not added</span><button class="btn primary" type="button" data-add="${a.id}" data-pc>Accept &amp; install…</button>
          <a class="linkbtn" href="${esc(a.licence_url)}" target="_blank" rel="noopener">Read licence</a>`;
}

function renderAddons() {
  const list = R.addons || [];
  $("#ad-filters").innerHTML = FILTERS.map(([k, label, f]) => `<button class="cat" type="button" data-f="${k}" aria-pressed="${R.filter === k}"><b>${label}</b><small>${list.filter(f).length}</small></button>`).join("");
  $$("#ad-filters .cat").forEach(b => b.onclick = () => { R.filter = b.dataset.f; store.set("uc-ad-filter", R.filter); renderAddons(); });
  const show = FILTERS.find(f => f[0] === R.filter)?.[2] || (() => true);
  const rows = list.filter(show);
  $("#ad-list").innerHTML = rows.length ? rows.map(a => `
    <article class="addon${a.optional ? " optional" : ""}" data-id="${esc(a.id)}">
      <div style="display:grid;gap:6px;min-width:0">
        <div class="row"><h4>${esc(a.name)}</h4>${licenceChip(a)}</div>
        <p class="what">${esc(a.adds)}</p>
        <div class="tags">${modChips(a)}<span class="chip">${sizeText(a)}</span><span class="chip" data-deep>${esc(a.licence)}</span></div>
      </div>
      <div class="side">${addonSide(a)}</div>
      ${R.open === a.id && !R.jobs[a.id] ? `<div class="accept">
        <p class="summary">${esc(a.licence_summary)}</p>
        <p class="meta"><a href="${esc(a.licence_url)}" target="_blank" rel="noopener">Read the full licence ↗</a></p>
        <label class="check"><input type="checkbox" id="ad-ok"><span>I've read the licence and accept it (${esc(a.licence)}).</span></label>
        <div class="row"><button class="btn primary" type="button" id="ad-go" disabled>Install · ${sizeText(a)}</button>
          <button class="linkbtn" type="button" id="ad-cancel">Cancel</button>
          <span class="meta">Downloads in the background; you can keep using UnderCover.</span></div>
      </div>` : ""}
      ${R.jobs[a.id] ? `<div class="inprog"><div class="row spread"><span class="meta" id="ad-msg-${a.id}">${esc(R.jobs[a.id].msg || "Starting")}</span>
        <span class="meta" id="ad-left-${a.id}">${esc(R.jobs[a.id].left || "")}</span></div>
        <div class="bar"><i id="ad-bar-${a.id}" style="width:${Math.round((R.jobs[a.id].frac || 0) * 100)}%"></i></div></div>` : ""}
      <div class="deepbox" data-deep>id ${esc(a.id)}${a.packages ? ` · ${a.packages} pip packages (pinned, --no-deps)` : ""}${a.files?.length ? ` · ${esc(a.files.join(", "))}` : ""}${a.accepted ? ` · accepted ${esc(a.accepted)} (${esc(a.accepted_licence || "")})` : ""}${a.open_note ? ` · ${esc(a.open_note)}` : ""}${a.installable ? ` · <code>python -m undercover.addons install ${esc(a.id)} --accept-licence</code>` : ""}</div>
    </article>`).join("") : `<p class="meta">Nothing here.</p>`;
  $$("#ad-list [data-add]").forEach(b => b.onclick = () => { R.open = b.dataset.add; renderAddons(); $("#ad-ok")?.focus(); });
  const ok = $("#ad-ok"), go = $("#ad-go");
  if (ok) ok.onchange = () => { go.disabled = !ok.checked; };
  if ($("#ad-cancel")) $("#ad-cancel").onclick = () => { R.open = null; renderAddons(); };
  if (go) go.onclick = async () => {
    const id = R.open;
    go.disabled = true;
    try { const r = await api(`/api/addons/${id}/install`, { json: { accept: ok.checked } }); R.open = null; followInstall(id, r.job); }
    catch (e) { go.disabled = false; showError(e.message, "Couldn't install"); }
  };
  $$("#ad-list [data-rm]").forEach(b => {
    const a = list.find(x => x.id === b.dataset.rm);
    confirmClick(b, `Remove ${a.name}? Click again`, async () => {
      const r = await api(`/api/addons/${a.id}/remove`, { json: {} });
      showError(`${a.name} is removed (${gb(r.freed || 0)} freed).${a.engine ? " SpeakEasy reads with Chatterbox again." : ""}`, "Add-on removed", null, true);
      loadAddons();
    });
  });
  $$("#ad-list [data-use]").forEach(c => c.onchange = async () => {
    c.disabled = true;
    try { await api(`/api/addons/${c.dataset.use}/use`, { json: { on: c.checked } }); }
    catch (e) { c.checked = !c.checked; showError(e.message, "Couldn't switch"); }
    loadAddons();
  });
  if (typeof findPlace === "function") findPlace();   // a search typed before the list drew still applies to it (findset.js)
}

function followInstall(id, jobId) {
  R.jobs[id] = { job: jobId, frac: 0, msg: "Starting" };
  renderAddons();
  const off = watchJob(jobId, ev => {
    const st = R.jobs[id]; if (!st) return;
    const f = ev.frac ?? ev.fraction ?? ev.progress;
    if (f != null) st.frac = f;
    if (ev.message) st.msg = ev.message;
    if (ev.total_left != null) st.left = leftText(ev.total_left);
    const bar = $(`#ad-bar-${id}`), msg = $(`#ad-msg-${id}`), left = $(`#ad-left-${id}`);
    if (bar) bar.style.width = `${Math.round((st.frac || 0) * 100)}%`;
    if (msg) msg.textContent = st.msg;
    if (left) left.textContent = st.left || "";
    if (ev.final) {
      off();
      delete R.jobs[id];
      if (ev.state === "error") showError(ev.message, "Couldn't install");
      else if (ev.state === "done") showError(ev.message, "Add-on installed", null, true);
      loadAddons();
    }
  });
}

// ------------------------------------------------------------ Storage
const GCOL = { library: "var(--c-glib)", working: "var(--c-gwork)", models: "var(--c-gmodels)" };

async function loadStorage() {
  let s;
  try { s = R.storage = await api("/api/storage"); }
  catch (e) { if (!R.storage) couldntRead($("#st-places"), "where your files live", loadStorage); return; }   // (a later miss keeps what it said)
  const g = s.groups, total = Object.values(g).reduce((n, x) => n + x.size, 0) || 1;
  $("#st-stack").innerHTML = Object.entries(g).map(([k, x]) => `<i style="width:${(x.size / total * 100).toFixed(2)}%;background:${GCOL[k]}" title="${esc(x.label)} ${gb(x.size)}"></i>`).join("");
  $("#st-legend").innerHTML = Object.entries(g).map(([k, x]) => `<span><i class="sw" style="background:${GCOL[k]}"></i>${esc(x.label)} <b>${gb(x.size)}</b></span>`).join("");
  $("#room-n-storage").textContent = gb(total);
  const moving = runningJobs().find(j => j.kind === "move");
  if (moving && !R.moving) followMove(moving);
  renderPlaces();
  $("#st-drive").textContent = ((s.root || s.folder || s.path || "").match(/^([A-Za-z]:)/) || ($("#lib-free").textContent.match(/drive ([A-Z]:)/)) || [])[1] || "";
  stCleanCount();
  if (typeof vaultLoad === "function") vaultLoad();   // the Vault section (vault.js)
  if (typeof smallerLoad === "function") smallerLoad();   // Make it smaller (smaller.js)
  if (typeof asideLoad === "function") asideLoad();   // voices set aside, with what they take (aside.js)
  if (typeof trashLoad === "function") trashLoad();   // what was deleted from afar (trash.js)
}

// Storage's rows (consult 5): one row open at a time; its panel opens under it. Clean up's row loads its groups (library.js owns that click).
function stOpen(key, already) {
  const panel = $("#" + key); if (!panel) return;
  if (!already) panel.hidden = !panel.hidden;
  $$("#room-storage .fopen").forEach(p => { if (p !== panel) p.hidden = true; });
  stRowsSync();
  if (!panel.hidden) panel.scrollIntoView({ block: "nearest", behavior: "smooth" });
}
function stRowsSync() {
  $$("#room-storage .frow[data-open]").forEach(b => { const open = !($("#" + b.dataset.open)?.hidden ?? true); b.setAttribute("aria-expanded", open); b.querySelector(".chev").innerHTML = open ? "&#9662;" : "&#8250;"; });
}
$$("#room-storage .frow[data-open]").forEach(b => b.addEventListener("click", () => stOpen(b.dataset.open, b.id === "lib-clean-btn")));
if ($("#lib-clean")) new MutationObserver(stRowsSync).observe($("#lib-clean"), { attributes: true, attributeFilter: ["hidden"] });   // Clean up opens after its groups arrive: the row follows
// the Clean up row's number: what the ticked-by-default groups would free (and move), without opening it
async function stCleanCount() {
  try {
    const g = await api("/api/library/cleanup");
    const on = Object.values(g).filter(x => x.count && x.default);
    const free = on.reduce((a, x) => a + (x.size || 0), 0), moved = on.reduce((a, x) => a + (x.aside_size || 0), 0);
    $("#st-n-clean").textContent = free ? `about ${gb(free)}` : moved ? `${gb(moved)} to set aside` : "nothing to free";
  } catch (e) { $("#st-n-clean").textContent = ""; }
}
function renderPlaces() {
  const s = R.storage; if (!s) return;
  $("#st-places").innerHTML = Object.entries(s.groups).map(([k, x]) => `
    <div class="place" style="--gc:${GCOL[k]}" data-g="${k}">
      <i class="gsw"></i>
      <div style="display:grid;gap:2px;min-width:0"><b>${esc(x.label)}</b><span class="meta">${esc(x.about)}</span></div>
      <span class="size">${gb(x.size)}</span>
      <div class="full row spread"><span class="folder" data-deep>${esc(x.folder)}</span>
        ${R.move?.group === k || R.moving ? "" : `<button class="btn" type="button" data-change="${k}" data-pc>Change…</button>`}</div>
      <div class="full meta mono" data-deep>${Object.entries(x.keys).map(([kk, v]) => `[paths] ${esc(kk)} = ${esc(v)}`).join(" · ")} · ${x.files} files</div>
      ${R.move?.group === k ? movePanel(k, x) : ""}
      ${R.moving?.group === k ? `<div class="full inprog"><div class="row spread"><span class="meta" id="mv-msg">${esc(R.moving.msg || "Starting")}</span>
        <span class="meta" id="mv-left">${esc(R.moving.left || "")}</span></div>
        <div class="bar"><i id="mv-bar" style="width:${Math.round((R.moving.frac || 0) * 100)}%"></i></div>
        <span class="meta">Copied, then every file checked, then the old copies removed.</span></div>` : ""}
    </div>`).join("");
  $$("#st-places [data-change]").forEach(b => b.onclick = () => {
    const k = b.dataset.change, here = s.groups[k].folder;
    const other = s.drives.find(d => !here.toUpperCase().startsWith(d.drive.toUpperCase()) && !d.removable) || s.drives[0];
    R.move = { group: k, folder: other ? `${other.drive}\\UnderCover` : here };
    R.check = null;
    renderPlaces(); runCheck();
  });
  wireMove();
}

function movePanel(k, x) {
  const s = R.storage, cur = (R.move.folder || "").slice(0, 2).toUpperCase();
  const subs = Object.keys(x.keys).map(v => v.replace(/_dir$/, "")).join(", ");
  const c = R.check;
  const verdict = !c ? "Checking…" : c.ok ? `Needs ${gb(c.need)} · ${esc(c.folder.slice(0, 2))} has ${gb(c.free)} free ✓${c.same_drive ? " · same drive, so it's instant" : c.minutes ? ` · about ${Math.max(1, Math.round(c.minutes))} min` : ""}` : esc(c.why);
  return `<div class="full move">
    <div class="meta">Pick a drive, or type a folder. ${esc(x.label)}'s folders (<span class="mono">${esc(subs)}</span>) go inside it.</div>
    <div class="drives">${s.drives.map(d => `<button class="drive" type="button" data-drive="${esc(d.drive)}" aria-pressed="${cur === d.drive.toUpperCase()}">
      <b>${esc(d.drive)}${x.folder.toUpperCase().startsWith(d.drive.toUpperCase()) ? ` <small>(now)</small>` : ""}</b>
      ${facts([d.removable ? "USB" : "", `${gb(d.free)} free of ${gb(d.total)}`])}<span class="dbar"><i style="width:${Math.round((1 - d.free / d.total) * 100)}%"></i></span></button>`).join("")}</div>
    <div class="mfield"><input id="mv-folder" value="${esc(R.move.folder)}" aria-label="New folder" spellcheck="false" autocomplete="off">
      <button class="btn primary" type="button" id="mv-go" ${c?.ok ? "" : "disabled"}>Move ${esc(x.label.toLowerCase())} here</button></div>
    <div class="verdict ${c ? (c.ok ? "ok" : "bad") : ""}" id="mv-verdict">${verdict}</div>
    <p class="meta">Your files are copied, checked, and only then removed from the old place. Nothing else can run while they move.
      <button class="linkbtn" type="button" id="mv-cancel">Cancel</button></p>
  </div>`;
}

let checkTimer = 0;
function runCheck() {
  clearTimeout(checkTimer);
  checkTimer = setTimeout(async () => {
    const m = R.move; if (!m) return;
    try { R.check = await api("/api/storage/check", { json: { group: m.group, folder: m.folder } }); }
    catch (e) { R.check = { ok: false, why: e.message }; }
    if (R.move !== m) return;
    const v = $("#mv-verdict"), go = $("#mv-go"), c = R.check;
    if (!v) return;
    v.className = `verdict ${c.ok ? "ok" : "bad"}`;
    v.innerHTML = c.ok ? `Needs ${gb(c.need)} · ${esc(c.folder.slice(0, 2))} has ${gb(c.free)} free ✓${c.same_drive ? " · same drive, so it's instant" : c.minutes ? ` · about ${Math.max(1, Math.round(c.minutes))} min` : ""}` : esc(c.why);
    go.disabled = !c.ok;
  }, 250);
}

function wireMove() {
  const inp = $("#mv-folder"); if (!inp) return;
  inp.oninput = () => {
    R.move.folder = inp.value; R.check = null;
    $$("#st-places .drive").forEach(d => d.setAttribute("aria-pressed", inp.value.slice(0, 2).toUpperCase() === d.dataset.drive.toUpperCase()));
    $("#mv-go").disabled = true; $("#mv-verdict").className = "verdict"; $("#mv-verdict").textContent = "Checking…";
    runCheck();
  };
  $$("#st-places .drive").forEach(d => d.onclick = () => {
    const rest = (R.move.folder || "").slice(2) || "\\UnderCover";
    inp.value = d.dataset.drive + (rest.startsWith("\\") ? rest : "\\" + rest);
    inp.oninput();
  });
  $("#mv-cancel").onclick = () => { R.move = null; R.check = null; renderPlaces(); };
  // two clicks: moving the user's files is never one slip away
  confirmClick($("#mv-go"), "Move them now? Click again", async () => {
    const m = R.move;
    try {
      const r = await api("/api/storage/move", { json: { group: m.group, folder: m.folder, confirm: true } });
      R.move = null;
      followMove({ id: r.job, title: "" }, m.group);
    } catch (e) { showError(e.message, "Couldn't move"); runCheck(); }
  });
}

function followMove(job, group) {
  const g = group || Object.keys(R.storage?.groups || {}).find(k => (job.title || "").toLowerCase().includes(R.storage.groups[k].label.toLowerCase())) || "library";
  R.moving = { group: g, frac: 0, msg: "Starting" };
  renderPlaces();
  const off = watchJob(job.id, ev => {
    const st = R.moving; if (!st) return;
    const f = ev.frac ?? ev.fraction ?? ev.progress;
    if (f != null) st.frac = f;
    if (ev.message) st.msg = ev.message;
    if (ev.total_left != null) st.left = leftText(ev.total_left);
    const bar = $("#mv-bar"), msg = $("#mv-msg"), left = $("#mv-left");
    if (bar) bar.style.width = `${Math.round((st.frac || 0) * 100)}%`;
    if (msg) msg.textContent = st.msg;
    if (left) left.textContent = st.left || "";
    if (ev.final) {
      off();
      R.moving = null;
      if (ev.state === "error") showError(ev.message, "Couldn't move");
      else if (ev.state !== "cancelled") showError(ev.message, "Moved", null, true);
      loadStorage();
      if (typeof loadSummary === "function") loadSummary();
    }
  });
}

// ------------------------------------------------------------ System: the UnderCover row and the Doctor's sweep (phase 10)
// /api/doctor: fast checks (+ the last full run); a row per problem with button[data-fix]; long fixes and "Check everything"
// are jobs (kind "doctor") on the shared feed. The diagnostics file: its contents are shown before it's saved.
const D = { rep: null, watching: {}, ask: null };   // ask: a Fix waiting for its second button ({ id, preview })
const ASK_FIRST = new Set(["packages"]);   // Fixes that install something: named first, installed on the second click
const DSTATE = { bad: ["bad", "problem"], warn: ["warn", "check"], info: ["now", "note"], ok: ["ok", "fine"] };
async function loadDoctor() {
  try { D.rep = await api("/api/doctor"); }
  catch (e) { $("#sys-doctor").innerHTML = `<p class="meta">${esc(e.message)}</p>`; return; }
  renderDoctor();
  if (D.rep.full_job) watchFix(D.rep.full_job, "#sys-doctor-full", "Check everything");
}
function doctorRow(r) {
  const [cls, word] = DSTATE[r.state] || DSTATE.info, f = r.fix;
  const asking = f && D.ask?.id === f.id;
  const act = !f ? "" : f.how === "offer" ? `<small class="meta">${esc(f.label)}</small>${f.detail ? `<small class="meta mono" data-deep>${esc(f.detail)}</small>` : ""}`
    : asking ? "" : `<button class="btn" type="button" data-fix="${esc(f.id)}" data-pc>${esc(f.label)}</button>`;
  return `<div class="sys" data-check="${esc(r.id)}"><span><b>${esc(r.title)}</b><small>${esc(r.say)}</small>${r.detail ? `<span class="kv2" data-deep>${esc(r.detail)}</span>` : ""}</span>
    <span class="acts"><span class="dotw ${cls}">${esc(word)}</span>${act}</span>${asking ? fixAsk(D.ask) : ""}</div>`;
}
// a Fix that installs says exactly what first (each package, the version it puts back, the version there now)
function fixAsk(a) {
  const pv = a.preview, list = pv?.packages || [], refused = pv?.refused || [];
  if (!pv) return `<div class="fix-ask"><p class="meta">Checking what it would install…</p></div>`;
  const rest = refused.length ? ` ${esc(refused.join(", "))} need${refused.length === 1 ? "s" : ""} the installer's repair instead.` : "";
  return `<div class="fix-ask">${list.length ? `<p>This installs ${list.length === 1 ? "one package" : `${list.length} packages`} from UnderCover's pinned list, each checked against its checksum:</p>
      <ul class="fix-pkgs">${list.map(x => `<li><b>${esc(x.name)}</b><span class="mono">${esc(x.version || "")}</span><small class="meta">${x.now ? `now ${esc(x.now)}` : "missing"}</small></li>`).join("")}</ul>
      <p class="meta">Nothing else changes, and PyTorch never does here.${rest} Restart UnderCover afterwards.</p>`
    : `<p class="meta">Nothing to reinstall right now.${rest}</p>`}
    <div class="row">${list.length ? `<button class="btn primary" type="button" data-fix-go="${esc(a.id)}">Install ${list.length === 1 ? "it" : `these ${list.length}`}</button>` : ""}
      <button class="linkbtn" type="button" data-fix-cancel>Cancel</button></div></div>`;
}
function renderDoctor() {
  const r = D.rep, a = r.about || {};
  $("#sys-version").textContent = `Version ${a.version}${a.git && a.git.branch ? ` · ${a.git.branch}` : ""}`;
  $("#sys-about-deep").textContent = [a.folder, `Python ${a.python}`, `PyTorch ${a.torch || "not found"}`, a.git && a.git.commit, a.os].filter(Boolean).join(" · ");
  // a row per problem; notes that carry a Fix (leftovers, the install record) or tell what happened (interrupted work) too
  const rows = r.results.filter(x => x.state === "bad" || x.state === "warn" || (x.state === "info" && (x.fix || x.id === "interrupted")));
  const order = { bad: 0, warn: 1, info: 2 };
  rows.sort((x, y) => order[x.state] - order[y.state]);
  const fine = r.results.filter(x => x.state === "ok");
  $("#sys-doctor").innerHTML = (rows.length ? rows.map(doctorRow).join("")
    : `<p class="meta">All clear: ${r.results.length} checks passed.</p>`) +
    (fine.length ? `<div data-deep>${fine.map(doctorRow).join("")}</div>` : "");
  const lf = r.last_full;
  $("#sys-doctor-when").textContent = `Quick check ${r.seconds} s` + (lf ? ` · last full check ${lf.made.replace("T", " ").slice(0, 16)}, ${lf.counts.bad + lf.counts.warn} problem(s)` : " · no full check yet");
  document.body.dataset.doctor = r.counts.bad ? "bad" : r.counts.warn ? "warn" : "ok";   // hook: a dot on SafeHouse / System
}
// sel: the button's selector, looked up at every event (the Sweep list is redrawn while a fix runs)
function watchFix(jobId, sel, label) {
  const btn = () => $(sel);
  if (btn()) btn().disabled = true;
  if (D.watching[jobId]) return;
  D.watching[jobId] = true;
  const off = watchJob(jobId, ev => {
    const f = ev.frac ?? ev.fraction ?? ev.progress, b = btn();
    if (b && !ev.final) { b.disabled = true; b.textContent = f != null ? `${Math.round(f * 100)}%` : "Working…"; }
    if (ev.final) {
      off();
      delete D.watching[jobId];
      if (b) { b.disabled = false; b.textContent = label; }
      if (ev.state === "error") showError(ev.message, "That didn't work");
      else if (ev.state === "done") showError(ev.message, "Done", null, true);
      loadDoctor();
    }
  });
}
$("#sys-doctor").addEventListener("click", async e => {
  if (e.target.closest("[data-fix-cancel]")) { D.ask = null; return renderDoctor(); }
  const go = e.target.closest("[data-fix-go]");
  if (go) { D.ask = null; renderDoctor(); return runFix(go.dataset.fixGo); }
  const b = e.target.closest("[data-fix]"); if (!b) return;
  const id = b.dataset.fix;
  if (!ASK_FIRST.has(id)) return runFix(id);
  const ask = D.ask = { id, preview: null };
  renderDoctor();
  try { ask.preview = await api(`/api/doctor/fix/${encodeURIComponent(id)}`); }
  catch (err) { if (D.ask === ask) D.ask = null; showError(err.message, "Couldn't check what it installs"); }
  renderDoctor();
});
async function runFix(id) {
  const sel = `[data-fix="${CSS.escape(id)}"]`, label = D.rep?.results.find(r => r.fix?.id === id)?.fix.label || "Fix";
  if ($(sel)) $(sel).disabled = true;
  try {
    const r = await api(`/api/doctor/fix/${encodeURIComponent(id)}`, { method: "POST" });
    if (r.job) return watchFix(r.job, sel, label);
    if (r.message) showError(r.message, r.ok === false ? "Not now" : "Done", null, r.ok !== false);
    loadDoctor();
  } catch (err) { showError(err.message, "That didn't work"); if ($(sel)) $(sel).disabled = false; }
}
$("#sys-doctor-full").onclick = async () => {
  try { watchFix((await api("/api/doctor/full", { method: "POST" })).job, "#sys-doctor-full", "Check everything"); }
  catch (err) { showError(err.message, "Couldn't start the check"); }
};
$("#sys-logs").onclick = async () => {
  try { await api("/api/doctor/open-logs", { method: "POST" }); } catch (err) { showError(err.message, "Couldn't open the logs"); }
};
async function showBundle() {   // (1.1: what the file still holds, and "Leave names out")
  const q = $("#sys-bundle-nonames").checked ? "?names=0" : "";
  let c;
  try { c = await api(`/api/doctor/bundle${q}`); } catch (err) { return showError(err.message, "Couldn't list it"); }
  $("#sys-bundle-list").innerHTML = c.files.map(f => `<li><b>${esc(f.about)}</b> <span class="meta" data-deep>${esc(f.name)} · ${(f.size / 1e3).toFixed(0)} KB</span></li>`).join("");
  $("#sys-bundle-size").textContent = `about ${(c.size / 1e6).toFixed(1)} MB before it's zipped`;
  $("#sys-bundle-note").innerHTML = `${esc(c.never)}<span data-deep> ${c.shortened.map(s => `${esc(s.folder)} → ${esc(s.reads)}`).join(" · ")}</span>`;
  $("#sys-bundle-kept").textContent = c.kept?.length ? `It still holds ${c.kept.join("; ")}.` : "";
  $("#sys-bundle-save").setAttribute("href", `/api/doctor/bundle.zip${q}`);
  $("#sys-bundle-save").setAttribute("download", c.name);
  $("#sys-bundle-box").hidden = false;
}
$("#sys-bundle").onclick = showBundle;
$("#sys-bundle-nonames").onchange = showBundle;
$("#sys-bundle-cancel").onclick = () => { $("#sys-bundle-box").hidden = true; };
$("#sys-bundle-save").addEventListener("click", () => setTimeout(() => { $("#sys-bundle-box").hidden = true; }, 500));
setTimeout(loadDoctor, 4000);   // once after the page opens, so a problem shows on the tab before the room is opened

// ------------------------------------------------------------ Settings: Your phone (phase 11; one link since 1.2.1)
// /api/phone (PC only; app/phone_api.state): Set up walks the link's steps (the secure-link piece, Tailscale's sign-in
// and its one approval), then the card holds the phones asking in (Allow / No), the QR of the link's pair page (or a
// typed code, on request) and the phones with Remove. It checks every few seconds while something can change on its own.
const PH = { st: null, tick: null, poll: null, seen: null, drawn: {} };
// a phone's page, or one opened from afar (UnderCover Remote): the PC's cards aren't theirs. Unknown until /api/status
// has answered, and then it counts as the PC's (a stored room opens before that)
const AWAY_PAGE = () => ["phone", "remote"].includes(document.body.dataset.client);
const phoneDraw = (id, html) => { if (PH.drawn[id] === html) return false; PH.drawn[id] = html; $(`#${id}`).innerHTML = html; return true; };
const PHONE_STEP = { fetching: "Getting the secure link (about 39 MB, once).", starting: "Starting the secure link…",
  "sign-in": "Sign in to Tailscale, the free service that carries the link. Pick one sign-in you don't use for Tailscale already, like a Google, Microsoft, Apple or GitHub account, and finish with that one. Switching partway through ends in Tailscale's “session expired”.",
  approve: "One more click in that tab: approve the link.",
  shared: "This Tailscale account has other devices on it (even ones that are off), and they could reach programs on this PC while the link is on, so it's off. Sign in with an account just for UnderCover, or remove the other devices on Tailscale's site and check again." };
// a retried error in basic view: what it means, not the driver's words (those are Deep Cover's)
const PHONE_NET = /dial tcp|no such host|getaddrinfo|connectex|connection (?:refused|reset)|network is unreachable|i\/o timeout|timed out|TLS handshake|\bEOF\b/i;
async function loadPhone(after) {
  if (AWAY_PAGE()) return;
  try { PH.st = after || await api("/api/phone"); } catch (e) { $("#phone-step").hidden = false; $("#phone-step").textContent = e.message; return; }
  renderPhone();
}
const mmss = t => `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
function renderPhone() {
  const s = PH.st, p = s.pairing, ready = s.enabled && s.phase === "ready";
  $("#set-phone-say").textContent = !s.supported ? s.why : "Use UnderCover from your phone, at home or away. One link works for both.";
  $("#set-phone-row").hidden = s.offered === false && !s.enabled;   // (a release without the phone link: no setup at all)
  $("#phone-setup").hidden = s.enabled;
  $("#phone-setup").disabled = !s.supported;
  $("#phone-box").hidden = !s.enabled;
  if (!s.enabled) { clearInterval(PH.tick); clearInterval(PH.poll); return; }
  // the setup's step (none once ready); the error it's retrying past, or what stops the link's listener
  let say = PHONE_STEP[s.phase] || "";
  if (s.phase === "fetching" && s.progress && s.progress.total) say += ` ${Math.round(100 * s.progress.done / s.progress.total)}%`;
  const retry = !s.problem && s.error ? (PHONE_NET.test(s.error) ? "No internet right now; trying again." : "Trying again.") : "";
  say = s.problem || [say, retry].filter(Boolean).join(" ");
  if (s.offered === false) say = s.why;   // (switched on before: its phones on the home Wi-Fi, no link)
  const step = $("#phone-step"), deep = document.createElement("span");
  deep.className = "kv2"; deep.dataset.deep = ""; deep.textContent = !s.problem && s.error && s.offered !== false ? ` (${s.error})` : "";
  step.hidden = !say; step.replaceChildren(say, deep);
  const si = $("#phone-signin"), ap = $("#phone-approve");
  si.hidden = !s.auth_url; if (s.auth_url) si.href = s.auth_url;
  // the sign-in as a QR code only when asked for (a code on screen can be read by any camera or screen share)
  if (!s.auth_qr) PH.qrAsked = false;
  $("#phone-signin-phone").hidden = !s.auth_qr || PH.qrAsked;
  $("#phone-signin-qr").hidden = !(s.auth_qr && PH.qrAsked); if (s.auth_qr && PH.qrAsked) phoneDraw("phone-signin-qr", s.auth_qr);   // (an SVG the server made)
  // which Tailscale account this PC is signed in to: someone else's sign-in would show here
  $("#phone-account").hidden = !s.account;
  if (s.account) phoneDraw("phone-account", `Signed in to Tailscale as <b>${esc(s.account)}</b>. Not you? <button class="linkbtn" id="phone-notme" type="button">Sign in with another account</button>`) && ($("#phone-notme").onclick = () => $("#phone-reaccount").click());
  ap.hidden = !s.approve_url; if (s.approve_url) ap.href = s.approve_url;
  $("#phone-ct").hidden = !s.approve_url;
  $("#set-away-private").setAttribute("aria-checked", !!s.private);
  $("#phone-shared").hidden = s.phase !== "shared";
  $("#phone-private-note").hidden = !s.private;
  // the phones asking in: a new one (it scanned the QR or typed the code) or one from before switching to the link
  phoneDraw("phone-asks", s.pending.map(d => `
    <div class="sys" data-ask="${esc(d.id)}"><span><b>${esc(d.name)}</b> ${d.asks === "move" ? "wants to switch to the new link." : "wants to connect."} Allow only if your phone shows <b class="mono">${esc(d.match || "")}</b>.</span>
      <span class="acts"><button class="btn" type="button" data-allow="${esc(d.id)}">Allow</button><button class="btn" type="button" data-refuse="${esc(d.id)}">No</button></span></div>`).join(""));
  $$("#phone-asks [data-allow]").forEach(b => b.onclick = async () => {
    try { PH.st = await api("/api/phone/allow", { json: { id: b.dataset.allow } }); renderPhone(); } catch (e) { showError(e.message, "Couldn't allow it"); loadPhone(); }
  });
  $$("#phone-asks [data-refuse]").forEach(b => b.onclick = async () => {
    try { PH.st = await api("/api/phone/refuse", { json: { id: b.dataset.refuse } }); renderPhone(); } catch (e) { showError(e.message); loadPhone(); }
  });
  // the QR (the link's pair page, its code after #), or the typed code when asked for
  const known = s.devices.filter(d => !d.pending);
  $("#phone-ready").hidden = !ready || !!p;
  $("#phone-pair").textContent = known.length ? "Connect another phone" : "Connect a phone";
  $("#phone-pairing").hidden = !p;
  clearInterval(PH.tick);
  if (p) {
    phoneDraw("phone-qr", p.qr);   // an SVG made by the server (core/qr.py)
    $("#phone-qr").hidden = !!p.short; $("#phone-point").hidden = !!p.short;
    $("#phone-typed").hidden = !p.short; $("#phone-short").hidden = !!p.short;
    $("#phone-url").textContent = p.url; $("#phone-code").textContent = p.code;
    $("#phone-wrong").hidden = !p.wrong;
    $("#phone-wrong").textContent = `${p.wrong} wrong ${p.wrong === 1 ? "try" : "tries"} on this code so far.`;
    const left = () => {
      const t = Math.round((p.short ? p.short.until : p.until) - Date.now() / 1000);
      if (t <= 0) { $("#phone-left").textContent = "That code has run out."; clearInterval(PH.tick); return loadPhone(); }
      $("#phone-left").textContent = `Works once, for another ${mmss(t)}`;
    };
    left(); PH.tick = setInterval(left, 1000);
  }
  // the phones: Remove ends a phone's way in at once (the next thing it asks for is refused, and it forgets the page)
  const was = PH.seen; PH.seen = new Set(known.map(d => d.id));
  const fresh = was ? known.find(d => !was.has(d.id) && !d.moving) : null;
  if (fresh) showError(`${fresh.name} is connected.`, "Phone connected", null, true);
  const drew = phoneDraw("phone-devices", known.length ? known.map(d => `
    <div class="sys" data-device="${esc(d.id)}"><span><b>${esc(d.name)}</b>${facts([`Connected ${dayWord(d.paired)}${dateOf(d.paired) ? ", " + dateOf(d.paired).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }) : ""}`, { t: `Last seen ${d.seen}`, muted: true }])}
      ${d.lan ? `<small class="meta">On its old address until it switches to the new link.</small>` : ""}<span class="kv2" data-deep>${esc(d.ip || "")}</span></span>
      <span class="acts"><button class="btn" type="button" data-revoke="${esc(d.id)}">Remove</button></span></div>`).join("")
    : ready ? `<p class="meta">No phones on file yet.</p>` : "");
  if (drew) $$("#phone-devices [data-revoke]").forEach(b => confirmClick(b, "Remove? Click again", async () => {
    PH.st = await api("/api/phone/revoke", { json: { id: b.dataset.revoke } }); renderPhone();
  }));
  $("#phone-all-wrap").hidden = known.length < 2;
  $("#phone-link").hidden = !s.link;
  if (s.link) $("#phone-link").innerHTML = `Your phone's link: <b class="mono">${esc(s.link)}</b>`;
  if (s.lan) phoneChecks(); else { $("#phone-checks").innerHTML = ""; phoneChecksAt = 0; }   // (the home Wi-Fi's checks: only while a phone from before uses it)
  clearInterval(PH.poll);
  if (!ready || p || s.pending.length || s.lan) PH.poll = setInterval(() => { if (R.room === "settings" && !document.hidden) loadPhone(); }, 3000);
}
// UnderCover Remote's card (app/remote_api.state): the PC's, and from afar its Guests for the owner (body[data-owner], app.js),
// with everything that stays at the PC marked data-pc. Link to Discord makes a link that works once, for ten
// minutes: opened on a device and logged in with Discord, it makes that device this PC's owner's. The card then holds
// the devices with Remove, Add a device, the owner's full rights from afar, and what was done from afar.
const RM = { st: null, url: null, tick: null, poll: null, seen: null, said: null, invite: null };
const REMOTE_HOST = s => (s.site || s.host.site || "").replace(/^https?:\/\//, "");
const OWNER_AFAR = () => document.body.hasAttribute("data-owner");
async function loadRemote(after) {
  if (AWAY_PAGE() && !OWNER_AFAR()) return;
  try { RM.st = after || await api("/api/remote"); } catch (e) { return; }   // (an older server: no card)
  if (RM.st.url) RM.url = { url: RM.st.url, qr: RM.st.qr, until: RM.st.until, add: !!RM.add };
  renderRemote();
}
function renderRemote() {
  const s = RM.st, now = Date.now() / 1000;
  const own = s.codes.filter(c => c.kind !== "invite");   // (an invite is a guest's link, out for a day: it has its own place below)
  const out = own.filter(c => c.until > now).sort((a, b) => b.until - a.until)[0];
  if (RM.url && !own.some(c => c.until === RM.url.until && c.until > now)) RM.url = null;   // its own code was used, or ran out
  $("#set-remote-row").hidden = !s.offered;
  $("#set-remote-say").textContent = s.unreadable ? "Remote's record (remote.json) can't be read, so Remote is off. Nothing was changed in it."
    : OWNER_AFAR() ? "Invite a friend to this PC, or show a guest out. The rest of Remote's settings are on the PC."
    : `Use this PC from any browser, anywhere: log in with Discord at ${REMOTE_HOST(s)}. Sealed end to end, so the site in the middle carries it and can't read it.`;
  $("#remote-link").hidden = s.linked || !!out || s.unreadable;
  const open = s.offered && !s.unreadable && (s.linked || !!out);
  $("#remote-on").hidden = !open || s.on;
  $("#remote-box").hidden = !open;
  clearInterval(RM.tick); clearInterval(RM.poll);
  if (!open) return;
  // where the connection stands
  const live = s.link.sessions.length;
  const say = !s.on ? "Remote is off: nothing connects out, and nobody gets in."
    : s.link.state === "connected" ? (s.linked ? (live ? `${live} ${live === 1 ? "device is" : "devices are"} in right now.` : "Ready. Nobody is in right now.") : "")
    : s.link.text || "Connecting…";
  $("#remote-status").hidden = !say; $("#remote-status").textContent = say;
  // a link that is out: its QR and address while this page still has them (they are shown once), else only its time
  $("#remote-linking").hidden = !RM.url || !s.on; $("#remote-out").hidden = !out || (!!RM.url && s.on);   // (off: nothing would answer the link)
  if (RM.url) {
    phoneDraw("remote-qr", RM.url.qr);   // an SVG made by the server (core/qr.py)
    $("#remote-open").href = RM.url.url;
    $("#remote-how").textContent = RM.url.add ? "Open this on the new device and log in with the same Discord account. Point a phone's camera at it, or:"
      : "Open this on the device you want to use and log in with Discord. That device becomes yours on this PC. Point a phone's camera at it, or:";
  }
  if (out) {
    const left = () => {
      const t = Math.ceil(out.until - Date.now() / 1000);   // (rounded up: at 0 the code is past, here and at the server)
      if (t <= 0) { clearInterval(RM.tick); RM.url = null; return loadRemote(); }
      $("#remote-left").textContent = `Works once, for another ${mmss(t)}. Anyone with this link can take that place, so don't pass it on.`;
      $("#remote-out-left").textContent = `A link is out for another ${mmss(t)}.`;
    };
    left(); RM.tick = setInterval(left, 1000);
  }
  // the people and their devices: Remove ends a device's way in at once
  const devices = s.people.flatMap(p => p.devices.map(d => ({ ...d, person: p })));
  const was = RM.seen; RM.seen = new Set(devices.map(d => d.id));
  const fresh = was ? devices.find(d => !was.has(d.id)) : null;
  if (fresh) showError(`${fresh.name} is linked.`, "UnderCover Remote", null, true);
  const drew = phoneDraw("remote-people", devices.map(d => `
    <div class="sys" data-device="${esc(d.id)}"><span><b>${esc(d.name)}</b>${facts([d.person.owner ? `${d.person.label} (you)` : d.person.label,   // (facts escapes)
      `Linked ${dayWord(d.added)}`, d.used > d.added + 60 ? `Last used ${dayWord(d.used)}` : ""].filter(Boolean))}</span>
      <span class="acts"><button class="btn" type="button" data-remove="${esc(d.id)}">Remove</button></span></div>`).join(""));
  if (drew) $$("#remote-people [data-remove]").forEach(b => confirmClick(b, "Remove? Click again", async () => {
    await removeDevice(b.dataset.remove, devices.find(d => d.id === b.dataset.remove)?.name);
  }));
  $("#remote-add-row").hidden = !s.linked || !!out;
  $("#remote-closed-row").hidden = !s.linked || !s.asks_closed || (OWNER_AFAR() && !s.full_rights);   // (answering, and this, take full rights from afar)
  $("#remote-rights-row").hidden = !s.linked;
  $("#remote-rights").setAttribute("aria-checked", String(!!s.full_rights));
  $("#remote-name-row").hidden = !s.linked;
  if (document.activeElement !== $("#remote-name")) $("#remote-name").value = s.name || "";
  // a relay with several sites: which one this PC's links open (one site: nothing to pick)
  const sites = s.sites || [];
  $("#remote-site-row").hidden = sites.length < 2;
  if (sites.length > 1 && document.activeElement !== $("#remote-site")) {
    $("#remote-site").innerHTML = sites.map(u => `<option value="${esc(u)}">${esc(u.replace(/^https?:\/\//, ""))}</option>`).join("");
    $("#remote-site").value = s.site;
  }
  // guests (sharing): Invite someone, the invites still out, and each guest with Remove
  const sharing = !!s.sharing && s.linked, guests = sharing ? s.people.filter(p => !p.owner) : [];
  $("#remote-guests").hidden = !sharing;
  if (sharing) {
    const invites = s.codes.filter(c => c.kind === "invite" && c.until > now).sort((a, b) => a.until - b.until);
    if (RM.invite && !invites.some(c => c.until === RM.invite.until)) RM.invite = null;   // used, cancelled or ran out: its address leaves the page
    const noRights = OWNER_AFAR() && !s.full_rights;   // (inviting from afar needs full rights; Cancel and Remove don't: app/phone_api.ROUTES)
    $("#remote-invite").hidden = !s.on || noRights;   // (off: a link made now would be shown to nobody, and nothing would answer it)
    $("#remote-invite-pc").hidden = !s.on || !noRights;
    if (!s.on || noRights) $("#remote-inviting").hidden = true;
    const copy = $("#remote-invite-copy");
    if (!copy.dataset.said) copy.textContent = copyWord();
    $("#remote-invited").hidden = !RM.invite || !s.on;
    if (RM.invite) {
      phoneDraw("remote-invite-qr", RM.invite.qr);   // an SVG made by the server (core/qr.py)
      $("#remote-invite-url").value = RM.invite.url;
      $("#remote-invite-how").textContent = `${RM.invite.label}'s link. Good for one person, for a day. Send it to them yourself.`;
    }
    const until = t => new Date(t * 1000).toLocaleString(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" });
    if (phoneDraw("remote-invites", invites.map(c => `
      <div class="sys"><span><b>${esc(c.label)}</b>${facts(["Invited", `Their link works once, until ${until(c.until)}`])}</span>
        <span class="acts"><button class="btn" type="button" data-cancel="${esc(c.id)}">Cancel</button></span></div>`).join("")))
      $$("#remote-invites [data-cancel]").forEach(b => { b.onclick = remoteDo("/api/remote/cancel-invite", { id: b.dataset.cancel }, "Couldn't cancel it"); });
    if (phoneDraw("remote-guest-list", guests.map(p => `
      <div class="sys" data-guest="${esc(p.sub)}"><span><b>${esc(p.label)}</b>${facts(["Guest", p.account ? `Their account calls itself ${p.account}` : "",
        `${p.devices.length} ${p.devices.length === 1 ? "device" : "devices"}`, p.invited_by && p.invited_by !== "pc" && !devices.some(d => d.id === p.invited_by) ? "Invited from a device you've removed" : ""].filter(Boolean))}</span>
        <span class="acts"><button class="btn" type="button" data-remove-person="${esc(p.sub)}">Remove</button></span></div>`).join("")))
      $$("#remote-guest-list [data-remove-person]").forEach(b => confirmClick(b, "Remove? Click again", () => removeGuest(b.dataset.removePerson, guests.find(p => p.sub === b.dataset.removePerson)?.label)));
    $("#remote-guest-say").hidden = !guests.length;
  }
  $("#remote-off-say").hidden = !s.on || !guests.length;
  // what was done from afar with the owner's full rights (since UnderCover started; the Doctor's log keeps the rest).
  // A guest who came in has Remove beside the line, while they are still a person here
  if (phoneDraw("remote-notices", s.notices.slice(-5).reverse().map(n => `
    <div class="sys"><span><b>From afar</b><small class="meta">${esc(n.who)}${n.device ? ` (${esc(n.device)})` : ""} ${esc(n.what)} · ${new Date(n.at * 1000).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}</small></span>${
      n.guest && guests.some(p => p.sub === n.guest) ? `<span class="acts"><button class="btn" type="button" data-shown-out="${esc(n.guest)}">Remove</button></span>` : ""}</div>`).join("")))
    $$("#remote-notices [data-shown-out]").forEach(b => { b.onclick = () => removeGuest(b.dataset.shownOut, guests.find(p => p.sub === b.dataset.shownOut)?.label); });
  $("#remote-off").hidden = !s.on;
  $("#remote-unlink-wrap").hidden = !s.linked;
  if (s.on) RM.poll = setInterval(() => { if (R.room === "settings" && !document.hidden) loadRemote(); }, out ? 3000 : 15000);
}
// Something done from afar is said on the PC's page in whatever room it is (the status poll carries the count and the
// newest; app/remote_api.said). The first look says nothing old; a real error on screen isn't covered, it waits.
function afarSaid(fa) {
  if (!fa || typeof fa.n !== "number") return;
  const was = RM.said, now = { since: fa.since, n: fa.n };
  if (!was) { RM.said = now; return; }
  const fresh = was.since === now.since && now.n >= was.n ? now.n - was.n : now.n;   // (another run: UnderCover restarted)
  if (fresh <= 0 || !fa.last) { RM.said = now; return; }
  if (!$("#err").hidden && !$("#err").classList.contains("info")) return;
  RM.said = now;
  // a guest who just came in: the notice stays up, with Remove (no question is asked before they are in: this is the way out)
  const guest = typeof fa.last.guest === "string" && fa.last.guest ? fa.last.guest : null;
  showError(`${fa.last.who} (${fa.last.device}) ${fa.last.what}.${fresh > 1 ? ` And ${fresh - 1} more: Settings lists them.` : ""}`, guest ? "A guest came in" : "From afar",
    guest ? { label: "Remove", run: () => removeGuest(guest, fa.last.who) } : null, true);
  if (R.room === "settings") loadRemote();
}
// New browsers that ask to be added (the status's new_browsers; core/remote.new_ask), said in any room until answered or
// run out. The number is typed, never shown or offered here: only the browser it stands on can give it.
function newBrowsers(list) {
  list = Array.isArray(list) ? list : [];
  const box = $("#newbrowser"), ids = list.map(a => a.id).join(" ");
  if (box.dataset.ids !== ids) { box.dataset.ids = ids; $("#newbrowser-wrong").hidden = true; }
  $("#newbrowser-two").hidden = list.length < 2;
  const typed = $$("#newbrowser-list input").map(i => ({ id: i.dataset.askNumber, v: i.value, on: document.activeElement === i }));   // (a second ask leaves what's typed for the first)
  if (phoneDraw("newbrowser-list", list.map(a => `
    <div class="sys"><span><b>It calls itself ${esc(a.name)}</b>${facts([`Asked at ${new Date(a.at * 1000).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}`])}</span>
      <span class="acts"><input type="text" inputmode="numeric" autocomplete="off" maxlength="9" placeholder="Its number" aria-label="The number ${esc(a.name)} shows" data-ask-number="${esc(a.id)}"><button class="btn primary" type="button" data-ask="${esc(a.id)}">Add it</button></span></div>`).join(""))) {
    $$("#newbrowser-list [data-ask]").forEach(b => { b.onclick = () => answerAsk(b.dataset.ask, list.find(a => a.id === b.dataset.ask).name); });
    typed.forEach(t => { const i = $(`#newbrowser-list [data-ask-number="${t.id}"]`); if (i) { i.value = t.v; if (t.on) i.focus(); } });
    $$("#newbrowser-list [data-ask-number]").forEach(i => { i.onkeydown = e => { if (e.key === "Enter") $(`#newbrowser-list [data-ask="${i.dataset.askNumber}"]`).click(); }; });
  }
  box.hidden = !list.length;
}
async function answerAsk(id, name) {
  const field = $(`#newbrowser-list [data-ask-number="${id}"]`), b = $(`#newbrowser-list [data-ask="${id}"]`), wrong = $("#newbrowser-wrong");
  if (b.disabled) return;
  b.disabled = true; wrong.hidden = true;
  try {
    asksAnswered(await api("/api/remote/ask", { json: { id, number: field.value } }));
    showError(`${name} is added. Press Open it on that browser.`, "UnderCover Remote", null, true);
  } catch (e) {
    // (the ask may be over with this: then its row goes, and what was said moves to the page's own line)
    const st = await api("/api/remote").catch(() => null);
    if (st) asksAnswered(st);
    if (!st || (st.asks || []).some(a => a.id === id)) { wrong.textContent = e.message; wrong.hidden = false; field.select(); }
    else showError(e.message, "That browser wasn't added");
  } finally { b.disabled = false; }
}
function asksAnswered(st) {
  newBrowsers(st.asks);
  if (R.room === "settings") loadRemote(st); else RM.st = st;
}
confirmClick($("#newbrowser-no"), "Drop it? Click again", async () => {
  asksAnswered(await api("/api/remote/ask-no", { json: {} }));
  showError("No browser was added, and none can ask until you allow it in Settings. If you didn't ask, somebody may be signed in to your Discord: sign out everywhere there and change its password.",
    "UnderCover Remote", { label: "Got it", run: () => { $("#err").hidden = true; } }, true);
});
// A device was removed: what came in through it is still in. It may have been lost, and the invite or the new device
// somebody else's doing, so each guest and each device is named, with Remove when there is just one.
function stillIn(st, id, name) {
  const people = st.people || [], guests = people.filter(p => !p.owner && p.invited_by === id);
  const added = people.filter(p => !guests.includes(p)).flatMap(p => p.devices.filter(d => d.added_by === id));
  const all = [...guests.map(p => p.label), ...added.map(d => d.name)];
  if (!all.length) return;
  const and = l => l.length < 2 ? l.join("") : `${l.slice(0, -1).join(", ")} and ${l.at(-1)}`, from = name || "that device";
  const said = [guests.length ? `${and(guests.map(p => p.label))} came in with an invite made on ${from}, and ${guests.length > 1 ? "are" : "is"} still a guest here.` : "",
    added.length ? `${and(added.map(d => d.name))} ${added.length > 1 ? "were" : "was"} added from ${from}, and can still get in.` : ""].filter(Boolean).join(" ");
  const one = all.length === 1;
  showError(said + (one ? "" : " Remove is beside each one in the list."), added.length ? "Still let in" : "Still a guest",
    one ? { label: "Remove", run: () => guests[0] ? removeGuest(guests[0].sub, guests[0].label) : removeDevice(added[0].id, added[0].name) } : null, true);
}
async function removeDevice(id, name) {
  try { const st = await api("/api/remote/remove-device", { json: { id } }); loadRemote(st); stillIn(st, id, name); } catch (e) { showError(e.message, "Couldn't remove it"); }
}
// Remove a guest: their way in ends and their work stops at once; what they made stays on the PC.
async function removeGuest(sub, label) {
  try {
    const st = await api("/api/remote/remove-person", { json: { sub } });
    showError(`${label || "That guest"} was shown out. Their work was stopped; what they made stays on this PC.`, "UnderCover Remote", null, true);
    if (R.room === "settings") loadRemote(st); else RM.st = st;
  } catch (e) { showError(e.message, "Couldn't remove them"); }
}
const remoteDo = (path, body, title, add) => async () => {
  try { RM.add = !!add; await loadRemote(await api(path, { json: body })); } catch (e) { showError(e.message, title); }
};
$("#remote-link").onclick = remoteDo("/api/remote/link", {}, "Couldn't make a link");
$("#remote-again").onclick = () => remoteDo(RM.st && RM.st.linked ? "/api/remote/device-code" : "/api/remote/link", {}, "Couldn't make a link", RM.st && RM.st.linked)();
$("#remote-add").onclick = remoteDo("/api/remote/device-code", {}, "Couldn't make a link", true);
// Invite someone: a name first (whose work is whose), then their link, shown once with its QR
$("#remote-invite").onclick = () => { $("#remote-inviting").hidden = false; $("#remote-guest-name").focus(); };
$("#remote-invite-no").onclick = () => { $("#remote-inviting").hidden = true; $("#remote-guest-name").value = ""; };
$("#remote-invite-make").onclick = async () => {
  const label = $("#remote-guest-name").value.trim();
  if (!label) return showError("Give them a name first, so you know whose work is whose.", "Couldn't make a link");
  try {
    const { url, qr, until, ...st } = await api("/api/remote/invite", { json: { label, groups: ["make"] } });   // (its address is the invite's, never the owner's own link)
    RM.invite = { url, qr, until, label };
    $("#remote-inviting").hidden = true; $("#remote-guest-name").value = "";
    await loadRemote(st);
  } catch (e) { showError(e.message, "Couldn't make a link"); }
};
$("#remote-guest-name").onkeydown = e => { if (e.key === "Enter") $("#remote-invite-make").click(); };
// from afar the page runs sealed in the site's frame, with no clipboard (on purpose): the button selects the address instead
const copyWord = () => OWNER_AFAR() ? "Select link" : "Copy link";
$("#remote-invite-copy").onclick = async () => {
  const b = $("#remote-invite-copy"), url = $("#remote-invite-url"), afar = OWNER_AFAR();
  const pick = () => { url.focus(); url.setSelectionRange(0, url.value.length); };
  b.dataset.said = "1";
  if (afar) { pick(); b.textContent = "Now copy it"; }
  else try { await navigator.clipboard.writeText(url.value); b.textContent = "Copied"; }
  catch (e) { pick(); b.textContent = "Select and copy it"; }
  setTimeout(() => { delete b.dataset.said; b.textContent = copyWord(); }, 3000);
};
$("#remote-on").onclick = remoteDo("/api/remote", { on: true }, "Couldn't turn Remote on");
$("#remote-allow").onclick = remoteDo("/api/remote/ask-allow", {}, "Couldn't allow it");
$("#remote-name").onchange = () => remoteDo("/api/remote/name", { name: $("#remote-name").value }, "Couldn't name this PC")();
$("#remote-site").onchange = () => remoteDo("/api/remote/site", { site: $("#remote-site").value }, "Couldn't change the site")();
$("#remote-rights").onclick = () => remoteDo("/api/remote/rights", { on: $("#remote-rights").getAttribute("aria-checked") !== "true" }, "Couldn't change full rights")();
confirmClick($("#remote-off"), "Turn off? Click again", async () => { await loadRemote(await api("/api/remote", { json: { on: false } })); });
confirmClick($("#remote-unlink"), "Unlink? Every device is removed. Click again", async () => { RM.url = null; await loadRemote(await api("/api/remote/unlink", { json: {} })); });
// the Doctor's two network rows (home network type, Windows Firewall) while a phone from before still uses the home
// Wi-Fi; at most every 10 s
let phoneChecksAt = 0;
async function phoneChecks() {
  if (Date.now() - phoneChecksAt < 10000) return;
  phoneChecksAt = Date.now();
  try {
    const rows = (await api("/api/doctor")).results.filter(r => r.group === "network");
    $("#phone-checks").innerHTML = rows.map(doctorRow).join("");
  } catch (e) { $("#phone-checks").innerHTML = ""; }
}
const phoneDo = (path, body, title) => async () => {
  try { PH.st = await api(path, { json: body }); renderPhone(); } catch (e) { showError(e.message, title); }
};
$("#phone-setup").onclick = phoneDo("/api/phone", { on: true }, "Couldn't set up your phone");
$("#phone-pair").onclick = phoneDo("/api/phone/pair", {}, "Couldn't make a code");
$("#phone-short").onclick = phoneDo("/api/phone/pair/short", {}, "Couldn't make a code");
$("#phone-pair-x").onclick = phoneDo("/api/phone/pair/cancel", {});
confirmClick($("#phone-off"), "Turn off? Click again", async () => { PH.st = await api("/api/phone", { json: { on: false } }); renderPhone(); });
confirmClick($("#phone-all"), "Remove all? Click again", async () => { PH.st = await api("/api/phone/revoke-all", { json: {} }); renderPhone(); });
$("#set-away-private").onclick = async () => {   // Deep Cover: Serve on the tailnet instead of Funnel's public link
  const priv = $("#set-away-private").getAttribute("aria-checked") !== "true";
  await phoneDo("/api/phone", { private: priv }, "Couldn't change Private")();
};
confirmClick($("#away-forget"), "Forget? Click again", async () => { PH.st = await api("/api/phone/forget", { json: {} }); renderPhone(); });
$("#phone-recheck").onclick = phoneDo("/api/phone", { recheck: true }, "Couldn't check");
$("#phone-signin-phone").onclick = () => { PH.qrAsked = true; renderPhone(); };
// another Tailscale account: sign this one out, then set up again (the card shows the new sign-in)
$("#phone-reaccount").onclick = async () => {
  try { await api("/api/phone/forget", { json: {} }); PH.st = await api("/api/phone", { json: { on: true } }); renderPhone(); }
  catch (e) { showError(e.message, "Couldn't change the account"); loadPhone(); }
};
// a phone from before, on the home Wi-Fi: Switch asks for its one-use move code and opens the link with it (app.js
// shows #ph-move only on such a phone)
$("#ph-move-go").onclick = async () => {
  try { location.href = (await api("/api/phone/move/link", { json: {} })).url; }
  catch (e) { showError(e.message, "Couldn't switch"); }
};
