// Shaping a cover: the edit list's page (frontman/edits.py, ARCHITECTURE "Edit list"). Pick a stretch of the cover's words, say what
// changes there, and hear it sung again; undo, redo, and Keep makes a new cover beside this one. PC only: the routes aren't the
// paired phone's, and its row says so.
// Everything the cover heard or said (its words, the gate's sentences, a note, a title) is outside text: shown through esc() or
// textContent, never as HTML (the maintainers' notes, editlist).
// Uses app.js ($, $$, esc, api, showError, HIST, vname, voiceDisplay, vinitial, coverTitle, loadHistory, stopAll, ownPlayer), jobs.js (watchJob).

const SH = { id: null, item: null, doc: null, state: null, pick: null, probes: null, seq: 0, busy: null, live: null, said: null, error: null,
             retry: false, confirm: false, keptAs: null, jobs: new Set(), audio: ownPlayer(new Audio()), stopAt: null, focus: 0 };
// a job that ended in one of these can go differently next time; a plain refusal (the gate's or prepare's sentence) can't
const SH_RETRY = /ran out of memory|Something went wrong|blocked writing|try again/i;
const SH_GAP_S = 0.6;   // a pause this long between two heard words starts a new line (duets.phrases joins under it)
const SH_FADE_S = 0.04;   // duets.FADE_S: a pause shorter than the crossfade isn't a place to land
const SH_OCT = 2;   // edits.OCTAVE_BOUND
// the cover a Keep would roll off Recent covers (core/tray.leaver: the oldest, when the tray of RECENT_TRAY is full, unless it's
// kept; the one being edited is spared), else null: the Keep sheet says it only when it will happen (Internal Affairs D8). HIST is
// read again when the sheet opens, so a cover finished meanwhile is counted. Guests have trays of their own: only the owner's count.
const shRollsOff = () => { const mine = HIST.filter(x => !isGuests(x)), o = mine.length >= RECENT_TRAY ? mine[RECENT_TRAY - 1] : null; return o && !o.kept && o.id !== SH.id ? o : null; };

SH.audio.addEventListener("timeupdate", () => { if (SH.stopAt != null && SH.audio.currentTime >= SH.stopAt) { SH.audio.pause(); SH.stopAt = null; } });
const shName = who => voiceDisplay(who === "B" ? SH.item?.duet_voice : SH.item?.voice);
const shClock = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const shWord = i => String(SH.doc.words[i]?.[0] ?? "").trim();
const shBare = s => s.replace(/[,.!?;:]+$/, "");
const shLive = () => SH.doc.edits.slice(0, SH.doc.cursor);
// the compiled part ([s, e, who, octave, src]) under a time, and the absolute octave it sings at
const shPartAt = (part, t) => SH.doc.compiled[part].find(p => p[0] <= t && t < p[1]) || SH.doc.compiled[part].at(-1);
const shOctOf = p => p[3] ?? SH.doc.octaves[p[2]] ?? 0;

function shapeOpen(id) {
  const item = HIST.find(h => h.id === id);
  if (!item) return;
  Object.assign(SH, { id, item, doc: null, state: "loading", pick: null, probes: null, busy: null, live: null, said: null, error: null, retry: false, confirm: false, keptAs: null, landing: null, focus: 0, heard: 0, drag: null, showBack: false });
  $("#shape").hidden = false;
  shDraw();
  $("#shape").scrollIntoView({ block: "start", behavior: "smooth" });
  shLoad(true);
}
function shapeClose() {
  const id = SH.id;
  SH.audio.pause(); SH.id = null; $("#shape").hidden = true; $("#shape").innerHTML = ""; shSay("");
  ($$("[data-shape]").find(b => b.dataset.shape === id) || $("#hist-library"))?.focus();   // back where it was opened from (or Recent covers, if it rolled off)
}

async function shLoad(first) {
  const id = SH.id;
  let v;
  try { v = await api(`/api/history/${id}/edits`); }
  catch (e) { if (SH.id === id) { SH.state = "error"; SH.error = e.message; SH.retry = !(e.status >= 400 && e.status < 500); shDraw(); } return; }   // (no answer or a fault: worth another try; a refusal gives the same answer again)
  if (SH.id !== id) return;
  if (v.none) {
    if (!first) { SH.state = "error"; SH.error = "This cover's words couldn't be heard."; SH.retry = true; return shDraw(); }
    SH.state = "listening"; SH.live = null; shDraw();
    try { const { job } = await api(`/api/history/${id}/edits/open`, { json: {} }); if (job) return shFollow(job, () => shLoad(false)); return shLoad(false); }
    catch (e) { SH.state = "error"; SH.error = e.message; SH.retry = false; return shDraw(); }   // (refused outright: trying again gives the same answer)
  }
  SH.doc = v; SH.state = "ready"; SH.heard++;
  if (SH.pick && !(SH.pick[1] < v.words.length)) SH.pick = null;
  shDraw();
  if (SH.pick) shProbe();
}

// follow a job of ours to its end: then(ev) on done, its sentence on anything else
function shFollow(job, then) {
  SH.jobs.add(job);
  const id = SH.id;
  const stop = watchJob(job, ev => {
    if (SH.id !== id) return;
    if (!ev.final) { if (ev.message && (SH.busy || SH.state === "listening")) { SH.live = ev.message; shDraw(); } return; }   // the job's own words
    stop();
    SH.busy = SH.live = SH.landing = null;
    if (ev.state === "done") return then(ev);
    if (SH.state === "listening") { SH.state = "error"; SH.error = ev.message || "The words couldn't be heard."; SH.retry = SH_RETRY.test(SH.error); }
    else if (ev.state !== "cancelled") SH.said = { k: "no", s: ev.message || "That didn't finish." };
    shDraw();
  });
}

// ---------------------------------------------------------------- what can change over the picked words, and what the gate says of each
function shChoices() {
  const d = SH.doc, [a, b] = SH.pick, t0 = d.words[a][1], t1 = d.words[b][2];
  const over = part => d.compiled[part].filter(p => p[0] < t1 && p[1] > t0);
  const out = [];
  const add = (part, list) => list.forEach(c => out.push({ part, ...c }));
  const octs = (part, parts) => {
    const at = [...new Set(parts.map(shOctOf))];
    if (at.length !== 1) return [];   // two singers at their own octaves: one octave for both isn't "up" for each
    return [1, -1].filter(s => Math.abs(at[0] + s) <= SH_OCT).map(s => ({ op: "octave", octave: at[0] + s, label: `An octave ${s > 0 ? "up" : "down"}` }));
  };
  const lead = over("lead"), whos = new Set(lead.map(p => p[2]));
  add("lead", [...(d.duet ? ["A", "B"].filter(w => !(whos.size === 1 && whos.has(w))).map(w => ({ op: "singer", who: w, label: shName(w) + " takes it" })) : []), ...octs("lead", lead)]);
  if (d.duet && d.backing) {
    const back = over("backing"), bw = new Set(back.map(p => p[2]));
    add("backing", [...["A", "B"].filter(w => !(bw.size === 1 && bw.has(w))).map(w => ({ op: "singer", who: w, label: shName(w) + " takes it" })),
                    ...(bw.size === 1 && bw.has("original") ? [] : [{ op: "singer", who: "original", label: "The original" }]),
                    ...(bw.has("original") ? [] : octs("backing", back))]);
  }
  return { out, mixed: { lead: new Set(lead.map(shOctOf)).size > 1 } };
}
const shBody = c => ({ op: c.op, part: c.part, ...(c.op === "singer" ? { who: c.who } : { octave: c.octave }), words: SH.pick, words_hash: SH.doc.words_hash });

// every choice through the gate and the price (edits/price: nothing is sung), so the bar says what the gate will say
async function shProbe() {
  const seq = ++SH.seq, { out } = shChoices();
  SH.probes = null; shDraw();
  const got = await Promise.all(out.map(c => api(`/api/history/${SH.id}/edits/price`, { json: shBody(c) }).then(r => ({ c, ok: r }), e => ({ c, no: e.message }))));
  if (seq !== SH.seq) return;
  SH.probes = got; shDraw();
}

// the gate's landing for a part, as a sentence: fine, a join that may be heard, or no place (with which way to move)
function shLanding(part) {
  const p = (SH.probes || []).filter(x => x.c.part === part);
  if (!p.length) return null;
  const ok = p.find(x => x.ok);
  if (!ok) {
    const s = [...new Set(p.map(x => x.no))].join(" ");   // (an octave refused for range and a singer for landing say different things)
    // which way to move, only when the pick doesn't already go there (Internal Affairs D2: a pick from a line's first word was told to start at the line's start)
    const lines = shLines(), [a, b] = SH.pick;
    const way = /near the start/.test(s) && !lines.some(l => l.words[0] === a) ? " Take the stretch from the start of the line."
      : /near the end/.test(s) && !lines.some(l => l.words.at(-1) === b) ? " Take the stretch a little further, to the end of the line." : "";
    return { k: "no", s: s + way };
  }
  const e = ok.ok.edit, m = ok.ok.landed ?? e.moved;   // (where it lands; the backing's sentence goes with its own choice: shBar)
  if (m) return { k: /may be heard/.test(m) ? "warn" : "ok", s: m };   // (the gate's one sentence: where it landed)
  const w = e.words || SH.pick, d = SH.doc;
  const from = e.t0 <= 0.05 ? "Starts at the top of the song" : "Starts in the pause before “" + shBare(shWord(w[0])) + "”";   // (plain text)
  const to = e.t1 >= d.duration - 0.05 ? "ends at the end of the song" : "ends in the pause after “" + shBare(shWord(w[1])) + "”";
  return { k: "ok", s: `${from} and ${to}.` };
}

async function shSend(c) {
  try {
    const r = await api(`/api/history/${SH.id}/edits`, { json: shBody(c) });
    SH.busy = "Singing the change…"; SH.live = null; SH.said = r.fit?.said ? { k: "warn", s: r.fit.said } : null; SH.keptAs = null; SH.probes = null;
    shDraw();
    shFollow(r.job, () => { shLoad(false); loadHistory(); });
  } catch (e) { SH.said = { k: "no", s: e.message }; shDraw(); }
}
async function shStep(what) {
  try {
    const { job } = await api(`/api/history/${SH.id}/edits/${what}`, { json: {} });
    SH.busy = "Mixing it again…"; SH.live = null; SH.said = null; SH.keptAs = null; SH.probes = null; shDraw();
    shFollow(job, () => shLoad(false));
  } catch (e) { SH.said = { k: "no", s: e.message }; shDraw(); }
}
async function shKeep() {
  SH.confirm = false;
  try {
    const { job } = await api(`/api/history/${SH.id}/edits/keep`, { json: {} });
    SH.busy = "Keeping it…"; SH.live = null; shDraw();
    shFollow(job, ev => { SH.keptAs = ev.result?.title || SH.doc.keep_as || SH.item.title + " (edited)"; shDraw(); loadHistory(); });   // (its name in Recent covers: edits.keep_name)
  } catch (e) { SH.said = { k: "no", s: e.message }; shDraw(); }
}

// "Hear it": the result (the cover itself before any change) from a second before to a second after
function shHear(t0, t1) {
  stopAll();
  const src = SH.doc?.result ? `${SH.doc.result}?v=${SH.heard}` : SH.item.output;   // (the result keeps its file name from edit to edit)
  if (!SH.audio.src.endsWith(src)) SH.audio.src = src;
  SH.audio.currentTime = Math.max(0, t0 - 1); SH.stopAt = t1 + 1;
  SH.audio.play().catch(e => showError("The browser couldn't play this file.", "Couldn't play it"));
}

// ---------------------------------------------------------------- drawing
const shChangeName = e => {
  const part = e.part === "lead" ? "singing" : "backing";
  if (e.op === "singer") return e.who === "original" ? "The original backing" : shName(e.who) + " takes the " + part;   // (plain text: esc'd where it's drawn)
  const p = shPartAt(e.part, (e.t0 + e.t1) / 2), apart = e.octave - (SH.doc.octaves[p[2]] ?? 0);
  return !apart ? `The ${part} at its own octave` : `The ${part} ${Math.abs(apart) > 1 ? `${Math.abs(apart)} octaves` : "an octave"} ${apart > 0 ? "up" : "down"}`;
};
function shLines() {
  const d = SH.doc, lines = [];
  let cur = null;
  d.words.forEach((w, i) => {
    const mid = (w[1] + w[2]) / 2, sec = d.sections.findIndex(s => s.t0 <= mid && mid < s.t1);
    const prev = d.words[i - 1];
    if (!cur || sec !== cur.sec || (prev && w[1] - prev[2] > SH_GAP_S)) lines.push(cur = { sec, words: [] });
    cur.words.push(i);
  });
  return lines;
}
// Deep Cover: where a change may land before word i (a lead pause, a dip only, neither)
function shLand(i) {
  const d = SH.doc, a = d.words[i - 1]?.[2] ?? 0, b = d.words[i][1];
  if (d.points.lead.some(([s, e]) => e - s >= SH_FADE_S && s <= b + 0.05 && e >= a - 0.05)) return "silence";
  return d.points.dips.some(x => x >= a - 0.05 && x <= b + 0.05) ? "dip" : "none";
}
const shChip = (who, id) => `<span class="vchip ${who.toLowerCase()}"><span class="av">${vinitial(id)}</span>${vname(id)}</span>`;

// ---------------------------------------------------------------- the bands (Deep Cover, a duet): who sings what, over the song
// The lead's plan as bands over its take's waveform (edits.peaks_of); the backing's row only where it doesn't just follow the lead.
// A band picks its words (the bar under the words is its menu); an edge between two singers drags, or moves with the arrow keys, to
// a place the edit list's snap() would land on, and becomes an edit by times. The words stay the place for fine cuts.
// (The words: ExteriorDesign, the maintainers' notes, duet-bands.)
const SH_SNAP_S = 2.0;   // edits.MAX_SNAP_S
const SH_NO_LAND = "No pause near there to cut on, so it stays where it was.";
const shPct = t => (100 * t / SH.doc.duration).toFixed(3) + "%";   // (a number: a left or a width)
// edits.snap() on the page, so an edge is shown where the edit will land: the nearest point inside a lead pause long enough to cross
// in (a pause first, whatever is nearer), else the nearest dip; null with neither within SH_SNAP_S
const shPauses = () => SH.doc.points.lead.filter(([a, b]) => b - a >= SH_FADE_S);
function shSnap(t) {
  const half = SH_FADE_S / 2, near = (list, f) => list.map(f).filter(x => Math.abs(x - t) <= SH_SNAP_S).reduce((m, x) => m == null || Math.abs(x - t) < Math.abs(m - t) ? x : m, null);
  return near(shPauses(), ([a, b]) => Math.min(Math.max(t, a + half), b - half)) ?? near(SH.doc.points.dips, x => x);
}
// the places the arrow keys walk to and the rail marks: each pause's middle, and a dip only where no pause is in reach (snap() would
// take the pause instead)
function shSnaps() {
  const d = SH.doc, mids = shPauses().map(([a, b]) => (a + b) / 2);
  const dips = d.points.dips.filter(x => !shPauses().some(([a, b]) => Math.abs(Math.min(Math.max(x, a), b) - x) <= SH_SNAP_S));
  return [...mids, ...dips].filter(t => t > 0.05 && t < d.duration - 0.05).sort((a, b) => a - b);
}
// a part's bands: runs of one singer (an octave or an edit inside one doesn't split it)
function shRuns(part) {
  const out = [];
  for (const p of SH.doc.compiled[part]) {
    if (out.length && out.at(-1).who === p[2]) out.at(-1).t1 = p[1];
    else out.push({ t0: p[0], t1: p[1], who: p[2] });
  }
  return out;
}
const shFollows = () => { const d = SH.doc; return !d.backing || d.compiled.backing.every(p => shPartAt("lead", (p[0] + p[1]) / 2)[2] === p[2]); };
const shWhoSays = who => who === "original" ? "The original backing" : shName(who);
function shBandRow(part) {
  return shRuns(part).map((r, i) => `<button class="sh-band ${r.who === "original" ? "o" : r.who === "B" ? "b" : "a"}" type="button" data-band="${part}:${i}" style="left:${shPct(r.t0)};width:${shPct(r.t1 - r.t0)}"
    aria-label="${esc(shWhoSays(r.who))}, ${shClock(r.t0)} to ${shClock(r.t1)}: pick its words"></button>`).join("");
}
function shBands() {
  const d = SH.doc, bandsN = d.peaks?.length || 0;
  // (the path is numbers only: the peaks are 0-99 from the server, drawn above and below the middle line)
  const bandsPath = bandsN ? "M0 50 " + d.peaks.map((v, i) => "L" + i + " " + (50 - v / 2)).join(" ") + " " + d.peaks.map((v, i) => "L" + i + " " + (50 + v / 2)).reverse().join(" ") + " Z" : "";
  const bandsWave = bandsN ? `<svg class="sh-wave" viewBox="0 0 ${bandsN} 100" preserveAspectRatio="none" aria-hidden="true"><path d="${bandsPath}"/></svg>` : "";
  const bandsQuiet = d.points.lead.filter(([a, b]) => b - a >= 1).map(([a, b]) => `<i class="sh-quiet" style="left:${shPct(a)};width:${shPct(b - a)}"></i>`).join("");
  const runs = shRuns("lead");
  const bandsEdges = runs.slice(1).map((r, bandsK) => {
    // (while a dropped edge's change is sung, it's drawn dashed where it will land, not back where it was)
    const k = bandsK, landing = SH.busy && SH.landing?.k === k, t = SH.drag?.k === k ? SH.drag.t : landing ? SH.landing.t : r.t0;
    return `<button class="sh-edge${SH.drag?.k === k ? " moving" : ""}${landing ? " landing" : ""}" type="button" data-edge="${bandsK}" style="left:${shPct(t)}"${SH.busy ? " disabled" : ""}
      aria-label="Where ${esc(shName(runs[k].who))} hands over to ${esc(shName(r.who))}, at ${shClock(t)}. Drag it, or use the arrow keys to move it to the next pause, then Enter."></button>`;
  }).join("");
  const bandsPick = SH.pick ? `<i class="sh-pickbox" style="left:${shPct(d.words[SH.pick[0]][1])};width:${shPct(d.words[SH.pick[1]][2] - d.words[SH.pick[0]][1])}"></i>` : "";
  const bandsTicks = shSnaps().map(t => `<i style="left:${shPct(t)}"></i>`).join("");
  // the rail: each section's name where it starts (the way along a long song), the snap ticks small under them
  const bandsSecs = d.sections.map(s => `<b style="left:${shPct(s.t0)}">${esc(s.kind.charAt(0).toUpperCase() + s.kind.slice(1))}</b>`).join("");
  const showBack = d.backing && (SH.showBack || !shFollows());
  const bandsLegend = `<span class="sh-legend"><span><i class="sh-dot a"></i>${esc(shName("A"))}</span><span><i class="sh-dot b"></i>${esc(shName("B"))}</span></span>`;
  const bandsBack = !showBack && d.backing ? `<span>Backing follows the lead · <button class="linkbtn" type="button" data-sh="showback">Show</button></span>` : "";
  let h = `<div class="sh-bandsbox" data-deep><div class="sh-bands" role="group" aria-label="Who sings what, over the song">${bandsWave}${shBandRow("lead")}${bandsQuiet}${bandsPick}${bandsEdges}</div>
    <div class="sh-rail" aria-hidden="true">${bandsSecs}${bandsTicks}</div>`;
  if (showBack) h += `<div class="sh-bands back" role="group" aria-label="Who sings the backing">${shBandRow("backing")}</div>`;
  h += `<div class="meta sh-legline">${bandsLegend}${bandsBack}</div>`;
  h += `<p class="meta sh-hint">Tap a band: pick its words. · Drag an edge: it snaps to a pause. · Grey: no singing.</p>`;
  if (SH.busy && !SH.pick) h += `<div class="busy"><i></i>${esc(SH.live || SH.busy)}</div>`;
  else if (SH.said && !SH.pick) h += `<p class="land-say ${SH.said.k}">${esc(SH.said.s)}</p>`;
  return h + `</div>`;
}
// a band: its words picked (the words scroll to them; the bar under them says who can take it)
function shPickBand(part, bi) {
  const r = shRuns(part)[bi], d = SH.doc;
  const ws = d.words.map((w, k) => ({ k, mid: (w[1] + w[2]) / 2 })).filter(w => w.mid >= r.t0 && w.mid < r.t1).map(w => w.k);
  if (!ws.length) { SH.pick = null; SH.probes = null; SH.said = { k: "no", s: "No words were heard there, so there's nothing to give to a singer." }; return shDraw(); }
  const i = ws[0];
  SH.pick = [i, ws.at(-1)]; SH.focus = i; SH.said = null;
  shDraw();
  // the list scrolled to the band's first word, after the draw (the draw replaces the words, so a smooth scroll started
  // before it never lands), and the list itself brought into view; the bar under it stays on screen while a stretch is picked
  const lyr = $(".shape .lyr"), w = lyr && $(`[data-w="${i}"]`, lyr);
  if (w) { lyr.scrollTop += w.getBoundingClientRect().top - lyr.getBoundingClientRect().top - 8; lyr.scrollIntoView({ block: "nearest" }); }
  if (!SH.busy) shProbe();
}
// an edge let go at t: the stretch between where it was and where it lands goes to the singer it grew into
async function shDropEdge(k, t) {
  const runs = shRuns("lead"), was = runs[k + 1].t0, at = shSnap(t);
  SH.drag = null;
  if (at == null) { SH.said = { k: "no", s: SH_NO_LAND }; return shDraw(); }
  if (Math.abs(at - was) < SH_FADE_S) return shDraw();
  const body = at < was ? { op: "singer", part: "lead", who: runs[k + 1].who, t0: at, t1: was }
                        : { op: "singer", part: "lead", who: runs[k].who, t0: was, t1: at };
  SH.pick = null; SH.probes = null;
  try {
    const r = await api(`/api/history/${SH.id}/edits`, { json: body });
    SH.busy = "Singing the change…"; SH.live = null; SH.said = r.fit?.said ? { k: "warn", s: r.fit.said } : null; SH.keptAs = null; SH.landing = { k, t: at };
    shDraw();
    shFollow(r.job, () => { shLoad(false); loadHistory(); });
  } catch (e) { SH.said = { k: "no", s: e.message }; shDraw(); }
}
function shWireBands(box) {
  const bands = $(".sh-bands", box); if (!bands) return;
  $$("[data-band]", box).forEach(b => b.onclick = () => { const [part, i] = b.dataset.band.split(":"); shPickBand(part, +i); });
  const tAt = x => { const r = bands.getBoundingClientRect(); return Math.min(1, Math.max(0, (x - r.left) / r.width)) * SH.doc.duration; };
  $$("[data-edge]", box).forEach(b => {
    const k = +b.dataset.edge;
    b.onpointerdown = e => {
      if (SH.busy) return;
      e.preventDefault(); b.setPointerCapture(e.pointerId); b.focus({ preventScroll: true });
      const x0 = e.clientX;
      let moved = false;   // (a press and a release with no drag only focuses the edge: nothing is sent)
      b.onpointermove = ev => {
        if (!moved && Math.abs(ev.clientX - x0) < 4) return;
        moved = true; SH.drag = { k, t: tAt(ev.clientX) }; b.style.left = shPct(SH.drag.t); b.classList.add("moving");
      };
      b.onpointerup = ev => { b.onpointermove = b.onpointerup = null; if (moved) shDropEdge(k, tAt(ev.clientX)); };
    };
    b.onkeydown = e => {
      const runs = shRuns("lead"), now = SH.drag?.k === k ? SH.drag.t : runs[k + 1].t0, all = shSnaps();
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        e.preventDefault();
        const lo = runs[k].t0, hi = runs[k + 1].t1;   // (never past either singer's other change)
        const to = e.key === "ArrowRight" ? all.find(x => x > now + 0.01 && x < hi) : [...all].reverse().find(x => x < now - 0.01 && x > lo);
        if (to != null) { SH.drag = { k, t: to }; shDraw(); }
      } else if ((e.key === "Enter" || e.key === " ") && SH.drag?.k === k) { e.preventDefault(); shDropEdge(k, SH.drag.t); }
      else if (e.key === "Escape" && SH.drag) { e.preventDefault(); SH.drag = null; shDraw(); }
    };
  });
}

// what to say aloud: the page's one live region (#shape-say, beside the box) is told each new sentence once; the drawn status lines
// are plain text, so a redraw (a probe, a job's message) doesn't announce them again (IA pass 13)
function shSay(s) { const r = $("#shape-say"); if (r && r.textContent !== s) r.textContent = s; }
// the control the keyboard is on: its kind (data-w, -sh, -pick-c, -hear), its value, and which of its twins it is (Keep is in the head
// and under the changes), so the same control is found again after a redraw. Matched by value, never put into a selector
const SH_KEYS = ["w", "sh", "pickC", "hear", "edge", "band"];
const shTwins = (box, k, v) => [...box.querySelectorAll("button, [data-w]")].filter(e => e.dataset[k] === v);
function shFocusKey(box) {
  const a = document.activeElement, k = a && box.contains(a) && SH_KEYS.find(k => a.dataset[k] != null);
  return k ? { k, v: a.dataset[k], n: shTwins(box, k, a.dataset[k]).indexOf(a) } : null;
}
function shDraw() {
  const box = $("#shape");
  if (!SH.id || !box) return;
  const key = shFocusKey(box);
  shPaint(box);
  // a redraw keeps the keyboard on the same control; one that went (a choice sent, the sheet closed) hands it to the word last picked
  if (!key) return;
  const same = shTwins(box, key.k, key.v);
  (same[key.n] || same[0] || shTwins(box, "w", String(SH.focus))[0] || $('[data-sh="done"]', box))?.focus({ preventScroll: true });
}
function shPaint(box) {
  const it = SH.item, d = SH.doc;
  const chips = shChip("A", it.voice) + (it.duet_voice ? shChip("B", it.duet_voice) : "");
  const head = `<div class="sh-head"><div><h2>Shaping ${esc(coverTitle(it))}</h2><div class="sh-who">${chips}</div></div><div class="sh-acts">${d ? `
    <button class="btn" type="button" data-sh="undo"${d.cursor && !SH.busy ? "" : " disabled"}>Undo</button>
    <button class="btn" type="button" data-sh="redo"${d.cursor < d.edits.length && !SH.busy ? "" : " disabled"}>Redo</button>
    <button class="btn primary" type="button" data-sh="keep"${d.cursor && !SH.busy ? "" : " disabled"}>Keep this version</button>` : ""}
    </div><button class="linkbtn quiet sh-done" type="button" data-sh="done">Done</button></div>`;
  if (SH.state !== "ready") {
    const st = SH.state === "listening" ? `<b>Listening for the words…</b><span>Once only: the app hears the song through, then keeps the words with this cover.</span>${SH.live ? `<span class="meta">${esc(SH.live)}</span>` : ""}`
      : SH.state === "error" ? `<b>${esc(SH.error || "This cover can't be shaped.")}</b>${SH.retry ? `<span><button class="btn" type="button" data-sh="retry">Try again</button></span>` : ""}`
      : `<b>Opening…</b>`;
    box.innerHTML = `<div class="ed">${head}<div class="state">${st}</div></div>`;
    shSay($$(".state > b, .state > span:not(:has(button))", box).map(e => e.textContent.trim()).join(" "));   // (not the Try again button's label)
    return shWire();
  }
  const live = shLive(), pick = SH.pick;
  let h = `<div class="ed">${head}<p class="meta">Pick a stretch of the words and say what should change there. Each change is sung again, and you hear it here. Nothing touches the cover until you keep it.</p>`;
  if (!d.duet) h += `<p class="meta">One singer here, so the changes are octaves. For two singers, make the cover again with a second singer.</p>`;
  if (d.duet) h += shBands();
  if (!d.words.length) h += `<p class="meta">No words were heard in this cover, so there's nothing to pick here.</p>`;
  else {
    h += `<div class="lyr" role="group" aria-label="The words: pick the first and the last word of a stretch">`;
    let last = null;
    shLines().forEach(ln => {
      const kind = ln.sec >= 0 ? d.sections[ln.sec].kind : null;
      if (kind && ln.sec !== last) h += `<div class="sec">${esc(kind)}</div>`;
      last = ln.sec;
      const w0 = d.words[ln.words[0]], lead0 = shPartAt("lead", (w0[1] + w0[2]) / 2);
      h += `<div class="ln ${d.duet ? lead0[2].toLowerCase() : "a"}">` + ln.words.map(i => {
        const w = d.words[i], mid = (w[1] + w[2]) / 2, lead = shPartAt("lead", mid), back = d.backing ? shPartAt("backing", mid) : null;
        let cls = `sh-w s${lead[2].toLowerCase()}`;
        if (pick && i >= pick[0] && i <= pick[1]) cls += ` in${i === pick[0] ? " first" : ""}${i === pick[1] ? " last" : ""}`;
        if (lead[4]) cls += ` e${lead[2].toLowerCase()}`;
        else if (back?.[4]) cls += back[2] === "original" ? " eo" : ` e${back[2].toLowerCase()}`;
        return `${i ? `<span class="land ${shLand(i)}" aria-hidden="true"></span>` : ""}<span class="${cls}" data-w="${i}" role="button" tabindex="${i === SH.focus ? 0 : -1}" aria-pressed="${pick && i >= pick[0] && i <= pick[1] ? "true" : "false"}">${esc(shWord(i))}</span>`;
      }).join(" ") + `</div>`;   // (the line is a flex row: the spaces fold away and the words' padding touches, so a changed stretch's square-ended underlines join)
    });
    h += `</div><div class="deeplegend" data-deep><span><i class="silence"></i>a pause: a change lands here</span><span><i class="dip"></i>a dip only: it may be heard</span><span><i class="none"></i>no place</span></div>
      <p class="meta">The words are what the app heard, so one may be off. The sound is what counts.${shLive().length ? " A changed stretch is underlined." : ""}</p>`;
  }
  h += shBar();
  if (d.edits.length) {
    h += `<div class="chg"><div class="hd"><b>Changes · ${live.length}</b></div>` + d.edits.map((e, k) => ({ e, k })).reverse().map(({ e, k }) => {
      const off = k >= d.cursor, at = String(e.at || "").slice(11, 16);
      return `<div class="sh-row${off ? " sh-off" : ""}"><span class="sh-t">${shClock(e.t0)}–${shClock(e.t1)}</span><span class="sh-what"><b>${esc(shChangeName(e))}</b>${e.moved ? `<span class="say">${esc(e.moved)}</span>` : ""}
        <span class="by" data-deep>by ${e.by === "ai" ? "your AI" : "you"}${at ? ` · ${esc(at)}` : ""} · ${esc(e.id)}${e.note ? ` · “${esc(e.note)}”` : ""}</span>${off ? `<span class="say">Undone. Redo brings it back.</span>` : ""}</span>
        ${off || !d.result ? "<span></span>" : `<button class="sh-play" type="button" data-hear="${e.t0},${e.t1}" aria-label="Hear this change">▶</button>`}</div>`;
    }).join("") + `</div>`;
    if (SH.keptAs) h += `<div class="kept">Kept as <b>${esc(SH.keptAs)}</b>. The changes went with it, and this cover is as it was. Undo still works here, and a new Keep makes another version.</div>`;
    else if (live.length && d.kept_now) h += `<div class="kept">This version is kept: it's a cover of its own in Recent covers.</div>`;
    else if (live.length) h += `<div class="unkept"><span>Not kept yet. These changes stay with this cover, and roll off with it when it leaves Recent covers.</span><button class="btn primary" type="button" data-sh="keep"${SH.busy ? " disabled" : ""}>Keep this version</button></div>`;
  }
  if (SH.confirm) h += `<div class="sheet" role="dialog" aria-label="Keep this version?"><h3>Keep this version?</h3><p>It becomes a new cover, <b>${esc(d.keep_as || it.title + " (edited)")}</b>, next to the one it came from, with its changes.${shRollsOff() ? ` Recent covers holds 15, so the oldest one there, <b>${esc(shRollsOff().title)}</b>, rolls off to make room. Covers sent to SafeHouse stay.` : ""}</p>
    <div class="row"><button class="btn primary" type="button" data-sh="keep-yes">Keep it</button><button class="btn" type="button" data-sh="keep-no">Not yet</button></div></div>`;
  const scrolled = $(".lyr", box)?.scrollTop || 0;   // (a redraw keeps the words where they were scrolled: a pick's later answers redraw)
  box.innerHTML = h + `</div>`;
  if (scrolled && $(".lyr", box)) $(".lyr", box).scrollTop = scrolled;
  shSay([".sh-bar .busy", ".land-say", ".kept"].map(s => $(s, box)?.textContent.trim()).find(Boolean) || "");
  shWire();
}
function shBar() {
  const d = SH.doc, pick = SH.pick;
  if (!pick) return SH.said ? `<p class="land-say ${SH.said.k}">${esc(SH.said.s)}</p>` : `<p class="meta pickhint">Pick a word, then the last word of the stretch. A third word starts a new stretch.</p>`;
  const [a, b] = pick, quote = a === b ? shWord(a) : shWord(a) + (b - a > 1 ? " … " : " ") + shWord(b);   // (plain text: esc'd below)
  let h = `<div class="sh-bar"><div class="pick"><button class="sh-play" type="button" data-hear="${d.words[a][1]},${d.words[b][2]}" aria-label="Hear this stretch">▶</button><q>${esc(quote)}</q>
    <span class="sh-t">${shClock(d.words[a][1])}–${shClock(d.words[b][2])}</span><button class="x" type="button" data-sh="unpick" aria-label="Drop the stretch">×</button></div>`;
  if (SH.busy) return h + `<div class="busy"><i></i>${esc(SH.live || SH.busy)}</div>${SH.said ? `<p class="land-say ${SH.said.k}">${esc(SH.said.s)}</p>` : ""}</div>`;
  if (SH.said) h += `<p class="land-say ${SH.said.k}">${esc(SH.said.s)}</p>`;
  if (!SH.probes) return h + `<p class="meta">Asking where it would land…</p></div>`;
  const land = shLanding("lead");
  if (land) h += `<p class="land-say ${land.k}">${esc(land.s)}</p>`;
  const { mixed } = shChoices();
  const row = (part, lab) => {
    const p = SH.probes.filter(x => x.c.part === part);
    if (!p.length) return "";
    const ok = p.filter(x => x.ok), bl = part === "backing" ? shLanding("backing") : null;
    if (!ok.length) return part === "lead" ? "" : `<div class="sh-choice"><span class="lab">${lab}</span><span class="land-say no">${esc(bl.s)}</span></div>`;
    const poor = ok.map(x => x.ok.fit?.said).filter(Boolean);
    return `<div class="sh-choice"><span class="lab">${lab}</span>${ok.map(x => `<button class="pill" type="button" data-pick-c="${SH.probes.indexOf(x)}">${esc(x.c.label)}</button>`).join("")}</div>`
      + ok.map(x => x.ok.if ? `<p class="meta">${esc(x.ok.if)}</p>` : "").join("")   // (the backing that would go with a choice: plain text, not announced)
      + (bl && bl.s !== land?.s && bl.k !== "ok" ? `<p class="land-say ${bl.k}">${esc(bl.s)}</p>` : "")
      + poor.map(s => `<p class="land-say warn">${esc(s)}</p>`).join("");
  };
  h += `<div class="sh-choices">${row("lead", "The singing")}${row("backing", "The backing")}</div>`;
  if (mixed.lead) h += `<p class="meta">The two singers sit at different octaves here, so pick one singer's stretch to change its octave.</p>`;
  return h + `</div>`;
}
function shWire() {
  const box = $("#shape");
  $$("[data-sh]", box).forEach(b => b.onclick = () => {
    const k = b.dataset.sh;
    if (k === "done") return shapeClose();
    if (k === "retry") { SH.state = "loading"; SH.error = null; shDraw(); return shLoad(true); }
    if (k === "undo" || k === "redo") return shStep(k);
    if (k === "keep") { SH.confirm = true; shDraw(); $('[data-sh="keep-yes"]', box)?.focus();
      const id = SH.id;   // (Recent covers as it is now: what the sheet says rolls off is what will)
      return loadHistory().then(() => { if (SH.confirm && SH.id === id) { shDraw(); $('[data-sh="keep-yes"]', box)?.focus(); } }, () => {});
    }
    if (k === "keep-yes") return shKeep();
    if (k === "keep-no") { SH.confirm = false; shDraw(); return $('[data-sh="keep"]', box)?.focus(); }
    if (k === "unpick") { SH.pick = null; SH.probes = null; SH.said = null; SH.seq++; return shDraw(); }
    if (k === "showback") { SH.showBack = true; shDraw(); return $('[data-band^="backing:"]', box)?.focus(); }
  });
  shWireBands(box);
  $$("[data-hear]", box).forEach(b => b.onclick = () => { const [t0, t1] = b.dataset.hear.split(",").map(Number); shHear(t0, t1); });
  $$("[data-pick-c]", box).forEach(b => b.onclick = () => shSend(SH.probes[+b.dataset.pickC].c));
  box.onkeydown = e => { if (e.key === "Escape" && SH.confirm) { SH.confirm = false; shDraw(); $('[data-sh="keep"]', box)?.focus(); } };
  const lyr = $(".lyr", box);
  if (!lyr) return;
  const choose = i => {
    const p = SH.pick;
    SH.pick = !p || p[0] !== p[1] || i < p[0] ? [i, i] : [p[0], i];
    SH.focus = i; SH.said = null;
    shDraw(); $(`[data-w="${i}"]`, box)?.focus();   // (a click focuses it too; every later draw keeps it there)
    if (!SH.busy) shProbe();
  };
  lyr.onclick = e => { const w = e.target.closest("[data-w]"); if (w) choose(+w.dataset.w); };
  lyr.onkeydown = e => {   // one stop in the tab order; the arrows move along the words (a roving tabindex)
    const w = e.target.closest("[data-w]"); if (!w) return;
    const i = +w.dataset.w, n = SH.doc.words.length;
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); return choose(i); }
    const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: n - 1 }[e.key];
    if (to == null || to < 0 || to >= n) return;
    e.preventDefault();
    w.tabIndex = -1; SH.focus = to;
    const next = $(`[data-w="${to}"]`, box); next.tabIndex = 0; next.focus();
  };
}
