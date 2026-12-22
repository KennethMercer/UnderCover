"""What a guest is given (sharing). Their files: the index core/guest.py describes, made from the three stores a
guest's things live in. Their views: each built for a guest from a list of the keys it has, never the owner's answer
with keys taken out, so a key added for the owner tomorrow is not a guest's by default. Their routes: answer(), the
one table a guest's request is answered from (the gate sends it here and nowhere else), so a route is a guest's only
once it has a line there."""
import os
import re
import time

from pathlib import Path

from ..core import config, guest, jobs, trash, worklist
from ..frontman import history, pipeline, songs
from ..frontman.api import _ui_defaults
from ..safehouse import library
from ..speakeasy import speak


def files(mark) -> frozenset:
    """The files of the guest with this mark, as they are now: their covers' audio, their speech, the songs they hold."""
    return guest.index([*history.files_for(mark), *speak.files_for(mark), *songs.files_for(mark)])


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
STATUS_KEYS = ("build", "client", "guest", "device", "afar", "models", "paused", "ahead", "job")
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
    from . import server
    return h._static(server.WEB / "index.html")


def _static(h, mark, rest):
    from . import server
    return h._static(server.WEB / rest)   # (h._static serves a file inside the page's folder and nothing else)


def _status(h, mark):
    from . import server
    return h._json(status(mark, h.afar, server.BUILD))


def _jobs(h, mark):
    return h._json(job_list(mark))


def _events(h, mark, job_id):
    j = job(mark, job_id)
    return h._sse(j.id, job=j, through=event)


def _cancel(h, mark, job_id):
    job(mark, job_id).cancel = True
    return h._json({"ok": True})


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
    for m, rx, fn in _ANSWERS:
        hit = rx.fullmatch(p) if m == method else None
        if hit:
            return fn(h, mark, *hit.groups())
    return h._error(NOT_YET, 404)
