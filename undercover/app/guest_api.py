"""What a guest is given (sharing). Their files: the index core/guest.py describes, made from the three stores a
guest's things live in. Their views: each built for a guest from a list of the keys it has, never the owner's answer
with keys taken out, so a key added for the owner tomorrow is not a guest's by default. Their routes: answer(), the
one table a guest's request is answered from (the gate sends it here and nowhere else), so a route is a guest's only
once it has a line there."""
import hashlib
import os
import re
import threading
import time

from pathlib import Path

from ..core import config, guest, jobs, remote, remotelink, trash, worklist
from ..core.files import file_url
from ..frontman import history, pipeline, songs
from ..frontman.api import _ui_defaults
from ..safehouse import library
from ..speakeasy import speak


def files(mark) -> frozenset:
    """The files of the guest with this mark, as they are now: their covers' audio, their speech, the songs they hold."""
    return guest.index([*history.files_for(mark), *speak.files_for(mark), *songs.files_for(mark), *sentences(mark)])


def sentences(mark) -> list:
    """The sentences of the speech this guest has made since UnderCover started, as they are made: the page plays each
    from there while the rest is read. Only of a job that is theirs, and only the files a reading writes."""
    return [f for j in list(jobs.JOBS.values()) if j.kind == "speech" and guest.may(j, mark) and re.fullmatch(r"\w+", j.id)
            for f in speak.parts_dir(j.id).glob("s*.wav") if _SENTENCE.fullmatch(f.name)]


_SENTENCE = re.compile(r"s\d{4,6}\.wav")


def may_file(mark, resolved) -> bool:
    """Whether the file a request would open (its real path, resolved by the caller) is this guest's."""
    return guest.names(files(mark), resolved)


# -- the room a guest's things take ------------------------------------------------------------------------------------
def _size(p: Path) -> int:
    try:
        if p.is_symlink():
            return 0
        if p.is_file():
            return p.stat().st_size
        if p.is_dir():
            return sum(f.stat().st_size for f in p.rglob("*") if f.is_file() and not f.is_symlink())
    except OSError:
        pass
    return 0


def disk(mark) -> int:
    """Everything of this guest's on the disk, in bytes: their covers (in the tray, stayed or kept) with their
    edit lists, their speech with its sentences, the songs they hold with the working files made from them, and
    what of theirs is in the trash. A song held with others counts in full for each holder. Nobody's mark: 0."""
    if not jobs.is_mark(mark):
        return 0
    parts = [*history.files_for(mark), *speak.files_for(mark), *speak.dirs_for(mark), *songs.files_for(mark),
             *(d for i in history.finished() if guest.may(i, mark) for d in history.dirs_of(i))]
    total = sum(_size(p) for p in {os.path.normcase(str(p)): Path(p) for p in parts}.values())
    total += sum(int(s.get("size") or 0) for m in songs.held(mark) for s in library._stems_for(m["id"]))
    for kind, record, size in trash.records():
        thing = (record.get("line") if kind == "cover" else record if kind == "speech" else None) if isinstance(record, dict) else None
        if thing is not None and guest.may(thing, mark):
            total += size
    return total


def check_room(mark, own=None):
    """Before new work of a guest's is taken: refused (guest.OverBound, a plain sentence) once everything of theirs
    on the disk has reached their room. Nothing is deleted; moving a thing to the trash frees nothing, since the
    trash is theirs to fill and the owner's to empty."""
    guest.check("disk", disk(mark), own)


# -- a guest's views ---------------------------------------------------------------------------------------------------
STATUS_KEYS = ("build", "client", "guest", "pc", "device", "afar", "models", "paused", "ahead", "job")
# a job of theirs, from its snapshot: what it is and how far along. Never its log (the PC's paths and names), the
# engine's settings, the graphics card's numbers, a training project or what a job works on
JOB_KEYS = ("id", "kind", "state", "title", "created", "ended", "pausing", "stage", "retry", "message", "events",
            "progress", "eta", "total_left", "stage_left", "index", "of", "elapsed", "step", "step_n", "steps",
            "waits_for", "plan_steps", "sid", "step_frac", "step_left", "n", "n_of", "unit")
STEP_KEYS = ("id", "state", "label", "est_s", "took_s")   # one step of its plan (never its line, "sub": voice work writes there)
SEEN_S = 3600   # a finished job of theirs stays in their list this long (as the owner's does)


def _unfinished() -> list:
    return [j for j in list(jobs.JOBS.values()) if not j.finished]


def status(mark, who: dict, build) -> dict:
    """GET /api/status for the guest with this mark. who: the session's own record (the person's label and the
    device's name, as the owner wrote them). Exactly STATUS_KEYS:
    models  "ready", "loading", "starting" or "error": one word, never the PC's own sentence about its graphics card
    paused  the owner has paused the PC's work
    ahead   how many jobs that aren't theirs are in front of their first waiting one (of any they would start now, when
            none of theirs waits). A number and nothing else: it does tell a guest that the PC is in use
    job     their own running job's id, or None"""
    mine = [j for j in _unfinished() if guest.may(j, mark)]
    waiting = min((j.created for j in mine if j.state == "queued"), default=None)
    ahead = sum(1 for j in _unfinished() if not guest.may(j, mark) and (waiting is None or j.created < waiting))
    running = sorted((j for j in mine if j.state == "running"), key=lambda j: j.created)
    word = str(jobs.STATUS.get("models") or "starting").split(":")[0]
    return {"build": build, "client": "remote", "guest": True,   # (guest: the page hides the owner's controls; the gate decides)
            "pc": remote.pc_name(),   # (what this PC is called on its people's screens: their notice names it)
            "device": who.get("name"),
            "afar": {"person": who.get("label"), "device": who.get("name"), "owner": False, "full": False},
            "models": word if word in ("ready", "loading", "starting") else "error",
            "paused": worklist.held(), "ahead": ahead, "job": running[0].id if running else None}


# what a guest's job waits for: one of these words, never the id or the name of the job in front (it may be the
# owner's or another guest's). With it the sentence is ours: the engine's own names the job it waits for
WAITS = {"the song": "Preparing the song first…", "other work": "Waiting for other work on this PC to finish.",
         "Low profile": "Waiting for room on this PC.", "YouTube": "Waiting for YouTube."}


def _waiting(d: dict) -> dict:
    """A job's snapshot or event that says it waits, as a guest is told it. A job held at the stage "waiting" with
    no reason given (the PC is busy with something of the owner's: the sentence written for the owner names it and
    says where to answer) gets our sentence too."""
    w = d.get("waits_for")
    if w is None:
        out, word = {k: v for k, v in d.items() if k != "waits_for"}, "Low profile"
        if d.get("stage") != "waiting":
            return out
    else:
        word = w if isinstance(w, str) and w in ("Low profile", "YouTube") else "the song" if d.get("stage") == "preparing" else "other work"
        out = {**d, "waits_for": word}
    for k in [k for k in ("message", "label") if k in out] or ["label"]:
        out[k] = WAITS[word]
    return out


# how a guest's job ended, in our own words. The engine's last sentence is written for the owner: it may name a folder
# on the PC, a drive, the graphics card, or a step only the owner can take, and a job that ends itself calls its own
# sentence one written for people. So a guest reads ENDS, and of the engine's own sentences only those in SAID: ones it
# writes for people about their own work, word for word. A sentence added to the engine tomorrow is not a guest's
# until it is added here
TRYING = "Trying again…"
RETRIES = frozenset({"Low profile's share of the card ran out; trying again",   # (core/jobs.py: the owner's setting and
                     "The GPU ran out of memory; freed some and trying again"})   # the PC's card are not a guest's to read)
ENDS = {"done": "Done.", "cancelled": "Cancelled.", "paused": "Paused on this PC. It goes on when the PC's owner resumes it.",
        "error": "That didn't work on this PC. Try again in a while."}
SAID = frozenset({"That audio file couldn't be read. Try converting it to mp3, wav or flac first.",
                  "Downloaded the song but couldn't read it as audio."})
WORKING = "Working…"
# a path, as text: a backslash, a drive ("C:"), or a folder written the other way ("/home/someone/")
_PATH = re.compile(r"\\|(?<![A-Za-z0-9])[A-Za-z]:|(?<![\w.:/])[~/][\w.~-]+/")


def _pcs(text) -> bool:
    """Whether a sentence names something of the PC's: a path in any shape, or the app's folder, one of its own
    folders or the owner's home by its full path (a folder kept in the settings as a short name, "cache", is read
    as where it is; the word alone is no path). Anything that isn't a sentence at all counts too."""
    if not isinstance(text, str) or len(text) > 300 or _PATH.search(text):
        return True
    low = text.lower()
    try:
        own = [config.ROOT, Path.home(), *(Path(v) if Path(v).is_absolute() else config.ROOT / v
                                           for v in (config.CONFIG.get("paths") or {}).values() if isinstance(v, str) and v)]
    except Exception:   # noqa: BLE001 - not knowing the folders: the shapes above still hold
        own = []
    return any(len(str(o)) > 3 and str(o).lower() in low for o in own)


def _said(d: dict) -> dict:
    """A job's snapshot or event with the sentence a guest reads. Ended: ours for how it ended (the end wins over
    a wait it ended in), or the engine's own when it is one of SAID. Waiting: ours (_waiting). Otherwise the
    engine's, about the guest's own work as it runs, unless it names something of the PC's."""
    end = d.get("state") if d.get("state") in ENDS else None
    if "plan_steps" in d:   # a step's own words are the engine's too: its keys, and its label held to the same rule
        steps = d["plan_steps"] if isinstance(d["plan_steps"], list) else []
        d = {**d, "plan_steps": [{k: (WORKING if k == "label" and _pcs(s[k]) else s[k]) for k in STEP_KEYS if k in s}
                                 for s in steps if isinstance(s, dict)]}
    for k in ("step", "unit"):   # (a word or a number of the engine's: a number is a number, a word is held to the rule, anything else goes)
        v = d.get(k)
        if k in d and not (v is None or type(v) in (int, float) or (isinstance(v, str) and not _pcs(v))):
            d = {**{kk: vv for kk, vv in d.items() if kk != k}, **({k: WORKING} if k == "step" and isinstance(v, str) else {})}
    if end is None:
        out = _waiting(d)
        for k in ("message", "label"):
            if isinstance(out.get(k), str) and out[k] in RETRIES:
                out[k] = TRYING
            elif out.get(k) is not None and _pcs(out[k]):
                out[k] = WORKING
        return out
    out = {k: v for k, v in d.items() if k != "waits_for"}
    own = next((out[k] for k in ("message", "label") if isinstance(out.get(k), str) and out[k] in SAID), None)
    for k in [k for k in ("message", "label") if k in out] or ["message"]:
        out[k] = own if end == "error" and own else ENDS[end]
    return out


def _job(j) -> dict:
    try:
        snap = j.snapshot(log=False)
    except Exception:   # noqa: BLE001 - one odd job mustn't hide the others
        snap = {"id": j.id, "kind": j.kind, "state": j.state, "title": j.title}
    return _said({k: snap[k] for k in JOB_KEYS if k in snap})


def job(mark, job_id):
    """The job with this id if it is this guest's; LookupError for the owner's, another guest's and one that never was,
    alike. For a job's events, Cancel and Retry: looked up here first, and only what this returns is acted on."""
    j = jobs.JOBS.get(job_id) if isinstance(job_id, str) else None
    if j is None or not guest.may(j, mark):
        raise LookupError("Not found")
    return j


def job_list(mark) -> list:
    """GET /api/jobs for a guest: their own jobs, running or finished within the hour, newest first."""
    now = time.time()
    mine = [j for j in list(jobs.JOBS.values()) if guest.may(j, mark) and (not j.finished or (j.ended and now - j.ended < SEEN_S))]
    return [_job(j) for j in sorted(mine, key=lambda j: -j.created)]


# a job's live event for a guest: how far along it is. Never the log lines that ride on the owner's events, the
# engine's settings, a plan, or a result (the page reads the finished thing from the guest's own lists)
EVENT_KEYS = ("at", "stage", "message", "label", "frac", "fraction", "final", "state", "eta", "total_left", "stage_left",
              "index", "of", "elapsed", "step", "step_n", "steps", "waits_for", "plan_steps", "sid", "step_frac",
              "step_left", "n", "n_of", "unit")


def event(ev: dict) -> dict:
    """One event of a guest's own job, as it is sent to them."""
    return _said({k: ev[k] for k in EVENT_KEYS if k in ev})


def told(mark, j, ev: dict) -> dict:
    """One event of the guest's own job j, with what their page shows it by: a speech's sentences (their own text) and
    where each is once it's made, and at the end the cover or the speech as their own lists give it. Nothing of that
    is passed on as the engine wrote it: a sentence's address is made here from its number, and the finished thing is
    looked up as theirs by its id (none when it isn't there: the page says it's done and reads its list)."""
    out, num = event(ev), lambda v: type(v) in (int, float)
    if j.kind == "speech" and not ev.get("final"):
        said = ev.get("sentences")
        if isinstance(said, list) and all(isinstance(s, str) for s in said):
            out["sentences"] = list(said)
            if type(ev.get("start_after")) is int:
                out["start_after"] = ev["start_after"]
        if ev.get("stage") == "speaking" and type(ev.get("index")) is int and ev["index"] >= 0 and ev.get("url"):
            out["url"] = file_url(speak.parts_dir(j.id) / f"s{ev['index']:04d}.wav")
            if num(ev.get("seconds")):
                out["seconds"] = ev["seconds"]
    if ev.get("final") and ev.get("state") == "done" and isinstance(ev.get("result"), dict) and j.kind in ("speech", "cover"):
        rows = library_speech(mark) if j.kind == "speech" else recent_covers(mark)
        row = next((r for r in rows if r["id"] == ev["result"].get("id")), None)
        if row is not None:
            out["result"] = row
    return out


# the rows of a guest's lists, key by key: the owner's rows are made by the same functions, and a key added to one of
# those is not a guest's until it is added here
RECENT_KEYS = ("id", "title", "voice", "kept", "kept_at", "recent", "created", "seconds", "options", "output", "output_name",
               "original", "vocal", "backing", "edits", "edited_from", "backing_voice", "duet_voice", "notes")
COVER_KEYS = ("id", "title", "voice", "kept", "kept_at", "recent", "backing_voice", "duet_voice", "created", "seconds",
              "options", "notes", "file", "format", "size", "duration", "song_id", "song_source", "url", "original", "vocal")
SPEECH_KEYS = ("id", "title", "text", "voice", "reader", "reader_auto", "speed", "pitch", "created", "duration", "seconds",
               "file", "mp3", "mode", "engine", "pace", "kept", "kept_at", "recent", "directions_unknown", "directions_held",
               "not_english", "url", "mp3_url", "size", "format")
SONG_ROW_KEYS = ("id", "title", "duration", "key", "sample_rate", "channels", "lufs", "source", "source_url", "size", "stems",
                 "stems_size", "stems_old_model", "covers", "cover_titles", "last_used", "used", "url", "sample", "artist")


def _rows(rows: list, keys: tuple) -> list:
    return [{k: r[k] for k in keys if k in r} for r in rows]


def recent_covers(mark) -> list:
    """GET /api/history for a guest: their own recent tray."""
    return _rows(pipeline.history_items_for(mark), RECENT_KEYS)


def recent_speech(mark) -> list:
    """GET /api/speak/recent for a guest: their own recent tray."""
    return _rows(speak.list_speech_for(mark, everything=False), SPEECH_KEYS)


def covers_config() -> dict:
    """GET /api/config for a guest: the covers page's starting values as UnderCover ships them, never the owner's own
    settings."""
    return _ui_defaults(config.defaults())


def library_covers(mark) -> list:
    """The Library's covers for a guest: their own, each with its song's details only if it is a song they hold."""
    mine = {m["id"]: m for m in (songs.for_guest(m, mark) for m in songs.held(mark))}
    return _rows([library.cover_row(h, mine) for h in guest.visible(pipeline.history(), mark)], COVER_KEYS)


def library_speech(mark) -> list:
    return _rows(speak.list_speech_for(mark), SPEECH_KEYS)


def library_songs(mark) -> list:
    """The Library's songs for a guest: the songs they hold, under their own name for each, counted and named by
    their own covers. No stems (the PC's working files), no other holder, no other name."""
    by_song: dict = {}
    for h in guest.visible(pipeline.history(), mark):
        by_song.setdefault(Path(h["song"]).stem, []).append(h)
    out = []
    for m in songs.held(mark):
        row = library.song_row(m["id"], songs.for_guest(m, mark), by_song.get(m["id"], []), [])
        if songs.holders(m) != {mark}:   # (the file's own date is when the song first came here: someone else's bringing)
            row["last_used"] = row["used"] or 0.0
        out.append(row)
    out.sort(key=lambda x: -x["last_used"])
    return _rows(out, SONG_ROW_KEYS)


def library_summary(mark) -> dict:
    """The Library's header for a guest: how many things of theirs there are. Nothing of the PC's drives, folders or
    totals (the owner's summary is those)."""
    cv, sp = library_covers(mark), library_speech(mark)
    counts = {"covers": len(cv), "speech": len(sp), "songs": len(songs.held(mark))}
    return {"guest": True, "counts": counts,
            "tabs": {"kept": {**counts, "covers": sum(1 for x in cv if x["kept"]), "speech": sum(1 for x in sp if x["kept"])},
                     "recent": {"covers": sum(1 for x in cv if x["recent"]), "speech": sum(1 for x in sp if x["recent"])}}}

# -- a guest's routes --------------------------------------------------------------------------------------------------
# The one table a guest's request is answered from. The gate has already asked app/phone_api.ROUTES' sixth column (this
# person may have this route); a route with no line here answers NOT_YET, whatever the column says, and nothing in the
# owner's routes is ever reached for a guest. Each line: the method, the path, and what answers (h, mark, the path's
# groups); a thing named by an id is looked up as theirs first (job(), and its like), and only that is acted on.
NOT_A_GUESTS = "That's for this PC's owner."
NOT_YET = "That isn't open to guests on this PC yet."


def _page(h, mark):
    return h._static("index.html")


def _static(h, mark, rest):
    return h._static(rest)   # (a name under the page's folder, checked as text there before the disk is asked)


def _status(h, mark):
    from . import server
    return h._json(status(mark, h.afar, server.BUILD))


def _jobs(h, mark):
    return h._json(job_list(mark))


def _events(h, mark, job_id):
    j = job(mark, job_id)
    return h._sse(j.id, job=j, through=lambda ev: told(mark, j, ev))


def _cancel(h, mark, job_id):
    job(mark, job_id).cancel = True
    return h._json({"ok": True})


NO_RETRY = "That can't be started again from here."

# -- a guest's covers as one zip ----------------------------------------------------------------------------------------
# Covers of theirs only, each id looked up as theirs (pipeline.cover_for): one that isn't answers as one that never was,
# and nothing is sent. Made in memory and sent, nothing written on the PC, so it is bounded by how many and how big.
# Each file is named by the title they see, made safe as a file's name on any computer they open it on. A zip is
# held in memory until it is sent, so one at a time for a person and ZIP_AT_ONCE for all guests: what guests can make
# the PC hold is ZIP_AT_ONCE zips, however slowly their pages take them.
ZIP_ITEMS = 20
ZIP_BYTES = 300 * 1024 ** 2
ZIP_AT_ONCE = 2
_ZIPPING = threading.BoundedSemaphore(ZIP_AT_ONCE)
ZIP_BUSY = "Other downloads are being made on this PC. Try again in a minute."
ZIP_NONE = "Pick the covers to download first."
ZIP_MANY = f"A guest can download up to {ZIP_ITEMS} covers at once from this PC."
ZIP_BIG = f"That's over {ZIP_BYTES // 1024 ** 2} MB. Download fewer covers at once."
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def zip_name(title, ext: str, taken: set) -> str:
    """A title as a file's name in a zip: printable, one line, no path or Windows-forbidden characters, no leading or
    trailing dots and spaces, not a device's name (CON, NUL, COM1 ...), at most 80 characters before its ending, and
    not one already taken in this zip (case aside)."""
    s = "".join(c for c in str(title or "") if c.isprintable())   # (direction, zero-width and private-use characters aren't)
    s = re.sub(r'[<>:"/\\|?*]', "_", s).strip(" .")[:80].strip(" .") or "Cover"
    if s.split(".")[0].strip().upper() in _RESERVED:
        s = "_" + s
    ext = ext.lower() if re.fullmatch(r"\.[a-z0-9]{1,5}", ext or "", re.I) else ""
    name, n = s + ext, 1
    while name.lower() in taken:
        n += 1
        name = f"{s} ({n}){ext}"
    taken.add(name.lower())
    return name


def _covers_zip(h, mark):
    """GET /api/library/covers/zip?ids= for a guest: their covers as one zip."""
    raw = [x for x in str(_query(h).get("ids") or "").split(",") if x]
    if not raw:
        return h._error(ZIP_NONE)
    if any(not re.fullmatch(r"[0-9a-f]{10}", x) for x in raw):
        raise LookupError("That cover isn't there any more.")   # (as one that isn't theirs: pipeline.cover_for's words)
    ids = list(dict.fromkeys(raw))
    if len(ids) > ZIP_ITEMS:
        return h._error(ZIP_MANY, 429)
    items = [pipeline.cover_for(mark, i) for i in ids]   # (each one theirs, or LookupError: nothing is sent)
    mine = _alone("zip", mark)
    if not mine.acquire(blocking=False):
        return h._error(ONE_AT_A_TIME, 429)
    try:
        if not _ZIPPING.acquire(blocking=False):
            return h._error(ZIP_BUSY, 429)
        try:
            return _zip_send(h, mark, items)
        finally:
            _ZIPPING.release()
    finally:
        mine.release()


def _zip_send(h, mark, items):
    from ..core.config import path
    from ..safehouse import api as safehouse_api
    titles = {r["id"]: r.get("title") for r in library_covers(mark)}
    out_dir, files, taken, total = Path(path("output_dir")).resolve(), [], set(), 0
    for it in items:
        f = Path(str(it.get("output") or "")).resolve()
        if not f.is_file() or not f.is_relative_to(out_dir):
            raise LookupError("That cover isn't there any more.")
        total += f.stat().st_size
        if total > ZIP_BYTES:
            return h._error(ZIP_BIG, 429)
        files.append((f, zip_name(titles.get(it["id"]), f.suffix, taken)))
    return safehouse_api._zip_response(h, f"UnderCover covers ({len(files)}).zip", files)


def _retry(h, mark, job_id):
    """POST /api/jobs/<id>/retry for a guest: a failed job of theirs asked again as they first asked it, through this
    table and nothing else, so every check of that route runs again (their song, the voice, their room, their cap). Only
    a route of theirs is replayed: what the owner's routes recorded is never theirs to start."""
    from . import server
    j = job(mark, job_id)
    req = getattr(j, "retry_req", None)
    if j.state != "error":
        return h._error("Only work that failed can be retried.")
    p, body = req if isinstance(req, tuple) and len(req) == 2 else (None, None)
    if not isinstance(p, str) or not isinstance(body, dict) or not any(
            m == "POST" and fn is not _retry and rx.fullmatch(p) for m, rx, fn in _ANSWERS):
        return h._error(NO_RETRY, 404)
    r = server._Replay(p, body)
    r.guest, r.afar = mark, h.afar
    r.remote, r.device = getattr(h, "remote", True), getattr(h, "device", None)
    before, was = set(jobs.JOBS), getattr(jobs.ORIGIN, "h", None)
    jobs.ORIGIN.h = r   # (what it makes is theirs and counts against their cap: the replay asks as they did)
    try:
        answer(r, "POST", p)
    finally:
        jobs.ORIGIN.h = was
    new = [jobs.JOBS[i] for i in set(jobs.JOBS) - before if i in jobs.JOBS and jobs.JOBS[i].origin is r]
    if r.status >= 400 or not new:
        said = (r.out or {}).get("error") if isinstance(r.out, dict) else None
        return h._error(said or NO_RETRY, r.status if r.status >= 400 else 409)
    for n in new:
        n.retry_req, n.origin, n.pc_only = (p, dict(body)), None, False
    return h._json({"ok": True, "job": new[0].id, "was": j.id})


# what a guest reads about the PC's voices and SpeakEasy's plans: a list of keys each, as everywhere here. Every voice
# on the PC is open to guests (the owner's decision), by its name and what it is; never where it came from, the
# owner's thumbs on it, its training, or what waits in the owner's queue for it
VOICE_KEYS = ("name", "display", "version", "sr", "index", "f0", "installed", "trained", "demo", "likeness_word")
# (never where a voice's pitch was measured from: the engine words that with the person's name)
SPEAK_VOICE_KEYS = ("name", "display", "trained", "demo", "likeness_word", "kind", "reader", "reader_label", "pitch", "target_hz",
                    "target_low")
READER_KEYS = ("id", "label", "hz", "grade", "auto")
PLAN_KEYS = ("voice", "mode", "reader", "auto", "reader_label", "reader_hz", "target_hz", "target_low", "pitch",
             "nudge", "speed", "pace", "has_cadence", "engine_name")
NO_VOICE = "That voice isn't on this PC."
NUDGE = 12.0   # semitones either way a guest may move a reading's pitch
ESTIMATE_KEYS = ("estimate", "audio_seconds", "sentences", "mode", "first_s", "first_why")
SPOKEN_KEYS = ("job", "sentences", "estimate", "audio_seconds")   # a speech started (its plan goes by PLAN_KEYS; never how much waits on this PC)
KEY_KEYS = ("tonic", "mode", "name", "confidence")
SORRY = "That didn't work on this PC. Try again in a while."


def _ours(row: dict, keys: tuple, sentences: tuple = ()) -> dict:
    """A row by its keys; a sentence of the engine's among them stays only when it names nothing of the PC's."""
    return {k: row[k] for k in keys if k in row and not (k in sentences and row[k] is not None and _pcs(row[k]))}


def voices() -> list:
    """GET /api/voices (and the library's voices) for a guest: every voice on the PC, by VOICE_KEYS."""
    from . import server
    return _rows(server.voices_json(), VOICE_KEYS)


def voice(name):
    """A voice a guest names, for a read or for work: found by its name as the lists give it, among the voices people
    pick from (core/voices.listed_voices) and nowhere else. One that no list shows (a retrained candidate waiting
    beside its own) answers exactly as one that isn't there. Whatever a guest names a voice for goes through here."""
    from ..core.voices import listed_voices
    if isinstance(name, str) and name:
        for v in listed_voices():
            if v.name == name:
                return v
    raise LookupError(NO_VOICE)


def _number(v, usual: float, lo: float, hi: float) -> float:
    """A number a guest sends, as the engine may read it: finite and within its range, else the usual one."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return usual
    return min(hi, max(lo, f)) if f == f and abs(f) != float("inf") else usual


def _reading(q: dict) -> dict:
    """What a guest asks a reading to be: the voice (theirs to name: voice()), and its numbers held to their ranges."""
    return {"v": voice(q.get("voice")), "speed": _number(q.get("speed"), 1.0, *speak.SPEEDS), "nudge": _number(q.get("nudge"), 0.0, -NUDGE, NUDGE)}


def speak_voices() -> list:
    return [{**_ours(v, SPEAK_VOICE_KEYS), "cadence": {"has": bool((v.get("cadence") or {}).get("has"))}} for v in speak.voices()]


def speak_plan(q: dict) -> dict:
    r = _reading(q)
    return _ours(speak.plan(r["v"].name, q.get("reader", "auto"), r["speed"], r["nudge"],
                            False if q.get("cadence") in ("0", "false") else None, q.get("pace"), r["v"]), PLAN_KEYS)


def _spoken(q: dict, own=None) -> dict:
    """What a guest asks a speech to be, as the owner's route is handed it: a body of our making, never theirs. The
    text held to a guest's length first (nothing is planned for more); the voice theirs to name (voice()); its
    numbers in their ranges; a Reader and a pace only as one of SpeakEasy's own, by name (anything else is the usual
    one); and the three switches as what they are (with the voice's cadence or not, read again, the Reader's plan)."""
    from ..speakeasy import tts
    text = q.get("text") if isinstance(q.get("text"), str) else ""
    guest.check("speech_chars", len(text.strip()), own)
    r = _reading(q)
    reader, pace, cadence = q.get("reader"), q.get("pace"), q.get("cadence")
    return {"text": text, "voice": r["v"].name, "speed": r["speed"], "nudge": r["nudge"],
            "reader": reader if isinstance(reader, str) and reader in tts.READERS else "auto",
            "pace": pace if isinstance(pace, str) and pace in speak.PACES else None,
            "cadence": False if cadence is False or cadence in ("0", "false") else None,
            **({"mode": "reader"} if q.get("mode") == "reader" else {}),
            **({"reseed": True} if q.get("reseed") is True else {})}


def speak_estimate(q: dict, own=None) -> dict:
    """How long a speech would take, asked in the page's address or in a body (a long text)."""
    from ..speakeasy import api as speakeasy_api
    return _ours(speakeasy_api._estimate(_spoken(q, own)), ESTIMATE_KEYS, ("first_why",))


def song_key(mark, song_id) -> dict:
    """The key of a song they hold, read from the song's own file as its description names it."""
    meta = songs.song_to_use(mark, song_id)
    return _ours(pipeline.song_key(config.path("uploads_dir") / meta["file"]), KEY_KEYS)


def _query(h) -> dict:
    from urllib.parse import parse_qs, urlparse
    return {k: v[0] for k, v in parse_qs(urlparse(h.path).query).items()}


def _voices(h, mark):
    return h._json(voices())


def _config(h, mark):
    return h._json(covers_config())


def _history(h, mark):
    return h._json(recent_covers(mark))


def _song(h, mark, song_id, key):
    return h._json(song_key(mark, song_id) if key else songs.song_for(mark, song_id))


def _speak_read(h, mark, what):
    if what == "voices":
        return h._json(speak_voices())
    if what == "readers":
        return h._json(_rows(speak.readers(), READER_KEYS))
    if what == "recent":
        return h._json(recent_speech(mark))
    return h._json(speak_plan(_query(h)) if what == "plan" else speak_estimate(_query(h)))


def _library(h, mark, what):
    return h._json({"summary": library_summary, "covers": library_covers, "speech": library_speech, "songs": library_songs}[what](mark)
                   if what != "voices" else voices())


def _files(h, mark, p):
    return h._file(p, download="download" in _query(h), may=lambda f: may_file(mark, f))


# -- what a guest makes -------------------------------------------------------------------------------------------------
# The owner's own routes do the work, asked on the guest's behalf: handed the song the guest holds (never looked up by
# the owner's rule), asked for the guest's room on the disk before a job is made, and answering into _Kept, so what the
# guest is told is written here. The job is the guest's by the request it was made in (core/jobs.mark), counted
# against the person's cap where every job is made (core/jobs.py).
COVER_ESTIMATE_KEYS = ("separating", "converting", "mixing", "total", "song_seconds", "backing_quiet")
NOT_AUDIO = "That isn't a song UnderCover takes from a guest. Bring an mp3, wav, flac, m4a or ogg file."
EMPTY = "The file was empty."
CUT_SHORT = "The song didn't arrive whole. Bring it again."
BUSY = "This PC is busy with its own files. Try again in a while."


class _Kept:
    """What one of the owner's routes is handed when it is asked on a guest's behalf: the request's body, and a place
    for its answer, which is kept and never sent. It has nothing else of a request's, so a route that reaches for
    more fails and the guest is told SORRY."""

    def __init__(self, h):
        self._h, self.out, self.status = h, None, 200

    def _body(self) -> dict:
        return self._h._body()

    def _json(self, obj, status=200):
        self.out, self.status = obj, status

    def _error(self, message, status=400):
        self.out, self.status = {"error": message}, status


def _asked(h, keys: tuple, route, *a, **kw):
    """Ask one of the owner's routes and answer the guest: its answer by `keys`; its refusal in its own words only
    when they name nothing of the PC's; no answer at all as SORRY."""
    kept = _Kept(h)
    route(kept, *a, **kw)
    out = kept.out if isinstance(kept.out, dict) else None
    if out is None or kept.status >= 400:
        said = (out or {}).get("error")
        return h._error(SORRY if _pcs(said) else said, kept.status if out is not None and 400 <= kept.status < 500 else 500)
    return h._json(_ours(out, keys))


def _to_use(mark):
    """A song's id -> the song a guest's work is made from: one they hold (songs.song_to_use: for acting, never
    sent), of a length a guest's work may have. A length that can't be read is a no."""
    def find(song_id):
        meta = songs.song_to_use(mark, song_id)
        guest.check("song_s", meta.get("duration"))
        return meta
    return find


def _bring(h, mark):
    """POST /api/upload for a guest: a song they bring. A stranger's file on the owner's PC, so in this order: its
    name's ending and its size as the request says it (the body not read yet), their songs and bytes this hour, the
    room their things take; then the body, whose first bytes must be an audio container's (core/guest.audio_kind)
    before it is read, once, by a reader from a fixed list and written again as a FLAC of this PC's making
    (frontman/songs.remade), at most a guest's song long. That FLAC is the song: nothing after this reads the bytes
    a guest sent. They hold it; the answer is the song in a guest's form."""
    import uuid
    from urllib.parse import unquote
    from ..core import storage
    from ..core.files import AUDIO_EXT
    from ..frontman import api as frontman_api
    was, h.close_connection = getattr(h, "close_connection", True), True   # (a refusal leaves the body unread)
    name = songs._plain(unquote(h.headers.get("X-Filename") or "song"))
    n = h._length()
    if Path(name).suffix.lower() not in AUDIO_EXT:
        return h._error(NOT_AUDIO)
    if not n:
        return h._error(EMPTY)
    if n > frontman_api.UCFG["max_upload_mb"] * 1e6:   # (the PC's own rule for a song; a guest's bytes an hour are asked next)
        return h._error(f"That file is over {frontman_api.UCFG['max_upload_mb']} MB.")
    guest.spend(mark, {"uploads": 1, "upload_bytes": n})
    check_room(mark)
    if storage.start_writing():   # (the owner is moving UnderCover's folders: nothing is written meanwhile)
        return h._error(BUSY, 409)
    tmp = config.path("uploads_dir") / f"upload_{uuid.uuid4().hex}.part"
    made = tmp.with_suffix(".flac")
    try:
        try:
            sha = frontman_api._take_body(h, n, tmp)
        except remotelink.Gone:   # (the page stopped sending)
            sha = None
        if sha is None:
            return h._error(CUT_SHORT)
        h.close_connection = was
        with open(tmp, "rb") as f:
            if guest.audio_kind(f) is None:
                return h._error(NOT_AUDIO)
        try:
            seconds = songs.remade(tmp, made, guest.bound("song_s") + 1, _own(mark))
        except ValueError:
            return h._error(NOT_AUDIO)
        tmp.unlink(missing_ok=True)   # (what they sent has been read for the only time)
        guest.check("song_s", seconds)
        try:   # (the song is named by what this PC made of it; their name for it is text, with the kept file's ending)
            meta = songs.register_song(made, name[: len(name) - len(Path(name).suffix)] + ".flac")
        except ValueError:   # (its sentence quotes the file's name back: ours says the same without it)
            return h._error(NOT_AUDIO)
        return h._json(songs.for_guest(meta, mark))
    finally:
        tmp.unlink(missing_ok=True)
        made.unlink(missing_ok=True)
        storage.done_writing()


def _voices_named(body: dict, it: dict | None = None):
    """Every voice a cover names: in its request the lead, a backing voice and a second singer; for a cover made
    again (it), that cover's own. Each is found by voice(), or the request ends there (NO_VOICE): the owner's route
    looks a voice up among all of them, a guest's work only among the ones the lists show."""
    o = it.get("options") if it is not None else body.get("options")
    o = o if isinstance(o, dict) else {}
    lead = (o.get("voice") or it.get("voice")) if it is not None else body.get("voice")
    for name in (lead, o.get("backing_voice"), o.get("duet_voice")):
        if name not in (None, ""):
            voice(name)


def _cover_estimate(h, mark):
    from ..frontman import api as frontman_api
    _voices_named(h._body())
    return _asked(h, COVER_ESTIMATE_KEYS, frontman_api._estimate, h._body(), find=_to_use(mark))


def _cover(h, mark):
    """A cover: the guest's own job, made from a song they hold."""
    from ..frontman import api as frontman_api
    _voices_named(h._body())
    return _asked(h, ("job",), frontman_api._start_cover, h._body(), find=_to_use(mark), before=lambda: check_room(mark))


def _cover_again(h, mark, item_id):
    """A cover of theirs made again: the cover looked up as theirs first, and its song as one they still hold."""
    from ..frontman import api as frontman_api
    it = pipeline.cover_for(mark, item_id)
    _voices_named({}, it)
    return _asked(h, ("job",), frontman_api._cover_again, item_id, h._body(), it=it, find=_to_use(mark), before=lambda: check_room(mark))


def _speak_estimate(h, mark):
    return h._json(speak_estimate(h._body()))


def _speak_warm(h, mark):
    """POST /api/speak/warm for a guest: nothing. The owner's page warms the speech engine when SpeakEasy is opened;
    a guest opening it loads nothing on this PC. Their first speech starts the engine, and its estimate says so."""
    h._body()   # (read what the page sent, or it's taken for the start of its next request on the same connection)
    return h._json({"queued": False})


def _speak(h, mark):
    """A speech: the guest's own job. The owner's route is handed a body made here (_spoken) and asked for their room
    right before the job is made; what it answers is given by its keys, its plan by a plan's."""
    from ..speakeasy import api as speakeasy_api
    kept = _Kept(h)
    speakeasy_api._start(kept, _spoken(h._body()), before=lambda: check_room(mark))
    out = kept.out if isinstance(kept.out, dict) and kept.status == 200 else None
    if out is None or not isinstance(out.get("plan"), dict):
        return h._error(SORRY, 500)
    return h._json({**_ours(out, SPOKEN_KEYS), "plan": _ours(out["plan"], PLAN_KEYS)})


# -- a name and a keep for their own things -----------------------------------------------------------------------------
# A guest's rename changes the name a cover or a speech is listed under and nothing else: no file moves, and no file's
# name on this PC is ever chosen by a guest (so no answer can say whether a file of some name is here). Keep and
# unkeep set the flag the trays read. Each looks the thing up as theirs first (cover_for, speech_for: the owner's,
# another guest's and one that never was answer alike), and answers with their own row of it.
NAME_CHARS = 120
NO_NAME = "Type a name."


def _name(body: dict) -> str:
    """The name a guest gives: one line of text, without what a file's name can't hold, of a bounded length."""
    name = body.get("name")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', "_", name).strip().strip(".")[:NAME_CHARS].strip() if isinstance(name, str) else ""
    if not name:
        raise speak.SpeakError(NO_NAME)
    return name


def _named_kept(h, mark, kind, item_id, what):
    body = h._body()   # (read what the page sent, or it's taken for the start of its next request on the same connection)
    if kind == "covers":
        pipeline.cover_for(mark, item_id)
        if what == "rename":
            history.update(item_id, title=_name(body), title_set=True)
        else:
            history.set_kept(item_id, what == "keep")
        row = next((c for c in library_covers(mark) if c["id"] == item_id), None)
        if row is None:   # (gone in the meantime: as one that isn't there)
            raise LookupError("That cover isn't there any more.")
        return h._json(row)
    speak.speech_for(mark, item_id)
    row = speak.set_title(item_id, _name(body)) if what == "rename" else speak.set_kept(item_id, what == "keep")
    return h._json(_rows([row], SPEECH_KEYS)[0])


def _speech_named_kept(h, mark, item_id, what):
    return _named_kept(h, mark, "speech", item_id, what)


# -- what a guest asks of YouTube ---------------------------------------------------------------------------------------
# A search and a song from a link go out from the owner's address, so: each is counted by the hour before anything
# goes out, one of each at a time for a person, and a guest never names an address. A song is asked for by a YouTube
# video's id (a search result's, or read out of a YouTube link here); what the video is called and how long it runs is
# asked of YouTube, never taken from the request; and the owner's Doctor has a line for each, with who and which video.
SEARCH_KEYS = ("id", "title", "raw_title", "channel", "duration", "note", "album", "kind", "artist", "song", "year")
SEARCH_CHARS = 200
STYLE_CHARS = 40
NO_SEARCH = "Type a song name (and the artist, if you know it)."
NOT_A_VIDEO = "That isn't a YouTube video. Search for the song, or paste its YouTube link."
ONE_AT_A_TIME = "One at a time. Wait for the first to finish."
BLOCKED = "YouTube isn't answering this PC for now. Try again later, or bring the song as a file."
_TUBES = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com")
_ALONE: dict = {}   # (what, a person's mark) -> its lock
_ALONE_LOCK = threading.Lock()


def _alone(what: str, mark):
    with _ALONE_LOCK:
        return _ALONE.setdefault((what, mark), threading.Lock())


def _video_id(body: dict):
    """The video a guest names: its id, or a YouTube link from which only the id is read. Anything else is None: no
    address a guest gives is ever fetched."""
    from urllib.parse import parse_qs, urlparse
    vid = body.get("id")
    if vid in (None, "") and isinstance(body.get("url"), str):
        try:
            u = urlparse(body["url"].strip()[:500])
            host = (u.hostname or "").lower()
        except ValueError:
            return None
        if u.scheme not in ("http", "https") or u.username is not None or u.password is not None:
            return None
        bits = [b for b in u.path.split("/") if b]
        if host == "youtu.be" and len(bits) == 1:
            vid = bits[0]
        elif host in _TUBES and u.path == "/watch":
            vid = (parse_qs(u.query).get("v") or [""])[0]
        elif host in _TUBES and len(bits) == 2 and bits[0] in ("shorts", "embed", "live"):
            vid = bits[1]
    return vid if isinstance(vid, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None


# -- a cover in one go -------------------------------------------------------------------------------------------------
# The owner's one-shot may find, install or train a voice, and decides that while it runs, so it is never a guest's
# (POST /api/auto). A guest's page does the steps with the routes a guest has: search, fetch, a cover with its pitch fit
# to the voice. The one thing it needs from here is what the sentence says and which voices on this PC it names.
PLAN_TEXT_CHARS = 200
PLAN_TEXT_LONG = f"That's too long to read as a song and a voice: keep it under {PLAN_TEXT_CHARS} characters."
PLAN_VOICES = 5
ONESHOT_KEYS = ("guest", "song", "artist", "style", "search", "by_only", "person", "voices", "second", "second_voices", "missing")


def _here(name) -> list:
    """The voices on this PC a name means, for a guest: found among those the lists show, by what the lists show of
    them (name, display name), and in the order of their names: the owner's thumbs, trainings and marks play no part."""
    from ..core.voices import display_name, listed_voices, slug
    from ..doubleagent import service
    key = slug(name) if isinstance(name, str) else ""
    if not key:
        return []
    mine = [v for v in listed_voices() if service.names_person(v.name, key) or slug(display_name(v)) == key]
    return sorted(mine, key=lambda v: (key not in (v.name, slug(display_name(v))), v.name))


def _oneshot_plan(h, mark):
    """GET /api/auto/plan?text= for a guest, asked as they type: the song and the voices a sentence names, and which of
    its singers this PC has no voice of. It reads the sentence and the list of voices and nothing else: nothing goes
    out, nothing is remembered, and neither the owner's library nor their earlier answers are looked at."""
    from ..core.voices import display_name
    from ..frontman import oneshot
    text = _query(h).get("text") or ""
    if len(text) > PLAN_TEXT_CHARS:   # (before anything reads it)
        return h._error(PLAN_TEXT_LONG)
    req = oneshot.parse_request(songs._plain(text))
    who, second = req["person"], None
    duet = oneshot.split_duet(who, req["by_only"], here=_here)
    if duet:
        who, second = duet["person"], duet["with"]
    row = lambda v: {"name": v.name, "display": display_name(v)}
    first = _here(who)
    # (a voice that answers to the first singer isn't the second's: oneshot.split_duet)
    other = [v for v in _here(second) if v.name not in {x.name for x in first}] if second else []
    out = {"guest": True, "song": req["song"], "artist": req["artist"], "style": req["style"], "by_only": bool(req["by_only"]),
           "search": f"{req['song']} {req['artist']}" if req["artist"] else req["song"], "person": who, "voices": [row(v) for v in first[:PLAN_VOICES]],
           "second": second, "second_voices": [row(v) for v in other[:PLAN_VOICES]],
           "missing": [n for n, found in ((who, first), (second, other)) if n and not found]}
    return h._json(_ours(out, ONESHOT_KEYS))


def _asked_youtube(h, what: str, mark, ask):
    """One search or one fetch at a time for a person; YouTube's refusal of this PC said in a sentence of ours."""
    from ..core.youtube import YouTubeBlocked
    lock = _alone(what, mark)
    if not lock.acquire(blocking=False):
        return h._error(ONE_AT_A_TIME, 429)
    try:
        return ask()
    except YouTubeBlocked:
        return h._error(BLOCKED, 503)
    finally:
        lock.release()


def _search(h, mark):
    """GET /api/songs/search?q=&style= for a guest: the words as one plain line of a bounded length, counted, then the
    owner's search with its ranking (a style, "acoustic", ranks that version first and what has no singing last); each
    result by SEARCH_KEYS (what YouTube says of a video: nothing of this PC's library)."""
    from ..frontman import oneshot
    q = songs._plain(_query(h).get("q"))[:SEARCH_CHARS].strip()
    if not q:
        return h._error(NO_SEARCH)

    style = oneshot._clean_style(songs._plain(_query(h).get("style"))[:STYLE_CHARS])
    how = {"style": style, "words": oneshot.style_words(style)} if style else {}

    def ask():
        guest.spend(mark, {"searches": 1})
        return h._json([_ours(r.to_json(), SEARCH_KEYS) for r in songs.search(q, **how)])
    return _asked_youtube(h, "search", mark, ask)


def _own(mark) -> str:
    """The one tag in a song kept for a guest, brought or fetched (songs.remade): the same for all that is theirs and
    unlike anyone else's, so the kept file, and with it the song (named by its content), is theirs alone. Whatever
    they send or ask for, they never land on a song of the owner's or of another guest's, and nothing is written on
    one. A hash, not their mark itself: the file is theirs to take away."""
    return hashlib.sha256(f"kept for {mark}".encode("ascii")).hexdigest()[:16]


def _fetch(h, mark):
    """POST /api/songs/youtube for a guest: a YouTube video by its id, fetched as a song they hold. Counted and their
    room asked before anything goes out; the video's name and length asked of YouTube and held to a guest's song;
    the download and its decode bounded by the same length. What anyone else has fetched plays no part: which videos
    are here is never asked for a guest, a guest's fetch is remembered for nobody, and the song kept is their own
    writing of it, so it is theirs alone and its answer is the same whoever else has the video. Only a video they
    fetched themselves and still hold alone is given again without a fetch."""
    from ..core import doctor, remote, storage
    from ..core.voices import ModelError
    vid = _video_id(h._body())
    if vid is None:
        return h._error(NOT_A_VIDEO)

    def ask():
        mine = next((m for m in songs.held(mark) if m.get("youtube_id") == vid and songs.holders(m) == {mark}), None)
        if mine is not None:   # (their own, fetched before: nothing goes out again, and nothing is counted)
            return h._json(songs.for_guest(mine, mark))
        guest.spend(mark, {"fetches": 1})
        check_room(mark)
        who = h.afar if isinstance(getattr(h, "afar", None), dict) else {}
        doctor.log(f"From afar: {remote.clean_name(who.get('label'), 'a guest')} (a guest) asked for a song from YouTube: video {vid}.")
        r = songs.video(vid)
        guest.check("song_s", r.duration or None)   # (no length: a video that is live, or one YouTube won't measure)
        if storage.start_writing():   # (the owner is moving UnderCover's folders: nothing is written meanwhile)
            return h._error(BUSY, 409)
        def kept(f, name, sha, extra):   # what was fetched is read once more as a song a guest brings is, and only that is kept
            made = Path(f).with_name("kept.flac")
            try:
                songs.remade(Path(f), made, guest.bound("song_s") + 1, _own(mark))
                return songs.register_song(made, name, None, extra)
            except ValueError:
                raise ModelError("Downloaded the song but couldn't read it as audio.") from None
            finally:
                made.unlink(missing_ok=True)
        try:
            meta = songs.download(r, kept, upto=guest.bound("song_s"), known=False)
        finally:
            storage.done_writing()
        return h._json(songs.for_guest(meta, mark))
    return _asked_youtube(h, "fetch", mark, ask)


def _prepare(h, mark, song_id):
    """A song of theirs separated ahead of its first cover, while the PC has nothing else to do."""
    from ..frontman import api as frontman_api
    return _asked(h, ("started", "job"), frontman_api._presep, song_id, h._body(), find=_to_use(mark), before=lambda: check_room(mark))


def _themes(h, mark, p, theme_id=None):
    """A guest's themes are the ones that come with UnderCover: the list without the owner's own, and a theme's css,
    preview and fonts for a shipped id only (the owner's answer as no such theme). Nothing here tidies the owner's
    themes folder."""
    from ..core import themes
    from . import themes_api
    if theme_id is None:
        return h._json({"themes": themes.listing(shipped_only=True)})
    if themes.find(theme_id)[1] is not True:
        raise LookupError("No such theme.")
    return themes_api.handle(h, "GET", p)   # (the path this table matched, and no other reading of the request's)


_ID = r"[A-Za-z0-9_-]+"
ANSWERS = [
    ("GET", r"/|/index\.html", _page),
    ("GET", r"/static/(.+)", _static),
    ("GET", r"/api/status", _status),
    ("GET", r"/api/jobs", _jobs),
    ("GET", rf"/api/jobs/(\w+)/events", _events),
    ("POST", rf"/api/jobs/(\w+)/cancel", _cancel),
    ("POST", rf"/api/jobs/(\w+)/retry", _retry),
    ("GET", r"/api/voices", _voices),
    ("GET", r"/api/config", _config),
    ("GET", r"/api/history", _history),
    ("GET", r"/api/songs/([0-9a-f]{16})(/key)?", _song),   # (a song's id as it is written; "search" is another route's)
    ("GET", r"/api/speak/(voices|readers|recent|plan|estimate)", _speak_read),
    ("GET", r"/api/library/(summary|covers|speech|songs|voices)", _library),
    ("GET", r"/api/library/covers/zip", _covers_zip),
    ("GET", r"(/files/.+)", _files),
    ("POST", r"/api/upload", _bring),
    ("POST", r"/api/estimate", _cover_estimate),
    ("POST", r"/api/covers", _cover),
    ("POST", r"/api/history/([0-9a-f]{10})/again", _cover_again),
    ("POST", r"/api/songs/([0-9a-f]{16})/presep", _prepare),
    ("POST", r"/api/speak/estimate", _speak_estimate),
    ("POST", r"/api/speak/warm", _speak_warm),
    ("POST", r"/api/speak", _speak),
    ("POST", r"/api/speak/([0-9a-f]{10})/(rename|keep|unkeep)", _speech_named_kept),
    ("POST", r"/api/library/(covers|speech)/([0-9a-f]{10})/(rename|keep|unkeep)", _named_kept),
    ("GET", r"/api/auto/plan", _oneshot_plan),
    ("GET", r"/api/songs/search", _search),
    ("POST", r"/api/songs/youtube", _fetch),
    ("GET", r"(/api/themes)", _themes),
    ("GET", rf"(/api/themes/({_ID})/(?:theme\.css|preview\.png|fonts/[^/]+))", _themes),
]
_ANSWERS = [(m, re.compile(rx), fn) for m, rx, fn in ANSWERS]


def answer(h, method: str, p: str):
    """A guest's request, past the gate: answered by its line in ANSWERS, or not at all. A thing that isn't theirs
    answers as one that never was (LookupError: the caller's 404)."""
    mark = h.guest
    if not jobs.is_mark(mark):   # (the gate's own rule, asked again where it is used)
        return h._error(NOT_A_GUESTS, 403)
    from ..core import doctor
    from ..core.voices import ModelError
    from . import server
    for m, rx, fn in _ANSWERS:
        hit = rx.fullmatch(p) if m == method else None
        if hit:
            try:
                return fn(h, mark, *hit.groups())
            except guest.OverBound as e:   # (one of a guest's bounds: our own sentence, core/guest.OVER)
                return h._error(str(e), 429)
            except jobs.TooManyJobs as e:   # (the person's cap on jobs: its sentence is about their own work)
                return h._error(str(e), 429)
            except server.ClientError as e:   # the request itself can't be taken as sent (its size, its length)
                h.close_connection = True
                return h._error(str(e), e.status)
            except LookupError as e:   # not theirs, or not there: a sentence of ours, never a key or a path a fault names
                if type(e) is LookupError:
                    return h._error("Not found" if _pcs(str(e)) else str(e), 404)
                # (a missing key or index is a LookupError too, and a fault: the owner hears of it as of any other)
                doctor.log(f"A guest's request failed on this PC ({method} {rx.pattern}): {type(e).__name__}")
                return h._error(SORRY, 500)
            except (ModelError, speak.SpeakError) as e:   # the engine's own refusal, written for the owner: said only when
                return h._error(SORRY if _pcs(str(e)) else str(e))   # it names nothing of the PC's
            except remotelink.Gone:   # the page went away or stopped: no fault of the PC's, and no line for the owner
                return h._error(SORRY, 500)   # (said if it still listens; if not, this raises the same again, as it would have)
            except Exception as e:   # noqa: BLE001 - a fault is never worded for a guest by the owner's rules (which name
                # files and folders): one sentence for them, and a line for the owner that carries nothing they typed
                doctor.log(f"A guest's request failed on this PC ({method} {rx.pattern}): {type(e).__name__}")
                return h._error(SORRY, 500)
    return h._error(NOT_YET, 404)
