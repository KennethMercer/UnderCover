"""What a guest is given (sharing; nothing asks yet: the gate does, in its own part). Their files: the index
core/guest.py describes, made from the three stores a guest's things live in. Their views: each built for a guest from
a list of the keys it has, never the owner's answer with keys taken out, so a key added for the owner tomorrow is not a
guest's by default."""
import time

from pathlib import Path

from ..core import config, guest, jobs, worklist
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


# -- a guest's views ---------------------------------------------------------------------------------------------------
STATUS_KEYS = ("build", "client", "guest", "device", "afar", "models", "paused", "ahead", "job")
# a job of theirs, from its snapshot: what it is and how far along. Never its log (the PC's paths and names), the
# engine's settings, the graphics card's numbers, a training project or what a job works on
JOB_KEYS = ("id", "kind", "state", "title", "created", "ended", "pausing", "stage", "retry", "message", "events", "next",
            "progress", "eta", "total_left", "stage_left", "index", "of", "elapsed", "step", "step_n", "steps",
            "waits_for", "plan_steps", "sid", "step_frac", "step_left", "n", "n_of", "unit", "doing")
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


def _job(j) -> dict:
    try:
        snap = j.snapshot(log=False)
    except Exception:   # noqa: BLE001 - one odd job mustn't hide the others
        snap = {"id": j.id, "kind": j.kind, "state": j.state, "title": j.title}
    return {k: snap[k] for k in JOB_KEYS if k in snap}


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
              "index", "of", "elapsed", "step", "step_n", "steps", "waits_for", "next", "plan_steps", "sid", "step_frac",
              "step_left", "n", "n_of", "unit", "doing")


def event(ev: dict) -> dict:
    """One event of a guest's own job, as it is sent to them."""
    return {k: ev[k] for k in EVENT_KEYS if k in ev}


def covers_config() -> dict:
    """GET /api/config for a guest: the covers page's starting values as UnderCover ships them, never the owner's own
    settings."""
    return _ui_defaults(config.defaults())


def library_covers(mark) -> list:
    """The Library's covers for a guest: their own, each with its song's details only if it is a song they hold."""
    mine = {m["id"]: m for m in (songs.for_guest(m, mark) for m in songs.held(mark))}
    return [library.cover_row(h, mine) for h in guest.visible(pipeline.history(), mark)]


def library_speech(mark) -> list:
    return speak.list_speech_for(mark)


def library_songs(mark) -> list:
    """The Library's songs for a guest: the songs they hold, under their own name for each, counted and named by
    their own covers. No stems (the PC's working files), no other holder, no other name."""
    by_song: dict = {}
    for h in guest.visible(pipeline.history(), mark):
        by_song.setdefault(Path(h["song"]).stem, []).append(h)
    out = [library.song_row(m["id"], songs.for_guest(m, mark), by_song.get(m["id"], []), []) for m in songs.held(mark)]
    out.sort(key=lambda x: -x["last_used"])
    return out


def library_summary(mark) -> dict:
    """The Library's header for a guest: how many things of theirs there are. Nothing of the PC's drives, folders or
    totals (the owner's summary is those)."""
    cv, sp = library_covers(mark), library_speech(mark)
    counts = {"covers": len(cv), "speech": len(sp), "songs": len(songs.held(mark))}
    return {"guest": True, "counts": counts,
            "tabs": {"kept": {**counts, "covers": sum(1 for x in cv if x["kept"]), "speech": sum(1 for x in sp if x["kept"])},
                     "recent": {"covers": sum(1 for x in cv if x["recent"]), "speech": sum(1 for x in sp if x["recent"])}}}
