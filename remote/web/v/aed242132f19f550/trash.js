// The trash (a section of SafeHouse's Storage room): what a delete asked from afar left behind. Through UnderCover Remote nothing is deleted
// for good: a cover, a speech, a song, a theme or a training project deleted from afar is moved here, and Restore puts it back where it was.
// Only this PC empties it, and never on a timer.
// GET /api/trash -> {items: [{id, kind, label, at, who: {label, device}, state, files, size, why}], size}; POST /api/trash/restore {id} (from
// afar too) or {all: true} (this PC); POST /api/trash/empty {ids} or nothing for all of it (this PC only).
// Uses helpers from app.js ($, $$, esc, api, showError, gb, facts, dayWord, dayTime, upFirst, couldntRead, CONFIRM_MS).
const TRASH = { items: [], size: 0, ask: null, askAt: 0, timer: null, read: false };
const TRASH_KINDS = { cover: "Cover", speech: "Speech", song: "Song", theme: "Theme", project: "Training project" };

async function trashLoad() {
  const row = $("#tr-row"); if (!row) return;
  if (document.body.dataset.client === "phone") { row.hidden = true; $("#trash").hidden = true; return; }   // (a paired phone has no trash: nothing it does goes there)
  try { const r = await api("/api/trash"); TRASH.items = r.items || []; TRASH.size = r.size || 0; TRASH.read = true; }
  catch (e) { if (!TRASH.read) { $("#tr-say").textContent = "not now"; couldntRead($("#tr-body"), "the trash", trashLoad); } return; }
  renderTrash();
}
function renderTrash() {
  const box = $("#tr-body"), n = TRASH.items.length, afar = document.body.dataset.client === "remote";
  $("#tr-say").textContent = n ? gb(TRASH.size) : "empty";
  $("#tr-what").textContent = n ? `${n} thing${n > 1 ? "s" : ""} deleted from afar, kept until this PC empties it` : "what's deleted from afar waits here, never gone for good";
  if (!n) { box.innerHTML = `<p class="meta">Nothing in the trash. What's deleted through UnderCover Remote is moved here instead of being deleted, and Restore puts it back.</p>`; return; }
  const asking = id => TRASH.ask === id;
  box.innerHTML = `<p class="vt-lead">Deleted from afar, and kept: Restore puts a thing back where it was. ${afar ? "Only the PC empties the trash." : "Nothing here is removed until you say so, on this PC."}</p>`
    + TRASH.items.map(x => {
      const odd = x.state === "unreadable", cut = x.state === "interrupted";
      const who = x.who ? `Deleted by ${x.who.label}${x.who.device ? ` (${x.who.device})` : ""}` : "";
      return `<div class="vt-row trash-row"><span><b>${esc(x.label)}</b>${facts([TRASH_KINDS[x.kind] || "", who, { t: upFirst(dayWord(x.at)), muted: true }, { t: dayTime(x.at), deep: true }])}
        ${odd ? `<small class="meta aside-warn">UnderCover can't read this one (${esc(x.why || "its record is damaged")}), so it leaves it alone. Its files are in the trash folder on the PC.</small>` : ""}
        ${cut ? `<small class="meta aside-warn">This delete was cut short. Restore puts back what is here.</small>` : ""}</span>
        <span class="row"><span class="meta mono">${gb(x.size || 0)}</span>
        ${odd ? "" : `<button class="btn" type="button" data-trash-back="${esc(x.id)}">Restore</button>`}
        <button class="btn${asking(x.id) ? " confirm" : ""}" type="button" data-trash-rm="${esc(x.id)}" data-pc>${asking(x.id) ? "Delete it for good?" : "Delete…"}</button></span></div>`;
    }).join("")
    + `<div class="row trash-all" data-pc><button class="btn" type="button" id="tr-back-all">Restore all</button>
        <button class="btn${asking("*") ? " confirm" : ""}" type="button" id="tr-empty">${asking("*") ? "Empty it for good?" : "Empty the trash…"}</button>
        <span class="meta">Emptying can't be undone.</span></div>`;
  $$("[data-trash-back]", box).forEach(b => b.onclick = () => trashRestore({ id: b.dataset.trashBack }, b));
  $$("[data-trash-rm]", box).forEach(b => b.onclick = () => trashEmpty(b.dataset.trashRm, b));
  $("#tr-back-all").onclick = e => trashRestore({ all: true }, e.currentTarget);
  $("#tr-empty").onclick = e => trashEmpty("*", e.currentTarget);
}
// what the lists on the page show comes back with the thing: each reloads if its script is there
function trashChanged() {
  if (typeof loadStorage === "function") loadStorage(); else trashLoad();
  if (typeof loadHistory === "function") loadHistory();
  if (typeof seLoadRecent === "function") seLoadRecent();
  if (typeof loadThemes === "function") loadThemes();
  if (typeof loadProjects === "function") loadProjects();
  if (typeof afterChange === "function" && typeof L !== "undefined" && L.visible) afterChange();
}
async function trashRestore(body, btn) {
  btn.disabled = true;
  try {
    const r = await api("/api/trash/restore", { json: body });
    TRASH.items = r.items || []; TRASH.size = r.size || 0;
    const back = r.restored || [], failed = r.failed || [];
    const say = [back.length ? `Back where ${back.length > 1 ? "they were" : "it was"}: ${back.join(", ")}.` : "",
      failed.length ? `Still in the trash: ${failed.map(f => `${f.label} (${f.why})`).join("; ")}` : ""].filter(Boolean).join(" ");
    showError(say || "Nothing needed restoring.", failed.length && !back.length ? "Couldn't restore" : "Restored", null, !failed.length || !!back.length);
  } catch (e) { showError(e.message, "Couldn't restore it"); }
  if (btn.isConnected) btn.disabled = false;
  trashChanged();
}
// two clicks within 4 s, as for every delete that is for good ("*": all of it)
async function trashEmpty(id, btn) {
  if (TRASH.ask !== id) {
    TRASH.ask = id; TRASH.askAt = Date.now(); renderTrash();
    clearTimeout(TRASH.timer); TRASH.timer = setTimeout(() => { if (TRASH.ask === id) { TRASH.ask = null; renderTrash(); } }, 4000);
    return;
  }
  if (Date.now() - TRASH.askAt < CONFIRM_MS) return;   // a double click isn't a confirmation
  clearTimeout(TRASH.timer); TRASH.ask = null; btn.disabled = true;
  try {
    const r = await api("/api/trash/empty", { json: id === "*" ? {} : { ids: [id] } });
    TRASH.items = r.items || []; TRASH.size = r.size || 0;
    showError(r.removed?.length ? `${gb(r.freed || 0)} freed.` : "Nothing was removed.", "Emptied", null, true);
  } catch (e) { showError(e.message, "Couldn't empty it"); }
  trashChanged();
}
