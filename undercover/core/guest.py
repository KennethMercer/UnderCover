"""What a guest may reach (sharing; nothing asks yet: the gate does, in its own part).

One rule: a guest reaches a thing only if its mark is theirs. Anything else is answered as a thing that isn't there,
the owner's and another guest's alike. A mark is read one way (core/tray.whose), so a thing whose mark can't be read
is nobody's here too, and a guest with no mark reaches nothing.

- `may(thing, mark)`: a cover's line, a speech's description or a job.
- `visible(things, mark)`: a list, narrowed.
- `holds(song, mark)`: a song is held, not made (frontman/songs.py): the guest is among its holders.
- files: a guest never names a path. `/files/` resolves the path it would open, as it always has, and then asks
  whether that very path is in the index of this guest's files (`index`, `names`): the paths their own things name
  in the stores, each inside UnderCover's own folders and outside every trash (core/trash.place). A short name, a
  trailing dot, another stream of the file or a link fails by not being in the index, not by a rule on names. The
  index is made when it is asked for, from the stores as they are then, so a path a guest's thing had and someone
  else's thing has now is no longer theirs.
"""
import os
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


def file_key(p) -> str | None:
    """A file as the index names it: its real path, in the case the OS compares in. None unless it lies inside
    UnderCover's own folders and outside every trash."""
    try:
        real = Path(p).resolve()
    except (OSError, ValueError, RuntimeError, TypeError):
        return None
    return os.path.normcase(str(real)) if trash.place(real) is not None else None


def index(paths) -> frozenset:
    """The index of a guest's files, from the paths their things name in the stores."""
    return frozenset(k for k in (file_key(p) for p in paths if p) if k)


def names(idx, resolved) -> bool:
    """Whether the index names this file. resolved: the real path the caller would open, already resolved."""
    return isinstance(idx, frozenset) and os.path.normcase(str(resolved)) in idx
