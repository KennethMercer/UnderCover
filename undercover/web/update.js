"use strict";
// Check for updates, update in place (1.3; core/update.py, app/update_api.py): the System room's UnderCover row. A quiet
// line when a newer release is out ("UnderCover 1.3.1 is ready · What's new · Update"); Update waits for work being made
// ("Update when it's done"). A source checkout, or a release that can't install over this one, gets the release page
// instead of the button. The PC's only (data-pc). The strip (work.js renderBar) asks updateStrip() when nothing runs.
// The words: the maintainers' notes, updater-copy. Uses app.js (api, esc, showError) and work.js (hhmm).

const UP = { st: null, ask: null, poll: 0 };

async function loadUpdate() {
  try { UP.st = await api("/api/update"); } catch (e) { return; }   // (a phone: the PC's only)
  renderUpdate();
  if (typeof renderBar === "function") renderBar();
  clearTimeout(UP.poll);
  UP.poll = setTimeout(loadUpdate, UP.st.checking || UP.st.fetching || UP.st.armed || UP.st.handing ? 3000 : 10 * 60 * 1000);   // (fast while something moves)
}

const upWhy = w => w ? `${esc(w)} ` : "";
function updateLine(s) {
  const o = s.offer, last = s.last;
  if (s.handing) return `Updating to ${esc(s.handing)}. Back in about a minute.`;
  if (o && s.armed) return `${esc(o.version)} goes in once ${s.waiting_for ? `\u201c${esc(s.waiting_for)}\u201d` : "the work being made"} is done.`;
  if (o) return `<b>UnderCover ${esc(o.version)} is ready.</b> <a href="${esc(o.notes)}" target="_blank" rel="noopener">What's new</a>`;
  if (last && !last.ok) return last.rolled_back ? `The update to ${esc(last.to)} didn't take. ${upWhy(last.why)}${esc(s.version)} is back, as it was.`
    : `The update to ${esc(last.to)} didn't finish. ${upWhy(last.why)}Download it from its ${last.page ? `<a href="${esc(last.page)}" target="_blank" rel="noopener">release page</a>` : "release page"} to finish by hand.`;
  if (s.checking) return "Checking for updates…";
  if (s.error) return esc(s.error);
  if (last?.ok) return `Updated to ${esc(s.version)}.`;
  if (s.checked) return `Up to date · checked at ${esc(hhmm(s.checked))}`;
  return "";
}

// a refusal that needs a yes because there'd be no way back comes as the state's error, ending "Update anyway?"
const upAnyway = s => /Update anyway\?$/.test(s?.error || "");

function renderUpdate() {
  const s = UP.st; if (!s) return;
  if (upAnyway(s) && UP.ask !== "anyway") UP.ask = "anyway";
  const o = s.offer, line = updateLine(s);
  $("#sys-update").hidden = !line;
  $("#sys-update").innerHTML = line;
  $("#sys-update-auto").checked = !!s.auto;
  let btns = "";
  if (o && (s.by_hand || !s.can_install)) {   // a source checkout, or too old to update itself: the release page
    btns = `<a class="btn" href="${esc(o.notes)}" target="_blank" rel="noopener">Release page</a>` +
      (s.by_hand ? `<small class="meta">This version is too old to update itself. Download ${esc(o.version)} from its release page.</small>`
        : `<small class="meta">${esc(s.why_not)}</small>`);
  } else if (s.handing) btns = "";
  else if (o && s.fetching) btns = `<button class="btn" type="button" disabled>Getting ${esc(o.version)}…</button>`;
  else if (o && s.armed) btns = `<button class="linkbtn" type="button" data-up="cancel">Don't update</button>`;
  else if (o && UP.ask === "busy") btns = (UP.busy ? `<small class="meta">${esc(UP.busy)}</small>` : "") + `<button class="btn primary" type="button" data-up="idle">Update when it's done</button><button class="linkbtn" type="button" data-up="no">Not now</button>`;
  else if (o && UP.ask === "anyway") btns = `<small class="meta">${esc(s.error)}</small><button class="btn" type="button" data-up="anyway">Update anyway</button><button class="linkbtn" type="button" data-up="no">Not now</button>`;
  else if (o) btns = `<button class="btn primary" type="button" data-up="now">Update</button><small class="meta">UnderCover closes, installs it and opens again. About a minute; your voices, songs and settings stay as they are.</small>`;
  if (s.keys && !s.handing && (!o || !s.fetching)) btns += `<button class="linkbtn" type="button" data-up="check"${s.checking ? " disabled" : ""}>Check now</button>`;
  $("#sys-update-acts").innerHTML = btns;
}

async function upAct(what, b) {
  if (what === "no") { UP.ask = null; UP.busy = ""; if (UP.st) UP.st.error = null; return renderUpdate(); }
  if (b) b.disabled = true;
  try {
    if (what === "check") UP.st = await api("/api/update/check", { json: {} });
    else if (what === "cancel") UP.st = await api("/api/update/cancel", { json: {} });
    else { UP.ask = null; UP.busy = ""; UP.st = await api("/api/update/install", { json: { when: what } }); }
  } catch (err) {
    if (err.status === 409) { UP.ask = "busy"; UP.busy = err.message; }   // ("“Plankton cover” is still being made.")
    else showError(err.message, "Couldn't update");
    if (err.data?.version) UP.st = err.data;
  }
  renderUpdate();
  if (typeof renderBar === "function") renderBar();
  clearTimeout(UP.poll); UP.poll = setTimeout(loadUpdate, 1500);
}
$("#sys-update-acts").addEventListener("click", e => {
  const b = e.target.closest("[data-up]"); if (b) upAct(b.dataset.up, b);
});

// The strip (work.js renderBar), the PC's only: while work runs and an update waits for it, " · then the update" after
// the job's own text; when nothing runs, the update's own line. "Updated to 1.3.0" shows once after an update, until What's
// new is opened or something starts, and never while the What's new card is up (it says it better).
const UP_SAID = "uc-updated-said";
const upPC = () => document.body.dataset.client !== "phone";
function updateStripTail() { return upPC() && UP.st?.offer && UP.st.armed ? " · then the update" : ""; }
function updateStrip() {
  const s = UP.st; if (!s || !upPC()) return null;
  if (s.handing) return { text: `Updating to ${s.handing}. Back in about a minute.` };
  if (s.offer && !s.armed && !s.fetching && !s.by_hand && s.can_install) return { text: `UnderCover ${s.offer.version} is ready`, notes: s.offer.notes, go: true };
  if (s.last?.ok && store.get(UP_SAID, null) !== s.version && $("#wn").hidden) return { text: `Updated to ${s.version}`, notes: "room" };
  if (s.last && !s.last.ok && !s.offer && store.get(UP_SAID, null) !== upFailKey(s))   // (once, like "Updated to"; the row says the rest)
    return { text: `The update to ${s.last.to} didn't ${s.last.rolled_back ? "take" : "finish"}`, notes: "room", label: "What happened" };
  return null;
}
const upFailKey = s => `not-${s.last.to}-${s.last.from}`;
function updateSaid() { const l = UP.st?.last; if (l) store.set(UP_SAID, l.ok ? UP.st.version : upFailKey(UP.st)); }   // (the strip's "Updated to" goes)
$("#wb-up-notes").onclick = e => {
  e.stopPropagation();
  const s = UP.st, o = s?.offer;
  if (o && !s.handing) return window.open(o.notes, "_blank", "noopener");
  updateSaid();
  location.hash = "#safehouse/system"; window.scrollTo({ top: 0 });
  if (typeof renderBar === "function") renderBar();
};
$("#wb-up-go").onclick = e => { e.stopPropagation(); upAct("now", e.currentTarget); };
loadUpdate();
$("#sys-update-auto").onchange = async e => {
  try { UP.st = await api("/api/update/settings", { json: { auto: e.target.checked } }); renderUpdate(); }
  catch (err) { e.target.checked = !e.target.checked; showError(err.message, "Couldn't change that"); }
};
