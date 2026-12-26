"""UnderCover Remote on the PC: this PC's link, and who may come in through it (the maintainers' notes, Remote).

Remote lets the owner, and later the friends they invite, reach this PC from a web page through a relay that can't
read what passes. Nothing here talks to the network: this is the record and its rules. core/remotelink.py is the
connection, app/remote_api.py the routes.

remote.json, beside the settings file:
    on           Remote switched on (off: no connection to the relay at all)
    full_rights  "Owner's full rights from afar" (on by default; from afar it can only be switched off)
    profile      the host this PC is linked to: its site, its relay, and the public keys (by kid) its relay signs
                 enrolment assertions with. The PC trusts only the profile its owner linked.
    pcid, secret, key   this PC's name at the relay (128 random bits), the secret it shows the relay, and its own
                 X25519 private key, which never leaves this file. A browser learns the public half from the link.
    owner        the account (the login's `sub`) that linked this PC
    people       each person: sub, label, owner, groups, may_add, invited_by, and their devices (public key, name,
                 when added, which device added it, last used)
    codes        outstanding single-use codes, hashed: Link (the owner), Add a device (the minter's own account)
    asks_closed  the owner said "It isn't me" to a browser that asked: none may ask until the owner allows it again
    pass         the relay's pass for this PC (30 days), so a reconnect doesn't show the secret again

A device is its X25519 public key: a known key is in, with its person's rights; an unknown one may only enrol, with a
code this PC minted and the relay's signed word on who is asking (an assertion: Ed25519, a pinned kid, for this PC and
this device key only, five minutes). The relay's operator can sign an assertion for anyone, but without a code minted
here it opens nothing, and a code never passes the relay in the clear.

Or it asks (the maintainers' notes, Remote, Approving a new browser): a browser signed in to the owner's account that
nobody gave a code sends an ask, both ends work out the same six-digit number, and the owner types the number the new
browser shows on this PC or on a device of theirs that is already in. Only then is its key added. The number comes from
the handshake's hash and two random parts, this PC's committed to before it sees the browser's, so a relay that puts
itself in between makes the two ends' numbers differ, with one guess in a million per ask. An ask waits in memory only.

In test mode (storage.ALLOWED_ROOTS) the file is only written inside the test's folders, and only there may a profile
point at this machine over plain http (a stand-in relay).

The staging switch (`chosen_host`): a test copy whose config says `[remote] host = '<file>'` links to the host that
file describes (the maintainers' staging copy of the site and relay, with its own signing key) and may reach that one
relay on the internet. Only in test mode: a release never reads the key, and pins only HOME.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import config, fsutil

# The default host. keys: the relay's Ed25519 signing keys this app takes for it, by kid (the public x, base64url).
# Exactly these and no other: a proof of who someone is or a site list signed by anything else is refused for the
# default host, whatever a stored record or a handed-in profile names. A new key for the relay is a new version of
# this app (the old one kept beside it while both are in use).
HOME = {"name": "goundercover", "site": "https://goundercover.app", "relay": "https://goundercover.app/relay",
        "keys": {"uc-enrol-goundercover-1": "y-wmdMgyWkN3FFkzGBAWRTg8GtHId5vVEdENpHVO8pw"}}
RETIRED = ("https://undercover.catcave.gg",)   # the default host's earlier address, before the site's own domain
LINK_S = 600            # a Link code
DEVICE_CODE_S = 600     # an Add a device code
MAX_DEVICES = 5         # per person
CODES_PER_HOUR = 3      # Add a device codes, per person
MAX_CODES = 16          # outstanding at once, all kinds
ASSERT_MAX_S = 300      # an assertion's whole life (exp - iat)
SKEW_S = 60             # this PC's clock against the relay's
MAX_JWS = 2048
MAX_SITES = 8           # a relay's site list
SITES_FRESH_S = 86400   # ... signed at most this long ago
USED_EVERY = 300        # write "last used" at most this often (s)
GROUPS = ("make", "library", "voices", "tidy")
OPEN_GROUPS = ("make",)  # ... of which an invite can give these today. The others aren't built: a group outside this
#                          set is never taken from a request, a code or the file
INVITE_S = 86400        # an invite
INVITES_PER_HOUR = 3
MAX_PEOPLE = 8          # on a PC, the owner included; an invite that is still out counts as a person
ASK_S = 600             # a new browser's ask waits this long for its number
MAX_ASKS = 2            # asks waiting at once
ASKS_PER_HOUR = 6
ASK_TRIES = 3           # wrong numbers, and the ask is over
MAX_RETIRED = 256       # the pids of people who were removed, remembered so none is given twice

_SUB = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_PCID = re.compile(r"[0-9a-f]{32}")
_PID = re.compile(r"[0-9a-f]{16}")   # a guest's mark on what they make (never the account id, which stays in this file)
_B64U = re.compile(r"[A-Za-z0-9_-]*")
_KID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_HOST = re.compile(r"(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*")
_UNSEEN = re.compile(r"[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]")

_LOCK = threading.RLock()
_STATE: dict = {}
_FILE: list = [None]         # the file _STATE was read from, and its version on disk
_UNREADABLE: list = [None]   # a version of remote.json that couldn't be read: never saved over
_MINTED: dict = {}           # sub -> when its Add a device codes were minted (memory: the hourly rule)
_USED_AT: dict = {}          # device id -> when "last used" was last written
_ASKS: dict = {}             # ask id -> a new browser's ask (memory only: a restart forgets them)
_ASKED: list = []            # when the last asks came in (the hourly rule)


class RemoteError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text: str) -> bytes:
    if not isinstance(text, str) or not _B64U.fullmatch(text) or len(text) % 4 == 1:
        raise RemoteError("not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError as e:
        raise RemoteError("not base64url") from e


def sha256hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def device_id(public_key: bytes) -> str:
    return sha256hex(public_key)[:12]


def clean_name(name, fallback: str = "") -> str:
    """A label as it is shown: no control or direction characters, 40 characters."""
    s = _UNSEEN.sub("", name if isinstance(name, str) else "").strip()[:40]
    return s or fallback


# ------------------------------------------------------------------------------------------------ the file
OFFERED = True    # Remote's card and Link. A release that hides them flips this, with its check (u_remote_card): a PC
#                   that is linked already keeps its card then; a test copy always has it (it only ever reaches a relay
#                   on its own machine, or its staging switch's: chosen_host).
NOT_OFFERED_WHY = "UnderCover Remote isn't part of this release yet."


def offered() -> bool:
    if OFFERED or _test_mode() or linked():
        return True
    return _UNREADABLE[0] is not None   # (a record that can't be read may be a linked PC's: its card says why Remote is off)


SHARING = True    # Inviting people. Every part built and reviewed; off, no invite is made and none is taken (a
#                   release that holds sharing back flips this and its checks).
NO_SHARING_WHY = "Inviting people isn't part of this release yet."
NOT_SHARED = "This PC isn't shared with this account."


def pc_name() -> str:
    """What this PC is called on a visitor's screen: said only to a device that is let in (HELLO). The owner's own
    name for it (set_name), else the machine's."""
    import socket
    with _LOCK:
        given = _load().get("name")
    if given:
        return given
    try:
        return clean_name(socket.gethostname(), "UnderCover PC")
    except OSError:
        return "UnderCover PC"


def set_name(name):
    """The owner's name for this PC (40 characters, shown as text); nothing: the machine's name again."""
    with _LOCK:
        st = _edit()
        new = clean_name(name) or None
        if st.get("name") != new:
            st["name"] = new
            _save()


def state_file() -> Path:
    return Path(config.CONFIG_FILE).with_name("remote.json")


def _test_mode() -> bool:
    from . import storage
    return storage.ALLOWED_ROOTS is not None


def _file_key(f: Path):
    try:
        st = f.stat()
        return (f, st.st_mtime_ns, st.st_size)
    except OSError:
        return (f, None, None)


def _blank() -> dict:
    return {"version": 1, "on": False, "full_rights": True, "profile": json.loads(json.dumps(HOME)), "pcid": None,
            "secret": None, "key": None, "owner": None, "people": [], "codes": [], "pass": None, "sites": None, "site": None,
            "name": None, "retired": [], "names": {}, "asks_closed": False}


def _address(v, site: bool) -> str | None:
    """An https address with a host name and no login, query or fragment (a site: nothing after the host either) ->
    the one way this app writes it: the host in lower case, no port that is the default anyway, no last slash. None
    for anything else. So two spellings of one host are one host wherever addresses are compared, and a list of
    sites (which must be written this way already) holds nothing that only looks like a host. Plain http to this
    machine only in test mode."""
    try:
        ok = isinstance(v, str) and len(v) <= 200 and not _UNSEEN.search(v) and v.isascii() and not re.search(r"\s", v)
        u = urlsplit(v) if ok else None
        port = u.port if u is not None else None   # (a port that isn't a number raises here)
    except ValueError:
        u = port = None
    host = (u.hostname or "") if u else ""
    local = bool(u) and u.scheme == "http" and host == "127.0.0.1" and _test_mode()
    if (not u or not (u.scheme == "https" or local) or not _HOST.fullmatch(host) or u.username or u.password or "@" in u.netloc
            or u.query or u.fragment or "?" in v or "#" in v or port == 0):
        return None
    if site and u.path not in ("", "/"):
        return None
    if port == (443 if u.scheme == "https" else 80):
        port = None
    return f"{u.scheme}://{host}{'' if port is None else f':{port}'}{u.path.rstrip('/')}"


def clean_profile(p) -> dict:
    """A host's profile, checked: an https site (an origin, nothing after the host) and an https relay address, and
    the relay's Ed25519 public keys by kid. Plain http to this machine only in test mode."""
    if not isinstance(p, dict):
        raise RemoteError("That host's profile can't be read.")
    out = {"name": clean_name(p.get("name"), "a host")}
    for field in ("site", "relay"):
        v = _address(p.get(field), site=field == "site")
        if v is None:
            if field == "site" and _address(p.get(field), site=False) is not None:
                raise RemoteError("That host's site must be an address with nothing after the host.")
            raise RemoteError(f"That host's {field} address must be an https address.")
        out[field] = v
        if field == "site" and (v == HOME["site"] or v in RETIRED):
            # the default host, wherever the profile came from (the record, or a host handed in at Link): its relay
            # address and its keys are the app's own, so a pin an update changes reaches every PC, and a stored copy
            # can't keep an old key or name another relay for it. Only a host the owner chose keeps what was stored.
            return json.loads(json.dumps(HOME))
    keys = p.get("keys")
    if not isinstance(keys, dict) or not 1 <= len(keys) <= 4:
        raise RemoteError("That host's profile has no signing keys.")
    out["keys"] = {}
    for kid, x in keys.items():
        if not isinstance(kid, str) or not _KID.fullmatch(kid) or not isinstance(x, str) or len(x) != 43 or len(unb64u(x)) != 32:
            raise RemoteError("That host's profile has a signing key that can't be read.")
        out["keys"][kid] = x
    return out


HOST_FILE_MAX = 4096


def chosen_host() -> dict | None:
    """The staging switch: the host a test copy's config names ([remote] host, an absolute path to a profile file:
    name, site, relay, keys), checked like any other profile -> that profile, or None when none is named. Never the
    default host (a file naming goundercover.app would be read as the app's own pin anyway): a switch that names it is
    refused. Outside test mode always None, whatever the config says: a release links only to HOME."""
    if not _test_mode():
        return None
    named = (config.CONFIG.get("remote") or {}).get("host")
    if named in (None, ""):
        return None
    # (a path on this machine: a network share's, \\host\share or //host/share, would reach another machine to read it)
    f = Path(named) if isinstance(named, str) and not named.startswith(("\\", "//")) and "\0" not in named else None
    if f is None or not f.is_absolute():
        raise RemoteError("The staging switch ([remote] host) must be the full path of a profile file on this PC.")
    try:
        with open(f, "rb") as fh:
            raw = fh.read(HOST_FILE_MAX + 1)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= HOST_FILE_MAX else None
    except (OSError, UnicodeDecodeError, ValueError):
        data = None
    if not isinstance(data, dict):
        raise RemoteError("The staging switch's profile file can't be read.")
    live = {urlsplit(a).hostname for a in (HOME["site"], HOME["relay"], *RETIRED)}
    relay = _address(data.get("relay"), site=False)
    if _address(data.get("site"), site=True) in (HOME["site"], *RETIRED) or (relay and urlsplit(relay).hostname in live):
        # (its site or its relay: a test copy never reaches the live relay, whatever a profile file says)
        raise RemoteError("The staging switch names the live host; it is only for another one.")
    return clean_profile(data)


def _clean_state(data: dict) -> dict:
    st = _blank()
    st["on"], st["full_rights"] = bool(data.get("on")), data.get("full_rights") is not False
    st["name"] = clean_name(data.get("name")) or None
    st["asks_closed"] = data.get("asks_closed") not in (None, False)   # (anything unreadable here: closed)
    try:
        st["profile"] = clean_profile(data.get("profile"))
    except RemoteError:
        pass   # (the default host)
    if (isinstance(data.get("pcid"), str) and _PCID.fullmatch(data["pcid"]) and isinstance(data.get("secret"), str)
            and re.fullmatch(r"[0-9a-f]{32}", data["secret"]) and isinstance(data.get("key"), str)):
        try:
            if len(unb64u(data["key"])) == 32:
                st["pcid"], st["secret"], st["key"] = data["pcid"], data["secret"], data["key"]
        except RemoteError:
            pass
    st["retired"] = [x for x in data.get("retired") or [] if isinstance(x, str) and _PID.fullmatch(x)][-MAX_RETIRED:]   # (kept
    #   through Unlink, when there is no identity: what those people made is still on the disk under these marks)
    names = data.get("names") if isinstance(data.get("names"), dict) else {}   # what the owner called each of them (guests())
    st["names"] = {m: clean_name(names[m]) for m in st["retired"] if isinstance(names.get(m), str) and clean_name(names[m])}
    if st["pcid"] is None:   # no identity, so nobody is enrolled against it
        return st
    for p in data.get("people") or []:
        if not isinstance(p, dict) or not isinstance(p.get("sub"), str) or not _SUB.fullmatch(p["sub"]):
            continue
        devices = []
        for d in p.get("devices") or []:
            if isinstance(d, dict) and isinstance(d.get("key"), str) and _HEX64.fullmatch(d["key"]):
                devices.append({"id": device_id(bytes.fromhex(d["key"])), "key": d["key"], "name": clean_name(d.get("name"), "a device"),
                                "added": float(d.get("added") or 0), "added_by": str(d.get("added_by") or "pc")[:12],
                                "used": float(d.get("used") or 0)})
        st["people"].append({"sub": p["sub"], "label": clean_name(p.get("label"), "someone"), "owner": False,
                             "groups": [g for g in p.get("groups") or [] if g in OPEN_GROUPS], "may_add": p.get("may_add") is not False,
                             "invited_by": (str(p["invited_by"])[:12] if p.get("invited_by") else None),
                             "added": float(p.get("added") or 0), "devices": devices[:MAX_DEVICES],
                             "pid": p.get("pid") if isinstance(p.get("pid"), str) and _PID.fullmatch(p["pid"]) else None,
                             "account": clean_name(p.get("account")) or None})
    owner = data.get("owner")
    if isinstance(owner, str) and any(p["sub"] == owner for p in st["people"]):
        st["owner"] = owner
        for p in st["people"]:
            p["owner"] = p["sub"] == owner
    marks = set(st["retired"])   # one pid, one person: the owner has none, and one that is retired or taken is no pid
    for p in st["people"]:       # (a guest left without one keeps their place on the card and reaches nothing)
        if p["owner"] or p["pid"] in marks:
            p["pid"] = None
        marks.add(p["pid"])
    seen = set()   # a device is asked after by its id: one device per id, the owner's first, then as listed
    for p in sorted(st["people"], key=lambda p: not p["owner"]):
        keep = [d for d in p["devices"] if not (d["id"] in seen or seen.add(d["id"]))]
        p["devices"][:] = keep
    for c in data.get("codes") or []:
        if (isinstance(c, dict) and isinstance(c.get("hash"), str) and _HEX64.fullmatch(c["hash"]) and c.get("kind") in ("link", "device", "invite")
                and isinstance(c.get("until"), (int, float))):
            code = {"hash": c["hash"], "kind": c["kind"], "until": float(c["until"]), "sub": c.get("sub") if isinstance(c.get("sub"), str) else None,
                    "by": str(c.get("by") or "pc")[:12]}
            if c["kind"] == "invite":   # an invite carries who it is for, what it gives and the mark its person will have
                groups = c.get("groups") if isinstance(c.get("groups"), list) else None
                if (not groups or any(g not in OPEN_GROUPS for g in groups) or not clean_name(c.get("label"))
                        or not isinstance(c.get("pid"), str) or not _PID.fullmatch(c["pid"]) or c["pid"] in marks):
                    continue
                marks.add(c["pid"])
                code.update(sub=None, label=clean_name(c["label"]), groups=sorted(set(groups)), pid=c["pid"])
            st["codes"].append(code)
    ps = data.get("pass")
    if isinstance(ps, dict) and isinstance(ps.get("jws"), str) and len(ps["jws"]) <= MAX_JWS and isinstance(ps.get("until"), (int, float)):
        st["pass"] = {"jws": ps["jws"], "until": float(ps["until"])}
    _clean_sites(st, data)
    return st


def _clean_sites(st: dict, data: dict):
    """The relay's site list as this PC kept it, and the owner's pick from it (both dropped if they can't be read, or
    if the list is no longer its profile's: _sites)."""
    kept = data.get("sites")
    if (isinstance(kept, dict) and type(kept.get("v")) is int and kept["v"] >= 1 and isinstance(kept.get("list"), list)
            and 1 <= len(kept["list"]) <= MAX_SITES and all(_address(s, site=True) == s for s in kept["list"])
            and len(set(kept["list"])) == len(kept["list"]) and isinstance(kept.get("kid"), str) and isinstance(kept.get("relay"), str)):
        st["sites"] = {"list": list(kept["list"]), "v": kept["v"], "at": float(kept.get("at") or 0) if isinstance(kept.get("at"), (int, float)) else 0.0,
                       "kid": kept["kid"], "relay": kept["relay"]}
        if _sites(st) is None:
            st["sites"] = None
    if isinstance(data.get("site"), str) and st["sites"] and data["site"] in st["sites"]["list"]:
        st["site"] = data["site"]


def _sites(st: dict) -> dict | None:
    """The kept site list, while it is still its profile's: signed by a key the profile pins today and asked of the
    relay the profile names today. A list never outlives its key or its relay: when the app's own pin for the default
    host changes, or the record's profile does, what the earlier key said about where links lead is gone with it (and
    so is its number, which a later key's lists are not measured against)."""
    kept = st["sites"]
    if kept and kept.get("kid") in st["profile"]["keys"] and kept.get("relay") == st["profile"]["relay"]:
        return kept
    return None


def _load() -> dict:
    f = state_file()
    key = _file_key(f)
    if _FILE[0] != key:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not an object")
            fresh = _clean_state(data)
            _UNREADABLE[0] = None
        except FileNotFoundError:
            fresh, _UNREADABLE[0] = _blank(), None
        except Exception:   # noqa: BLE001 - half-written, or edited by hand into something else (a word where a number
            #                 goes): Remote stays off, nobody is in, and the file is never saved over
            _UNREADABLE[0], _FILE[0] = key, key
            _STATE.clear()
            _STATE.update(_blank())
            return _STATE
        _STATE.clear()
        _STATE.update(fresh)
        _FILE[0] = key
    now = time.time()
    _STATE["codes"] = [c for c in _STATE["codes"] if c["until"] > now]
    return _STATE


def _may_save():
    from . import storage
    f = state_file()
    if storage.ALLOWED_ROOTS is not None and not any(storage._inside(f, r) for r in storage.ALLOWED_ROOTS):
        raise RemoteError(f"Test mode: {f} is outside the test's folders.", 500)
    if _UNREADABLE[0] is not None and _file_key(f) == _UNREADABLE[0]:
        raise RemoteError(f"Remote's settings file can't be read ({f}). Fix it or delete it, then try again.", 500)


def _edit() -> dict:
    """The state, to change it: refused before anything changes when it couldn't be saved (a file that can't be read is
    never saved over; a test never writes outside its folders)."""
    st = _load()
    _may_save()
    return st


def _save():
    _may_save()
    f = state_file()
    fsutil.write_text(f, json.dumps(_STATE, indent=1))
    _FILE[0] = _file_key(f)


def forget_cache():
    """For the tests: read the file again."""
    with _LOCK:
        _FILE[0] = None
        _MINTED.clear()
        _USED_AT.clear()
        _ASKS.clear()
        _ASKED.clear()


# ------------------------------------------------------------------------------------------------ the link
def enabled() -> bool:
    with _LOCK:
        return bool(_load()["on"])


def set_enabled(on: bool):
    with _LOCK:
        st = _edit()
        if st["on"] != bool(on):
            st["on"] = bool(on)
            _save()
        if not on:
            _ASKS.clear()


def linked() -> bool:
    with _LOCK:
        return _load()["owner"] is not None


def linking() -> bool:
    """A Link code is out: the owner may be opening it now."""
    with _LOCK:
        return any(c["kind"] == "link" for c in _load()["codes"])


def profile() -> dict:
    with _LOCK:
        return json.loads(json.dumps(_load()["profile"]))


def identity() -> dict | None:
    """This PC at the relay: {pcid, secret, key (the 32 private bytes), public (the 32 public bytes)}, or None before
    the first Link."""
    with _LOCK:
        st = _load()
        if st["pcid"] is None:
            return None
        pcid, secret, raw = st["pcid"], st["secret"], unb64u(st["key"])
    from . import noise
    return {"pcid": pcid, "secret": secret, "key": raw, "public": noise.public_bytes(noise.private_key(raw))}


def _mint(st: dict, kind: str, seconds: int, sub: str | None, by: str, **more) -> tuple[str, float]:
    if len(st["codes"]) >= MAX_CODES:
        st["codes"] = sorted(st["codes"], key=lambda c: c["until"])[-(MAX_CODES - 1):]
    code, until = secrets.token_bytes(16), time.time() + seconds
    st["codes"].append({"hash": sha256hex(code), "kind": kind, "until": until, "sub": sub, "by": by, **more})
    return b64u(code), until


def link_code(host: dict | None = None) -> dict:
    """Link to Discord, at the PC: this PC's identity (made the first time) and a Link code -> {url, until}. The
    address's fragment carries the pcid, this PC's public key, the code and the secret's hash; a browser never sends a
    fragment to a server. host: another host's profile, only while no one is linked."""
    from . import noise
    with _LOCK:
        st = _edit()
        if host is not None:
            if st["owner"] is not None:
                raise RemoteError("This PC is linked already. Unlink it first to link it to another host.", 409)
            new = clean_profile(host)
            if new != st["profile"]:
                st["profile"], st["pcid"], st["codes"] = new, None, []
                st["sites"] = st["site"] = None   # (another relay's list)
        if st["pcid"] is None:
            st["pcid"], st["secret"] = secrets.token_hex(16), secrets.token_hex(16)
            st["key"] = b64u(noise.private_bytes(noise.private_key()))
            st["pass"] = None
        st["codes"] = [c for c in st["codes"] if c["kind"] != "link"]   # one Link code at a time
        code, until = _mint(st, "link", LINK_S, None, "pc")
        _save()
        pub = noise.public_bytes(noise.private_key(unb64u(st["key"])))
        url = f"{_site(st)}/link#{st['pcid']}.{b64u(pub)}.{code}.{sha256hex(st['secret'].encode('ascii'))}"
        return {"url": url, "until": until}


def device_code(sub: str, by: str) -> dict:
    """Add a device: a code that enrols one more device for the SAME account, with that person's existing rights and
    nothing more -> {url, until}. by: the device that asked ("pc" at the PC). Three an hour per person; five devices."""
    from . import noise
    with _LOCK:
        st = _edit()
        p = _person(st, sub)
        if p is None or st["pcid"] is None:
            raise RemoteError("That person isn't on this PC.", 404)
        if by != "pc":
            if _device(st, by) is None or _device(st, by)[0] is not p:
                raise RemoteError("Only your own devices can add a device for you.", 403)
            if not p["owner"] and not p["may_add"]:
                raise RemoteError("The owner has switched off adding your own devices.", 403)
        if len(p["devices"]) >= MAX_DEVICES:
            raise RemoteError(f"That's {MAX_DEVICES} devices already. Remove one first.", 409)
        now = time.time()
        made = [t for t in _MINTED.get(sub, []) if now - t < 3600]
        if len(made) >= CODES_PER_HOUR:
            raise RemoteError("Three codes an hour is the limit. Try again later.", 429)
        _MINTED[sub] = made + [now]
        code, until = _mint(st, "device", DEVICE_CODE_S, sub, by)
        _save()
        pub = noise.public_bytes(noise.private_key(unb64u(st["key"])))
        return {"url": f"{_site(st)}/link#{st['pcid']}.{b64u(pub)}.{code}", "until": until}


def _marks(st: dict) -> set:
    """Every pid that is someone's, was someone's, or waits in an invite."""
    return ({p["pid"] for p in st["people"] if p.get("pid")} | set(st["retired"])
            | {c["pid"] for c in st["codes"] if c["kind"] == "invite"})


def current_marks() -> set:
    """The marks of the guests who may come in now. The owner has none, and a mark that was retired is not one."""
    with _LOCK:
        return {p["pid"] for p in _load()["people"] if p.get("pid")}


def _retire(st: dict, people):
    """These people's marks are nobody's again, ever. The owner's name for each is kept with its mark: what they made
    stays on this PC, and is still said to be theirs."""
    gone = {p["pid"]: p["label"] for p in people if p.get("pid")}
    st["retired"] = (st["retired"] + [x for x in gone if x not in st["retired"]])[-MAX_RETIRED:]
    st["names"] = {m: n for m, n in {**st["names"], **gone}.items() if m in st["retired"]}


def guests() -> dict:
    """Every guest this PC knows by their mark, for the owner's own lists: {mark: {label, here}}. here: they are a person
    on this PC now; one who was removed keeps the name the owner gave them."""
    with _LOCK:
        st = _load()
        return {**{m: {"label": n, "here": False} for m, n in st["names"].items()},
                **{p["pid"]: {"label": p["label"], "here": True} for p in st["people"] if p.get("pid")}}


def account_of(mark=None) -> dict:
    """Who a thing's maker is to this PC, for its record (core/origin.py): for None the owner ({"sub"} once linked);
    for a guest's mark {"sub", "name"} while they are a person here, {"name"} once removed (the owner's name for them is
    kept with the mark); nothing for a mark this PC doesn't know."""
    with _LOCK:
        st = _load()
        if mark is None:
            return {"sub": st["owner"]} if isinstance(st["owner"], str) and st["owner"] else {}
        p = next((p for p in st["people"] if p.get("pid") == mark), None)
        if p is not None:
            return {"sub": p["sub"], "name": p["label"]}
        return {"name": st["names"][mark]} if mark in st["names"] else {}


def invite_code(label, groups=("make",), by: str = "pc") -> dict:
    """Invite someone: a link that makes whoever opens it and signs in a guest on this PC, with these groups and the
    owner's name for them -> {url, until, id}. Single use, a day. by: "pc", or the owner's device that asked. Three an
    hour; eight people on a PC with the invites still out."""
    from . import noise
    if not SHARING:
        raise RemoteError(NO_SHARING_WHY, 409)
    name = clean_name(label)
    if not name:
        raise RemoteError("Give them a name first, so you know whose work is whose.", 400)
    if not isinstance(groups, (list, tuple)) or not groups or any(g not in OPEN_GROUPS for g in groups):   # (never an
        raise RemoteError("An invite can't give that.", 400)                                               # invite to nothing)
    with _LOCK:
        st = _edit()
        if st["owner"] is None or st["pcid"] is None:
            raise RemoteError("Link this PC first.", 409)
        if by != "pc" and (_device(st, by) is None or not _device(st, by)[0]["owner"]):
            raise RemoteError("Only the owner invites people.", 403)
        now = time.time()
        out = [c for c in st["codes"] if c["kind"] == "invite" and c["until"] > now]
        if len(st["people"]) + len(out) >= MAX_PEOPLE:
            raise RemoteError(f"That's {MAX_PEOPLE} people, counting the invites still out. Remove someone or cancel an invite first.", 409)
        made = [t for t in _MINTED.get("invite", []) if now - t < 3600]
        if len(made) >= INVITES_PER_HOUR:
            raise RemoteError("Three invites an hour is the limit. Try again later.", 429)
        pid = secrets.token_hex(8)
        while pid in _marks(st):
            pid = secrets.token_hex(8)
        _MINTED["invite"] = made + [now]
        st["codes"] = [c for c in st["codes"] if c["kind"] != "invite" or c["until"] > now]   # (an invite that ran out frees its mark)
        code, until = _mint(st, "invite", INVITE_S, None, by, label=name, groups=sorted(set(groups)), pid=pid)
        _save()
        pub = noise.public_bytes(noise.private_key(unb64u(st["key"])))
        return {"url": f"{_site(st)}/link#{st['pcid']}.{b64u(pub)}.{code}", "until": until, "id": st["codes"][-1]["hash"][:12]}


def cancel_invite(invite_id: str | None = None) -> int:
    """Cancel an invite that is still out (id: as public() names it), or all of them -> how many."""
    if invite_id is not None and not isinstance(invite_id, str):
        raise RemoteError("That isn't an invite.", 400)
    with _LOCK:
        st = _edit()
        gone = [c for c in st["codes"] if c["kind"] == "invite" and (invite_id is None or c["hash"][:12] == invite_id)]   # (the id is no secret: the card shows it)
        st["codes"] = [c for c in st["codes"] if c not in gone]
        _save()
        return len(gone)


def unlink() -> dict | None:
    """Unlink, at the PC only: everyone is dropped and this PC's identity is thrown away (the next Link makes a new
    pcid, secret and key). -> what the relay needs to forget the old one ({pcid, secret, profile}), or None."""
    with _LOCK:
        st = _edit()
        old = {"pcid": st["pcid"], "secret": st["secret"], "profile": st["profile"]} if st["pcid"] else None
        _retire(st, st["people"])   # (what they made is still on the disk, under those marks)
        keep = {"on": st["on"], "full_rights": True, "profile": st["profile"], "name": st["name"], "retired": st["retired"], "names": st["names"]}   # (not
        #         the relay's site list or the pick from it: the next Link starts from the site the profile pins, and asks again)
        st.clear()
        st.update(_blank())
        st.update(keep)
        _MINTED.clear()
        _USED_AT.clear()
        _ASKS.clear()
        _ASKED.clear()
        _save()
        return old


def relay_pass() -> str | None:
    with _LOCK:
        ps = _load()["pass"]
        return ps["jws"] if ps and ps["until"] > time.time() + 3600 else None


def set_relay_pass(jws: str | None, days: float = 30):
    with _LOCK:
        st = _edit()
        st["pass"] = {"jws": jws, "until": time.time() + days * 86400} if isinstance(jws, str) and 0 < len(jws) <= MAX_JWS else None
        _save()


# ------------------------------------------------------------------------------------------------ people and devices
def _person(st: dict, sub: str) -> dict | None:
    return next((p for p in st["people"] if p["sub"] == sub), None)


def _device(st: dict, dev_id: str) -> tuple[dict, dict] | None:
    for p in st["people"]:
        for d in p["devices"]:
            if d["id"] == dev_id:
                return p, d
    return None


def comes_in(who: dict) -> bool:
    """Whether a device's person is let in at all (who: still_valid's answer): the owner, or, with sharing on, an
    invited person with a mark of their own. Asked where a session is let in and again at the gate, never route by
    route: work run for a person with no mark would carry none, be the owner's, and roll the owner's tray."""
    if who.get("owner") is True:
        return True
    pid = who.get("pid")
    return bool(SHARING) and isinstance(pid, str) and _PID.fullmatch(pid) is not None


def grant(person: dict, st: dict | None = None) -> dict:
    """What a person's devices may do: {owner, full (the owner, with full rights on), groups, pid (a guest's mark;
    the owner has none, and a guest without one reaches nothing)}."""
    full_on = (st or _STATE).get("full_rights", True)
    owner = person["owner"] is True
    return {"owner": owner, "full": bool(owner and full_on), "groups": [] if owner else [g for g in person["groups"] if g in OPEN_GROUPS],
            "pid": None if owner else person.get("pid")}


def lookup(public_key: bytes) -> dict | None:
    """The device with this key -> {id, name, sub, label, owner, full, groups}, or None (unknown: it may only enrol)."""
    key = public_key.hex()
    with _LOCK:
        st = _load()
        for p in st["people"]:
            for d in p["devices"]:
                if hmac.compare_digest(d["key"], key):
                    return {"id": d["id"], "name": d["name"], "sub": p["sub"], "label": p["label"], **grant(p, st)}
    return None


def still_valid(dev_id: str, key: bytes | None = None) -> dict | None:
    """Asked on every request and every frame of a stream: the device's rights as they are now, or None once it (or
    its person, or Remote itself) is gone. key: the key the session proved at its handshake; the device under that id
    must be the one holding it (an id is short, a key is not)."""
    with _LOCK:
        st = _load()
        if not st["on"]:
            return None
        got = _device(st, dev_id)
        if got is None:
            return None
        p, d = got
        if key is not None and not hmac.compare_digest(d["key"], key.hex()):
            return None
        return {"id": d["id"], "name": d["name"], "sub": p["sub"], "label": p["label"], **grant(p, st)}


def touch(dev_id: str):
    """Last used, written at most every five minutes."""
    now = time.time()
    with _LOCK:
        if now - _USED_AT.get(dev_id, 0) < USED_EVERY:
            return
        got = _device(_load(), dev_id)
        if got is None or _UNREADABLE[0] is not None:
            return
        _USED_AT[dev_id] = now
        got[1]["used"] = now
        try:
            _save()
        except (OSError, RemoteError):
            pass


def _added_by(st: dict, ids: set) -> set:
    """Every device added, directly or through others, by one of these devices."""
    grown = True
    while grown:
        grown = False
        for p in st["people"]:
            for d in p["devices"]:
                if d["added_by"] in ids and d["id"] not in ids:
                    ids.add(d["id"])
                    grown = True
    return ids


def remove_device(dev_id: str, cascade: bool = False) -> list[str]:
    """Remove a device; cascade: and every device, and every person, it added (directly or through those). The codes a
    removed device minted go with it. -> the ids removed (their sessions close)."""
    with _LOCK:
        st = _edit()
        if _device(st, dev_id) is None:
            raise RemoteError("That device isn't on this PC.", 404)
        gone = _added_by(st, {dev_id}) if cascade else {dev_id}
        if cascade:
            for p in list(st["people"]):
                if p["invited_by"] in gone and not p["owner"]:
                    gone.update(d["id"] for d in p["devices"])
                    st["people"].remove(p)
                    _retire(st, [p])
        for p in st["people"]:
            p["devices"] = [d for d in p["devices"] if d["id"] not in gone]
        st["codes"] = [c for c in st["codes"] if c["by"] not in gone]
        _save()
        return sorted(gone)


def remove_person(sub: str) -> list[str]:
    """Remove a person and all their devices (never the owner: Unlink does that)."""
    with _LOCK:
        st = _edit()
        p = _person(st, sub)
        if p is None:
            raise RemoteError("That person isn't on this PC.", 404)
        if p["owner"]:
            raise RemoteError("The owner can't be removed. Remove their devices, or Unlink.", 409)
        gone = [d["id"] for d in p["devices"]]
        st["people"].remove(p)
        _retire(st, [p])
        st["codes"] = [c for c in st["codes"] if c["by"] not in gone and c["sub"] != sub]
        _save()
        return gone


def set_may_add(sub: str, on: bool):
    with _LOCK:
        st = _edit()
        p = _person(st, sub)
        if p is None:
            raise RemoteError("That person isn't on this PC.", 404)
        p["may_add"] = bool(on)
        if not on:
            st["codes"] = [c for c in st["codes"] if not (c["kind"] == "device" and c["sub"] == sub)]
        _save()


def set_full_rights(on: bool, at_pc: bool):
    """Owner's full rights from afar. It can be switched off from anywhere, and on only at the PC."""
    with _LOCK:
        st = _edit()
        if on and not at_pc:
            raise RemoteError("Full rights from afar can only be switched back on at the PC.", 403)
        st["full_rights"] = bool(on)
        _save()


def public() -> dict:
    """Remote's card: nothing secret (no key, no secret, no code)."""
    with _LOCK:
        st = _load()
        now = time.time()
        return {"on": st["on"], "linked": st["owner"] is not None, "full_rights": st["full_rights"],
                "host": {"name": st["profile"]["name"], "site": st["profile"]["site"]}, "name": pc_name(), "named": bool(st["name"]),
                "site": _site(st), "sites": list(_sites(st)["list"]) if _sites(st) else [st["profile"]["site"]],
                "sharing": SHARING, "asks_closed": st["asks_closed"],
                "people": [{"sub": p["sub"], "label": p["label"], "owner": p["owner"], "groups": list(p["groups"]), "may_add": p["may_add"],
                            "account": p.get("account"), "invited_by": p["invited_by"],   # ("pc", or the device that made their invite)
                            "devices": [{"id": d["id"], "name": d["name"], "added": d["added"], "added_by": d["added_by"], "used": d["used"]}
                                        for d in p["devices"]]} for p in st["people"]],
                "codes": [{"kind": c["kind"], "until": c["until"], **({"id": c["hash"][:12], "label": c["label"], "groups": list(c["groups"])}
                                                                      if c["kind"] == "invite" else {})}
                          for c in st["codes"] if c["until"] > now],
                "unreadable": _UNREADABLE[0] is not None}


# ------------------------------------------------------------------------------------------------ the relay's word
def _signed(jws, typ: str, keys: dict, bad: RemoteError) -> dict:
    """What the relay signed (a compact JWS) -> its claims. EdDSA only, of this typ only, by a key the profile pins."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if not isinstance(jws, str) or len(jws) > MAX_JWS or jws.count(".") != 2:
        raise bad
    head64, body64, sig64 = jws.split(".")
    try:
        header, claims, sig = json.loads(unb64u(head64)), json.loads(unb64u(body64)), unb64u(sig64)
    except (RemoteError, ValueError, RecursionError):
        raise bad from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise bad
    kid = header.get("kid")
    if header.get("alg") != "EdDSA" or header.get("typ") != typ or not isinstance(kid, str) or kid not in keys or len(sig) != 64:
        raise bad
    try:
        Ed25519PublicKey.from_public_bytes(unb64u(keys[kid])).verify(sig, f"{head64}.{body64}".encode("ascii"))
    except (InvalidSignature, ValueError, RemoteError):
        raise bad from None
    return claims


def _site(st: dict) -> str:
    """Where this PC's links lead: the owner's pick from the relay's site list, else the list's first, else the site
    the profile pins."""
    kept = _sites(st)
    if kept:
        return st["site"] if st["site"] in kept["list"] else kept["list"][0]
    return st["profile"]["site"]


def site() -> str:
    with _LOCK:
        return _site(_load())


def keep_sites(jws: str, relay: str, now: float | None = None) -> bool:
    """The relay's site list, as it signed it (GET <relay>/sites) -> True when it was kept. Signed by a key this PC's
    profile pins, typ uc-sites; claims {sites: 1 to 8 https origins, v: the list's number, iat}. Signed within the
    last day; never a lower v than the list this PC has, and never another list under the same v, so a site the
    host took off can't be handed back by whoever sits in between. relay: the address it was asked at (refused if the
    profile changed meanwhile). Kept with the kid that signed it and that relay (_sites)."""
    bad = RemoteError("The relay's site list wasn't accepted.", 403)
    with _LOCK:
        st = _load()
        if st["profile"]["relay"] != relay:
            raise bad
        claims = _signed(jws, "uc-sites", dict(st["profile"]["keys"]), bad)
        now = time.time() if now is None else now
        got, v, iat = claims.get("sites"), claims.get("v"), claims.get("iat")
        if (type(iat) is not int or abs(now - iat) > SITES_FRESH_S + SKEW_S or type(v) is not int or not 1 <= v < 2 ** 31
                or not isinstance(got, list) or not 1 <= len(got) <= MAX_SITES
                or any(_address(s, site=True) != s or len(s) > 100 for s in got) or len(set(got)) != len(got)):
            raise bad
        kept = _sites(st)
        if kept and (v < kept["v"] or (v == kept["v"] and got != kept["list"])):
            raise bad
        if kept and v == kept["v"]:   # (the list this PC has)
            return True
        kid = json.loads(unb64u(jws.split(".")[0]))["kid"]   # (checked in _signed: a kid the profile pins)
        st = _edit()
        st["sites"] = {"list": list(got), "v": v, "at": float(now), "kid": kid, "relay": relay}
        if st["site"] not in got:
            st["site"] = None
        _save()
        return True


def set_site(pick):
    """The owner's pick of the site this PC's links lead to (at the PC): one from the relay's list, or None for the
    list's first."""
    with _LOCK:
        st = _edit()
        if pick is not None and not (_sites(st) and pick in _sites(st)["list"]):
            raise RemoteError("That site isn't one this relay lists.", 400)
        if st["site"] != pick:
            st["site"] = pick
            _save()


# ------------------------------------------------------------------------------------------------ enrolment
def verify_assertion(jws: str, device_key: bytes, now: float | None = None) -> dict:
    """The relay's signed word on who is asking -> {sub, name}. EdDSA only; the kid must be one this PC's profile
    pins; for this PC (aud) and this device key (cnf) only; at most five minutes from iat to exp, and in date."""
    bad = RemoteError("That proof of who you are wasn't accepted.", 403)
    with _LOCK:
        st = _load()
        keys, pcid = dict(st["profile"]["keys"]), st["pcid"]
    claims = _signed(jws, "uc-enrol", keys, bad)
    now = time.time() if now is None else now
    iat, exp, sub = claims.get("iat"), claims.get("exp"), claims.get("sub")
    if (type(iat) is not int or type(exp) is not int or not 0 < exp - iat <= ASSERT_MAX_S or iat > now + SKEW_S or exp < now - SKEW_S
            or pcid is None or claims.get("aud") != pcid
            or not isinstance(claims.get("cnf"), str) or not hmac.compare_digest(claims["cnf"], b64u(hashlib.sha256(device_key).digest()))
            or not isinstance(sub, str) or not _SUB.fullmatch(sub)):
        raise bad
    return {"sub": sub, "name": clean_name(claims.get("name"))}


def enrol(code: str, proof: str, device_key: bytes, name: str = "", now: float | None = None) -> dict:
    """An unknown device asks to come in, with a code this PC minted and the relay's assertion of who it is. The code
    works once, whatever happens next. -> the device as lookup() gives it."""
    refused = RemoteError("That link has been used or has run out. Make a new one.", 403)
    if len(device_key) != 32:
        raise refused
    try:
        want = sha256hex(unb64u(code)) if isinstance(code, str) and len(code) <= 64 else None
    except RemoteError:
        want = None
    with _LOCK:
        st = _edit()
        hit = None
        for c in st["codes"]:   # every code is compared, in constant time each
            if want is not None and hmac.compare_digest(c["hash"], want) and c["until"] > time.time():
                hit = c
        if hit is None:
            raise refused
        st["codes"].remove(hit)   # single use, also when the proof below fails
        _save()
    who = verify_assertion(proof, device_key, now)
    with _LOCK:
        st = _edit()
        key = device_key.hex()
        if any(d["key"] == key for p in st["people"] for d in p["devices"]):
            raise RemoteError("This device is on this PC already.", 409)
        t, first = time.time(), st["owner"] is None
        new = None   # the person this makes. Nothing is changed in the record until every check below has passed
        if hit["kind"] == "link":
            if st["owner"] is not None and st["owner"] != who["sub"]:
                raise RemoteError("This PC is linked to another account. Unlink it at the PC first.", 403)
            p = _person(st, who["sub"])
            if p is None:
                p = new = {"sub": who["sub"], "label": who["name"] or "the owner", "owner": True, "groups": [], "may_add": True,
                           "invited_by": None, "added": t, "devices": [], "pid": None, "account": who["name"] or None}
        elif hit["kind"] == "device":
            p = _person(st, hit["sub"] or "")
            if p is None or who["sub"] != p["sub"]:   # the same account as the one that minted it, and still here
                raise RemoteError("That code adds a device for the account that made it, and this is another account.", 403)
            if hit["by"] != "pc" and _device(st, hit["by"]) is None:   # the device that minted it was removed since
                raise refused
        elif hit["kind"] == "invite":
            groups, pid = hit.get("groups"), hit.get("pid")
            if (not SHARING or st["owner"] is None or not isinstance(groups, list) or not groups or any(g not in OPEN_GROUPS for g in groups)   # (what
                    # an invite may give is asked again here: the set may have changed since it was made)
                    or not isinstance(pid, str) or not _PID.fullmatch(pid) or pid in _marks(st)
                    or (hit["by"] != "pc" and _device(st, hit["by"]) is None)):
                raise refused
            if who["sub"] == st["owner"]:
                raise RemoteError("That invite is for someone else: this account owns this PC. Use Add a device.", 409)
            if _person(st, who["sub"]) is not None:
                raise RemoteError("This account is on this PC already.", 409)
            if len(st["people"]) >= MAX_PEOPLE:
                raise RemoteError("This PC has all the people it takes. Ask the owner.", 409)
            p = new = {"sub": who["sub"], "label": hit["label"], "owner": False, "groups": sorted(set(groups)), "may_add": False,   # (one
                       # invite is one device until the owner says otherwise; the label is the owner's, never the account's own name)
                       "invited_by": hit["by"], "added": t, "devices": [], "pid": pid, "account": who["name"] or None}
        else:
            raise refused
        _has_room(st, p, device_key)
        if new is not None:
            st["people"].append(new)
        if hit["kind"] == "link":
            _retire(st, [p])   # (a person who becomes the owner has no mark from here on)
            st["owner"], p["owner"], p["pid"] = who["sub"], True, None
        d = _put_device(p, device_key, name, hit["by"], t)
        _save()
        return {"id": d["id"], "name": d["name"], "sub": p["sub"], "label": p["label"], "account": p.get("account"), "new_owner": first,
                "new_guest": hit["kind"] == "invite", "linked": hit["kind"] == "link", **grant(p, st)}


def _has_room(st: dict, p: dict, device_key: bytes):
    """May this person have one more device, with this key? Asked before anything is changed."""
    if len(p["devices"]) >= MAX_DEVICES:
        raise RemoteError(f"That's {MAX_DEVICES} devices already. Remove one at the PC first.", 409)
    if _device(st, device_id(device_key)) is not None:   # (another key under the same short id: one device per id)
        raise RemoteError("This device can't be added here. Try another browser on it, or another device.", 409)


def _put_device(p: dict, device_key: bytes, name, by: str, t: float) -> dict:
    d = {"id": device_id(device_key), "key": device_key.hex(), "name": clean_name(name, "a device"), "added": t, "added_by": by, "used": t}
    p["devices"].append(d)
    return d


# ------------------------------------------------------------------------------------------------ a new browser asks
def ask_commit(mine: bytes) -> bytes:
    """What HELLO says of this PC's random part before the browser has sent its own."""
    return hashlib.sha256(b"uc-ask" + mine).digest()


def ask_number(handshake: bytes, theirs: bytes, mine: bytes) -> str:
    """The six digits both ends show or check: from the handshake's hash (both keys, this PC's name at the relay), the
    browser's random part and this PC's. 32 bytes each, so there is one way to read the whole."""
    if not len(handshake) == len(theirs) == len(mine) == 32:
        raise ValueError("32 bytes each")
    n = int.from_bytes(hashlib.sha256(b"uc-ask-number" + handshake + theirs + mine).digest()[:8], "big")
    return f"{n % 1_000_000:06d}"


def _live_asks(st: dict) -> dict:
    """(under _LOCK) The asks still waiting; none while asking is closed, Remote is off or nobody owns this PC."""
    now = time.time()
    for k in [k for k, a in _ASKS.items() if a["until"] <= now or a["pcid"] != st["pcid"] or a["sub"] != st["owner"]]:
        del _ASKS[k]
    if not _may_ask(st):
        _ASKS.clear()
    return _ASKS


def _may_ask(st: dict) -> bool:
    return bool(st["on"] and st["owner"] is not None and not st["asks_closed"])


def asks_open() -> bool:
    with _LOCK:
        return _may_ask(_load())


def new_ask(proof, name, device_key: bytes, number: str) -> dict:
    """A browser this PC doesn't know asks to be added, with the relay's word that it is signed in as the owner. Nothing
    is given: the ask waits for the owner to type its number (answer_ask) -> {id, name, account, until}.
    number: worked out by the session, and told to nobody from here."""
    who = verify_assertion(proof, device_key)
    now = time.time()
    with _LOCK:
        st = _load()
        if st["owner"] is None or who["sub"] != st["owner"]:   # (a guest asks the owner, who has Invite someone)
            raise RemoteError("That proof of who you are wasn't accepted.", 403)
        if not _may_ask(st):
            raise RemoteError("This PC isn't taking new browsers this way. Use Add a device on the PC.", 403)
        key = device_key.hex()
        if any(d["key"] == key for p in st["people"] for d in p["devices"]):
            raise RemoteError("This device is on this PC already.", 409)
        _has_room(st, _person(st, st["owner"]), device_key)
        _ASKED[:] = [t for t in _ASKED if 0 <= now - t < 3600]
        if len(_ASKED) >= ASKS_PER_HOUR:
            raise RemoteError("Too many browsers have asked in the last hour. Try again later, or use Add a device on the PC.", 429)
        waiting = _live_asks(st)
        mine = [k for k, a in waiting.items() if a["key"] == key]
        if not mine and len(waiting) >= MAX_ASKS:
            raise RemoteError("Two browsers are waiting to be added already. Answer those first.", 429)
        for k in mine:   # (it asked again: its earlier number is nobody's)
            del waiting[k]
        _ASKED.append(now)
        a = {"id": secrets.token_hex(8), "key": key, "name": clean_name(name, "a browser"), "sub": who["sub"], "account": who["name"] or None,
             "pcid": st["pcid"], "at": now, "until": now + ASK_S, "number": number, "tries": 0}
        waiting[a["id"]] = a
        return {k: a[k] for k in ("id", "name", "account", "until")}


def asks() -> list[dict]:
    """The browsers waiting to be added, for the owner's screens: never the number."""
    with _LOCK:
        return [{"id": a["id"], "name": a["name"], "at": a["at"], "until": a["until"]} for a in _live_asks(_load()).values()]


def _answers(st: dict, by: str):
    """Who may answer an ask: the PC, or a device of the owner's while full rights from afar are on."""
    if by != "pc":
        got = _device(st, by)
        if got is None or not grant(got[0], st)["full"]:
            raise RemoteError("Adding a browser from afar needs the owner's full rights.", 403)


def answer_ask(ask_id, number, by: str) -> dict:
    """The owner typed the number the new browser shows: right, and its key is added to the owner's devices -> the
    device, as enrol() gives it. Wrong: refused, and after ASK_TRIES the ask is over."""
    typed = re.sub(r"[\s-]", "", number) if isinstance(number, str) and len(number) <= 40 else ""
    with _LOCK:
        st = _edit()
        _answers(st, by)
        a = _live_asks(st).get(ask_id) if isinstance(ask_id, str) else None
        if a is None:
            raise RemoteError("That browser isn't waiting any more. Ask again on it.", 404)
        if not re.fullmatch(r"[0-9]{6}", typed):
            raise RemoteError("Type the six digits the new browser shows.", 400)
        if not hmac.compare_digest(typed, a["number"]):
            a["tries"] += 1
            left = ASK_TRIES - a["tries"]
            if left <= 0:
                del _ASKS[a["id"]]
                raise RemoteError("That isn't the number either, so that browser wasn't added. If it's yours, press Start over on it.", 403)
            raise RemoteError("That isn't the number. Look at the new browser again. If it really shows what you typed, press Start over there, and don't open this PC from it.", 403)
        key, p = bytes.fromhex(a["key"]), _person(st, a["sub"])
        _has_room(st, p, key)
        d = _put_device(p, key, a["name"], by, time.time())
        try:
            _save()
        except Exception:
            p["devices"].remove(d)   # (not written, so not in: the ask still waits)
            raise
        del _ASKS[a["id"]]
        return {"id": d["id"], "name": d["name"], "sub": p["sub"], "label": p["label"], "account": p.get("account"), "new_owner": False,
                "new_guest": False, "linked": False, **grant(p, st)}


def refuse_asks(by: str) -> int:
    """It isn't me: every ask is dropped, and no browser may ask until the owner allows it again (allow_asks)."""
    with _LOCK:
        st = _edit()
        _answers(st, by)
        n = len(_live_asks(st))
        st["asks_closed"] = True
        _ASKS.clear()
        _save()
        return n


def allow_asks(by: str):
    with _LOCK:
        st = _edit()
        _answers(st, by)
        st["asks_closed"] = False
        _ASKED.clear()
        _save()
