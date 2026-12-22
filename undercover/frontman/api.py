"""FrontMan's HTTP routes (the Covers tab): songs, covers, previews and the one-shot. The app's server routes here.

GET    /api/config                          the page's default cover options (config.toml)
GET    /api/history                         the recent tray: the latest 15 finished covers, newest first (kept or not;
                                            each has id, kept, kept_at). Keep/unkeep: POST /api/library/covers/<id>/keep|unkeep
GET    /api/songs/search?q=                 YouTube song search
GET    /api/songs/<id> | /api/songs/<id>/key
GET    /api/auto/plan?text=&train=          what a one-shot would do (nothing downloaded)
POST   /api/upload                          raw body + X-Filename: a song dropped on the page
POST   /api/songs/youtube                   {url} or a search result -> fetched into uploads/
POST   /api/songs/<id>/presep               separate in the background while the GPU is idle
POST   /api/estimate | /api/covers | /api/preview      (estimate: seconds per stage; a duet's backing_quiet: true when
                                            the song's split is cached and its backing is almost silent, else false/null)
POST   /api/history/<id>/octaves            {variants: [{octave, key}, {octave, key}]} 15 s previews of the cover at
                                            each (the one-shot's plan.settings_fit.alt: two octaves that fit about as
                                            well, for a quick blind pick; the pick then goes to /again) -> {job}
POST   /api/history/<id>/again              {options} the cover made again: its song, voice and settings, with these
                                            changed (the ear's fix: {octave: -1}; the backing follows the lead's octave)
POST   /api/auto                            {text, prefer_train, song_url, choice} -> one-shot job (choice: the song_url picked from the plan's `choices`)
GET    /api/history/<id>/edits              the cover's edit list (edits.view) and keep_as, or {none: true}
POST   /api/history/<id>/edits              an edit (edits.check_edit): refused at once with a plain 400, else -> {job, edit, fit}
POST   /api/history/<id>/edits/price        the same edit through the gate and priced (edits.price), nothing sung -> {edit, fit}
POST   /api/history/<id>/edits/open         hear the words of a cover that has no list yet -> {job}
POST   /api/history/<id>/edits/undo|redo    the cursor moves and the song is mixed again -> {job}
POST   /api/history/<id>/edits/keep         the edited song as a new cover -> {job}
"""
import hashlib
import re
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from ..core.config import CONFIG, path
from ..core.files import AUDIO_EXT, file_url
from ..core.voices import label_of
from ..core.jobs import GPU_QUEUE, JOBS, Cancelled, Job
from .pipeline import ENGINE, cancel_presep as _cancel_presep, history_items
from .songs import register_song, song_meta

UCFG = CONFIG["ui"]
COVER_STEPS = {"separating": "Separate the voice from the music", "converting": "Sing it in the new voice",
               "mixing": "Mix the cover"}   # a cover's steps on the job sheet, in order


def handle(h, method: str, p: str) -> bool:
    """Route one request. h: the BaseHTTPRequestHandler. Returns False if the path isn't ours."""
    if method == "GET":
        q = parse_qs(urlparse(h.path).query)
        if p == "/api/config":
            h._json(_ui_defaults())
        elif p == "/api/history":
            h._json(history_items())
        elif p == "/api/songs/search":
            from ..core.voices import ModelError
            from . import songs
            try:
                h._json([r.to_json() for r in songs.search((q.get("q") or [""])[0])])
            except ModelError as e:
                h._error(str(e))
        elif p == "/api/auto/plan":
            _auto_plan(h, (q.get("text") or [""])[0], (q.get("train") or ["0"])[0] == "1", (q.get("subject") or [""])[0] or None)
        elif m := re.fullmatch(r"/api/history/([0-9a-f]{10})/edits", p):
            from . import edits
            from .history import get
            item = get(m.group(1))
            doc = edits.load(item["id"])
            if doc:   # keep_as: the name a Keep would give it now (edits.keep_name), so the page's sheet says the name it gets
                pk = edits.peaks_of(item, doc) if doc["duet"] else []   # (the bands' waveform, made once)
                res = edits.result_of(doc["cover"])
                keep_as = edits.keep_name(item, (res or Path(item["output"])).suffix.lstrip(".") or "wav")[1]
            h._json({**edits.view(doc, pk), "result": file_url(res), "keep_as": keep_as} if doc else {"none": True})
        elif m := re.fullmatch(r"/api/songs/([0-9a-f]{16})/key", p):
            from .pipeline import song_key
            h._json(song_key(path("uploads_dir") / song_meta(m.group(1))["file"]))
        elif m := re.fullmatch(r"/api/songs/([0-9a-f]{16})", p):
            h._json(song_meta(m.group(1)))
        else:
            return False
        return True
    if method == "POST":
        if p == "/api/upload":
            _upload(h)
        elif p == "/api/estimate":
            _estimate(h, h._body())
        elif p == "/api/covers":
            _start_cover(h, h._body())
        elif m := re.fullmatch(r"/api/history/([0-9a-f]{10})/again", p):
            _cover_again(h, m.group(1), h._body())
        elif m := re.fullmatch(r"/api/history/([0-9a-f]{10})/octaves", p):
            _cover_octaves(h, m.group(1), h._body())
        elif m := re.fullmatch(r"/api/history/([0-9a-f]{10})/edits(?:/(open|undo|redo|keep|price))?", p):
            _edit(h, m.group(1), m.group(2), h._body())
        elif p == "/api/preview":
            _start_preview(h, h._body())
        elif p == "/api/songs/youtube":
            _song_from_youtube(h, h._body())
        elif m := re.fullmatch(r"/api/songs/([0-9a-f]{16})/presep", p):
            _presep(h, m.group(1), h._body())
        elif p == "/api/auto":
            _start_auto(h, h._body())
        else:
            return False
        return True
    return False


def _upload(h):
    n = h._length()
    name = unquote(h.headers.get("X-Filename") or "song")
    ext = Path(name).suffix.lower()
    if ext not in AUDIO_EXT:
        return h._error(f"'{name}' doesn't look like an audio file. Use mp3, wav, flac, m4a or ogg.")
    if not n:
        return h._error("The file was empty.")
    if n > UCFG["max_upload_mb"] * 1e6:
        return h._error(f"That file is over {UCFG['max_upload_mb']} MB.")
    from ..core import storage
    why = storage.start_writing()   # (refused while a Storage move runs; a move waits for it)
    if why:
        h.close_connection = True   # (the body isn't read)
        return h._error(why, 409)
    up = path("uploads_dir")
    tmp = up / f"upload_{uuid.uuid4().hex}.part"
    try:
        sha = _take_body(h, n, tmp)
        if sha is None:
            return h._error("The upload was interrupted. Drop the file again.")
        try:
            meta = register_song(tmp, name, sha)
        except ValueError as e:
            return h._error(str(e))
        h._json(meta)
    finally:
        tmp.unlink(missing_ok=True)   # moved into place by register_song when it worked
        storage.done_writing()


def _take_body(h, n: int, tmp: Path) -> str | None:
    """A request's body of n bytes, written to tmp -> its sha256 in hex, or None when it ended early."""
    sha = hashlib.sha256()
    with open(tmp, "wb") as f:
        left = n
        while left > 0:
            chunk = h.rfile.read(min(1 << 20, left))
            if not chunk:
                break
            sha.update(chunk)
            f.write(chunk)
            left -= len(chunk)
    return None if left else sha.hexdigest()


def _checked_options(h, body: dict, duration: float | None = None):
    """_options, with a request the cover can't take (a number that isn't one, a duet's options) answered as a plain
    400. duration: the song's length, so a duet's plan is held to it before anything is queued."""
    from ..core.voices import ModelError
    try:
        return _options(body, duration)
    except ModelError as e:
        h._error(str(e))
        return None


# find, before: how a route is asked on someone else's behalf (a guest: app/guest_api.py). find(song id) gives the song
# to work with in place of song_meta (theirs, or LookupError); before() is called once the request is known to be one
# UnderCover would start, right before its job is made, and refuses by raising.
def _estimate(h, body: dict, find=None):
    from .pipeline import estimate
    meta = (find or song_meta)(body.get("song", ""))
    opts = _checked_options(h, body, meta.get("duration"))
    if opts is not None:
        h._json(estimate(path("uploads_dir") / meta["file"], opts))


def _start_cover(h, body: dict, find=None, before=None):
    from ..core.voices import get_voice
    meta = (find or song_meta)(body.get("song", ""))
    opts = _checked_options(h, body, meta.get("duration"))
    if opts is None:
        return
    get_voice(opts.voice)  # friendly error now rather than inside the job
    if opts.backing_voice:
        get_voice(opts.backing_voice)
    if before is not None:
        before()
    song = path("uploads_dir") / meta["file"]
    _cancel_presep(keep=(meta["id"], opts.quality, bool(opts.dereverb), bool(opts.karaoke or opts.backing_voice or opts.duet_voice)))
    job = Job("cover", title=f"{meta['title']} · {label_of(opts.voice)}" + (f" & {label_of(opts.duet_voice)}" if opts.duet_voice else ""))
    job.voices = {v for v in (opts.voice, opts.backing_voice, opts.duet_voice) if v}   # what it reads with (jobs.jobs_using)
    job.lp_hears = bool(opts.duet_voice and not opts.duet_plan)   # (a duet finds its verses and choruses in the words)
    JOBS[job.id] = job
    try:   # its own time after the song's preparation (which does the separating), added to that wait
        from .pipeline import estimate
        e = estimate(song, opts)
        job.own_estimate = e["converting"] + e["mixing"]
    except Exception:   # noqa: BLE001 - the wait is still said, without this part
        job.own_estimate = 0
    _say_why_waiting(job, meta["id"])

    def run(job: Job):
        from .pipeline import Countdown, estimate
        est = estimate(song, opts)
        clock = Countdown(est)
        t0 = time.perf_counter()
        job.plan_steps([{"key": k, "label": COVER_STEPS[k], "est_s": est.get(k)} for k in COVER_STEPS])   # (the job sheet)

        def progress(stage, frac, msg):
            if job.cancel:
                raise Cancelled()
            if stage == "done":
                return
            if stage in COVER_STEPS:
                job.step(stage)
            left = clock.left(stage, frac)
            job.push(stage=stage, frac=round(frac, 3), message=msg, elapsed=round(time.perf_counter() - t0, 1),
                     **({"stage_left": left[0], "total_left": left[1]} if left else {}),
                     **({"step_frac": round(frac, 3)} if stage in COVER_STEPS else {}))

        job.push(stage="queued", frac=0, message="Starting", estimate=est, elapsed=0)
        res = ENGINE.make_cover(song, opts, progress=progress, title=meta["title"])
        hist = history_items()
        item = next((h for h in hist if h["id"] == res.id), None)
        job.finish("done", message="Finished", result=item, seconds=res.seconds, notes=res.notes,
                   elapsed=round(time.perf_counter() - t0, 1))

    GPU_QUEUE.put((job, run))
    h._json({"job": job.id, "position": GPU_QUEUE.qsize()})


AGAIN_KEYS = ("octave", "key")   # what a "make it again" may change (the ear's fixes)


def _cover_again(h, item_id: str, body: dict, it=None, find=None, before=None):
    """Make a finished cover again with its own song, voice and settings, `options` changed (only AGAIN_KEYS). When
    the backing was at the lead's octave, it moves with it. it: the cover, when the caller has looked it up."""
    from .history import get
    it = it or get(item_id)   # LookupError when it's gone
    old = _stored_options(it)
    change = body.get("options") if isinstance(body.get("options"), dict) else {}
    change = {k: v for k, v in change.items() if k in AGAIN_KEYS}
    opts = {**old, **change}
    if change:   # the ear's own octave or key: kept, not fitted over again
        opts["fit"] = False
    if any(len(p) == 3 and p[2] not in ("A", "B") for p in opts.get("duet_plan") or [] if isinstance(p, list)):
        opts.pop("duet_plan")   # a plan from before one-singer-at-a-time ("both"): found again from the song
    if "octave" in change and old.get("backing_octave") == old.get("octave"):
        opts["backing_octave"] = change["octave"]
    _start_cover(h, {"song": Path(it.get("song") or "").stem, "voice": opts.pop("voice", None) or it.get("voice"),
                     "options": opts}, find, before)


def _signed(v) -> str:
    """A stored octave or key for a label, "+2" or "+1.5": a cover's own settings hold a key as a float (2.0), or not at all."""
    try:
        f = float(v) if v not in (None, "") else 0.0
        if not abs(f) < 100:   # (NaN and Infinity too: no key a cover sings)
            return "+0"
        return f"{int(f):+d}" if f.is_integer() else f"{f:+g}"
    except (TypeError, ValueError, OverflowError):
        return "+0"


def _cover_octaves(h, item_id: str, body: dict, it=None, find=None, before=None):
    """Short previews of a finished cover at two octave / key settings (phase 22: when two octaves fit a voice about as
    well, the user picks by ear). Only octave and key change; the backing follows the lead's octave as in /again."""
    from .history import get
    it = it or get(item_id)
    variants = []
    old = _stored_options(it)
    from ..core.voices import ModelError
    asked = body.get("variants") if isinstance(body.get("variants"), list) else []
    for v in asked[:2]:
        try:
            change = {k: _whole(v[k], OCTAVES if k == "octave" else 12) for k in AGAIN_KEYS if isinstance(v, dict) and k in v}
        except ModelError as e:
            return h._error(str(e))
        if "octave" in change and old.get("backing_octave") == old.get("octave"):
            change["backing_octave"] = change["octave"]
        variants.append({"label": f"octave {_signed(change.get('octave', old.get('octave')))}, key {_signed(change.get('key', old.get('key')))}",
                         **change})
    if len(variants) != 2:
        return h._error("Give the two octave / key settings to compare.")
    opts = {k: v for k, v in old.items() if k != "voice"}
    _start_preview(h, {"song": Path(it.get("song") or "").stem, "voice": old.get("voice") or it.get("voice"),
                       "options": opts, "variants": variants}, find, before)


def _edit(h, item_id: str, what: str | None, body: dict):
    """One step on a cover's edit list, as a job in the GPU queue, one at a time per cover. An edit goes through the gate first, so
    a refusal comes back at once."""
    from ..core.voices import ModelError
    from . import edits
    from .history import get
    it = get(item_id)   # LookupError when it's gone
    if any(getattr(j, "editing", None) == item_id and not j.finished for j in list(JOBS.values())):
        return h._error("This cover is still taking its last edit.")
    doc = edits.load(item_id)
    if what == "open":
        if doc:
            return h._json({"cover": item_id, "ready": True})
    elif doc is None:
        return h._error("This cover has no edit list yet. Open it first.")
    answer = {}
    to = None if doc is None else doc["cursor"] + {"undo": -1, "redo": 1}.get(what, 0)
    try:
        if what in (None, "price"):
            say = {}
            answer["edit"] = edits.check_edit(body, doc, it, say)
            if what == "price":   # (a choice not made yet: where it lands, and the backing only as "if")
                answer["landed"] = say.get("landed", "")
                if say.get("if"):
                    answer["if"] = say["if"]
            answer["fit"] = edits.price(it, doc, answer["edit"])   # (the fit said before anything is sung)
        elif what in ("undo", "redo") and not 0 <= to <= len(doc["edits"]):
            raise ModelError(f"There's nothing to {what}.")
        elif what == "keep" and edits.result_of(item_id) is None:
            raise ModelError("There's nothing edited to keep.")
    except ModelError as e:
        return h._error(str(e))
    if what == "price":
        return h._json(answer)

    def run(job: Job):
        def report(frac, msg):
            if job.cancel:
                raise Cancelled()
            job.push(stage="converting", frac=round(frac, 3), message=msg)
        cur = get(item_id)   # (as it is now: it may have waited its turn)
        if what == "open":
            edits.prepare(ENGINE, cur, report)
        elif what is None:
            edits.apply(ENGINE, cur, body, report)
        elif what in ("undo", "redo"):
            edits.step(ENGINE, cur, to)
        else:
            new = edits.keep(cur)
            return job.finish("done", message="Finished", result=next((x for x in history_items() if x["id"] == new["id"]), None))
        job.finish("done", message="Finished", edits=item_id)

    job = Job("cover", title=edits.title_of(it))
    job.voices = edits.voices_of(it)   # what it reads with (jobs.jobs_using)
    job.editing = item_id
    job.lp_hears = what == "open" and doc is None   # (a first open hears the song's words: Low profile sizes it so)
    JOBS[job.id] = job
    GPU_QUEUE.put((job, run))
    h._json({"job": job.id, **answer})


def _stored_options(it: dict) -> dict:
    """A history item's own options, for Make again and its previews: a plain dict, and a duet's plan only when it's
    a list (anything else is ignored, and the duet finds its plan again from the song)."""
    old = it.get("options")
    old = dict(old) if isinstance(old, dict) else {}
    if not isinstance(old.get("duet_plan"), list):
        old.pop("duet_plan", None)
    return old


def _presep(h, song_id: str, body: dict, find=None, before=None):
    """Separate a just-loaded song in the background with the page's saved settings, so the first cover skips
    that step (review C3). Only when the GPU is idle; a cover of another song, or with other separation settings,
    cancels it."""
    o = body.get("options") or {}
    if not isinstance(o, dict):
        return h._error("Those cover settings aren't ones UnderCover makes.")
    meta = (find or song_meta)(song_id)
    want = (song_id, o.get("quality") if o.get("quality") in ("fast", "high", "max") else None,
            bool(o.get("dereverb")), bool(o.get("karaoke") or o.get("backing_voice") or o.get("duet_voice")))
    busy = GPU_QUEUE.qsize() or any(not j.finished for j in JOBS.values() if j.kind != "presep")
    if busy or any(not j.finished and getattr(j, "presep", None) == want for j in JOBS.values()):
        return h._json({"started": False})
    if before is not None:
        before()
    job = Job("presep", title=f"Preparing {meta['title']}")
    job.presep = want
    job.followers = []   # covers / previews of this song queued behind it: they show its steps
    JOBS[job.id] = job

    def run(job: Job):
        from .pipeline import CoverOptions, estimate
        from ..core.separate import separate
        steps = ["main"] + (["karaoke"] if want[3] else []) + (["dereverb"] if want[2] else [])
        song = path("uploads_dir") / meta["file"]
        from .pipeline import blend_left
        try:
            est = estimate(song, CoverOptions(voice="", quality=want[1], dereverb=want[2], karaoke=want[3]))["separating"]
        except Exception:   # noqa: BLE001 - extrapolated from progress instead
            est = None
        t0 = time.perf_counter()

        def progress(frac, step):
            if job.cancel:
                raise Cancelled()
            elapsed = time.perf_counter() - t0
            left = (blend_left(est, elapsed, frac) if est else
                    (elapsed / frac * (1 - frac)) if frac > 0.05 else None)
            n = steps.index(step) + 1 if step in steps else 1
            ev = {"stage": "separating", "fraction": round(frac, 3), "label": PRESEP_LABELS.get(step, "Separating the vocal"),
                  "step": step, "step_n": n, "steps": len(steps)}
            if left is not None:
                ev["total_left"] = round(left, 1)
            job.push(**ev)
            for f in list(getattr(job, "followers", [])):
                if not f.finished and f.state == "queued":
                    f.push(stage="preparing", fraction=ev["fraction"], step_n=n, steps=len(steps), waits_for=job.id,
                           label=f"Preparing the song first ({n} of {len(steps)})…",
                           **({"total_left": round(left + (getattr(f, "own_estimate", 0) or 0), 1)} if left is not None else {}))
        progress(0.0, steps[0])
        separate(song, dereverb=want[2], karaoke=want[3], separator=ENGINE.separator, quality=want[1],
                 progress=progress, one_voice_if_no_lead=True)
        job.finish("done", message="Stems ready")
    GPU_QUEUE.put((job, run))
    h._json({"started": True, "job": job.id})


PRESEP_LABELS = {"main": "Separating the vocal", "karaoke": "Splitting lead and backing", "dereverb": "Removing reverb"}


def _say_why_waiting(job: Job, song_id: str):
    """A cover or preview that has to wait says why: behind its own song's preparation (and follows its steps: the
    presep pushes them on), or behind other work by name. Never a bare "starting" when the reason is known."""
    from ..core import jobs as J
    pre = next((j for j in list(JOBS.values()) if j.kind == "presep" and not j.finished and not j.cancel
                and (getattr(j, "presep", None) or (None,))[0] == song_id), None)
    if pre is not None:
        pre.followers = getattr(pre, "followers", [])
        pre.followers.append(job)
        last = next((e for e in reversed(pre.events) if e.get("stage") == "separating"), {})
        n, steps = last.get("step_n", 1), last.get("steps", 1)
        job.push(stage="preparing", fraction=last.get("fraction", 0), step_n=n, steps=steps, waits_for=pre.id,
                 label=f"Preparing the song first ({n} of {steps})…",
                 **({"total_left": round(last["total_left"] + (getattr(job, "own_estimate", 0) or 0), 1)}
                    if last.get("total_left") is not None else {}))
        return
    cur = J.CURRENT[0]
    if cur is not None and not cur.finished:
        job.push(stage="queued", fraction=0, waits_for=cur.id, label=f"Waiting for: {cur.title or cur.kind}")


def _song_from_youtube(h, body: dict):
    """Fetch a song from YouTube (a search result or a pasted link) into uploads/, like a dropped file."""
    from ..core.voices import ModelError
    from . import songs
    try:
        if body.get("url") and not body.get("id"):
            r = songs.from_link(body["url"])
        else:   # a search result: a YouTube video id, its address made here (1.1 hardening: never the body's url)
            vid = str(body.get("id") or "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
                raise ValueError("That isn't a YouTube video. Search again.")
            r = songs.SongResult(id=vid, url=f"https://www.youtube.com/watch?v={vid}",
                                 **{k: body[k] for k in ("title", "raw_title", "channel", "duration")})
        from ..core import storage
        why = storage.start_writing()   # (refused while a Storage move runs; a move waits for it)
        if why:
            return h._error(why, 409)
        try:
            h._json(songs.download(r, register_song))
        finally:
            storage.done_writing()
    except (ModelError, ValueError, KeyError, TypeError) as e:
        h._error(str(e) if not isinstance(e, (KeyError, TypeError)) else "That song result is incomplete. Search again.")


def _auto_plan(h, text: str, prefer_train: bool, subject: str | None = None):
    """What a one-shot request would do, without downloading anything (shown before it starts). An ambiguous bare
    title answers `ask: true` with 2-3 `choices` ({artist, year, title, song_url}) instead of silently picking; while
    an earlier answer is in effect (until a different song is requested) it comes back as `chosen` + `others`."""
    from ..core.voices import ModelError, display_name, get_voice, slug
    from . import ambiguity, oneshot
    from ..doubleagent import service
    try:
        req = ambiguity.settle(oneshot.parse_request(text))
    except ModelError as e:
        return h._error(str(e))
    song, person, artist = req["song"], req["person"], req["artist"]
    want_train = prefer_train   # (the switch as sent: the first singer's rule below narrows it for them alone)
    asked = person   # the voices as written ("Barry White and Michael Jackson"): what the plan's notes say back
    duet = oneshot.split_duet(person, req["by_only"])   # "... as A and B" (duets.py): A as below, B taking turns
    if duet:
        person = duet["person"]
    inst = service.installed_for(person)
    trained = [v for v in inst if v.extra.get("trained")]
    demo = service.demo_for(person, inst)   # "... as Agent Smoke": installed, nothing to check, look up or ask
    failed = None
    if demo:
        voice = {"how": "installed", "name": demo.name, "display": display_name(demo), "trained": False, "demo": True,
                 "quality": {"ok": True, "problems": []}}
    elif trained:
        q = service.voice_quality(trained[0])
        voice = {"how": "installed", "name": trained[0].name, "display": display_name(trained[0]), "trained": True,
                 "quality": service.train_note(trained[0], q) if prefer_train else q}   # said before anything starts (phase 15)
    else:
        # the last check couldn't be done on these clips (rc-polish1): not offered again as it was; with no voice of
        # theirs here the plan trains, and says why and how a check can work (adding clips)
        prefer_train = prefer_train and not inst   # (the switch only passes a download, never a voice that's here: Q)
        failed = None if prefer_train else service.check_failed(person)
        # (looked up with Train switched on too: the switch says the download's own time, one click back)
        found = service.online_for(person)   # (a check that couldn't be done: the best one is used unchecked, said so)
        online = [] if prefer_train else found
        community = [] if prefer_train else inst
        cands = {}   # id -> what people read; an online result already installed is listed once
        for k, d in [(v.name, display_name(v)) for v in community] + [(r.name, r.name) for r in online]:
            cands.setdefault(k, d)
        voice = ({"how": "check", "candidates": list(cands.values()), "candidate_ids": list(cands),
                  "name": f"{slug(person)}-uc", "display": person, **({"unchecked": failed} if failed and not inst else {})}
                 if community or online else {"how": "train", "name": f"{slug(person)}-uc", "display": person,
                                              **({"after_failed": failed} if failed else {})})
    out = {"song_query": f"{song} by {artist}" if artist else song, "song": song, "artist": artist, "person": person,
           "style": req["style"], "voice": voice, "ask": False}
    if duet:
        from .duets import DUET_DEFAULT
        out["duet"] = {"with": duet["with"], "voice": duet["voice"], "way": DUET_DEFAULT,
                       "display": display_name(get_voice(duet["voice"])) if duet["voice"] else duet["with"]}
        if duet["voice"] and duet["voice"] == voice["name"]:   # one voice sings it: said before anything starts
            out["duet"]["alone"] = oneshot.duet_alone(duet["with"], duet["voice"], voice.get("display") or person)
    sample = None if req["style"] else oneshot.sample_song(song, artist)   # the first run's song, on the desk
    here = (path("uploads_dir") / sample["file"]) if sample else None if req["style"] else oneshot.library_song(song, artist)
    if sample:
        out["from_library"] = {"id": sample["id"], "title": sample.get("title") or song, "artist": sample.get("artist") or "",
                               "seconds": sample.get("duration")}   # (the plan says what it is: the sample, an excerpt this long)
        out["note"] = (f"Using the sample song in your library. For another “{song}”, add its artist "
                       f"(“{song} by <artist> as {asked}”).")
    if voice["how"] == "installed":   # from the measured speeds (timings.jsonl), not a fixed "1-3 min"
        out["eta_s"] = oneshot.cover_eta(voice["name"], here)
    elif voice["how"] == "check" and community:   # "Ask me each time" (the user): use one now, check, or train first
        out["voice_ask"] = True
        out["voice_choices"] = oneshot.voice_choices(person, community, here,
                                                     others=len([k for k in cands if k not in {v.name for v in community}]),
                                                     failed=failed)
    if voice["how"] == "check":   # the check's own time from the work it'll do, then the cover (IA pass 13: "a few minutes")
        try:
            n_est = len(community) + min(len([k for k in cands if k not in {v.name for v in community}]), service.ONLINE_TYPICAL)
            out["check_s"] = round(service.check_estimate_s(person, n_est) + oneshot.cover_eta("", here)["high"])
        except Exception:   # noqa: BLE001 - the page says "a few minutes", as before
            pass
    if voice["how"] != "installed" and not demo:
        # the training's estimate, the one the job says too (rc-fix7: the plan said 61 min, the question 2½ hours)
        try:   # (+ the song and the cover: the whole one-shot, as the button says it; rc-eta T1)
            out["train_s"] = round(service.train_estimate_s(person) + oneshot.cover_eta("", here)["high"])
        except Exception:   # noqa: BLE001 - the page asks the estimator itself, as before
            pass
    # the path it takes, said before anything starts (the user, 2026-11-10: a first track in minutes; the maintainers'
    # notes, oneshot-fastest), with the other path's time for the switch: download (check the voices found, the cover)
    # or train (hours), or a voice that's here
    if voice["how"] == "installed":
        voice.update(path="installed", can_download=False, download_s=None, train_s=None)
        out["total_s"] = out["cover_s"] = (out.get("eta_s") or {}).get("high")
    else:
        others = len(set(v.name for v in inst) | set(r.name for r in found))
        voice["can_download"] = bool(others)
        voice["path"] = "train" if voice["how"] == "train" else "installed" if community else "download"
        voice["download_s"] = out.get("check_s")
        if voice["download_s"] is None and others:   # (Train switched on: the download path's time all the same)
            try:
                n_est = len(inst) + min(len(found), service.ONLINE_TYPICAL)
                voice["download_s"] = round(service.check_estimate_s(person, n_est) + oneshot.cover_eta("", here)["high"])
            except Exception:   # noqa: BLE001 - the switch then says no time
                pass
        voice["train_s"] = out.get("train_s")
        out["total_s"] = voice["train_s"] if voice["path"] == "train" else voice["download_s"]
        try:   # the cover alone (the song and its conversion): the page takes it off either path for the voice's own time
            out["cover_s"] = round(oneshot.cover_eta("", here)["high"])
        except Exception:   # noqa: BLE001
            out["cover_s"] = None
    if duet and not duet["voice"]:
        # the second singer isn't a voice here: found the way the first is (duetdl), its own path and times on the card;
        # the one switch trains whichever singers would otherwise be downloaded (never past a voice that's here)
        d, who, cover = out["duet"], duet["with"], out.get("cover_s") or 0
        failed_b = None if want_train else service.check_failed(who)
        found_b = service.online_for(who)
        d.update(can_download=bool(found_b), path="train" if want_train or not found_b else "download",
                 candidates=[r.name for r in found_b], download_s=None, train_s=None)
        if failed_b and found_b:
            d["unchecked"] = failed_b
        try:
            if found_b:
                d["download_s"] = round(service.check_estimate_s(who, min(len(found_b), service.ONLINE_TYPICAL)) + cover)
            d["train_s"] = round(service.train_estimate_s(who) + cover)
        except Exception:   # noqa: BLE001 - the card then says no time for it
            pass
        b = d["train_s"] if d["path"] == "train" else d["download_s"]
        if out.get("total_s") is not None and b is not None:   # the whole duet: both voices' work, then one cover
            out["total_s"] = round(out["total_s"] + b - cover)
    if (voice["how"] != "installed" or not voice["quality"]["ok"] or subject) and not demo:
        # what the request names, in plain words (phase 15): a person, a singer, a character, a band; asked when it
        # can't tell ("Which Chris Evans?"), correctable either way (subject=person / character / role:<role>)
        try:
            out["subject"] = service.subject_of(person, subject)
        except Exception:
            out["subject"] = None
    if req["by_only"]:   # "<song> by <name>": the name is the voice, said out loud because it could be the artist
        out["note"] = (f"I read “by {asked}” as the voice. If {asked} is the song's artist, say "
                       f"“{song} by {asked} as <voice>”.")
    if not artist and not sample:
        known = ambiguity.recall(ambiguity.song_key(song))
        if known:
            out.update(chosen=known["chosen"], others=known["others"], choices=known["choices"])
        else:
            choices = ambiguity.choices_for(song)
            if len(choices) >= 2:
                out.update(ask=True, choices=choices)
    h._json(out)


def _start_auto(h, body: dict):
    from ..core.voices import ModelError
    try:
        from .oneshot import start_oneshot
        job = start_oneshot(body)
    except ModelError as e:
        return h._error(str(e), 409 if "already running" in str(e) else 400)
    h._json({"job": job.id, "position": GPU_QUEUE.qsize()})


def _start_preview(h, body: dict, find=None, before=None):
    from ..core.voices import get_voice
    meta = (find or song_meta)(body.get("song", ""))
    opts = _checked_options(h, body, meta.get("duration"))
    if opts is None:
        return
    get_voice(opts.voice)
    variants = body.get("variants") or []
    if not isinstance(variants, list) or not 1 <= len(variants) <= 6:
        return h._error("Pick between 1 and 6 versions to preview.")
    from ..core.voices import ModelError
    try:
        variants = _preview_variants(body, variants, meta.get("duration"))   # the checked values, not the request's
    except ModelError as e:
        return h._error(str(e))
    if before is not None:
        before()
    song = path("uploads_dir") / meta["file"]
    job = Job("cover", title=f"Preview: {meta['title']} · {label_of(opts.voice)}")  # same GPU queue as covers
    job.voices = {v for v in (opts.voice, opts.backing_voice) if v}
    JOBS[job.id] = job
    from .pipeline import Countdown, preview_estimate
    try:   # its own time from the start, so the wait behind its song's preparation doesn't jump up when it begins
        est = preview_estimate(song, opts, len(variants))
    except Exception:   # noqa: BLE001 - extrapolated from progress instead
        est = None
    job.own_estimate = est["rendering"] if est else 0
    _say_why_waiting(job, meta["id"])

    def run(job: Job):
        clock = Countdown(est, ("separating", "rendering")) if est else None

        def progress(stage, frac, msg):
            if job.cancel:
                raise Cancelled()
            left = clock.left(stage, frac) if clock else None
            job.push(stage=stage, frac=round(frac, 3), message=msg,
                     **({"stage_left": left[0], "total_left": left[1]} if left else {}))
        res = ENGINE.make_preview(song, opts, variants, progress=progress)
        job.finish("done", message="Previews ready",
                   previews=[{"label": r["label"], "url": file_url(r["file"]), "options": r["options"], "fit": r.get("fit")}
                             for r in res])

    GPU_QUEUE.put((job, run))
    h._json({"job": job.id})


PREVIEW_KEYS = ("octave", "key", "pitch_correction", "polish", "backing_octave")   # what a preview's versions may change


def _preview_variants(body: dict, variants: list, duration: float | None = None) -> list:
    """A preview's versions, checked as a cover's options are: each a plain set of the keys a preview offers (and a
    short label), and the request's options with each one laid over them pass _options. -> the versions as checked
    (each value as _options read it), for the job. ModelError otherwise."""
    from ..core.voices import ModelError
    base = body.get("options") if isinstance(body.get("options"), dict) else {}
    out = []
    for v in variants:
        label = v.get("label", "") if isinstance(v, dict) else None
        if (not isinstance(v, dict) or set(v) - set(PREVIEW_KEYS) - {"label"} or not isinstance(label, str)
                or len(label) > 80):
            raise ModelError("Those preview versions aren't ones UnderCover makes.")
        change = {k: x for k, x in v.items() if k != "label"}
        o = _options({**body, "options": {**base, **change}}, duration)
        out.append({**({"label": label} if "label" in v else {}), **{k: getattr(o, k) for k in change}})
    return out


def _whole(v, bound: int) -> int:
    """A whole number from -bound to bound (the range first: it refuses NaN, Infinity and huge integers alike)."""
    from ..core.voices import ModelError
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not -bound <= v <= bound or v != int(v):
        raise ModelError(f"An octave or key is a whole number from -{bound} to {bound}.")
    return int(v)


OCTAVES = 2   # an octave (the lead's or the backing's) is a whole number from -2 to 2, as the fit and the page use
RANGES = {"key": (-12, 12), "index_ratio": (0, 1), "protect": (0, 0.5), "volume_envelope": (0, 1),
          "reverb": (0, 1), "backing_db": (-24, 12), "pitch_correction": (0, 1)}   # what a cover's other numbers may be


def _options(body: dict, duration: float | None = None):
    """A request's cover options as CoverOptions, each value checked: a number within its setting's range (RANGES,
    OCTAVES), a voice's name a string. ModelError (a plain 400) for anything else; LookupError with no voice."""
    from .pipeline import CoverOptions
    from ..core.voices import ModelError
    o = body.get("options") or {}
    if not isinstance(o, dict):
        raise ModelError("Those cover settings aren't ones UnderCover makes.")

    def num(k):   # a setting's number, in its range (the range first: it refuses NaN, Infinity and huge integers alike)
        v = o.get(k)
        if v in (None, ""):
            return None
        lo, hi = RANGES[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            raise ModelError(f"One of the cover's settings ({k}) is a number from {lo} to {hi}.")
        return float(v)

    def octave_of(k):
        return _whole(o[k], OCTAVES) if o.get(k) not in (None, "") else None
    fmt = o.get("format")
    if fmt not in (None, "mp3", "flac", "wav"):
        fmt = None
    q = o.get("quality") if o.get("quality") in ("fast", "high", "max") else None
    voice = body.get("voice") or ""
    if not voice:
        raise LookupError("Pick a voice first.")
    bvoice = o.get("backing_voice") or None
    if not all(isinstance(v, str) and len(v) <= 200 for v in (voice, bvoice) if v is not None):
        raise ModelError("That voice isn't one of yours.")
    octave, boct = octave_of("octave"), octave_of("backing_octave")
    duet = _duet_options(o, voice, duration)
    if duet:   # a duet's backing is duet_backing's (duets.BACKINGS), never a third voice
        bvoice, boct = None, None
    return CoverOptions(**duet, voice=voice, key=num("key"), octave=octave, index_ratio=num("index_ratio"), protect=num("protect"),
                        volume_envelope=num("volume_envelope"), dereverb=bool(o.get("dereverb")),
                        karaoke=bool(o.get("karaoke")), quality=q, format=fmt,
                        reverb=None if o.get("reverb") in (None, "", "auto") else num("reverb"),
                        backing_voice=bvoice, backing_octave=boct, backing_db=num("backing_db"),
                        pitch_cleanup=o.get("pitch_cleanup", True) is not False,
                        pitch_correction=num("pitch_correction"),
                        polish=o.get("polish", True) is not False, fit=bool(o.get("fit")))


def _duet_options(o: dict, voice: str, duration: float | None = None) -> dict:
    """A duet's options from a request (1.2, duets.py), checked strictly: the second singer an installed voice that
    isn't the first, the way one of duets.WAYS and the backing one of duets.BACKINGS, its octave a whole number from
    -2 to 2, a plan (Make again's) only in duets.check_plan's shape. ModelError (a plain 400) for anything else; nothing when no second singer is asked for."""
    from .duets import BACKINGS, WAYS, check_plan
    from ..core.voices import ModelError, get_voice
    dv = o.get("duet_voice")
    if dv in (None, ""):
        return {}
    if not isinstance(dv, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", dv):
        raise ModelError("That second singer isn't one of your voices.")
    get_voice(dv)   # installed (ModelError otherwise)
    if dv == voice:
        raise ModelError("Pick someone else to sing with: a duet needs two different voices.")
    way = o.get("duet_way") or None
    if way is not None and way not in WAYS:
        raise ModelError(f"A duet is shared one of these ways: {', '.join(WAYS)}.")
    back = o.get("duet_backing") or None
    if back is not None and back not in BACKINGS:
        raise ModelError("A duet's backing is sung by the singer on the lead, by the other singer, or kept as the original.")
    doct = o.get("duet_octave")
    if doct not in (None, ""):
        if (isinstance(doct, bool) or not isinstance(doct, (int, float))
                or not -2 <= doct <= 2 or doct != int(doct)):   # (the range first: it refuses NaN, Infinity and 10**400 alike)
            raise ModelError("The second singer's octave is a whole number from -2 to 2.")
        doct = int(doct)
    else:
        doct = None
    plan = o.get("duet_plan")
    if plan not in (None, ""):
        try:
            plan = check_plan(plan, float(duration) if duration else None)
        except ValueError as e:
            raise ModelError(str(e)) from None
    else:
        plan = None
    return {"duet_voice": dv, "duet_way": way, "duet_octave": doct, "duet_plan": plan, "duet_backing": back}


def _ui_defaults(cfg: dict | None = None) -> dict:
    """What the covers page starts from: the owner's settings, or (cfg given) another set read the same way."""
    cfg = CONFIG if cfg is None else cfg
    c, r, s = cfg["conversion"], cfg["remix"], cfg["separation"]
    return {"key": c["key"], "octave": c["octave"], "index_ratio": c["index_ratio"], "protect": c["protect"],
            "volume_envelope": c["volume_envelope"], "quality": s["quality"], "dereverb": s["dereverb"],
            "karaoke": s["karaoke"], "reverb": r["reverb"], "format": r["format"],
            "backing_voice": "", "backing_octave": 0, "backing_db": r["backing_db"],
            "pitch_cleanup": c["pitch_cleanup"], "pitch_correction": c["pitch_correction"], "polish": r["polish"],
            "fit": False, "duet_voice": "", "duet_way": _duet_default(), "duet_backing": _duet_default("backing")}


def _duet_default(what: str = "way") -> str:
    from .duets import BACKING_DEFAULT, DUET_DEFAULT
    return BACKING_DEFAULT if what == "backing" else DUET_DEFAULT
