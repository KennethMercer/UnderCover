"""What a guest may reach (sharing; nothing asks yet: the gate does, in its own part).

One rule: a guest reaches a thing only if its mark is theirs. Anything else is answered as a thing that isn't there,
the owner's and another guest's alike. A mark is read one way (core/tray.whose), so a thing whose mark can't be read
is nobody's here too, and a guest with no mark reaches nothing.

- `may(thing, mark)`: a cover's line, a speech's description or a job.
- `visible(things, mark)`: a list, narrowed.
- `holds(song, mark)`: a song is held, not made (frontman/songs.py): the guest is among its holders.
- `said(marks, known)`: whose a thing is, in the owner's own lists: each guest by the name the owner gave them.
- files: a guest never names a path. `/files/` resolves the path it would open, as it always has, and then asks
  whether that very path is in the index of this guest's files (`index`, `names`): the paths their own things name
  in the stores, each inside UnderCover's own folders and outside every trash, both by their real paths
  (core/trash.real_place), so a folder set under a junction, a link or a short name is where it really is. A short
  name, a trailing dot, another stream of the file or a link fails by not being in the index, not by a rule on names. The
  index is made when it is asked for, from the stores as they are then, so a path a guest's thing had and someone
  else's thing has now is no longer theirs.
- what a guest may cost the owner: one table (`BOUNDS`), read only through `bound()`, so a number moves in one
  place and, later, per person. `spend` counts what isn't a job (a song brought, a song fetched, a search) by the
  hour; `check` refuses a song or a speech that is too long and new work once the guest's things have filled
  their room on the disk (app/guest_api.disk adds it up). A refusal is an `OverBound` with a plain sentence.
  Nothing here deletes anything.
"""
import os
import threading
import time
from pathlib import Path

from . import jobs, trash, tray


def may(thing, mark) -> bool:
    """Whether the guest with this mark may reach this thing: its own mark is that one, to the letter."""
    if not jobs.is_mark(mark):
        return False
    if isinstance(thing, jobs.Job):
        return thing.by == mark
    return tray.whose(thing) == mark


def visible(things, mark) -> list:
    """The things in a list that this guest may reach, order kept."""
    return [t for t in things if may(t, mark)]


def holds(song, mark) -> bool:
    """Whether this guest is among a song's holders, as its description lists them."""
    got = song.get("holders") if isinstance(song, dict) else None
    return jobs.is_mark(mark) and isinstance(got, list) and any(h == mark for h in got if isinstance(h, str))


UNKNOWN = "unknown"   # the id a thing's mark has in the owner's lists when it can't be read


def said(marks, known: dict) -> dict:
    """Whose a thing is, for the owner's lists and nobody else's (a guest's answers are made from lists of keys this is
    not in): {who: [{id, label, here}], mine}. marks: the guests' marks, None for the owner, tray.NOBODY for a mark
    that can't be read. known: core/remote.guests(), read once for a list. label None: a guest removed before names
    were kept, or a mark that can't be read."""
    who = []
    for m in marks:
        if m is None:
            continue
        hit = known.get(m) if jobs.is_mark(m) else None
        who.append({"id": m if jobs.is_mark(m) else UNKNOWN, "label": hit["label"] if hit else None, "here": bool(hit and hit["here"])})
    return {"who": sorted(who, key=lambda w: (not w["here"], (w["label"] or "~").lower(), w["id"])), "mine": None in marks}


def file_key(p, folders=None) -> str | None:
    """A file as the index names it: its real path, in the case the OS compares in. None unless it lies inside
    UnderCover's own folders and outside every trash, each compared by its real path too. folders:
    core/trash.real_folders(), read once for a whole index."""
    try:
        real = Path(p).resolve()
    except (OSError, ValueError, RuntimeError, TypeError):
        return None
    return os.path.normcase(str(real)) if trash.real_place(real, folders) is not None else None


def index(paths) -> frozenset:
    """The index of a guest's files, from the paths their things name in the stores."""
    paths = [p for p in paths if p]
    folders = trash.real_folders() if paths else None
    return frozenset(k for k in (file_key(p, folders) for p in paths) if k) if folders else frozenset()


def names(idx, resolved) -> bool:
    """Whether the index names this file. resolved: the real path the caller would open, already resolved."""
    return isinstance(idx, frozenset) and os.path.normcase(str(resolved)) in idx


# -- what a guest may cost the owner -----------------------------------------------------------------------------------
BOUNDS = {
    "disk": 5 * 1024 ** 3,            # bytes: everything of theirs on the disk, the trash included
    "uploads": 20,                    # songs brought in an hour
    "upload_bytes": 1024 ** 3,        # and their bytes in an hour
    "fetches": 10,                    # songs fetched from a link in an hour (they go out from the owner's address)
    "searches": 60,                   # searches in an hour
    "song_s": 12 * 60,                # a song's length, seconds (a running job is never interrupted)
    "speech_chars": 5000,             # one speech's text
}
HOURLY = ("uploads", "upload_bytes", "fetches", "searches")
HOUR = 3600
TOGETHER = {        # all guests together, in an hour: what goes out to YouTube from the owner's address. YouTube's
    "fetches": 20,  # own limit is on that address, whoever asked, and nothing on this PC gives its standing back
    "searches": 120,
}
OVER_TOGETHER = "This PC's guests have asked as much of YouTube as they may for now. Try again in a while."
OVER = {
    "disk": "Your things on this PC have reached the room a guest has here ({n}). Ask the PC's owner to make room.",
    "uploads": "A guest can bring {n} songs an hour to this PC. Try again in a while.",
    "upload_bytes": "A guest can bring {n} of songs an hour to this PC. Try again in a while.",
    "fetches": "A guest can fetch {n} songs an hour from links on this PC. Try again in a while.",
    "searches": "A guest can search {n} times an hour on this PC. Try again in a while.",
    "song_s": "A guest's song can be up to {n} long on this PC.",
    "speech_chars": "A guest's speech can be up to {n} characters on this PC.",
}
_SPENT: dict = {}   # (mark, what) -> [(when, how much)] within the hour. In memory: a restart starts the hour again
_SPENT_LOCK = threading.Lock()


class OverBound(Exception):
    """A guest asked for more than a guest may have here: its message says so plainly (the gate answers 429).
    what: the bound's name."""

    def __init__(self, message: str, what: str | None = None):
        super().__init__(message)
        self.what = what


def _whole(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def bound(name: str, own=None) -> int:
    """A bound's number. own: the person's own numbers, when the owner has set some ({name: number}); one that
    isn't a whole number of zero or more is not believed, and the table's stands."""
    v = own.get(name) if isinstance(own, dict) else None
    return v if _whole(v) else BOUNDS[name]


def _words(name: str, n: int) -> str:
    if name in ("disk", "upload_bytes"):
        return f"{n / 1024 ** 3:g} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.0f} MB"
    if name == "song_s":
        return f"{n / 60:g} minutes" if n >= 120 else f"{n} seconds"
    return f"{n:,}"


def _over(name: str, own=None) -> OverBound:
    return OverBound(OVER[name].format(n=_words(name, bound(name, own))), name)


# -- a file a guest sends -------------------------------------------------------------------------------------------------
# A guest's file is a stranger's, read by the PC's decoders: before any of them opens it, its first bytes must be those
# of one of the audio containers a song comes in. Anything else (a playlist, a script, an archive, a voice file) is
# never handed to a decoder, whatever its name says. A tag in front of the audio (an mp3's ID3) is stepped over and
# what follows it is held to the same rule: a decoder steps over it too, and reads what follows as it finds it.
# This is the first, cheap no. It is not the rule a decoder goes by (that one weighs everything a file's start
# holds): the one read of a guest's file names the readers it may use (frontman/songs.remade).
def _kind(h: bytes) -> str | None:
    if len(h) > 1 and h[0] == 0xFF and h[1] & 0xE0 == 0xE0:   # an MPEG audio frame: its layer says which
        layer = h[1] & 0x06
        if layer in (0x02, 0x04) or (layer == 0 and h[1] & 0xF0 == 0xF0):   # mp3, mp2, or aac as a bare stream. Not layer
            return "mpeg"                                                   # one: FF FE is also how a UTF-16 text starts
        return None
    if h[:4] == b"RIFF" and h[8:12] == b"WAVE":
        return "wav"
    if h[:4] == b"fLaC":
        return "flac"
    if h[:4] == b"OggS":
        return "ogg"
    if h[4:8] == b"ftyp" and 8 <= int.from_bytes(h[:4], "big") <= 4096:   # (its first box, with a box's length in front)
        return "mp4"
    if h[:4] == b"FORM" and h[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if h[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if h[:8] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11":
        return "wma"
    return None


def audio_kind(f) -> str | None:
    """The audio container a file says it is by its first bytes, or None. f: the file, open for reading bytes."""
    f.seek(0)
    h = f.read(16)
    if h[:3] == b"ID3" and len(h) >= 10:
        if any(b & 0x80 for b in h[6:10]):   # (a tag's length is four bytes of seven bits each)
            return None
        size = (h[6] << 21) | (h[7] << 14) | (h[8] << 7) | h[9]
        f.seek(10 + size + (10 if h[5] & 0x10 else 0))
        h = f.read(4096).lstrip(b"\x00")[:16]   # (some encoders leave a little padding after the tag)
    return _kind(h)


def check(name: str, amount, own=None):
    """Refuse (OverBound) what is past a bound that is a size and not a count by the hour: a song's seconds, a
    speech's characters (at most the bound), or the bytes of everything of theirs on the disk (new work is
    refused once they have reached it). An amount that isn't a number is refused too: what can't be measured
    isn't let in."""
    if name not in BOUNDS or name in HOURLY:
        raise ValueError(name)
    lim = bound(name, own)
    if not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount != amount or amount < 0:
        raise OverBound("That can't be measured, so it can't be used here.", name)
    if amount >= lim if name == "disk" else amount > lim:
        raise _over(name, own)


def spend(mark, costs: dict, own=None, now: float | None = None):
    """Count what a guest uses that isn't a job, by the hour: costs is {name: how much} with names from HOURLY (a
    song brought is {"uploads": 1, "upload_bytes": its size}). All of it is counted, or none and OverBound says
    which bound: checked and counted under one lock, so two asks at once can't both take the last one. What is
    counted stays counted, whatever became of the work."""
    if not isinstance(costs, dict) or not costs or any(k not in HOURLY or not _whole(n) for k, n in costs.items()):
        raise ValueError("costs")
    if not jobs.is_mark(mark):
        raise OverBound("That isn't open to you on this PC.")
    now = time.time() if now is None else now
    with _SPENT_LOCK:
        for k in [k for k, v in _SPENT.items() if not any(now - at < HOUR for at, _ in v)]:
            _SPENT.pop(k)
        for name, n in costs.items():
            if sum(c for at, c in _SPENT.get((mark, name), ()) if now - at < HOUR) + n > bound(name, own):
                raise _over(name, own)
        for name, n in costs.items():   # (their own bound first: its sentence is about them. Then every guest's together)
            if name in TOGETHER and n and sum(c for (_, what), v in _SPENT.items() if what == name for at, c in v if now - at < HOUR) + n > TOGETHER[name]:
                raise OverBound(OVER_TOGETHER, name)
        for name, n in costs.items():
            if n:
                _SPENT[(mark, name)] = [(at, c) for at, c in _SPENT.get((mark, name), ()) if now - at < HOUR] + [(now, n)]
