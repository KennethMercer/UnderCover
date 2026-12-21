"use strict";
// Check for updates, update in place (1.3; core/update.py, app/update_api.py): the System room's UnderCover row. A quiet
// line when a newer release is out ("UnderCover 1.3.1 is ready · What's new · Update"); Update waits for work being made
// ("Update when this finishes"). A source checkout, or a release that can't install over this one, gets the release page
// instead of the button. The PC's only (data-pc). Uses app.js (api, esc, showError) and work.js (hhmm).

const UP = { st: null, ask: null, poll: 0 };

async function loadUpdate() {
  try { UP.st = await api("/api/update"); } catch (e) { return; }
  renderUpdate();
  clearTimeout(UP.poll);
  if (UP.st.checking || UP.st.fetching || UP.st.armed) UP.poll = setTimeout(loadUpdate, 3000);   // (while something moves)
}

function updateLine(s) {
  const o = s.offer, last = s.last;
  if (o) return `<b>UnderCover ${esc(o.version)} is ready.</b> <a href="${esc(o.notes)}" target="_blank" rel="noopener">What's new</a>`;
  if (last && !last.ok) return last.rolled_back ? `The update to ${esc(last.to)} didn't take, so ${esc(s.version)} was put back.`
    : `The update to ${esc(last.to)} didn't finish. ${esc(last.why)}`;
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
      (s.by_hand ? `<small class="meta">This version is too old to update itself: download ${esc(o.version)} from its page.</small>`
        : `<small class="meta">${esc(s.why_not)}</small>`);
  } else if (o && s.fetching) btns = `<button class="btn" type="button" disabled>Getting it…</button>`;
  else if (o && s.armed) btns = `<span class="meta">Updates when the work being made finishes.</span><button class="linkbtn" type="button" data-up="cancel">Don't wait</button>`;
  else if (o && UP.ask === "busy") btns = `<button class="btn primary" type="button" data-up="idle">Update when this finishes</button><button class="linkbtn" type="button" data-up="no">Not now</button>`;
  else if (o && UP.ask === "anyway") btns = `<small class="meta">${esc(s.error)}</small><button class="btn" type="button" data-up="anyway">Update anyway</button><button class="linkbtn" type="button" data-up="no">Not now</button>`;
  else if (o) btns = `<button class="btn primary" type="button" data-up="now">Update</button><small class="meta">UnderCover closes, installs it and starts again: about a minute.</small>`;
  if (s.keys && (!o || !s.fetching)) btns += `<button class="linkbtn" type="button" data-up="check"${s.checking ? " disabled" : ""}>Check now</button>`;
  $("#sys-update-acts").innerHTML = btns;
}

$("#sys-update-acts").addEventListener("click", async e => {
  const b = e.target.closest("[data-up]"); if (!b) return;
  const what = b.dataset.up;
  if (what === "no") { UP.ask = null; if (UP.st) UP.st.error = null; return renderUpdate(); }
  b.disabled = true;
  try {
    if (what === "check") UP.st = await api("/api/update/check", { json: {} });
    else if (what === "cancel") UP.st = await api("/api/update/cancel", { json: {} });
    else { UP.ask = null; UP.st = await api("/api/update/install", { json: { when: what } }); }
  } catch (err) {
    if (err.status === 409) UP.ask = "busy";
    else showError(err.message, "Couldn't update");
    if (err.data?.version) UP.st = err.data;
  }
  renderUpdate();
  clearTimeout(UP.poll); UP.poll = setTimeout(loadUpdate, 1500);
});
$("#sys-update-auto").onchange = async e => {
  try { UP.st = await api("/api/update/settings", { json: { auto: e.target.checked } }); renderUpdate(); }
  catch (err) { e.target.checked = !e.target.checked; showError(err.message, "Couldn't change that"); }
};
