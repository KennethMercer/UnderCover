// A guest's way to an UnderCover of their own (sharing; the maintainers' notes, From guest to owner). Two things, a guest's only:
// - the line at the foot of every page (#guest-foot): whose PC they're on, and where to get their own;
// - one nudge, ever, in the card of a finished cover or speech, once they have made three here. It waits while anything of
//   theirs runs or waits, while a real error is up and while the first notice (guestSaid) is unread; "Get your own" and
//   "Not now" both end it for good, and leaving without an answer doesn't.
// In UnderCover Remote's frame a link to another site is handed to the shell, which asks before it opens (remote/web/shim.js).
// Uses app.js ($, api, S, GUEST), jobs.js (JF, onJobs, runningJobs) and speakeasy.js (SE).
const NUDGE = { key: "uc-guest-nudged", from: 3, over: false, el: null, ask: 0 };
const NUDGE_WORDS = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"];

function nudgeOver() {
  if (!NUDGE.over) { try { NUDGE.over = !!localStorage.getItem(NUDGE.key); } catch (e) { /* no storage here: once a visit */ } }
  return NUDGE.over;
}
function nudgeEnd() {
  NUDGE.over = true;
  try { localStorage.setItem(NUDGE.key, "1"); } catch (e) { /* as above */ }
  guestLook();
}
// not now: work of theirs under way (a followed job counts before the list has it), or something else to read first
function nudgeWaits() {
  const err = $("#err");
  return !!S.job || !!S.osBusy || Object.values(JF.ch).some(ch => !ch.done) || runningJobs({ background: true }).length > 0
    || (!err.hidden && (!err.classList.contains("info") || $("#err-title").textContent === GUEST.notice))
    || !!(NUDGE.el?.closest("#se-now") && !SE.result);   // (SpeakEasy's card shows another reading now, one that isn't finished)
}
// at every look at the status and every change of the jobs
function guestLook() {
  const at = $("#guest-foot-pc");
  if (at.textContent !== GUEST.pc) at.textContent = GUEST.pc;   // (asked at every live event: only a change is written)
  if (NUDGE.el) NUDGE.el.hidden = !document.body.hasAttribute("data-guest") || nudgeOver() || nudgeWaits();
}
// a finished cover's or speech's card is open (app.js showResult, speakeasy.js seStart)
async function guestDone(card) {
  if (!document.body.hasAttribute("data-guest") || nudgeOver()) return;
  const ask = ++NUDGE.ask;
  let n = 0;
  try { const { counts } = await api("/api/library/summary"); n = (counts.covers || 0) + (counts.speech || 0); }
  catch (e) { return; }   // (it isn't worth an error: the next finished card asks again)
  if (ask !== NUDGE.ask || !(n >= NUDGE.from) || nudgeOver()) return;
  if (!NUDGE.el) {
    const el = NUDGE.el = document.createElement("div");
    el.className = "guest-nudge"; el.id = "guest-nudge"; el.setAttribute("role", "status");
    el.innerHTML = `<p class="gn-h"></p><p>UnderCover is free on a Windows PC of your own. Your own voices, your own queue, and what you make stays with you.</p>
      <div class="gn-acts"><a class="btn" href="${$("#guest-foot-go").href}" target="_blank" rel="noopener">Get your own</a><button class="linkbtn" type="button">Not now</button></div>`;
    $("a", el).onclick = nudgeEnd; $("button", el).onclick = nudgeEnd;
  }
  $(".gn-h", NUDGE.el).textContent = `${NUDGE_WORDS[n] || n} down on ${GUEST.pc}.`;
  card.append(NUDGE.el);
  guestLook();
}
onJobs(guestLook);
