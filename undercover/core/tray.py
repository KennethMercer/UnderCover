"""Keep or roll off (phase 6): the recent tray.

Every module (covers, speech) has a *recent tray*: its latest TRAY_SIZE finished tracks, kept or not, newest first.
"Send to SafeHouse" keeps a track (`kept: true`, `kept_at`); a kept track lives on in SafeHouse's library. The tray is a
time window, not a shelf: when a track finishes successfully and the tray would hold TRAY_SIZE + 1, the one that just
fell out of the window leaves:
    kept   -> nothing happens (it stays in SafeHouse);
    unkept -> its files and its history line are deleted (through core/storage.remove_files, logged in logs/server.log).

Safety, by construction (each is proved in tests/smoke.py's "keep or roll off" check):
- `leaver()` returns at most ONE item per call: the TRAY_SIZE + 1'th newest. Anything older than that left the window at
  an earlier finish (or before this feature existed) and is never touched by a later roll-off, so a long history of
  unkept tracks from before the feature can't be swept away, and a failed delete can't cause a bigger one later.
- it never returns a kept item, and callers delete nothing but that item's own files (inside their module's folders).
- the roll-off only runs after a track was recorded successfully; failed, cancelled and paused work never reaches it.
- the delete goes through core/storage.remove_files: allow-listed folders, and in test mode the real folders refused.

A tray per person (sharing): a thing made for a guest carries the guest's mark (`by`, core/jobs.mark), and a person's
tray is the things with that person's mark: the owner's and the PC's own have none. So a guest's sixteenth pushes out
that guest's oldest and nobody else's, and what a guest's work makes room for goes to the trash, never for good.
- a mark is read one way, here (`whose`): no mark is the owner's, sixteen hex is that person's, anything else is
  NOBODY's. A thing that is nobody's is in no tray and never leaves one: a damaged mark is never read as no mark.
- a mark is written once, with the thing. Nothing rewrites it: whose a removed guest's things are is a view.
- `refusal()` is asked before anything moves, under the list's lock: the new thing's mark must be the one the work
  is being done for, and the owner's or a current person's. Its log line carries ids, never titles.
"""
import os
import sys
import time

from . import jobs
from .config import path

TRAY_SIZE = 15
NOBODY = type("Nobody", (), {"__repr__": lambda self: "NOBODY"})()   # whose a thing with a mark that can't be read is


def whose(item) -> object:
    """Whose tray a thing is in: None (the owner's: it has no mark), a guest's mark, or NOBODY."""
    if not isinstance(item, dict):
        return NOBODY
    if "by" not in item:
        return None
    return item["by"] if jobs.is_mark(item["by"]) else NOBODY


def of(items_oldest_first: list, mark) -> list:
    """One person's things, order kept: those whose mark reads as exactly this one (None: the owner's)."""
    if mark is not None and not jobs.is_mark(mark):
        return []
    return [i for i in items_oldest_first if whose(i) == mark]


def in_trays(items_oldest_first: list) -> list:
    """The things that are in a tray, order kept: each person's latest TRAY_SIZE. Nobody's things are in none."""
    seen, keep = {}, set()
    for n in range(len(items_oldest_first) - 1, -1, -1):
        w = whose(items_oldest_first[n])
        if w is NOBODY:
            continue
        seen[w] = seen.get(w, 0) + 1
        if seen[w] <= TRAY_SIZE:
            keep.add(n)
    return [i for n, i in enumerate(items_oldest_first) if n in keep]


def refusal(new, doer, people) -> str | None:
    """Why nothing may roll off after the thing `new` was recorded, or None. doer: the mark the work on this thread
    is being done for (core/jobs.mark()); people(): the marks of the guests who may come in now, asked only for a
    guest's thing (the owner's own tray never waits on, or fails with, the record of who may come in)."""
    if not isinstance(new, dict):
        return "the new one isn't in the list"
    mine = whose(new)
    if mine is NOBODY:
        return "the new one's mark can't be read"
    if doer is not None and not jobs.is_mark(doer) or mine != doer:
        return "the new one's mark isn't the one this work is done for"
    if mine is not None and mine not in people():
        return "the new one's mark is no longer a person's"
    return None


def in_tray(items_oldest_first: list) -> list:
    """The items that are in the tray: the latest TRAY_SIZE, oldest first."""
    return items_oldest_first[-TRAY_SIZE:]


def leaver(items_oldest_first: list):
    """The one item that just fell out of the tray (None if the tray isn't over full). Never a kept item: a kept one
    that falls out simply stays in SafeHouse, so it isn't returned for deletion."""
    n = len(items_oldest_first)
    if n <= TRAY_SIZE:
        return None
    item = items_oldest_first[n - TRAY_SIZE - 1]
    return None if item.get("kept") else item


def log(message: str):
    """One line in logs/server.log. The windowless server's stdout *is* that file (an inherited handle with its own file
    position: a second writer would be overwritten), so there it prints; anywhere else the line is appended to the file."""
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    try:
        f = path("logs_dir") / "server.log"
        try:
            same = os.path.samestat(os.fstat(sys.stdout.fileno()), os.stat(f))
        except (OSError, ValueError, AttributeError):
            same = False
        if same:
            print(line, flush=True)
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8") as out:
            out.write(line + "\n")
    except OSError:
        pass
