"""Where a thing came from (1.3.x; the maintainers' notes, contacts, 7b): every voice, cover, stem set and speech says,
once, who made it, on which PC, from what, with which engine and version, and when. Recorded on this PC only: nothing
here signs, shares or sends anything. Sharing between invited friends (2.0) builds on it without a migration.

The record, `origin`, is kept with the thing it describes:
    voice    models/voices/<name>/meta.json          extra.origin
    cover    output/history.jsonl                    the cover's line, key origin
    speech   output/speech/<id>.json                 key origin
    stems    cache/stems/<song>/<folder>/origin.json  (a stem set has no record of its own: this file is it)

{"v": 1, "kind": "voice" | "cover" | "speech" | "stems",
 "item": the thing's own id here (a cover's or speech's id, a stem set's folder under cache/stems), "" for a voice,
 "by": {"who": "owner" | "guest" | "unknown", "mark": a guest's (16 hex), "name": the owner's name for them then,
        "sub": the account, when this PC knew it},
 "pc": {"name": this PC's name then, "key": its public key from Remote (base64url), null before the first Link} | null,
 "from": what it was made from (the kind's own: how, song, voice, project, ...),
 "engine": {"app": UnderCover's version, ... the kind's own},
 "made": "YYYY-MM-DDTHH:MM:SSZ" | null, "recorded": "made" (written as it was made) | "later" (the one-time fill),
 "parents": [ids of the versions it came from: an edited cover names the cover it was edited from],
 "files": [{"role", "bytes", "sha256"}] (its defining files as made; none when recorded later),
 "id": SHA-256 (hex) of the canonical record without "id" and "sig"}
A "sig" key is left for 2.0, which signs the same bytes the id is taken from: adding it changes no id.

- Canonical bytes: sorted keys, no whitespace, UTF-8 (a voice pack's manifest is written the same way), so the id is
  the same on any PC. No floats with more than 2 decimals, so another language makes the same bytes.
- Recorded later never guesses: only what the thing's own record says (whose it is by its mark, its time, its song, its
  voice); everything else stays null. `pc` is null then: no record said where a thing was made.
- A record is read back as data (`read`): a wrong shape, more than MAX_BYTES, or an id that doesn't match its contents
  reads as no record at all, and the pages then say nothing about where the thing came from.
"""
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

V = 1
KINDS = ("voice", "cover", "speech", "stems")
WHO = ("owner", "guest", "unknown")
RECORDED = ("made", "later")
MAX_BYTES = 16384            # a record is a few hundred bytes; past this it isn't one
TEXT_MAX = 300               # a string in from / engine
LIST_MAX = 50                # items in a list in from / engine
KEYS_MAX = 30                # keys in a dict in from / engine
ID = re.compile(r"[0-9a-f]{64}")
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
SHA = re.compile(r"[0-9a-f]{64}")
_MARK = re.compile(r"[0-9a-f]{16}")


# ---------------------------------------------------------------- the record

def canonical(obj) -> bytes:
    """The one byte form the id is taken from (and a signature will cover): sorted keys, no whitespace, UTF-8."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def ident(o: dict) -> str:
    """A record's id: SHA-256 of its canonical bytes without "id" and "sig"."""
    return hashlib.sha256(canonical({k: v for k, v in o.items() if k not in ("id", "sig")})).hexdigest()


def utc(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def utc_of_local(text) -> str | None:
    """A record's own local time ("YYYY-MM-DD HH:MM[:SS]", as covers, speech and voices write it) in UTC, or None."""
    if not isinstance(text, str):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return utc(time.mktime(time.strptime(text.strip(), fmt)))
        except (ValueError, OverflowError):
            continue
    return None


def utc_of_epoch(t) -> str | None:
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t < 32503680000:
        return None
    return utc(float(t))


def _clean(v, depth: int = 0):
    """A value fit for from / engine: JSON's own types, strings and lists cut short, floats to 2 decimals."""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return round(v, 2) if v == v and abs(v) != float("inf") else None
    if isinstance(v, str):
        return v[:TEXT_MAX]
    if isinstance(v, Path):
        return str(v)[:TEXT_MAX]
    if depth >= 3:
        return None
    if isinstance(v, (list, tuple)):
        return [_clean(x, depth + 1) for x in list(v)[:LIST_MAX]]
    if isinstance(v, dict):
        return {str(k)[:60]: _clean(x, depth + 1) for k, x in list(v.items())[:KEYS_MAX]}
    return str(v)[:TEXT_MAX]


def file_fact(p, role: str) -> dict | None:
    """{role, bytes, sha256} of a file as it is now, or None when it isn't there."""
    try:
        p = Path(p)
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return {"role": role, "bytes": p.stat().st_size, "sha256": h.hexdigest()}
    except (OSError, TypeError, ValueError):
        return None


def here() -> dict:
    """This PC as a record names it: the name it goes by (the owner's name for it, else the machine's) and its public
    key from Remote, null before the first Link. Never makes a key."""
    from . import remote
    name, key = "", None
    try:
        name = remote.pc_name()
    except Exception:   # noqa: BLE001 - the name is only a label
        pass
    try:
        who = remote.identity()
        if who is not None:
            key = remote.b64u(who["public"])
    except Exception:   # noqa: BLE001 - no key is said as none
        key = None
    return {"name": str(name or "")[:80], "key": key}


def maker(mark) -> dict:
    """Who is making a thing: the owner (mark None) or the guest with this mark, with the account and name this PC
    knows them by; anything else is unknown."""
    from . import jobs, remote
    if mark is not None and not jobs.is_mark(mark):
        return {"who": "unknown"}
    try:
        acc = remote.account_of(mark)
    except Exception:   # noqa: BLE001 - who it is stays known without the account
        acc = {}
    if mark is None:
        return {"who": "owner", **({"sub": acc["sub"]} if acc.get("sub") else {})}
    return {"who": "guest", "mark": mark, **{k: acc[k] for k in ("name", "sub") if acc.get(k)}}


def make(kind: str, *, by: dict, source: dict, engine: dict, made: str | None, recorded: str = "made",
         item: str = "", pc: dict | None = None, files=(), parents=()) -> dict:
    """A record, its id taken last."""
    from . import about
    if kind not in KINDS or recorded not in RECORDED:
        raise ValueError(f"not a record: {kind}, {recorded}")
    o = {"v": V, "kind": kind, "item": str(item or "")[:200], "by": _clean(by), "pc": _clean(pc) if pc else None,
         "from": _clean(source or {}), "engine": {"app": about.VERSION, **_clean(engine or {})},
         "made": made, "recorded": recorded, "parents": [p for p in parents if isinstance(p, str) and ID.fullmatch(p)],
         "files": [f for f in files if f]}
    o["id"] = ident(o)
    return o


def now(kind: str, *, source: dict, engine: dict, item: str = "", files=(), parents=(), mark=None) -> dict:
    """The record of a thing made now, on this PC, for whoever this thread's work is for (core/jobs.mark)."""
    from . import jobs
    who = jobs.mark() if mark is None else mark
    return make(kind, by=maker(who), source=source, engine=engine, made=utc(), item=item, pc=here(),
                files=files, parents=parents)


def later(kind: str, *, by: dict, source: dict, engine: dict, made: str | None, item: str = "") -> dict:
    """The record of a thing made before records were kept: only what its own record says. engine's app is what that
    record says too: None, unless it named one."""
    o = make(kind, by=by, source=source, engine=engine, made=made, recorded="later", item=item)
    o["engine"]["app"] = (engine or {}).get("app")
    o["id"] = ident(o)
    return o


def by_mark(record: dict, known: dict | None = None) -> dict:
    """Who made a thing recorded later, by its own record's mark: no mark is the owner's (core/tray.whose); a guest
    by the name the owner gives them; a mark that can't be read is unknown."""
    from . import tray
    w = tray.whose(record)
    if w is None:
        return {"who": "owner"}
    if w is tray.NOBODY:
        return {"who": "unknown"}
    name = ((known or {}).get(w) or {}).get("label")
    return {"who": "guest", "mark": w, **({"name": name} if name else {})}


# ---------------------------------------------------------------- reading one back

def read(o) -> dict | None:
    """A stored record, checked; None for none, or for one that doesn't read (its shape, its size, its id)."""
    if not isinstance(o, dict):
        return None
    try:
        if len(canonical(o)) > MAX_BYTES:
            return None
    except (TypeError, ValueError):
        return None
    if o.get("v") != V or o.get("kind") not in KINDS or o.get("recorded") not in RECORDED:
        return None
    if not isinstance(o.get("id"), str) or not ID.fullmatch(o["id"]) or not isinstance(o.get("item"), str):
        return None
    by = o.get("by")
    if not isinstance(by, dict) or by.get("who") not in WHO:
        return None
    if by["who"] == "guest" and not (isinstance(by.get("mark"), str) and _MARK.fullmatch(by["mark"])):
        return None
    if any(k in by and not isinstance(by[k], str) for k in ("name", "sub")):
        return None
    pc = o.get("pc")
    if pc is not None and not (isinstance(pc, dict) and isinstance(pc.get("name", ""), str)
                               and (pc.get("key") is None or isinstance(pc.get("key"), str))):
        return None
    if not isinstance(o.get("from"), dict) or not isinstance(o.get("engine"), dict):
        return None
    if o.get("made") is not None and not (isinstance(o["made"], str) and STAMP.fullmatch(o["made"])):
        return None
    if not isinstance(o.get("parents"), list) or not all(isinstance(p, str) and ID.fullmatch(p) for p in o["parents"]):
        return None
    if not isinstance(o.get("files"), list) or not all(
            isinstance(f, dict) and isinstance(f.get("role"), str) and isinstance(f.get("sha256"), str)
            and SHA.fullmatch(f["sha256"]) and isinstance(f.get("bytes"), int) and not isinstance(f["bytes"], bool)
            for f in o["files"]):
        return None
    if ident(o) != o["id"]:
        return None
    return o


def id_of(o) -> str | None:
    """A stored record's id when it reads, else None."""
    o = read(o)
    return o["id"] if o else None


# ---------------------------------------------------------------- what SafeHouse says

def _host(url) -> str:
    try:
        h = urlsplit(url).hostname or ""
    except ValueError:
        h = ""
    return h[4:] if h.startswith("www.") else h


def _text(v, n: int = 80) -> str:
    return v.strip()[:n] if isinstance(v, str) else ""


def said(o, known: dict | None = None) -> dict | None:
    """What SafeHouse shows of a record: {line: one plain sentence (basic), deep: the detail (Deep Cover), id, later}.
    known: core/remote.guests(), so a guest is said by the name the owner gives them now. None: no record that reads."""
    o = read(o)
    if o is None:
        return None
    by, src, eng, pc = o["by"], o["from"], o["engine"], o.get("pc") or {}
    later = o["recorded"] == "later"
    if by["who"] == "owner":
        person = "you"
    elif by["who"] == "guest":
        person = _text(((known or {}).get(by["mark"]) or {}).get("label")) or _text(by.get("name")) or "a guest"
    else:
        person = ""
    on = f" on {_text(pc.get('name'))}" if _text(pc.get("name")) else ""
    app = _text(eng.get("app"), 20)
    with_ = f", with UnderCover {app}" if app and not later else ""
    how = src.get("how")
    kind = o["kind"]
    verb = "Trained" if kind == "voice" else "Separated" if kind == "stems" else "Edited" if o["parents"] else "Made"
    if kind == "voice" and how == "downloaded":
        line = f"Downloaded{' from ' + _host(src.get('url')) if _host(src.get('url')) else ''}. Who made it isn't recorded."
    elif kind == "voice" and how == "file":
        line = "Added from a file. Who made it isn't recorded."
    elif kind == "voice" and how == "pack":
        line = "Opened from a voice pack. Who made it isn't recorded."
    elif kind == "voice" and how == "shipped":
        line = "Comes with UnderCover."
    elif kind == "voice" and how != "trained":
        line = "Added to UnderCover. Who made it isn't recorded."
    elif not person:
        line = "Made before UnderCover recorded who made things." if later else f"{verb}{on}{with_}."
    else:
        line = f"{verb} by {person}{on}{with_}" + (" (recorded later)." if later else ".")
    deep = []
    if kind == "voice":
        deep += [f"RVC {eng['version']}" if _text(eng.get("version"), 8) else "",
                 f"{eng['sr'] / 1000:g} kHz" if isinstance(eng.get("sr"), int) and eng["sr"] > 0 else "",
                 f"epoch {eng['epoch']}" if isinstance(eng.get("epoch"), int) else ""]
    elif kind == "cover":
        n = len(src["stems"]) if isinstance(src.get("stems"), list) else 0
        deep += ["RVC" if eng.get("convert") == "rvc" else "", f"pitch {_text(eng.get('pitch'), 30)}" if _text(eng.get("pitch")) else "",
                 f"from {n} stem set{'s' if n != 1 else ''}" if n else ""]
    elif kind == "speech":
        deep += [_text(eng.get("engine"), 40) or ("Reader" if eng.get("mode") == "reader" else ""),
                 f"Reader {_text(eng.get('reader'), 40)}" if eng.get("mode") == "reader" and _text(eng.get("reader")) else ""]
    elif kind == "stems":
        deep += [_text(eng.get("model"), 80) or _text(eng.get("folder"), 80),
                 f"overlap {eng['overlap']}" if isinstance(eng.get("overlap"), int) else ""]
    deep += [f"UnderCover {app}" if app else "",
             f"PC key {pc['key'][:8]}…" if isinstance(pc.get("key"), str) and pc["key"] else "",
             "recorded later from its own record, nothing guessed" if later else "",
             f"from {len(o['parents'])} earlier version{'s' if len(o['parents']) != 1 else ''}" if o["parents"] else ""]
    return {"line": line, "deep": " · ".join(x for x in deep if x), "id": o["id"], "later": later}
