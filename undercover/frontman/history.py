"""FrontMan's cover history: output/history.jsonl, one JSON object per finished cover (the data contract is in
ARCHITECTURE.md, "History items").

Every item has a permanent `id` (10 hex characters, like speech) written when the cover is recorded. Before phase 6 the id
was the line number, which shifted after a delete, and a new cover with the same output name revived a deleted line:
`migrate()` gives the old lines ids once (a backup copy is kept next to the file). Deleting an item removes its line.

`kept` / `kept_at` mark a cover sent to SafeHouse. `record()` is the one place a finished cover is added, and where the
recent tray rolls one cover off (core/tray.py explains the rule and its safety).

`origin` (core/origin.py): where the cover came from, written with its line: who it was made for, on this PC, from which
song, voice and stem sets, and its file's SHA-256. Covers from before records were kept get one once, recorded later
(`backfill_origin`, at startup; a copy of the file is kept as history.before-origin.jsonl).

All reads and writes of the file go through LOCK; writes are crash-safe (core/fsutil).
"""
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from ..core import fsutil, jobs, origin, trash, tray
from ..core.config import path

LOCK = threading.RLock()
ID = re.compile(r"[0-9a-f]{10}")
BACKUP = "history.before-ids.jsonl"
BEFORE_ORIGIN = "history.before-origin.jsonl"


def _file() -> Path:
    return path("output_dir") / "history.jsonl"


def new_id(taken=()) -> str:
    while True:
        i = uuid.uuid4().hex[:10]
        if i not in taken:
            return i


_PARSED: dict = {"key": None, "items": []}   # the file parsed once per (path, size, mtime_ns); see _lines


def _copy(v):
    """A row's own copy, nested options, notes and plans too (4 ms for 2,000 rows; copy.deepcopy took 15)."""
    if isinstance(v, dict):
        return {k: _copy(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_copy(x) for x in v]
    return v


def _lines() -> list:
    """Every parsable line as a dict, in file order (a half-written last line after a power cut is skipped).
    The parse is kept until the file changes (its path, size or mtime_ns: another process writing it is seen too) and
    dropped by _write; the caller gets its own deep copies of the rows, so what it changes before a write (an
    option, a note) never reaches the cache (the maintainers' notes, efficiency)."""
    f = _file()
    try:
        st = f.stat()
    except OSError:
        return []
    key = (str(f), st.st_size, st.st_mtime_ns)
    with LOCK:
        if _PARSED["key"] != key:
            out = []
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict):
                        out.append(item)
            _PARSED.update(key=key, items=out)
        return [_copy(i) for i in _PARSED["items"]]


def _write(items: list):
    with LOCK:
        _PARSED["key"] = None
        fsutil.write_text(_file(), "".join(json.dumps(i) + "\n" for i in items))


def resolved_output(item: dict) -> Path | None:
    """The cover's file if it's there: where history says, or (stored before the app folder moved) in the output folder
    by name. None when it's gone."""
    o = Path(item.get("output") or "")
    if o.exists():
        return o
    by_name = path("output_dir") / o.name
    return by_name if o.name and by_name.exists() else None


def migrate() -> dict:
    """Give every line without an id one, once (a copy of the old file is kept as history.before-ids.jsonl). Lines whose
    cover file is gone are dropped then (they would come back to life when a new cover took the same name); the copy
    keeps them."""
    with LOCK:
        f = _file()
        items = _lines()
        if not items or all(isinstance(i.get("id"), str) and ID.fullmatch(i["id"]) for i in items):
            return {"migrated": 0, "dropped": 0}
        backup = f.with_name(BACKUP)
        if not backup.exists():
            shutil.copy2(f, backup)
        taken = {i["id"] for i in items if isinstance(i.get("id"), str) and ID.fullmatch(i["id"])}
        out, dropped, n = [], 0, 0
        for i in items:
            if not (isinstance(i.get("id"), str) and ID.fullmatch(i["id"])):
                if resolved_output(i) is None:
                    dropped += 1
                    continue
                i["id"] = new_id(taken)
                taken.add(i["id"])
                n += 1
            out.append(i)
        _write(out)
        tray.log(f"history: gave {n} covers a permanent id" + (f", dropped {dropped} lines whose file was gone" if dropped else "")
                 + f" (a copy of the old file: {backup.name})")
        return {"migrated": n, "dropped": dropped}


def _load() -> list:
    items = _lines()
    if any(not (isinstance(i.get("id"), str) and ID.fullmatch(i["id"])) for i in items):
        migrate()   # an older server may still append lines without an id
        items = _lines()
    return items


def _key(p) -> str:
    """A path as two lines are compared by it: whole, in the case the OS compares in."""
    return os.path.normcase(os.path.abspath(p))


def _claim(items: list, keeper, p):
    """The path p has just been given to the line `keeper` (a new cover's free name, a rename to a free name, a
    cover back from the trash). Any other line whose own stored path is p had lost its file, or the name wasn't
    free: its claim ends here, for good (`lost`), whatever its place in the list. In place, on the list about to be
    written. A line stored somewhere else that only finds this file by its name (resolved_output's second look) is
    not marked: its own file may be in a folder that is away and comes back, so it gives way while it is read
    (finished) and never for good."""
    key = _key(p)
    for i in items:
        if i.get("id") != keeper and not i.get("lost") and isinstance(i.get("output"), str) and i["output"] and _key(i["output"]) == key:
            i["lost"] = True


def finished() -> list:
    """Every finished cover whose file is there, oldest first (history order), with its output path made current.
    One path, one cover: a line whose own file went and whose path another cover was given since (`lost`, noted when
    the path was given: _claim) is not a finished cover any more, so it is in no list and no tray. When two lines
    come to one file, the line stored at that very path has it over one that only found it by name; of two alike
    (from before that note), the later one."""
    with LOCK:
        out, has = [], {}   # has: path -> (stored at it, place in out)
        for i in _load():
            o = None if i.get("lost") else resolved_output(i)
            if o is not None:
                key, own = _key(o), isinstance(i.get("output"), str) and _key(o) == _key(i["output"])
                if key not in has or own >= has[key][0]:
                    has[key] = (own, len(out))
                out.append({**i, "output": str(o)})
        return [i for n, i in enumerate(out) if has[_key(i["output"])][1] == n]


def _standing(line: dict):
    """A line found by its id is acted on only if it is a finished cover, or its file isn't there at all (a library
    on a drive that is away). One whose path is another cover's now is not there any more."""
    if resolved_output(line) is not None and line.get("id") not in {i["id"] for i in finished()}:
        raise LookupError("That cover isn't there any more.")


def every_line() -> list | None:
    """Every line, its cover's file there or not (finished() leaves those out, and the library may be on a drive that's away).
    None when there's no history to read, which never means there are no covers."""
    with LOCK:
        return _load() if _file().is_file() else None


def tray_ids() -> set:
    return {i["id"] for i in tray.in_trays(finished())}


def get(item_id: str) -> dict:
    for i in finished():
        if i["id"] == item_id:
            return i
    raise LookupError("That cover isn't there any more.")


def update(item_id: str, **fields) -> dict:
    """Change fields of one stored line (a field set to None is removed). Never whose it is: a mark is written once,
    with the line (record)."""
    if "by" in fields:
        raise ValueError("whose a cover is can't be changed")
    with LOCK:
        items = _load()
        for i in items:
            if i.get("id") == item_id:
                _standing(i)
                for k, v in fields.items():
                    if v is None:
                        i.pop(k, None)
                    else:
                        i[k] = v
                if fields.get("output") is not None:   # (given a path: it is this cover's alone from here on)
                    i.pop("lost", None)
                    _claim(items, item_id, i["output"])
                _write(items)
                return dict(i)
    raise LookupError("That cover isn't there any more.")


def set_kept(item_id: str, kept: bool) -> dict:
    return update(item_id, kept=True if kept else None, kept_at=time.strftime("%Y-%m-%d %H:%M:%S") if kept else None)


def remove_line(item_id: str):
    """Remove one line (the cover's files are the caller's business)."""
    with LOCK:
        items = _load()
        left = [i for i in items if i.get("id") != item_id]
        if len(left) != len(items):
            _write(left)


PATH_FIELDS = ("output", "converted_vocal", "converted_backing")


def bin_cover(item_id: str, who: dict | None = None):
    """A cover deleted from afar: its file, its converted vocals and its edit list are moved to the trash
    (core/trash.py), and its line leaves the history and waits in the item, to come back with them.
    who: for the tray's roll-off under a job asked from afar (no request carries the mark there)."""
    with LOCK:
        line = next((i for i in _load() if i.get("id") == item_id), None)
        if line is None or not ID.fullmatch(item_id or ""):
            raise LookupError("That cover isn't there any more.")
        _standing(line)   # (a line whose path is another cover's now would take that cover's file along)
        files, paths = [], {}
        for k in PATH_FIELDS:
            f = resolved_output(line) if k == "output" else (Path(line[k]) if line.get(k) and str(line[k]) != "None" else None)
            if f is not None and f.exists():
                where = trash.place(f)
                if where is None:
                    raise ModelError(f"{f.name} isn't in UnderCover's own folders, so it can't go to the trash from afar; delete it at the PC.")
                files.append(f)
                paths[k] = where
        song = trash.place(line["song"]) if isinstance(line.get("song"), str) and line["song"] else None
        if song is not None and (song["key"] != "uploads_dir" or "/" in song["rel"]):
            song = None   # (a song from somewhere else: its path in the line stays as it is)
        trash.take("cover", line.get("title") or Path(str(line.get("output") or "a cover")).stem,
                   files + dirs_of(line), {"line": line, "paths": paths, "song": song}, who=who)
        trash.allow_record(_file())
        remove_line(item_id)


def _trash_check(record: dict, parts: list) -> dict:
    line, paths, song = record.get("line"), record.get("paths"), record.get("song")
    if not isinstance(line, dict) or not isinstance(line.get("id"), str) or not ID.fullmatch(line["id"]) or len(json.dumps(line)) > 100_000:
        raise ValueError("its history line can't be read")
    if not isinstance(paths, dict) or not set(paths) <= set(PATH_FIELDS) or not all(trash.place_ok(v) for v in paths.values()):
        raise ValueError("its history line names no files")
    if song is not None and not (trash.place_ok(song) and song["key"] == "uploads_dir" and "/" not in song["rel"]):
        raise ValueError("its song isn't in the songs folder")
    own = {(v["key"], v["rel"]) for v in paths.values()}
    if "output" in paths and paths["output"]["key"] != "output_dir":
        raise ValueError("its file isn't in the covers folder")
    for k in PATH_FIELDS[1:]:
        if k in paths and not (paths[k]["key"] == "cache_dir" and paths[k]["rel"].startswith("converted/")):
            raise ValueError("its converted vocals aren't in the working folder")
    for p in parts:
        mine = (p["key"], p["rel"]) in own and not p["dir"]
        edits = p["dir"] and p["key"] == "cache_dir" and p["rel"] == f"converted/edits/{line['id']}"
        if not (mine or edits):
            raise ValueError("it holds files that aren't a cover's")
    line = dict(line)
    for k in (*PATH_FIELDS, "song"):   # a path the item doesn't name itself stays only inside UnderCover's own folders
        named = k in paths if k != "song" else song is not None
        if not named and line.get(k) is not None and not (isinstance(line[k], str) and (not line[k] or trash.place(line[k]))):
            line[k] = None
    return {"line": line, "paths": {k: {"key": v["key"], "rel": v["rel"]} for k, v in paths.items()},
            "song": {"key": song["key"], "rel": song["rel"]} if song else None}


def _trash_back(record: dict, places: list):
    """The line goes back with its paths made again from where its files are now, at its place by date."""
    line = dict(record["line"])
    for k, v in record["paths"].items():
        line[k] = str(trash.home(v))
    if record["song"]:
        line["song"] = str(trash.home(record["song"]))
    with LOCK:
        items = [i for i in _load() if i.get("id") != line["id"]]   # (a line that never left is replaced, not doubled)
        line.pop("lost", None)
        _claim(items, line["id"], line["output"])   # (its files are back at their path: nothing else names it now)
        made = str(line.get("created") or "")
        at = next((n for n, i in enumerate(items) if str(i.get("created") or "") > made), len(items))
        _write(items[:at] + [line] + items[at:])


trash.KINDS["cover"] = {"check": _trash_check, "free": lambda record: None, "back": _trash_back, "lock": LOCK}


def files_of(item: dict) -> list:
    return [Path(f) for f in (item.get("output"), item.get("converted_vocal"), item.get("converted_backing"))
            if f and str(f) != "None"]


def files_for(mark) -> list:
    """The files of the covers made for the guest with this mark (core/guest.py's index is made from these)."""
    from ..core import guest
    last = {}   # one path, one cover: a file is the last cover's that names it, whichever field names it
    for i in finished():
        for f in files_of(i):
            last[_key(f)] = (i, f)
    return [f for i, f in last.values() if guest.may(i, mark)]


def dirs_of(item: dict) -> list:
    """The cover's edit list and its snippets (frontman/edits.py), when it has them."""
    from . import edits
    d = edits.dir_of(item)
    return [d] if d is not None else []


def _stem_set_ids(stems) -> list:
    """The records' ids of the stem sets a cover used (each set's origin.json, beside its files), in order, once each."""
    out = []
    for p in (stems.values() if isinstance(stems, dict) else []):
        try:
            got = origin.id_of(json.loads((Path(p).parent / "origin.json").read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            got = None
        if got and got not in out:
            out.append(got)
    return out


def _song_source(song) -> dict:
    """The song a cover was made from, as its own description names it: its id, and its link when it came from one."""
    sid = Path(str(song or "")).stem
    try:
        m = json.loads((path("uploads_dir") / f"{sid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        m = {}
    url = m.get("source_url") if isinstance(m, dict) and isinstance(m.get("source_url"), str) else None
    return {"song": sid, "song_url": url}


def _voice_origin(name) -> str | None:
    from ..core.voices import get_voice
    try:
        return origin.id_of((get_voice(name).extra or {}).get("origin"))
    except Exception:   # noqa: BLE001 - a voice gone or unreadable: no id
        return None


def origin_facts(rec: dict, parent: dict | None = None) -> dict | None:
    """What a cover's record says, all but its id here (record() adds that): made now, on this PC, for whoever this
    work is for. parent: the cover it was edited from (frontman/edits.keep). None when it can't be made: the cover is
    recorded without one and gets one, recorded later, at the next start."""
    from ..core.config import CONFIG
    try:
        opts = rec.get("options") if isinstance(rec.get("options"), dict) else {}
        par = origin.id_of(parent.get("origin")) if isinstance(parent, dict) else None
        return {"by": origin.maker(jobs.mark()), "pc": origin.here(), "made": origin.utc(),
                "source": {**_song_source(rec.get("song")), "voice": rec.get("voice"), "voice_origin": _voice_origin(rec.get("voice")),
                           "backing_voice": opts.get("backing_voice") or None, "duet_voice": opts.get("duet_voice") or None,
                           "stems": _stem_set_ids(rec.get("stems")),
                           **({"edited_from": parent.get("id")} if isinstance(parent, dict) else {})},
                "engine": {"convert": "rvc", "pitch": Path(str(CONFIG["conversion"].get("rmvpe") or "")).stem,
                           "quality": opts.get("quality")},
                "files": [origin.file_fact(rec["output"], "cover")] if rec.get("output") else [],
                "parents": [par] if par else []}
    except Exception as e:   # noqa: BLE001 - never fails a cover
        tray.log(f"origin (covers): not recorded now: {type(e).__name__}: {e}")
        return None


def record(rec: dict, spare: tuple = (), parent: dict | None = None) -> dict:
    """Add a finished cover, then roll the recent tray (never raises: a failed roll-off must not fail the cover).
    spare: ids that don't roll off this time. parent: the cover it was edited from. Returns the stored item (with its
    new id)."""
    facts = origin_facts(rec, parent)   # (before the lock: its file's SHA-256 takes a moment)
    with LOCK:
        items = _load()
        by = jobs.mark()   # whose it is: a guest's mark, written with the line (never taken from the record handed in)
        rec = {**{k: v for k, v in rec.items() if k not in ("by", "lost", "origin")}, "id": new_id({i.get("id") for i in items}), **({"by": by} if by else {})}
        if facts is not None:
            try:
                rec["origin"] = origin.make("cover", item=rec["id"], **facts)
            except Exception as e:   # noqa: BLE001 - never fails a cover
                tray.log(f"origin (covers): not recorded now: {type(e).__name__}: {e}")
        if rec.get("output"):
            _claim(items, rec["id"], rec["output"])   # (a new cover's name was free: a line that still names it lost its file)
        _write(items + [rec])   # not an append: after a power cut the last line may be half written and would swallow this one
        try:
            roll_off(rec["id"], spare)
        except Exception as e:   # noqa: BLE001
            tray.log(f"roll-off (covers): failed, nothing removed: {type(e).__name__}: {e}")
        return rec


def _later_of(line: dict, known: dict) -> dict:
    """A cover's record from its line alone (core/origin.later)."""
    opts = line.get("options") if isinstance(line.get("options"), dict) else {}
    return origin.later("cover", by=origin.by_mark(line, known), item=line["id"], made=origin.utc_of_local(line.get("created")),
                        source={**_song_source(line.get("song")), "voice": line.get("voice"),
                                "backing_voice": opts.get("backing_voice") or None, "duet_voice": opts.get("duet_voice") or None,
                                **({"edited_from": line["edited_from"]} if isinstance(line.get("edited_from"), str) else {})},
                        engine={"quality": opts.get("quality")})


def backfill_origin() -> int:
    """Once: every line with no record gets one, recorded later, from the line alone: whose it is by its mark, its song,
    voice and time. A copy of the file is kept first (history.before-origin.jsonl, never written over); each line is
    checked to come back as the old line plus the one key, or nothing is written; a line with a record, even one that
    doesn't read, is left as it is. -> how many lines were given one."""
    from ..core import remote
    try:
        known = remote.guests()
    except Exception:   # noqa: BLE001 - a guest is then said by their mark only
        known = {}
    with LOCK:
        items = _load()
        if not any("origin" not in i for i in items):
            return 0
        out, n = [], 0
        for i in items:
            if "origin" in i or not (isinstance(i.get("id"), str) and ID.fullmatch(i["id"])):
                out.append(i)
                continue
            new = {**i, "origin": _later_of(i, known)}
            back = json.loads(json.dumps(new))
            back.pop("origin")
            if back != i:   # never write anything but the one new key
                return 0
            out.append(new)
            n += 1
        if not n:
            return 0
        f = _file()
        backup = f.with_name(BEFORE_ORIGIN)
        fsutil.guard(backup)
        if not backup.exists():
            shutil.copy2(f, backup)
        _write(out)
    tray.log(f"origin (covers): recorded later for {n} covers (a copy of the old file: {BEFORE_ORIGIN})")
    return n


def roll_off(new_id_: str, spare: tuple = ()) -> str | None:
    """After the cover `new_id_` finished: the one leaver of its maker's tray, if any, goes when it isn't kept (a
    tray per person: core/tray.py). Returns its id when something went. A guest's leaver goes to the trash."""
    from ..core import remote, storage
    with LOCK:
        items = finished()
        new = next((i for i in _load() if i.get("id") == new_id_), None)
        why = tray.refusal(new, jobs.mark(), remote.current_marks)
        if why:
            tray.log(f"roll-off (covers): nothing removed after {str(new_id_)[:40]!r}: {why}")
            return None
        mine = tray.whose(new)
        lv = tray.leaver(tray.of(items, mine))
        if lv is None or lv.get("id") in spare:
            return None
        assert lv.get("id") != new_id_ and not lv.get("kept"), "roll-off picked the new or a kept cover"
        if tray.whose(lv) != mine:
            tray.log(f"roll-off (covers): nothing removed after {new_id_}: {lv.get('id')} is in another tray")
            return None
        who = jobs.running_afar() or (trash.marked() if mine is not None else None)
        if mine is not None and who is None:   # (a guest's leaver never goes for good, so with no one to name it stays)
            tray.log(f"roll-off (covers): nothing removed after {new_id_}: a guest's cover leaves only for the trash")
            return None
        if mine is not None:
            bin_cover(lv["id"], who)
            tray.log(f"roll-off (covers): {lv['id']} went to the trash (a guest's tray holds that guest's latest {tray.TRAY_SIZE})")
            return lv["id"]
        if who is not None:   # made room for by work asked from afar: to the trash, never for good (core/trash.py)
            bin_cover(lv["id"], who)
            tray.log(f"roll-off (covers): {lv['id']} \"{lv.get('title') or Path(lv['output']).stem}\" went to the trash "
                     f"(the cover that took its place was asked from afar); the tray holds the latest {tray.TRAY_SIZE}")
            return lv["id"]
        within = [path("output_dir"), path("cache_dir") / "converted"]
        files = files_of(lv)
        try:
            storage.remove_files(files, within, dirs=dirs_of(lv))   # refuses everything (and removes nothing) if one path is out of bounds
        except Exception:
            if resolved_output(lv) is None:   # the cover itself went (a leftover was locked): its line would hide the rest forever
                remove_line(lv["id"])
            raise
        remove_line(lv["id"])
        tray.log(f"roll-off (covers): removed {lv['id']} \"{lv.get('title') or Path(lv['output']).stem}\" "
                 f"({', '.join(p.name for p in files)}); the tray holds the latest {tray.TRAY_SIZE}")
        return lv["id"]
