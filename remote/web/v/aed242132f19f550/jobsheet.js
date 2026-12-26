"use strict";
// Drill into a running job (1.3; ExteriorDesign's design, dev docs/design/drill-in): one sheet per job, opened from the
// strip's line, SafeHouse's Running room and the one-shot's Voice step (any [data-jsheet="<job id>"]). It reads the job
// from the job feed (jobs.js: plan_steps, engine, log and the running step's own fields, live from its events) and
// draws: the time left and what it's made of, a bar with a segment per part, the steps by part (done / now / next), the
// actions, and in Deep Cover the engine's facts and the log. Uses app.js (esc, api, fmtSecs, leftText, upFirst,
// showError, CONFIRM_MS) and work.js (ownerOf, MOD_NAME, glyph, jobName, put, hhmm, PAUSABLE_KINDS, pauseWork).

const JS = { id: null, back: null, cancelAsk: 0, logOpen: false };
const JS_WORDS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"];
const jsWord = n => JS_WORDS[n] || String(n);
const jsWho = p => p?.startsWith("voice:") ? p.slice(6) : "";
const jsPartName = p => p === "song" ? "The song" : p === "cover" ? "The cover" : jsWho(p) ? `${jsWho(p)}'s voice` : "";
const jsPartShort = p => p === "song" ? "Song" : p === "cover" ? "Cover" : jsWho(p) ? `${jsWho(p)}'s voice` : "";
const jsKey = s => s.id.split("/").pop();
const jsAbout = s => s == null ? "" : s < 60 ? "under a minute" : `about ${fmtSecs(s)}`;

function jobSheet(id, from) {
  JS.id = id; JS.back = from || document.activeElement; JS.cancelAsk = 0;
  $("#jd").hidden = $("#jd-scrim").hidden = false;
  document.body.classList.add("drawer-open");
  for (const el of $$("#jd [data-jd]")) { el.innerHTML = ""; shown.delete(el); }
  renderJobSheet();
  $("#jd-close").focus({ preventScroll: true });
}
function closeJobSheet() {
  if ($("#jd").hidden) return;
  $("#jd").hidden = $("#jd-scrim").hidden = true;
  JS.id = null;
  if ($("#q-drawer").hidden) document.body.classList.remove("drawer-open");
  if (JS.back?.isConnected) JS.back.focus({ preventScroll: true });
}

// each part's time left: the running step's own, then the estimates of the steps still to come
function jsParts(j) {
  const parts = [];
  for (const s of j.plan_steps || []) {
    let p = parts.find(x => x.part === s.part);
    if (!p) parts.push(p = { part: s.part, steps: [], took: 0, left: 0 });
    p.steps.push(s);
    if (s.state === "done" || s.state === "failed") p.took += s.took_s || 0;
    else if (s.state === "now") p.left += (j.sid === s.id && j.step_left != null ? j.step_left : s.est_s) || 0;
    else if (s.state === "next") p.left += s.est_s || 0;
  }
  return parts;
}
// one plain clause on what the time left is made of: the biggest part, when it's most of it
function jsMadeOf(parts) {
  const total = parts.reduce((a, p) => a + p.left, 0);
  if (!total) return "";
  const big = parts.reduce((a, p) => p.left > a.left ? p : a, parts[0]);
  if (big.left < total * 0.5) return "";
  const training = parts.filter(p => p.steps.some(s => jsKey(s) === "train" && (s.state === "next" || s.state === "now")));
  if (training.length > 1 && training.includes(big)) return `Most of it is training ${jsWord(training.length)} new voices, one after the other.`;
  if (training.includes(big)) return jsWho(big.part) ? `Most of it is training ${jsWho(big.part)}'s voice.` : "Most of it is training the voice.";
  if (big.steps.some(s => jsKey(s) === "look" && s.state !== "done")) return `Most of it is checking shared voices of ${jsWho(big.part)}.`;
  return big.part === "cover" ? "Most of it is making the cover." : big.part === "song" ? "Most of it is getting the song ready." : "";
}
// the running step's count in words: "7 of 12 sources · 11 of 30 min of clean voice kept"
function jsSay(j) {
  const bits = [];
  if (j.unit === "sources" && j.n) bits.push(`<b>${j.n} of ${j.n_of || j.n} sources</b>`);
  else if (j.unit === "voices" && j.n) bits.push(`<b>Voice ${j.n} of ${j.n_of || j.n}</b>`);
  if (j.kept_min != null && j.target_min) bits.push(`${Math.round(j.kept_min)} of ${Math.round(j.target_min)} min of clean voice kept`);
  if (!bits.length && j.unit === "epochs" && j.step_frac != null) bits.push(`<b>${Math.round(j.step_frac * 100)}% trained</b>`);
  return bits.join(" · ");
}
// Deep Cover's line under a step: the engine's own facts
function jsEngine(j, s) {
  const e = j.engine || {}, k = jsKey(s), here = j.sid === s.id, b = v => `<b>${esc(v)}</b>`;
  const f = (x, d = 1) => Number(x).toFixed(d);
  const bits = [];
  if (k === "get" && e.song) bits.push(...Object.entries(e.song).map(([n, m]) => `${esc(n)}: ${esc(m)}`));
  if (k === "look" && e.check) {
    const c = e.check;
    if (c.checked != null) bits.push(`${c.checked} voice${c.checked === 1 ? "" : "s"} checked`);
    if (c.best != null) bits.push(`best ${b(f(c.best, 2))} (${f(c.bar, 2)} needed)`);
  }
  if (k === "clips") {
    const c = e.clips || {};
    if (here && j.n) bits.push(`source ${j.n}/${j.n_of || j.n}`);
    const kept = here ? j.kept_min : c.kept_min, target = here ? j.target_min : c.target_min;
    if (kept != null && target) bits.push(`kept ${b(f(kept))}/${f(target)} min`);
    if (c.left_out) bits.push(`${c.left_out} left out (not clearly them)`);
    if (c.sec_per_source) bits.push(`${b(fmtSecs(c.sec_per_source))} a source`);
  }
  if (k === "train") {
    const t = e.train || {}, v = e.voice || {};
    bits.push([v.converter, t.sr ? `${Math.round(t.sr / 1000)} kHz` : "", t.batch ? `batch ${t.batch}` : ""].filter(Boolean).map(esc).join(" · "));
    if (here && j.n) bits.push(`epoch ${b(j.n)} of about ${j.n_of}`);
    else if (t.planned) bits.push(`about ${b(t.planned)} epochs${t.sec_per_epoch ? ` at ${f(t.sec_per_epoch)} s` : ""}`);
    if (here && t.sec_per_epoch) bits.push(`${f(t.sec_per_epoch)} s an epoch`);
    if (t.best_epoch) bits.push(`best so far: epoch ${t.best_epoch}${t.best_likeness != null ? ` (${f(t.best_likeness, 2)})` : ""}`);
  }
  if (k === "check") bits.push("likeness, melody and words, every save");
  if (k === "make" || k === "converting") { const v = e.voice; if (v) bits.push(esc([v.converter, v.features, `${v.pitch} pitch`].join(" · "))); }
  const line = bits.filter(Boolean).join(" · ");
  return line ? `<span class="jeng" data-deep>${line}</span>` : "";
}
function jsStep(j, s) {
  if (s.state === "now" && !isRunning(j)) s = { ...s, state: "stopped" };   // cancelled or paused there: not lit
  const say = s.state === "done" ? `took ${fmtSecs(Math.max(1, s.took_s || 0))}`
    : s.state === "failed" || s.state === "stopped" ? "stopped here"
    : s.state === "now" ? jsAbout(j.sid === s.id ? j.step_left : s.est_s)
    : jsAbout(s.est_s);
  let more = s.sub ? `<span class="jsub">${esc(s.sub)}</span>` : "";
  if (s.state === "now" && j.sid === s.id && !j.final) {
    const f = j.step_frac;
    more = (f != null ? `<div class="bar"><i style="width:${Math.round(Math.min(1, f) * 100)}%"></i></div>` : "") +
      (jsSay(j) ? `<span class="jsay">${jsSay(j)}</span>` : "") +
      (j.doing ? `<span class="jsub">Now: “${esc(j.doing)}”</span>` : j.message ? `<span class="jsub">${esc(j.message)}</span>` : "") + more;
  }
  if (s.state === "failed" && j.final?.message) more = `<span class="jsub">${esc(plainMsg(j.final.message))}</span>`;
  return `<li class="jstep ${s.state}" data-step="${esc(s.id)}"><span class="jdot" aria-hidden="true"></span><span class="jnm">${esc(s.label)}</span>` +
    `<span class="jtm">${esc(say)}</span>${more}${jsEngine(j, s)}</li>`;
}
function jsPartsHtml(j, parts) {
  const nowAt = parts.findIndex(p => p.steps.some(s => s.state === "now" || s.state === "failed"));
  return parts.map((p, i) => {
    const steps = p.steps.filter(s => s.state !== "skipped");
    if (!steps.length) return "";
    const started = steps.some(s => s.state !== "next");
    const time = !started || steps.some(s => s.state === "now") ? `<b>${esc(jsAbout(p.left))}</b>`
      : steps.every(s => s.state === "done") ? esc(fmtSecs(Math.max(1, p.took))) : "";
    const prev = parts[i - 1];
    let list;
    if (!started && nowAt >= 0 && i > nowAt + 0 && steps.length > 1 && prev) {   // a part that hasn't started folds to one line
      const keys = steps.map(jsKey).join(), before = prev.steps.filter(s => s.state !== "skipped").map(jsKey).join();
      const same = before === keys || before.endsWith("," + keys);   // (the first one looked for a voice before training)
      list = `<li class="jstep next jlater"><span class="jdot" aria-hidden="true"></span><span class="jnm">${same ? "The same steps" : `${upFirst(jsWord(steps.length))} steps`}, once ${esc(jsPartName(prev.part).replace(/^The /, "the "))} is ready</span><span class="jtm"></span></li>`;
    } else list = steps.map(s => jsStep(j, s)).join("");
    const head = p.part ? `<div class="jpart-h"><span></span><span>${esc(jsPartName(p.part))}</span><span class="t">${time}</span></div>` : "";
    return `<li class="jpart">${head}<ul class="jparts">${list}</ul></li>`;
  }).join("");
}
function jsMixHtml(parts) {
  if (parts.length < 2) return "";
  const segs = parts.map(p => {
    const all = p.took + p.left, lit = all ? p.took / all : 0, now = p.steps.some(s => s.state === "now");
    return `<span${now ? ` class="now"` : ""} style="flex:${Math.max(1, Math.round((all || 1) / 60))}" title="${esc(jsPartName(p.part))}"><i style="width:${Math.round(lit * 100)}%"></i></span>`;
  }).join("");
  const key = parts.map(p => `<li>${esc(jsPartShort(p.part))} <b>${p.left ? esc(fmtSecs(Math.max(60, p.left))) : "done"}</b></li>`).join("");
  return `<div class="jmix-bar">${segs}</div><ul class="jmix-key">${key}</ul>`;
}
function renderJobSheet() {
  if (!JS.id || $("#jd").hidden) return;
  const j = JF.list.find(x => x.id === JS.id);
  if (!j) return put($("#jd-head"), `<div class="jd-top"><span class="jd-k"></span></div><h2 id="jd-h">This job is gone</h2><p class="jd-left">UnderCover no longer lists it (it ended more than an hour ago, or UnderCover restarted).</p>`);
  const owner = ownerOf(j.kind), running = isRunning(j), parts = jsParts(j), left = j.total_left ?? j.eta;
  $("#jd").dataset.owner = owner;
  const lead = j.final?.state === "done" || j.state === "done" ? `<b>Done${j.ended ? ` in ${esc(fmtSecs(Math.max(1, j.ended - j.created)))}` : ""}.</b>`
    : j.state === "error" || j.final?.state === "error" ? `<b>It stopped.</b> ${esc(plainMsg(j.final?.message || j.message || ""))}`
    : j.state === "cancelled" ? "<b>Cancelled.</b>"
    : j.state === "paused" ? `<b>Paused${(j.plan_steps || []).find(s => s.state === "now") ? ` at ${esc((j.plan_steps.find(s => s.state === "now")).label)}` : ""}.</b> Resume carries on from there.`
    : j.state === "lost" ? `<b>Not running.</b> ${esc(j.final?.message || "")}`
    : j.pausing ? "<b>Pausing…</b> It stops at the next safe point; Resume carries on from there."
    : j.state === "queued" ? "<b>Waiting for the GPU.</b> It starts when the job before it is done."
    : left != null ? `<b>${esc(upFirst(leftText(left)))}.</b> ${esc(jsMadeOf(parts))}` : "";
  put($("#jd-head"), `<div class="jd-top"><span class="jd-k">${glyph(owner)}${MOD_NAME[owner]}<span class="jk-kind"> · ${esc(JOB_KIND[j.kind] || j.kind)}</span> · since ${esc(hhmm(j.created))}</span></div>
    <h2 id="jd-h">${esc(jobName(j))}</h2>${facts(whoFacts(j))}${lead ? `<p class="jd-left">${lead}</p>` : ""}`);
  put($("#jd-mix"), jsMixHtml(parts));
  put($("#jd-steps"), parts.length ? jsPartsHtml(j, parts)
    : `<li class="jpart"><ul class="jparts"><li class="jstep ${running ? "now" : "done"}"><span class="jdot" aria-hidden="true"></span><span class="jnm">${esc(upFirst(jobLine(j, false) || (running ? "Working" : "Finished")))}</span><span class="jtm">${running && left != null ? esc(jsAbout(left)) : ""}</span>${running && j.progress != null ? `<div class="bar"><i style="width:${Math.round(jobProgress(j) * 100)}%"></i></div>` : ""}</li></ul></li>`);
  const training = (j.plan_steps || []).some(s => jsKey(s) === "train" && (s.state === "now" || s.state === "next"));
  put($("#jd-acts"), `<div class="jd-acts">${running ? (PAUSABLE_KINDS.has(j.kind) ? `<button class="btn" type="button" data-jd-pause>Pause</button>` : "") +
      `<button class="btn${JS.cancelAsk ? " confirm" : ""}" type="button" data-jd-cancel>${JS.cancelAsk ? "Cancel it?" : "Cancel"}</button>` : ""}
      ${j.retry ? `<button class="btn primary" type="button" data-jd-retry>Try again</button>` : ""}
      <button class="linkbtn" type="button" data-jd-goto="${owner}">${j.state === "done" && j.kind === "auto" ? "Open the cover" : `Open in ${MOD_NAME[owner]}`}</button></div>
    ${running && training ? `<p class="jd-foot">Covers you start meanwhile are made right away; the training waits for them.</p>` : ""}`);
  const e = j.engine || {}, sep = e.song ? Object.values(e.song).join(" · ") : "", v = e.voice;
  const gpu = j.gpu_now_gb != null ? `${j.gpu_now_gb.toFixed(1)} GB in use${j.gpu_peak_now_gb != null ? `, ${j.gpu_peak_now_gb.toFixed(1)} GB at most` : ""}`
    : j.gpu_peak_gb != null ? `${j.gpu_peak_gb.toFixed(1)} GB at most` : "";
  const kv = [["Job", `${j.id} · ${JOB_KIND[j.kind] || j.kind} · started ${new Date(j.created * 1000).toLocaleTimeString()}`],
              ["Project", j.project ? `cache/training/${j.project}` : ""], ["Separation", sep],
              ["Voice", v ? [v.converter, v.features, `${v.pitch} pitch`].join(" · ") : ""], ["Graphics card", gpu]].filter(x => x[1]);
  put($("#jd-engine"), `<dl class="jkv">${kv.map(([k, t]) => `<dt>${esc(k)}</dt><dd>${esc(t)}</dd>`).join("")}</dl>`);
  const tail = $("#jd-log"), lines = [...(j.log || [])].reverse();
  const keep = tail.scrollTop;
  if (put(tail, lines.length ? lines.map(x => `<time>${esc(new Date(x.at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }))}</time> ${esc(x.text)}`).join("\n")
                             : `<span class="meta">Nothing logged yet.</span>`)) tail.scrollTop = keep;
  $("#jd-copy").hidden = !lines.length;
}

// ------------------------------------------------------------ wiring
document.addEventListener("click", e => {
  const b = e.target.closest("[data-jsheet]");
  if (b && b.dataset.jsheet) { e.preventDefault(); e.stopPropagation(); jobSheet(b.dataset.jsheet, b); }
}, true);
$("#jd-close").onclick = $("#jd-scrim").onclick = () => closeJobSheet();
document.addEventListener("keydown", e => {
  if ($("#jd").hidden) return;
  if (e.key === "Escape") { e.stopPropagation(); closeJobSheet(); }
  if (e.key === "Tab") {   // focus stays inside the sheet while it's open
    const f = $$("#jd button:not([hidden]), #jd [tabindex='0']").filter(x => x.offsetParent !== null);
    if (!f.length) return;
    if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
    else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
  }
}, true);
$("#jd").addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.matches("[data-jd-goto]")) { closeJobSheet(); showTab(b.dataset.jdGoto); window.scrollTo({ top: 0 }); return; }
  if (b.matches("[data-jd-pause]")) { b.disabled = true; await pauseWork(); b.disabled = false; refreshJobs(true); return; }
  if (b.matches("[data-jd-retry]")) {
    b.disabled = true;
    try { const r = await api(`/api/jobs/${JS.id}/retry`, { method: "POST" }); refreshJobs(true); if (r?.job) JS.id = r.job; }
    catch (err) { b.disabled = false; showError(err.message, "Couldn't try it again"); }
    return;
  }
  if (b.matches("[data-jd-cancel]")) {   // two clicks, as the Running room's Cancel
    if (!JS.cancelAsk) { JS.cancelAsk = Date.now(); renderJobSheet(); setTimeout(() => { JS.cancelAsk = 0; renderJobSheet(); }, 4000); return; }
    if (Date.now() - JS.cancelAsk < CONFIRM_MS) return;   // a double click isn't a confirmation
    JS.cancelAsk = 0; b.disabled = true; b.textContent = "Cancelling…";
    try { await api(`/api/jobs/${JS.id}/cancel`, { method: "POST" }); } catch (err) { showError(err.message, "Couldn't cancel that"); }
    refreshJobs(true);
  }
});
$("#jd-copy").onclick = async () => {
  const j = JF.list.find(x => x.id === JS.id);
  const text = (j?.log || []).map(x => `${new Date(x.at * 1000).toLocaleTimeString()} ${x.text}`).join("\n");
  try { await navigator.clipboard.writeText(text); $("#jd-copy").textContent = "Copied"; setTimeout(() => { $("#jd-copy").textContent = "Copy the log"; }, 1500); }
  catch (err) { showError("The browser didn't allow copying here. Select the lines and copy them instead.", "Couldn't copy the log"); }
};
onJobs(() => renderJobSheet());
