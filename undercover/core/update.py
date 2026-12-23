"""Check for updates, update in place (1.3; the maintainers' notes, updater design and its security review).

Once a day (and on Check now) UnderCover asks whether a newer release is out. The answer is a small release file,
release.json, with an Ed25519 signature over b"undercover-release/1\\n" + its exact bytes. The signature is checked against
the keys pinned here before the file is parsed, and nothing else decides: no valid signature, no update, and no "install
anyway". After the signature: the app's name and the file's format, a version strictly newer than this one (no downgrade,
and never older than the newest this PC has seen), and the installer's address exactly this repository's release asset
for that version. The installer is streamed, capped at the signed size and hashed while it arrives; its SHA-256 must be
the signed one.

Where things wait: <install>/update/, a folder no setting chooses, beside the app's own files (never the cache folder,
which can be on another drive). Only names this module builds are written or removed there.

Who may: an installed copy (about.launcher() == "start-menu") on its own port, outside test mode. A source checkout only
says that a newer release is out, with its page. Tests pass their own keys and fetchers to these functions; nothing (no
setting, variable, file or test flag) adds a key the running app trusts.

The install itself runs outside this process (it can't replace its own files): core/platform.start_update_helper starts
installer/update-helper.ps1 with the expected hash, the helper waits for UnderCover to close, hashes the exe through a
handle that keeps it from being changed, runs it silently, starts UnderCover again, and puts the running version back
from its own signed installer when the new one never answers.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import fsutil, platform, storage, tls
from .about import VERSION, launcher
from .config import ROOT

# The release keys this app trusts: {key id: raw Ed25519 public key, base64}. Two from the first signed release on (the
# second is the spare, kept apart), so a lost key doesn't stop updates and a stolen one can be dropped by a release the
# spare signs. Made with installer/release_key.py; the private keys and their passphrases never touch either repository.
RELEASE_KEYS: dict[str, str] = {
    "eda14c35e00e": "nFBl7MfCAkgR8vSUuwBIMDX8/80VZedANcoOWSyMo+0=",   # the main key
    "3fbc54ecde06": "rfljGEk/eYDVp+y2gyrYHkrhMNzrZf4rfFupaXUl27E=",   # the spare, kept apart
}
CONTEXT = b"undercover-release/1\n"    # what is signed: this line, then the release file's bytes

REPO = "https://github.com/KennethMercer/UnderCover"
ASSETS = f"{REPO}/releases/download/"
FIRST_URL = "https://goundercover.app/release.json"   # a static copy beside Remote's site (remote/web), cached by Cloudflare
LATEST_URL = f"{REPO}/releases/latest/download/release.json"
GITHUB_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
MAX_REDIRECTS = 3
MAX_JSON = 16 * 1024
MAX_EXE = 1 << 31
TIMEOUT_S = 15
DOWNLOAD_S = 30 * 60      # one download's whole time
DAY_S = 24 * 3600
GITHUB_EVERY_S = 7 * DAY_S   # GitHub is asked at least this often too, so the first host can't hide a newer release
CHECK_GAP_S = 60             # Check now: at most once a minute
VERSION_RX = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")
HELPER = "update-helper.ps1"
HELPER_RUN = "update-helper-run.ps1"   # the copy that runs, so the install can replace the helper it came from

HOME = ROOT / "update"
_LOCK = threading.RLock()
_S: dict = {"offer": None, "checking": False, "error": None, "fetching": False, "last_ask": 0.0, "armed": False,
            "waiting_for": "", "handing": None}   # (the title of the work an armed update waits for; the version handed to)


class UpdateError(Exception):
    """A refusal, said plainly; nothing on the PC changed."""


# ---------------------------------------------------------------- versions and the signed file

def vkey(v) -> tuple | None:
    """(major, minor, patch) for "1.3.1", else None."""
    return tuple(int(x) for x in v.split(".")) if isinstance(v, str) and VERSION_RX.fullmatch(v) else None


def _signature(sig: bytes) -> bytes:
    try:
        raw = base64.b64decode(sig.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise UpdateError("The release file's signature isn't readable.")
    if len(raw) != 64:
        raise UpdateError("The release file's signature isn't readable.")
    return raw


def verify(data: bytes, sig: bytes, keys: dict) -> dict:
    """The release file, once its signature checks out against one of keys ({id: base64 raw public key}), and its
    fields are all there with their types. The signature is checked before anything is parsed."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if not isinstance(data, bytes) or len(data) > MAX_JSON:
        raise UpdateError("The release file is too large.")
    raw = _signature(sig)
    for pub in keys.values():
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(pub, validate=True)).verify(raw, CONTEXT + data)
            break
        except (InvalidSignature, ValueError, binascii.Error):
            continue
    else:
        raise UpdateError("The release file isn't signed by UnderCover's release key." if keys else
                          "This copy of UnderCover has no release key yet, so it can't check a release.")
    try:
        d = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise UpdateError("The release file isn't readable.")
    return _fields(d)


def _fields(d) -> dict:
    """Every field there with its type, and the addresses exactly this repository's (the installer for this version,
    the notes on a release page)."""
    bad = UpdateError("The release file isn't one this version of UnderCover understands.")
    if not isinstance(d, dict) or d.get("v") != 1 or d.get("app") != "UnderCover":
        raise bad
    ver = d.get("version")
    if vkey(ver) is None or not isinstance(d.get("date"), str) or len(d["date"]) > 20:
        raise bad
    exe = platform.update_installer(ver)
    size, sha = d.get("size"), d.get("sha256")
    if d.get("exe") != exe or not isinstance(size, int) or isinstance(size, bool) or not 0 < size < MAX_EXE:
        raise bad
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise bad
    if d.get("url") != f"{ASSETS}v{ver}/{exe}":
        raise UpdateError("The release file points somewhere other than UnderCover's own releases.")
    notes = d.get("notes")
    if not isinstance(notes, str) or not re.fullmatch(rf"{re.escape(REPO)}/releases/tag/v\d{{1,4}}\.\d{{1,4}}\.\d{{1,4}}", notes):
        raise UpdateError("The release file points somewhere other than UnderCover's own releases.")
    if d.get("min_from") is not None and vkey(d.get("min_from")) is None:
        raise bad
    return {k: d.get(k) for k in ("version", "date", "exe", "size", "sha256", "url", "notes", "min_from")}


def newer(data: bytes, sig: bytes, keys: dict, running: str, seen: str | None = None) -> dict | None:
    """The release, when it is newer than the running version and not older than the newest seen; None when it isn't
    (a valid but older file is no news, and changes nothing)."""
    r = verify(data, sig, keys)
    v = vkey(r["version"])
    if v <= (vkey(running) or (0, 0, 0)) or (vkey(seen) and v < vkey(seen)):
        return None
    return r


def same(data: bytes, sig: bytes, keys: dict, running: str) -> dict:
    """The running version's own release (the installer that puts it back if an update fails): only that exact version,
    never another (its own call: nothing the route reaches can ask for an older one)."""
    r = verify(data, sig, keys)
    if r["version"] != running:
        raise UpdateError("The release file for the running version names another version.")
    return r


# ---------------------------------------------------------------- fetching

class _Redirects(urllib.request.HTTPRedirectHandler):
    """GitHub's redirects: at most three, https only, to GitHub's own release hosts."""
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        if u.scheme != "https" or (u.hostname or "").lower() not in GITHUB_HOSTS or u.username or u.port not in (None, 443):
            raise UpdateError("GitHub sent the download somewhere else.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, follow: bool):
    req = urllib.request.Request(url, headers={"User-Agent": "UnderCover", "Accept": "*/*"})
    if not follow:
        return tls.urlopen_direct(req, timeout=TIMEOUT_S)
    return tls.urlopen_with(req, _Redirects, timeout=TIMEOUT_S)


def https_get(url: str, cap: int = MAX_JSON, follow: bool = True) -> bytes:
    """A small file: https only, at most cap bytes. follow: GitHub's redirects (else none)."""
    if not url.startswith("https://"):
        raise UpdateError("Not an https address.")
    try:
        with _open(url, follow) as r:
            data = r.read(cap + 1)
    except UpdateError:
        raise
    except (OSError, urllib.error.URLError, ValueError) as e:
        raise UpdateError(f"Couldn't reach {urllib.parse.urlsplit(url).hostname} ({type(e).__name__}).")
    if len(data) > cap:
        raise UpdateError("The answer was larger than a release file.")
    return data


def _pair(url: str, get, follow: bool) -> tuple[bytes, bytes]:
    return get(url, MAX_JSON, follow), get(url + ".sig", 1024, follow)


# ---------------------------------------------------------------- state (in the fixed folder)

def _guard(home: Path):
    """Test mode never writes to the real folder (tests pass their own)."""
    if storage.ALLOWED_ROOTS is not None and Path(home).resolve() == HOME.resolve():
        raise UpdateError("Test mode: the update folder is the app's own.")


def load(home: Path = HOME) -> dict:
    try:
        st = json.loads((Path(home) / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    st = st if isinstance(st, dict) else {}
    st.setdefault("auto", True)        # Check for updates (on by default: said plainly in Settings and the README)
    st.setdefault("seen", None)        # the newest version this PC has been shown
    st.setdefault("checked", 0.0)      # the last check, and the last time GitHub was asked
    st.setdefault("github", 0.0)
    return st


def save(st: dict, home: Path = HOME):
    _guard(home)
    Path(home).mkdir(parents=True, exist_ok=True)
    fsutil.write_text(Path(home) / "state.json", json.dumps(st, indent=1))


def may_check(port: int, home_port: int) -> tuple[bool, str]:
    """Whether this server checks at all: never in test mode or on a sandbox's port."""
    if storage.ALLOWED_ROOTS is not None:
        return False, "Test mode doesn't check for updates."
    if not RELEASE_KEYS:
        return False, "This copy has no release key pinned, so there's nothing it could check a release against."
    if port != home_port:
        return False, "Only UnderCover on its own port checks for updates."
    return True, ""


def can_install(root: Path = ROOT) -> tuple[bool, str]:
    """Only an installed copy updates itself; a source checkout says a newer release is out, with its page."""
    if launcher(root) != "start-menu" or (root / ".git").exists():
        return False, "This copy runs from the source, so it updates with git, not here."
    ok, why = platform.supports("update")
    return ok, why


# ---------------------------------------------------------------- the check

def check(keys: dict | None = None, get=None, running: str = VERSION, home: Path = HOME, now: float | None = None) -> dict | None:
    """Ask for the newest release: the first host, and GitHub too when the first host can't be read or has nothing new
    and GitHub hasn't been asked for a week (an old, validly signed answer must not hide a newer release). The newer valid
    answer wins. Returns the offer (or None) and remembers it; raises UpdateError only when no host could be read."""
    keys = RELEASE_KEYS if keys is None else keys
    get = get or https_get
    now = time.time() if now is None else now
    st = load(home)
    best, errors, read = None, [], 0

    def ask(url, follow):
        nonlocal best, read
        try:
            r = newer(*_pair(url, get, follow), keys, running, st.get("seen"))
        except UpdateError as e:
            errors.append(str(e))
            return False
        read += 1
        if r and (best is None or vkey(r["version"]) > vkey(best["version"])):
            best = r
        return True

    first_ok = ask(FIRST_URL, False)   # (the site: no redirect)
    # GitHub too when the site fails, and weekly whatever the site said: an older offer there can't hide a newer release
    if not first_ok or now - float(st.get("github") or 0) >= GITHUB_EVERY_S:
        if ask(LATEST_URL, True):
            st["github"] = now
    st["checked"] = now
    if best and (not vkey(st.get("seen")) or vkey(best["version"]) > vkey(st["seen"])):
        st["seen"] = best["version"]
    try:
        save(st, home)
    except (OSError, UpdateError):
        pass
    with _LOCK:
        _S["offer"] = best
        _S["error"] = None if read else (errors[-1] if errors else None)
    if not read:
        raise UpdateError(errors[-1] if errors else "No release file could be read.")
    return best


def offer() -> dict | None:
    with _LOCK:
        return dict(_S["offer"]) if _S["offer"] else None


# ---------------------------------------------------------------- downloads (into the fixed folder, by our own names)

def exe_path(version: str, home: Path = HOME) -> Path:
    if vkey(version) is None:
        raise UpdateError("Not a version.")
    return Path(home) / platform.update_installer(version)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(r: dict, home: Path = HOME, opener=None, deadline_s: float = DOWNLOAD_S) -> Path:
    """The release's installer into the fixed folder, under the name built from its version, capped at its signed size
    and hashed while it arrives. A wrong hash, a size over the signed one or a stop leaves nothing behind."""
    _guard(home)
    dest = exe_path(r["version"], home)
    if dest.is_file() and dest.stat().st_size == r["size"] and sha256_file(dest) == r["sha256"]:
        return dest   # (fetched before: the same bytes)
    Path(home).mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h, n, t0 = hashlib.sha256(), 0, time.time()
    try:
        with (opener or (lambda u: _open(u, True)))(r["url"]) as resp, open(part, "wb") as out:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                n += len(chunk)
                if n > r["size"]:
                    raise UpdateError("The download was larger than the release says.")
                if time.time() - t0 > deadline_s:
                    raise UpdateError("The download took too long.")
                h.update(chunk)
                out.write(chunk)
        if n != r["size"] or h.hexdigest() != r["sha256"]:
            raise UpdateError("The downloaded installer isn't the one the release file vouches for, so it wasn't kept.")
        part.replace(dest)
        return dest
    except UpdateError:
        _drop(part)
        raise
    except (OSError, urllib.error.URLError, ValueError) as e:
        _drop(part)
        raise UpdateError(f"The download stopped ({type(e).__name__}).")


def _drop(p: Path):
    try:
        p.unlink()
    except OSError:
        pass


def clean(home: Path = HOME, keep: tuple = ()):
    """Our own files in the fixed folder, by the names this module builds (installers, their partial downloads, the
    helper's running copy): never a path read from a file."""
    _guard(home)
    try:
        names = [x.name for x in Path(home).iterdir()]
    except OSError:
        return
    for name in names:
        m = platform.UPDATE_INSTALLER_RX.fullmatch(name.removesuffix(".part"))
        if m and m.group(1) not in keep:   # (the name built again from the version it holds)
            built = platform.update_installer(m.group(1))
            _drop(Path(home) / built)
            _drop(Path(home) / (built + ".part"))
    for name in (HELPER_RUN, "pending.json"):
        _drop(Path(home) / name)


# ---------------------------------------------------------------- installing

def prepare(keys: dict | None = None, get=None, opener=None, running: str = VERSION, home: Path = HOME) -> dict:
    """Everything the helper needs, verified: the new installer, and the running version's own (to put it back if the
    new one never answers). The offer comes from this server's own state, never from the caller."""
    keys = RELEASE_KEYS if keys is None else keys
    r = offer()
    if not r:
        raise UpdateError("There's no update to install.")
    if r.get("min_from") and vkey(running) < vkey(r["min_from"]):
        raise UpdateError(f"This version is too old to update itself. Download {r['version']} from its release page.")
    exe = download(r, home, opener)
    back = None
    try:
        b = same(*_pair(f"{ASSETS}v{running}/release.json", get or https_get, True), keys, running)
        back = {"path": download(b, home, opener), "sha256": b["sha256"]}
    except UpdateError as e:
        back = {"error": str(e)}
    return {"to": r["version"], "path": exe, "sha256": r["sha256"], "back": back}


def start(p: dict, port: int, home: Path = HOME, root: Path = ROOT, logs: Path | None = None):
    """Hand over to the helper (core/platform), recording what's under way for the new version to find. The caller
    quits UnderCover right after, the way Quit does."""
    ok, why = can_install(root)
    if not ok:
        raise UpdateError(why)
    _guard(home)
    Path(home).mkdir(parents=True, exist_ok=True)
    src = root / "installer" / HELPER
    run = Path(home) / HELPER_RUN
    fsutil.write_text(run, src.read_text(encoding="utf-8"))
    fsutil.write_text(Path(home) / "pending.json", json.dumps({"from": VERSION, "to": p["to"], "started": time.time()}))
    back = p.get("back") or {}
    platform.start_update_helper(run, install=root, exe=p["path"], sha256=p["sha256"], port=port, to=p["to"],
                                 back=back.get("path") or "", back_sha256=back.get("sha256") or "",
                                 log=(logs or root / "logs") / f"update-{p['to']}.log", result=Path(home) / "result.json")


def _result(home: Path) -> dict | None:
    """The helper's result.json (Windows PowerShell writes UTF-8 with a byte-order mark), or None while it runs."""
    try:
        res = json.loads((Path(home) / "result.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return res if isinstance(res, dict) else {}


def _finish(home: Path):
    try:
        clean(home)
        _drop(Path(home) / "result.json")
    except UpdateError:
        pass


def after_start(home: Path = HOME, wait_s: float = 600.0) -> dict | None:
    """At startup: what the last update did ({from, to, ok, rolled_back, why}), said once. Its files go only once the
    helper has said how it ended (result.json): until then the helper may still need the running version's installer
    to put it back (this start can come before the new version answers)."""
    try:
        pending = json.loads((Path(home) / "pending.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    res = _result(home)
    out = {"from": str(pending.get("from") or ""), "to": str(pending.get("to") or ""), "ok": VERSION == pending.get("to"),
           "rolled_back": bool((res or {}).get("rolled_back")), "why": str((res or {}).get("why") or "")[:200]}
    if VERSION_RX.fullmatch(out["to"]):
        out["page"] = f"{REPO}/releases/tag/v{out['to']}"   # (to finish by hand: the release's own page)
    with _LOCK:
        _S["last"] = out
    if res is not None:
        _finish(home)
    else:   # (the helper still runs: its files go when it has written its result, or after wait_s)
        def later():
            t0 = time.time()
            while _result(home) is None and time.time() - t0 < wait_s:
                time.sleep(5)
            _finish(home)
        threading.Thread(target=later, daemon=True, name="update-after").start()
    return out


# ---------------------------------------------------------------- the page's view, and the daily check

def state(root: Path = ROOT) -> dict:
    st = load()
    ok, why = can_install(root)
    with _LOCK:
        o = dict(_S["offer"]) if _S["offer"] else None
        out = {"version": VERSION, "auto": st["auto"], "checked": st["checked"] or None, "offer": o,
               "checking": _S["checking"], "fetching": _S["fetching"], "armed": _S["armed"], "error": _S["error"],
               "waiting_for": _S["waiting_for"], "handing": _S["handing"], "can_install": ok, "why_not": why if not ok else "", "last": _S.get("last"), "keys": bool(RELEASE_KEYS)}
    if o and o.get("min_from") and vkey(VERSION) < vkey(o["min_from"]):
        out["by_hand"] = True   # below min_from: the line and the release page, no Update button
    return out


def set_auto(on: bool):
    st = load()
    st["auto"] = bool(on)
    save(st)


def check_now(force: bool = False) -> dict | None:
    """Check now (the System room), at most once a minute; the daily check passes force. With no release key pinned
    nothing is asked (every answer would be refused)."""
    if not RELEASE_KEYS:
        return None
    with _LOCK:
        if _S["checking"] or (not force and time.time() - _S["last_ask"] < CHECK_GAP_S):
            return offer()
        _S["checking"], _S["last_ask"] = True, time.time()
    try:
        return check()
    except UpdateError as e:
        with _LOCK:
            _S["error"] = str(e)
        return None
    finally:
        with _LOCK:
            _S["checking"] = False


def daily(port: int, home_port: int):
    """The once-a-day check, after a random delay (so PCs don't all ask at once); off when the user turned it off."""
    ok, _ = may_check(port, home_port)
    if not ok:
        return

    def loop():
        time.sleep(random.uniform(60, 15 * 60))
        first = True
        while True:
            st = load()
            # after a restart, a release already seen is asked for again once (the offer lives in memory); else daily
            known = first and vkey(st.get("seen")) and vkey(st["seen"]) > vkey(VERSION)
            first = False
            if st["auto"] and (known or time.time() - float(st.get("checked") or 0) >= DAY_S):
                check_now(force=True)
            time.sleep(3600 + random.uniform(0, 600))
    threading.Thread(target=loop, daemon=True, name="update-check").start()
