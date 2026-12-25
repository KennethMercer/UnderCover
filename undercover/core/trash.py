"""The trash: where a delete asked from afar puts things, so nothing asked through UnderCover Remote is ever destroyed
(the maintainers' notes, Remote, the trash).

    <folder key>/.trash/<item id>/<the same path, relative to the key's folder>
    <the first part's key>/.trash/<item id>/item.json

An item is one deleted thing (a cover, a speech, a song, a theme, a training project). Its files and folders are
RENAMED into the `.trash` of the folder key they live in (uploads_dir, output_dir, themes_dir, cache_dir), never
copied: a rename inside one folder can't cross a drive, takes no space, and a Storage move carries the trash along.
item.json says what it was: {id, kind, label, at, who, state, parts: [{key, rel, dir}], record}. Paths are a key and a
relative path, never absolute. There is no index: the trash is listed by reading the item files.

Rules:
- Everything is checked before anything moves, and a take or a restore moves all of its parts or none.
- Only core/storage.rename_into moves anything (os.rename; a target that exists is a refusal), and only
  core/storage.remove_files empties.
- Emptying is for the PC's own page. Nothing here empties on a timer.
- item.json is read as outside input every time (a restored backup or a hand edit can plant one): ids by pattern, keys
  from KEYS, relative paths with no way out of the item's folder or the key's, the record checked by its kind.
- A kind (a module's own knowledge of its thing) registers in KINDS: {"check": fn(record, parts) -> record (raises
  ValueError), "free": fn(record) (raises ModelError when it can't come back), "back": fn(record, places), and
  "lock": the module's own lock if its delete holds one when it calls take()}. Locks are always taken in that order,
  the kind's and then the trash's: restore takes its kind's lock first.

The from-afar mark. A delete asked from afar runs with a mark on its thread (mark / clear, one request, one thread).
While it is set:
- each kind's delete takes its trash form, and the old form refuses at its first line (never_afar);
- an audit hook refuses os.remove, os.rmdir, shutil.rmtree and a rename onto something that exists, anywhere under
  the user's folders and the working folder, except the working paths that item's own delete named (allow), the
  record it rewrites (allow_record) and this module's own item files.
  The hook is added the first time a mark is set and its first line is the thread's flag, so no other thread pays for
  it and a PC that never uses Remote never has it.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

from . import fsutil, storage
from .config import path
from .voices import ModelError

KEYS = ("uploads_dir", "output_dir", "themes_dir", "cache_dir")                     # where an item's parts may live
GUARDED = ("uploads_dir", "output_dir", "themes_dir", "voices_dir", "cache_dir")    # where the mark refuses a delete
# (the working folder is in it: the training projects and one trash live there)
DIR = ".trash"
ID = re.compile(r"[0-9a-f]{12}")
MAX_PARTS = 64
MAX_ITEM = 256 * 1024     # item.json, bytes
KINDS: dict = {}
HEARD: list = []          # fn(item, who): told of every take (who: the mark's {label, device}, or None at the PC)
_LOCK = threading.RLock()
_MARK = threading.local()
_HOOKED = [False]
_UNSEEN = re.compile(r"[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]")
_TMP = re.compile(r"\.[0-9a-f]{8}\.tmp$")


class AfarRefused(RuntimeError):
    """A delete for good was reached by a request from afar. Not an OSError on purpose: nothing that retries or
    ignores file errors may swallow it."""


# ---------------------------------------------------------------------------------------------- the from-afar mark
def mark(who: dict, what: str = ""):
    """This thread now answers a delete asked from afar. Always paired with clear() in a finally."""
    if not _HOOKED[0]:
        with _LOCK:
            if not _HOOKED[0]:
                sys.addaudithook(_audit)
                _HOOKED[0] = True
    _MARK.allow, _MARK.own = set(), 0
    _MARK.who = {"label": _text(who.get("label")) or "someone", "device": _text(who.get("name")) or "a device", "what": what}


def clear():
    _MARK.who = None
    _MARK.allow, _MARK.own = set(), 0


def marked() -> dict | None:
    return getattr(_MARK, "who", None)


def never_afar(what: str):
    """The first line of every delete that is for good."""
    if marked() is not None:
        raise AfarRefused(f"{what} is for good, and this was asked from afar: nothing was deleted.")


def allow(*paths):
    """Working files this delete may remove for good under the mark: re-made when needed, inside the working folder,
    built by the caller from the thing's own checked id. Never anything in a trash or a training project."""
    if marked() is None:
        return
    cache = path("cache_dir")
    for p in paths:
        p = Path(p)
        inside = storage._inside(p, cache) and not storage._same(p, cache)
        rel = os.path.relpath(p, cache).replace("\\", "/").split("/") if inside else [".."]
        if not inside or ".." in rel or any(n.lower() in (DIR, "training") for n in rel[:1]) or any(n.lower() == DIR for n in rel):
            raise AfarRefused(f"{p} isn't a working file a delete from afar may remove.")
        _MARK.allow.add(_norm(p))


def allow_record(*files):
    """A record file this delete rewrites under the mark (the covers' history): the write swaps a new file in over
    the old one, which the mark would otherwise refuse. Exactly these files, and their own temporary names."""
    if marked() is None:
        return
    for f in files:
        _MARK.allow.add(_norm(f))


def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(os.fsdecode(p)))


def _audit(event: str, args):
    if getattr(_MARK, "who", None) is None:   # (this line first: every other thread leaves here)
        return
    src = None
    if event in ("os.remove", "os.rmdir", "shutil.rmtree"):
        target, dir_fd = args[0], args[1] if len(args) > 1 else None
    elif event == "os.rename":
        src, target, dir_fd = args[0], args[1], args[3] if len(args) > 3 else None
        if len(args) > 2 and args[2] not in (None, -1):
            src = None
    else:
        return
    if getattr(_MARK, "own", 0):
        return   # (this module's own item files)
    if dir_fd not in (None, -1) or not isinstance(target, (str, bytes, os.PathLike)):
        return   # (a name relative to an open folder: shutil.rmtree's own steps, after its whole path was looked at)
    p = _norm(target)
    guarded = lambda x: any(storage._inside(x, path(k)) for k in GUARDED)
    if event == "os.rename":
        if isinstance(src, (str, bytes, os.PathLike)) and guarded(_norm(src)) and not guarded(p):
            raise AfarRefused(f"a rename of {_norm(src)} out of UnderCover's folders while answering a delete from afar: nothing of yours leaves from afar.")
        if not os.path.lexists(p):
            return   # a rename to a free place replaces nothing
    if not guarded(p):
        return
    allowed = getattr(_MARK, "allow", ())
    if any(p == a or p.startswith(a + os.sep) for a in allowed) or _TMP.sub("", p) in allowed:
        return
    raise AfarRefused(f"{event} on {p} while answering a delete from afar: nothing of yours is deleted for good from afar.")


class _own:
    """This module's own item files, written and removed while the mark is set."""

    def __enter__(self):
        _MARK.own = getattr(_MARK, "own", 0) + 1

    def __exit__(self, *exc):
        _MARK.own = max(0, getattr(_MARK, "own", 1) - 1)


# ---------------------------------------------------------------------------------------------- paths
def _not_moving():
    if storage.MOVING:
        raise ModelError("UnderCover's files are being moved (Storage). Try again when that's done.")


def root(key: str) -> Path:
    return path(key) / DIR


def _plain(key: str, name: str = "") -> bool:
    """An item's folder is a real folder in its key's own trash: no link and no junction (Path.is_symlink() doesn't
    see a junction), and not inside a .trash that is one. Everything under it is compared by real path, so a folder
    that leads elsewhere would make "inside the item" mean "inside wherever it leads". No name: the key's trash
    folder itself (one that isn't there yet is fine)."""
    return storage._same(Path(os.path.realpath(root(key) / name)), Path(os.path.realpath(path(key))) / DIR / name)


def _text(v, n: int = 120) -> str:
    return _UNSEEN.sub("", v if isinstance(v, str) else "").strip()[:n]


def _rel_ok(rel) -> bool:
    """A relative path as an item stores it: forward slashes, plain names, no way up or out, never through a trash."""
    if not isinstance(rel, str) or not rel or len(rel) > 400 or _UNSEEN.search(rel) or "\\" in rel or ":" in rel:
        return False
    names = rel.split("/")
    return all(n and n not in (".", "..") and n.lower() != DIR and n == n.strip() and not n.endswith(".") for n in names)


def _key_of(p: Path) -> tuple[str, str] | None:
    """The folder key a path lives in (the deepest, should two nest) and its relative path there."""
    best = None
    for k in KEYS:
        base = path(k)
        if storage._inside(p, base) and not storage._same(p, base):
            if best is None or len(str(base)) > len(str(path(best))):
                best = k
    if best is None:
        return None
    return best, os.path.relpath(p, path(best)).replace("\\", "/")


def place(p) -> dict | None:
    """Where a path lives, the way an item stores it: {key, rel}; None outside every folder key."""
    where = _key_of(Path(p))
    return {"key": where[0], "rel": where[1]} if where and _rel_ok(where[1]) else None


def real_folders():
    """Each folder key's real path and each trash folder's, as they are now ([(key, path)], [path]), for real_place.
    None when one can't be read (nothing is then anywhere)."""
    try:
        return [(k, Path(os.path.realpath(path(k)))) for k in KEYS], [Path(os.path.realpath(root(k))) for k in KEYS]
    except (OSError, ValueError, RuntimeError):
        return None


def real_place(real, folders=None) -> dict | None:
    """Where a path that is already its real path lives, {key, rel}, compared like with like: with each folder key's
    own real path, so a folder set under another spelling of its name (a short name, a junction, a link) is where it
    really is. None outside every folder key, at a key's folder itself, through a name an item can't store, or inside
    any trash, by its name or by where a trash folder really is (core/guest's index of a guest's files). folders:
    real_folders(), read once for many paths; read here when not given."""
    folders = real_folders() if folders is None else folders
    if not folders:
        return None
    bases, trashes = folders
    try:
        real = Path(real)
    except TypeError:
        return None
    best = None
    for k, base in bases:
        if storage._inside(real, base) and not storage._same(real, base) and (best is None or len(str(base)) > len(str(best[1]))):
            best = (k, base)
    if best is None or any(storage._inside(real, t) for t in trashes):
        return None
    rel = os.path.relpath(real, best[1]).replace("\\", "/")
    return {"key": best[0], "rel": rel} if _rel_ok(rel) else None


def place_ok(v) -> bool:
    return isinstance(v, dict) and v.get("key") in KEYS and _rel_ok(v.get("rel"))


def home(v: dict) -> Path:
    """The path a stored place means now (its key's folder today, wherever that has moved to)."""
    return _home(v)


def _held(item_id: str, part: dict) -> Path:
    return root(part["key"]) / item_id / Path(*part["rel"].split("/"))


def _home(part: dict) -> Path:
    return path(part["key"]) / Path(*part["rel"].split("/"))


def _real_inside(p: Path, base: Path) -> bool:
    return storage._inside(Path(os.path.realpath(p)), Path(os.path.realpath(base)))


def _home_ok(home: Path, key: str) -> bool:
    """A place something goes back to: inside its key's folder and in no trash, by the folders that are really there
    (a link, or another spelling of a folder's name, doesn't lead anywhere else)."""
    base = path(key)
    if not storage._inside(home, base) or storage._same(home, base):
        return False
    there = home.parent
    while not there.exists() and there != there.parent:
        there = there.parent
    return _real_inside(there, base) and not any(_real_inside(there, root(k)) for k in KEYS)


def _size(p: Path) -> int:
    try:
        if p.is_symlink():
            return 0
        if p.is_file():
            return p.stat().st_size
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file() and not f.is_symlink())
    except OSError:
        return 0


# ---------------------------------------------------------------------------------------------- taking
def take(kind: str, label: str, parts, record: dict | None = None, who: dict | None = None) -> dict:
    """Move one thing into the trash -> its item. parts: the files and folders that are the thing (what isn't there is
    left out). Refused, with nothing moved, when a part is outside every folder key, is a key's folder, a link, or
    inside a trash, or when anything is in the way. who: {label, device} when no request carries the mark (a job
    asked from afar that makes room in a tray)."""
    if kind not in KINDS:
        raise ModelError("That kind of thing has no trash; it's deleted at the PC.")
    _not_moving()
    who = marked() or who or {"label": "this PC", "device": ""}
    with _LOCK:
        todo, seen = [], set()
        for p in parts:
            p = Path(p)
            if not os.path.lexists(p):
                continue
            where = _key_of(p)
            if p.is_symlink() or where is None or not _rel_ok(where[1]):
                raise ModelError(f"{p.name} can't go to the trash from afar (it isn't in UnderCover's own folders); delete it at the PC.")
            if _norm(p) in seen:
                continue
            seen.add(_norm(p))
            todo.append({"key": where[0], "rel": where[1], "dir": p.is_dir()})
        if not todo or len(todo) > MAX_PARTS:
            raise ModelError("There's nothing there to move to the trash." if not todo else "That is too many files for one trip to the trash; delete it at the PC.")
        try:
            record = KINDS[kind]["check"](record or {}, todo)   # (what will be read back must pass its own check now)
        except ValueError as e:
            raise ModelError(f"That can't go to the trash from afar ({e}); delete it at the PC.") from None
        if not all(_plain(p["key"]) for p in todo):   # (it would carry the thing off to wherever the link leads)
            raise ModelError("The trash folder on the PC is a link to somewhere else, so nothing goes into it; delete this at the PC.")
        item_id = secrets.token_hex(6)
        while any((root(k) / item_id).exists() for k in KEYS):
            item_id = secrets.token_hex(6)
        item = {"id": item_id, "kind": kind, "label": _text(label) or kind, "at": time.time(),
                "who": {"label": who["label"], "device": who["device"]}, "state": "taking", "parts": todo, "record": record}
        home = root(todo[0]["key"]) / item_id / "item.json"
        moved = []
        try:
            _write(home, item)
            for key in dict.fromkeys(p["key"] for p in todo):
                pairs = [(_home(p), _held(item_id, p)) for p in todo if p["key"] == key]
                storage.rename_into(pairs, path(key))
                moved.append((key, pairs))
            item["state"] = "held"
            _write(home, item)
            for fn in HEARD:
                try:
                    fn(_public(item), marked())
                except Exception:   # noqa: BLE001 - saying it must never undo it
                    pass
        except BaseException:
            for key, pairs in reversed(moved):   # back where they were, and no item
                try:
                    storage.rename_into([(d, s) for s, d in reversed(pairs)], path(key))
                except (OSError, ModelError):
                    pass
            if not any(os.path.lexists(_held(item_id, p)) for p in todo):
                _forget(item_id, [p["key"] for p in todo])
            raise
        return _public(item)


def _write(f: Path, item: dict):
    with _own():
        f.parent.mkdir(parents=True, exist_ok=True)
        fsutil.write_text(f, json.dumps(item, indent=1))


def _forget(item_id: str, keys):
    """Remove an item's own file and its emptied folders (never anything that was a part)."""
    with _own():
        for key in dict.fromkeys(keys):
            d = root(key) / item_id
            f = d / "item.json"
            if f.is_file():
                storage.remove_files([f], within=[root(key)])
            if d.is_dir():
                for sub in sorted((x for x in d.rglob("*") if x.is_dir()), key=lambda x: -len(x.parts)):
                    storage.remove_empty(sub, root(key))
                storage.remove_empty(d, root(key))


# ---------------------------------------------------------------------------------------------- reading
def _read(key: str, item_id: str) -> dict:
    """An item as stored, checked -> the item; ValueError says why it can't be read."""
    f = root(key) / item_id / "item.json"
    if not ID.fullmatch(item_id) or not _plain(key, item_id):
        raise ValueError("its folder is a link to somewhere else")
    if f.is_symlink() or not f.is_file() or f.stat().st_size > MAX_ITEM:
        raise ValueError("its record is missing or too big")
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise ValueError("its record can't be read") from None
    if not isinstance(data, dict) or data.get("id") != item_id:
        raise ValueError("its record isn't its own")
    kind, parts, who = data.get("kind"), data.get("parts"), data.get("who")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("it is a kind of thing this version doesn't know")
    if data.get("state") not in ("taking", "held", "interrupted"):
        raise ValueError("its record has no state")
    if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS:
        raise ValueError("its record lists no files")
    clean = []
    for p in parts:
        if (not isinstance(p, dict) or p.get("key") not in KEYS or not _rel_ok(p.get("rel")) or not isinstance(p.get("dir"), bool)):
            raise ValueError("its record names a file outside UnderCover's folders")
        part = {"key": p["key"], "rel": p["rel"], "dir": p["dir"]}
        held, home = _held(item_id, part), _home(part)
        if not storage._inside(held, root(part["key"]) / item_id) or not _home_ok(home, part["key"]):
            raise ValueError("its record names a file outside UnderCover's folders")
        if os.path.lexists(held) and (held.is_symlink() or not _real_inside(held, root(part["key"]) / item_id)):
            raise ValueError("one of its files is a link")
        clean.append(part)
    if len({(p["key"], p["rel"].lower()) for p in clean}) < len(clean):
        raise ValueError("its record names a file twice")
    try:
        record = KINDS[kind]["check"](data.get("record") if isinstance(data.get("record"), dict) else {}, clean)
    except ValueError:
        raise
    except Exception:   # noqa: BLE001 - a kind's check that tripped over planted data
        raise ValueError("its record doesn't fit its kind") from None
    at = data.get("at")
    who = who if isinstance(who, dict) else {}
    return {"id": item_id, "kind": kind, "label": _text(data.get("label")) or kind,
            "at": float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0,
            "who": {"label": _text(who.get("label")) or "someone", "device": _text(who.get("device"))},
            "state": data["state"], "parts": clean, "record": record}


def _folders() -> dict:
    """Every item folder there is: id -> the keys that hold one (a name that isn't an id is listed under itself)."""
    out: dict = {}
    for key in KEYS:
        r = root(key)
        try:
            names = sorted(d.name for d in r.iterdir() if d.is_dir() and not d.is_symlink())
        except OSError:
            continue
        for name in names:
            out.setdefault(name, []).append(key)
    return out


def _find(item_id: str) -> tuple[dict | None, list, str]:
    """-> (the item or None, the keys that hold its folders, why it can't be read)."""
    keys = (_folders().get(item_id) or []) if isinstance(item_id, str) and ID.fullmatch(item_id) else []
    if not keys:
        raise LookupError("That isn't in the trash any more.")
    if not all(_plain(k, item_id) for k in keys):   # (one folder that leads elsewhere spoils the whole item)
        return None, keys, "its folder is a link to somewhere else"
    homes = [k for k in keys if (root(k) / item_id / "item.json").is_file()]
    if len(homes) != 1:
        return None, keys, "its record is missing" if not homes else "it has two records"
    try:
        item = _read(homes[0], item_id)
    except ValueError as e:
        return None, keys, str(e)
    if any(p["key"] not in keys for p in item["parts"] if os.path.lexists(_held(item_id, p))):
        return None, keys, "its record doesn't match its folders"
    return item, keys, ""


def _public(item: dict) -> dict:
    there = [p for p in item["parts"] if os.path.lexists(_held(item["id"], p))]
    state = item["state"] if item["state"] != "taking" else "interrupted"
    if state == "held" and len(there) < len(item["parts"]):
        state = "interrupted"   # (part of it is gone from the trash: someone's hand, or a take cut short)
    return {"id": item["id"], "kind": item["kind"], "label": item["label"], "at": item["at"], "who": item["who"],
            "state": state, "files": len(item["parts"]), "size": sum(_size(_held(item["id"], p)) for p in there)}


def items() -> list[dict]:
    """What is in the trash, newest first: {id, kind, label, at, who, state, files, size}. state: "held" (Restore
    works), "interrupted" (a take that was cut short: Restore puts back what it can), "unreadable" (its record can't
    be trusted: nothing here touches it; it is dealt with by hand at the PC, or emptied there by name)."""
    out = []
    with _LOCK:
        for name, keys in _folders().items():
            if not ID.fullmatch(name):
                out.append({"id": name, "kind": None, "label": name, "at": 0.0, "who": None, "state": "unreadable", "files": 0,
                            "size": sum(_size(root(k) / name) for k in keys if _plain(k, name)), "why": "it isn't an item of the trash"})
                continue
            item, keys, why = _find(name)
            if item is None:
                out.append({"id": name, "kind": None, "label": name, "at": 0.0, "who": None, "state": "unreadable", "files": 0,
                            "size": sum(_size(root(k) / name) for k in keys if _plain(k, name)), "why": why})
            else:
                out.append(_public(item))
    return sorted(out, key=lambda i: -i["at"])


def records() -> list[tuple]:
    """(kind, record, bytes in the trash) of every item whose record can be read. For a total by whose a thing was:
    a kind's own record says that, the trash doesn't know. An item that can't be read is nobody's and is left out."""
    out = []
    with _LOCK:
        for name in _folders():
            if not ID.fullmatch(name):
                continue
            try:
                item = _find(name)[0]
            except LookupError:
                continue
            if item is not None:
                out.append((item["kind"], item["record"], _public(item)["size"]))
    return out


# ---------------------------------------------------------------------------------------------- restoring
def restore(item_id: str) -> dict:
    """Put one thing back where it was -> {id, kind, label, whole}. Every part's place must be free and its kind must
    agree (KINDS[kind]["free"]); otherwise nothing changes and the error says what is in the way. A take that never
    finished (interrupted) puts back the parts that are in the trash and nothing else: its record was never taken
    out, so there is none to put back."""
    _not_moving()
    with _LOCK:
        item = _find(item_id)[0]
    lock = KINDS[item["kind"]].get("lock") if item is not None else None
    with lock if lock is not None else contextlib.nullcontext():   # (its kind's lock first, as when that kind deletes)
        return _restore(item_id)


def _restore(item_id: str) -> dict:
    with _LOCK:
        item, keys, why = _find(item_id)
        if item is None:
            raise ModelError(f"That item can't be restored ({why}). Nothing was changed; look in the trash folder on the PC.")
        there = [p for p in item["parts"] if os.path.lexists(_held(item_id, p))]
        if not there:
            raise ModelError("Nothing of that item is left in the trash.")
        for p in there:
            held, home = _held(item_id, p), _home(p)
            if held.is_dir() != p["dir"]:
                raise ModelError(f"{home.name} isn't what was put in the trash; nothing was changed.")
            if os.path.lexists(home):
                raise ModelError(f"Something called {home.name} is where that would go back. Rename or remove it first; nothing was changed.")
        whole = item["state"] == "held"   # (the take finished, so its kind took its record out: that goes back too)
        if whole:
            KINDS[item["kind"]]["free"](item["record"])
        moved = []
        try:
            for key in dict.fromkeys(p["key"] for p in there):
                pairs = [(_held(item_id, p), _home(p)) for p in there if p["key"] == key]
                storage.rename_into(pairs, path(key))
                moved.append((key, pairs))
            if whole:
                KINDS[item["kind"]]["back"](item["record"], [_home(p) for p in item["parts"]])
        except BaseException:
            for key, pairs in reversed(moved):
                try:
                    storage.rename_into([(d, s) for s, d in reversed(pairs)], path(key))
                except (OSError, ModelError):
                    pass
            raise
        try:
            _forget(item_id, keys)
        except (OSError, ModelError):
            pass   # (everything is back; an item file that wouldn't go is listed with nothing in it, and goes when named)
        return {"id": item_id, "kind": item["kind"], "label": item["label"], "whole": whole}


def settle() -> list[str]:
    """At startup: a take that was cut short (the item still says "taking") is undone where it can be, deleting
    nothing: the parts go back where their places are free. What can't go back stays, and the item is marked
    interrupted (listed, never emptied except by name). -> the ids it looked at."""
    seen = []
    with _LOCK:
        for name, keys in _folders().items():
            if not ID.fullmatch(name):
                continue
            item, keys, _ = _find(name)
            if item is None or item["state"] != "taking":
                continue
            seen.append(name)
            for p in item["parts"]:
                held, home = _held(name, p), _home(p)
                if os.path.lexists(held) and not os.path.lexists(home) and held.is_dir() == p["dir"]:
                    try:
                        storage.rename_into([(held, home)], path(p["key"]))
                    except (OSError, ModelError):
                        pass
            if any(os.path.lexists(_held(name, p)) for p in item["parts"]):
                home_key = next(k for k in keys if (root(k) / name / "item.json").is_file())
                _write(root(home_key) / name / "item.json", {**item, "state": "interrupted"})
            else:
                _forget(name, keys)
    return seen


# ---------------------------------------------------------------------------------------------- emptying (the PC's)
def empty(ids=None) -> dict:
    """Remove items for good -> {removed: [ids], freed}. The PC's own page only; never from afar, never on a timer.
    ids None: every item that is whole and readable. An unreadable or interrupted item goes only when named."""
    never_afar("Emptying the trash")
    _not_moving()
    removed, freed = [], 0
    with _LOCK:
        folders = _folders()
        if ids is None:
            ids = [i["id"] for i in items() if i["state"] == "held"]
        for item_id in ids:
            keys = folders.get(item_id) if isinstance(item_id, str) else None
            if not keys or item_id in (".", "..") or "/" in item_id or "\\" in item_id:
                continue
            if not all(_plain(k, item_id) for k in keys):
                continue   # a folder that leads elsewhere: nothing here follows it; it is taken away by hand
            dirs = [root(k) / item_id for k in keys]
            freed += sum(_size(d) for d in dirs)
            for k, d in zip(keys, dirs):
                storage.remove_files([], within=[root(k)], dirs=[d])
            removed.append(item_id)
    return {"removed": removed, "freed": freed}
