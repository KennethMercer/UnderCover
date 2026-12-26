"""The suite's web server: the HTTP shell (static files, /files/, status, restart), the routes every module shares
(jobs, voices, Pause / Resume and the queue) and the route assembly (FrontMan, DoubleAgent, SafeHouse). Python
standard library only.

    python -m undercover.server        (or scripts/UnderCover.bat; undercover/server.py runs main() here)

JSON API + Server-Sent Events for live progress; audio served with HTTP Range support so the
player can seek. All GPU work runs on one worker thread, so the models stay loaded and jobs queue.
"""
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from ..core import about, gpu, jobs, phone, platform
from ..core.config import CONFIG, ROOT, path
from ..core.files import AUDIO_EXT, roots as _roots
from ..core.jobs import GPU_QUEUE, JOBS, STATUS, Cancelled, Job, friendly, gpu_worker
from ..safehouse import api as safehouse_api
from ..frontman import api as frontman_api
from ..doubleagent import api as train_api
from ..frontman import oneshot  # noqa: F401 - registers the one-shot with Pause / Resume
from ..doubleagent import night  # noqa: F401 - registers the overnight queue's improve / new items
from ..doubleagent import cadence  # noqa: F401 - registers the cadence items (phase 4) and the engines' add-ons
from ..speakeasy import api as speakeasy_api
from ..speakeasy import speak  # noqa: F401 - registers SpeakEasy's user-facing errors
from . import doctor_api, ear_api, firstrun, firstrun_api, gamepause_api, guest_api, lowprofile_api, phone_api, remote_api, themes_api, trash_api, update_api, vault_api

UCFG = CONFIG["ui"]
PKG = Path(__file__).resolve().parents[1]   # the undercover package
WEB = PKG / "web"
for ext, mt in ((".flac", "audio/flac"), (".mp3", "audio/mpeg"), (".wav", "audio/wav"), (".m4a", "audio/mp4"),
                (".opus", "audio/ogg"), (".js", "text/javascript"), (".css", "text/css"), (".woff2", "font/woff2"),
                (".webmanifest", "application/manifest+json")):
    mimetypes.add_type(mt, ext)


def code_stamp() -> float:
    """Newest modification time of the server's Python code and its shipped defaults. If it changes after startup, the
    running process is out of date (Python doesn't reload code), and the page tells the user to restart. The user's
    config.toml is left out: every setting changed from the page writes it and takes effect at once, and with it in,
    any change said "Restart needed" in every tab (the maintainers' notes, bug hunt 2026-11-08).
    The walk (about 110 files, 8 ms) is kept for CODE_STAMP_TTL seconds: /api/status is polled every 5 s per tab,
    and a "restart me" notice a few seconds late costs nothing (the maintainers' notes, efficiency)."""
    from ..core import config
    now = time.monotonic()
    if _CODE_STAMP["at"] is not None and now - _CODE_STAMP["at"] < CODE_STAMP_TTL:
        return _CODE_STAMP["value"]
    files = list(PKG.rglob("*.py")) + [config.DEFAULT_FILE]
    value = max((f.stat().st_mtime for f in files if f.exists()), default=0.0)
    _CODE_STAMP.update(at=now, value=value)
    return value


CODE_STAMP_TTL = 5.0
_CODE_STAMP: dict = {"at": None, "value": 0.0}   # the last walk's answer and when (time.monotonic)
STARTUP_STAMP = code_stamp()


def build_stamp() -> str:
    """What this server runs and serves, fixed at startup: version, commit, and the newest code or page file. A page
    remembers the one it loaded with; when /api/status says another, the tab is older than the server and offers a
    reload (phase 11b: a tab left open across an update ran the old page against the new server)."""
    from ..core import about
    files = [f for f in PKG.rglob("*") if f.suffix in (".py", ".js", ".css", ".html") and "__pycache__" not in f.parts]
    newest = max((f.stat().st_mtime for f in files), default=0.0)
    return f"{about.VERSION}-{(about.git_commit() or {}).get('commit') or 'copy'}-{int(newest)}"


BUILD = build_stamp()


SERVER = None          # the running ThreadingHTTPServer
RESTART = threading.Event()

# JSON request bodies (1.1 hardening): read whole, so capped. The upload routes read their bodies in chunks under their
# own limits and never come here.
JSON_MAX = 1 << 20                        # 1 MB: the longest speech (50,000 characters) is a few hundred KB
JSON_MAX_FOR = {"/api/themes": 8 << 20,          # a theme saved from the editor (its files are capped at 4 MB)
                "/api/vault/restore": 32 << 20,   # the list of what to restore from a big library
                **{p: 4 << 10 for p in ("/api/phone/claim", "/api/phone/wait", "/api/phone/move", "/api/phone/away")}}
#                 (the link's open routes, before a token: a code, a nonce and a name)
# job kinds only the PC starts (a Storage move, an add-on, Make smaller, the yt-dlp update): never cancelled or retried
# from a phone, whatever route started them
PC_ONLY_KINDS = ("move", "addon", "smaller", "ytdlp")
# job kinds a restart or quit never cuts off, not even "Restart now" (which exits at once: a cancel isn't waited for):
# ended halfway they leave things half done (a move killed while rewriting paths has config.toml switched and the stored
# paths half rewritten; an add-on's packages, Make smaller's indexes and the yt-dlp swap likewise)
UNSTOPPABLE_KINDS = ("move", "addon", "smaller", "ytdlp")
# job kinds a restart ends without asking: nothing of the user's is lost (the engine warms again; a voice's preview line
# is made again by the backfill)
RESTART_SAFE_KINDS = ("speakwarm", "voicepreview")
LAST_LOG_S = 900   # /api/jobs carries the log of the job that ended last for this long (a failed job's last lines)
LATE_WORK_WAIT_S = 600   # a pause-restart waits this long for work started while voice work paused, then gives up


def _unfinished_work() -> list:
    """The unfinished jobs a restart or quit would cut off: everything except the voice work Pause sets aside (it keeps
    its place and carries on after) and RESTART_SAFE_KINDS. A one-shot keeps making its cover when paused: it counts."""
    from ..core import worklist
    return [j for j in list(JOBS.values()) if not j.finished and j.kind not in RESTART_SAFE_KINDS
            and (j.kind not in worklist.PAUSABLE or j.kind in worklist.PARTLY_PAUSABLE)]


def _wait_late_work(limit: float | None = None) -> bool:
    """After voice work paused for a restart or quit: wait for work started meanwhile that Pause doesn't set aside (it
    finishes, never cut off). -> True when there's none left, False when some still runs after LATE_WORK_WAIT_S (the
    caller calls the restart or quit off rather than end it)."""
    t0 = time.time()
    while _unfinished_work():
        if time.time() - t0 > (LATE_WORK_WAIT_S if limit is None else limit):
            return False
        time.sleep(1)
    return True


AWAY_401, AWAY_403 = b"Unauthorized", b"Forbidden"   # the away listener's refusals before a token: no names, no state
PC_ONLY_JOB = "That work was started on the PC and can only be stopped or retried there."
BUSY_503 = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"   # past a listener's cap


def _cross_site(method: str, path: str, headers) -> bool:
    """A request another web site's page made (1.1 hardening: Sec-Fetch-Site, which every browser that runs the page
    sends), on any listener and method, refused. Following a link to one of the pages is let through: it can read
    nothing. A page on another port of this PC is the "same site" to a browser: its other requests meet the Origin
    check, and its GETs to /api/ and /files/ are refused here (only this page's own, same-origin, or a typed address)."""
    site = (headers.get("Sec-Fetch-Site") or "").lower()
    if site in ("", "same-origin", "none"):
        return False
    p = urlparse(path).path
    data = p.startswith(("/api/", "/files/"))
    if site == "same-site":
        return method == "GET" and data
    return not (method == "GET" and (headers.get("Sec-Fetch-Mode") or "").lower() == "navigate"
                and not data and not p.startswith("/static/"))


def _pc_only(job) -> bool:
    """A job a phone may not cancel or retry: started by a PC-only route, or of a kind only the PC starts."""
    return job.kind in PC_ONLY_KINDS or bool(getattr(job, "pc_only", False))


class ClientError(Exception):
    """A request the server can't take as sent: answered with its status, no traceback logged, the connection closed."""
    status = 400


class BodyTooLarge(ClientError):
    """A JSON body over its route's cap: answered 413, the body never read."""
    status = 413


# ---------------------------------------------------------------- heartbeat (what was happening if the PC dies)

HEARTBEAT = None


def _hb_write(rec: dict):
    """Append one fsync'd line to logs/heartbeat.jsonl (rotated at 5 MB) so the last one survives a power cut."""
    global HEARTBEAT
    if HEARTBEAT is None:
        port = SERVER.server_address[1] if SERVER else UCFG["port"]
        HEARTBEAT = path("logs_dir") / ("heartbeat.jsonl" if port == UCFG["port"] else f"heartbeat-{port}.jsonl")
    try:
        if HEARTBEAT.exists() and HEARTBEAT.stat().st_size > 5e6:
            HEARTBEAT.replace(HEARTBEAT.with_name("heartbeat.1.jsonl"))
        with open(HEARTBEAT, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), **rec}) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        pass


def _hb_state() -> dict:
    jobs = []
    for j in list(JOBS.values()):
        if not j.finished:
            ev = j.events[-1] if j.events else {}
            jobs.append({"kind": j.kind, "stage": ev.get("stage"), "epoch": ev.get("epoch"),
                         "message": (ev.get("message") or "")[:80], "id": j.id,
                         "spec": j.resume_spec})   # the Doctor resumes (or offers) it after a crash (phase 10)
    from ..core import storage
    space = storage.work_space()   # (the drive the work writes to with the least free: the one that runs out)
    rec = {"jobs": jobs, "disk_free_gb": round((space[0][1] if space else shutil.disk_usage(ROOT).free) / 1e9, 1)}
    torch = sys.modules.get("torch")
    if torch is not None and STATUS.get("gpu"):
        try:
            free, total = torch.cuda.mem_get_info()
            rec["vram_used_gb"] = round((total - free) / 2**30, 2)
        except Exception:
            pass
    return rec


def heartbeat_loop():
    """Every 30 s while a job runs, every 5 min when idle. On start: if the last session didn't end with a clean
    "stop", remember when it died and what it was doing (shown once on the page)."""
    port = SERVER.server_address[1] if SERVER else UCFG["port"]
    f = path("logs_dir") / ("heartbeat.jsonl" if port == UCFG["port"] else f"heartbeat-{port}.jsonl")
    try:
        last = json.loads(f.read_text(encoding="utf-8").strip().splitlines()[-1]) if f.exists() and f.stat().st_size else None
    except (ValueError, IndexError, OSError):
        last = None
    # Only worth a notice when work was in progress (an idle stop without "stop" is just logged)
    if last and last.get("event") != "stop" and last.get("jobs"):
        during = ", ".join((f"{j['kind']} ({j.get('message') or j.get('stage') or ''})").replace(" ()", "")
                           for j in last.get("jobs", [])) or "nothing (idle)"
        STATUS["last_abrupt"] = {"at": last["t"], "during": during}
    _hb_write({"event": "start"})
    while True:
        _hb_write({"event": "beat", **_hb_state()})
        busy = any(not j.finished for j in list(JOBS.values()))
        time.sleep(30 if busy else 300)


def ytdlp_swapped() -> str | None:
    """When the YouTube downloader last changed (a self-heal swap, phase 16; or the old pinned Update)."""
    from ..core import addons, ytdlp
    try:
        return ytdlp.load().get("swapped") or addons.updated("ytdlp")
    except Exception:   # noqa: BLE001
        return addons.updated("ytdlp")


def voices_json() -> list[dict]:
    from ..core.voices import listed_voices, voice_info
    return [{"name": v.name, "version": v.version, "sr": v.sr, "index": bool(v.index), "f0": v.f0,
             "source": v.source, "installed": v.installed, **voice_info(v)} for v in listed_voices()]


# ---------------------------------------------------------------- HTTP handler

class _Counted:
    """The request's reader, counting what's read: a body left unread ends the connection (Handler._left_unread)."""

    def __init__(self, f):
        self._f, self.n = f, 0

    def read(self, size=-1):
        b = self._f.read(size)
        self.n += len(b)
        return b

    def readline(self, size=-1):
        b = self._f.readline(size)
        self.n += len(b)
        return b

    def __getattr__(self, k):
        return getattr(self._f, k)


# Windows' device names, which name a device and not a file in any folder (with or without an extension, and older
# Windows reads "con .txt" as the device too).
_DEVICE = re.compile(r"(?i)(con|prn|aux|nul|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3]|conin\$|conout\$)( *\..*)?")
_PAGE_PIECE = re.compile(r"[A-Za-z0-9._-]+")


def _inside(root: Path, rel: str, strict: bool = False) -> Path | None:
    """`root / rel` when the text of `rel` can only name something plainly inside `root`, else None. Asked before
    anything touches the disk: on Windows a path that begins with two slashes or backslashes names another computer
    (\\\\host\\share), and resolving it (or asking whether it is a file) makes this PC go there and sign in as its user.
    So: pieces split on "/" only, none empty (no doubled or leading slash), none "." or "..", no backslash, colon or
    control character anywhere, no device name, no piece ending in a dot or a space (Windows drops those). `strict`
    (the page's own files): each piece letters, digits, ".", "_" and "-" only. The joined path must then start with
    the root's own parts; the caller still resolves it and checks it is inside, for links on the disk."""
    if not rel or "\\" in rel or ":" in rel or any(ord(ch) < 32 or ord(ch) == 127 for ch in rel):
        return None
    pieces = rel.split("/")
    for piece in pieces:
        if piece in ("", ".", "..") or piece[-1] in ". " or _DEVICE.fullmatch(piece):
            return None
        if strict and not _PAGE_PIECE.fullmatch(piece):
            return None
    f = root.joinpath(*pieces)
    return f if f.parts[:len(root.parts)] == root.parts and len(f.parts) == len(root.parts) + len(pieces) else None


class Handler(BaseHTTPRequestHandler):
    server_version = "UnderCover"
    protocol_version = "HTTP/1.1"
    timeout = 30   # (1.1 hardening) every read of a request, on every listener: a client that stalls is dropped
    OPEN_S = 60.0  # the link: a request has this long from its first byte to show its token (an open route, to finish)
    guest = None   # a guest's mark, on a guest's request through Remote and on nothing else (RemoteHandler._gate_guest)

    def handle_one_request(self):
        """The link's listener: a deadline for the whole request until its token is shown, so a client that sends a byte
        now and then (each read within `timeout`) can't hold the listener's places for long without one."""
        t = None
        if getattr(self.server, "away", False):
            t = threading.Timer(self.OPEN_S, self._too_slow)
            t.daemon = True
            t.start()
        self._slow, self._shut = t, False
        try:
            super().handle_one_request()
            self._left_unread()   # (a body left unread ends the connection: below)
        except OSError:
            if not self._shut:   # (not the deadline's own doing)
                raise
            self.close_connection = True   # (past the deadline: the connection was shut, quietly)
        finally:
            if t is not None:
                t.cancel()

    def _too_slow(self):
        import socket
        self._shut = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)   # (the read waiting on it ends; the connection goes)
        except OSError:
            pass

    def setup(self):
        super().setup()
        self.rfile = _Counted(self.rfile)

    def parse_request(self) -> bool:
        ok = super().parse_request()
        self.rfile.n = 0   # (the body starts here)
        return ok

    def _left_unread(self):
        """(hardening) A request answered without its whole body read (a refusal before the upload): the rest would be
        read as the next request on a kept-alive connection, so the connection ends instead."""
        h = getattr(self, "headers", None)
        if self.close_connection or h is None:
            return
        v = (h.get("Content-Length") or "").strip()
        if h.get("Transfer-Encoding") or (v and (not v.isdigit() or self.rfile.n < int(v))):
            self.close_connection = True

    def log_message(self, fmt, *args):  # keep the console quiet; errors are reported in the UI
        pass

    # helpers
    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        sc = getattr(self, "set_cookie", None)
        for c in ([sc] if isinstance(sc, str) else sc or []):
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, message, status=400):
        self._json({"error": message}, status)

    def _body(self) -> dict:
        if getattr(self, "_read", None) is not None:   # read once per request (Retry replays what was sent)
            return self._read
        n = self._length()
        cap = JSON_MAX_FOR.get(urlparse(self.path).path, JSON_MAX)
        if n < 0 or n > cap:
            self.close_connection = True   # (the body isn't read)
            raise BodyTooLarge(f"That request is too large ({max(n, 0) // 1024} KB; this one takes up to {cap // 1024} KB).")
        if not n:
            self._read = {}
            return {}
        try:
            got = json.loads(self.rfile.read(n))
        except ValueError:
            got = {}
        self._read = got if isinstance(got, dict) else {}   # (every route reads an object: a list or a number is nothing)
        return self._read

    def _length(self) -> int:
        """The request's Content-Length: digits only (1.1 hardening), else a ClientError, the body never read."""
        v = (self.headers.get("Content-Length") or "").strip()
        if not v:
            return 0
        if not re.fullmatch(r"[0-9]{1,15}", v):
            self.close_connection = True
            raise ClientError("That request's length isn't a number.")
        return int(v)

    def _guard_host(self) -> bool:
        """Refuse requests whose Host isn't this server (a DNS-rebinding page could otherwise READ local files)."""
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").lower()
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"):
            self._error("Forbidden", 403)
            return False
        return True

    def _guard_origin(self) -> bool:
        """Block cross-site requests from other web pages (only this page may call the API): an Origin, when there is
        one, must be this server's own, scheme, host and port (1.1 hardening: as the home-network gate compares it).
        A request with no Origin (the tray, the command line) isn't a web page's."""
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        port = self.server.server_address[1]
        if origin.rstrip("/").lower() not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}"):
            self._error("Forbidden", 403)
            return False
        return True

    def end_headers(self):
        """Every response (1.1 hardening): its type is the one it says, and no page sends this address on."""
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def version_string(self) -> str:
        """The Server header: the away-from-home listener (what the internet reaches) names nothing."""
        return "web" if getattr(self.server, "away", False) else super().version_string()

    # Your phone (phase 11; one link since 1.2.1)
    remote = False   # the request came from the network (a paired phone), not from this PC
    device = None    # that phone ({id, name, hash, ...})
    afar = None      # the request came through Remote's sealed session: its device and rights (RemoteHandler)

    def _still_in(self) -> bool:
        """Asked between a stream's frames: may whoever is listening still listen? (A phone removed, or the link off.)"""
        return not self.remote or phone.still_valid(self.device["hash"])

    def _relayed(self) -> bool:
        """Is this loopback connection held by a relay (the link's daemon) rather than a program of the PC's own? Asked
        once per connection."""
        got = getattr(self, "_relay", None)
        if got is None:
            try:
                got = _relay_peer(self.connection.getpeername(), self.connection.getsockname())
            except OSError:
                got = _link_running()
            self._relay = got
        return got

    def _gate(self, method: str) -> bool:
        """Who's asking, and may they? From this PC (the loopback listener, a loopback address): exactly the checks from
        before phase 11. From the home network (a phone paired before the link, until it moves): the link on, this
        server's own address in Host (DNS rebinding), a same-origin Origin on anything but GET, then its LAN token for
        everything but the home-screen manifest and icons (app/phone_api.ROUTES), and "pc" routes refused for phones.
        From the link: _gate_away."""
        self._read, self.set_cookie, self.device = None, None, None
        self.remote = getattr(self.server, "phone", False) or not _loopback(self.client_address[0])
        self.away = getattr(self.server, "away", False)
        if _cross_site(method, self.path, self.headers):
            return self._deny(403, AWAY_403 if self.away else None)
        if not self.remote:
            if self._relayed():   # (hardening)
                return self._deny(403)
            return self._guard_host() and (method == "GET" or self._guard_origin())
        if self.away:
            return self._gate_away(method)
        if not phone.enabled():   # (the listener closes when the link is turned off; this is the moment between)
            return self._deny(401)
        own, port = self.server.server_address[:2]
        if own in ("0.0.0.0", ""):   # [ui] host set to every address by hand: the home-network one is ours
            own = phone.lan_address()
        host = (self.headers.get("Host") or "").lower()
        if not own or host != f"{own}:{port}":
            return self._deny(403)
        if method != "GET":
            o = urlparse(self.headers.get("Origin") or "")
            if o.scheme != "http" or o.netloc.lower() != host:
                return self._deny(403)
        p = urlparse(self.path).path
        pol, what = phone_api.policy(method, p)
        if pol == "open" and p.startswith("/static/"):   # (the home-screen manifest and icons; pairing is the link's)
            return True
        tok = self._cookie(phone.LAN_COOKIE)
        self.device = phone.device_for(tok, self.client_address[0])   # (a token from before the move, on the home network)
        if self.device is None:
            return self._deny(401, clear=bool(tok))
        self.set_cookie = phone_api.home_cookie(tok)   # (its life runs from this use)
        if pol == "pc":
            return self._deny(403, json.dumps({"error": f"That needs the PC ({what}): it can't be done from a phone."}).encode(),
                              "application/json")
        return True

    def _gate_away(self, method: str) -> bool:
        """The link's listener: what Tailscale Funnel (or Serve, in Private mode) brings in from outside. Its own ts.net
        name in Host, https:// that name as Origin on anything but GET; open before a token: the pairing page, its claim
        and its wait, the move page and its redeem, the service worker, the home-screen manifest and icons (none with
        data); everything else the one token (cookie MAIN_COOKIE) and the phone policy (PC-only routes refused). Every
        refusal is the generic one (nothing says what exists), and a refused token's 401 clears the phone's caches."""
        from ..core import tailnet
        if not phone.enabled() or not tailnet.STATE["host"]:
            return self._deny(401, AWAY_401)
        host = (self.headers.get("Host") or "").lower()
        if host != tailnet.STATE["host"].lower():
            return self._deny(403, AWAY_403)
        if method != "GET":
            o = urlparse(self.headers.get("Origin") or "")
            if o.scheme != "https" or o.netloc.lower() != host:
                return self._deny(403, AWAY_403)
        pol, what = phone_api.policy(method, urlparse(self.path).path)
        if pol == "open":
            return True
        tok = self._cookie(phone.MAIN_COOKIE)
        old = None if tok else self._cookie(phone.OLD_AWAY_COOKIE)   # (a phone that used away from home in 1.1/1.2)
        self.device = phone.device_for(tok or old, "", away=True)   # Funnel's loopback: no address to keep, no header read
        if self.device is None:
            return self._deny(401, AWAY_401, clear=bool(tok or old))
        if getattr(self, "_slow", None) is not None:   # a phone's request: its uploads and streams take as long as they take
            self._slow.cancel()
        self.set_cookie = phone_api.main_cookie(tok or old)   # (its life runs from this use)
        if old:   # the same token under the one name, and the old name gone
            self.set_cookie = [self.set_cookie, phone_api.gone_cookie(phone.OLD_AWAY_COOKIE)]
        if pol == "pc":
            return self._deny(403, json.dumps({"error": f"That needs the PC ({what}): it can't be done from a phone."}).encode(),
                              "application/json")
        return True

    def _deny(self, status: int, body: bytes | None = None, ctype: str = "text/plain; charset=utf-8", clear: bool = False) -> bool:
        """401 / 403 and nothing else: no page, no data, the connection closed (the body is never read). clear: a token
        was shown and refused (removed, or the link off), so the phone clears its caches and storage with this answer."""
        if body is None:
            body = (b"This phone isn't connected to UnderCover. On the PC: SafeHouse, Settings, Your phone."
                    if status == 401 else b"Forbidden")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if clear:
            self.send_header("Clear-Site-Data", '"cache", "storage"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        return False

    def _cookie(self, name: str) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def _other_method(self):
        if getattr(self.server, "phone", False) or not _loopback(self.client_address[0]):
            return self._deny(401, AWAY_401 if getattr(self.server, "away", False) else None)
        self.send_error(HTTPStatus.NOT_IMPLEMENTED, f"Unsupported method ({self.command!r})")

    do_HEAD = do_PUT = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = _other_method

    # routing
    def do_GET(self):
        if not self._gate("GET"):   # also resets the last request's body: a keep-alive connection reuses this handler
            return
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        try:
            if self.guest is not None:   # a guest's request: answered from the guest's own table, and by nothing below
                return guest_api.answer(self, "GET", p)
            if p == "/api/work":
                from ..core import worklist
                return self._json(worklist.status())
            if (train_api.handle(self, "GET", p) or safehouse_api.handle(self, "GET", p)
                    or frontman_api.handle(self, "GET", p) or speakeasy_api.handle(self, "GET", p)
                    or doctor_api.handle(self, "GET", p) or phone_api.handle(self, "GET", p)
                    or remote_api.handle(self, "GET", p) or trash_api.handle(self, "GET", p)
                    or themes_api.handle(self, "GET", p) or ear_api.handle(self, "GET", p)
                    or vault_api.handle(self, "GET", p) or gamepause_api.handle(self, "GET", p)
                    or update_api.handle(self, "GET", p)):
                return
            if p in ("/", "/index.html"):
                return self._static("index.html")
            if p in ("/move", "/away"):   # the page that moves a phone paired before the link onto it
                return self._static("move.html")
            if p == "/sw.js":   # the phone app's service worker (1.2): only where a phone can register one
                return self._static("sw.js") if self.away else self._error("Not found", 404)
            if p == "/pair":
                return self._static("pair.html")
            if p.startswith("/static/"):
                return self._static(p.removeprefix("/static/"))
            if p.startswith("/files/"):
                return self._file(p, download="download" in q)
            if p == "/api/status":
                auto = next((j.id for j in JOBS.values() if j.kind == "auto" and not j.finished), None)
                cover = next((j.id for j in JOBS.values() if j.kind == "cover" and not j.finished), None)
                training = None   # a voice training anywhere (Train tab, "Do it all" or a one-shot): for the header chip
                for name, a in list(train_api.ACTIVE.items()):
                    if a["kind"] in ("train", "auto") and not a["job"].finished:
                        ev = next((e for e in reversed(a["job"].events) if e.get("epoch") or e.get("eta")), {})
                        training = {"project": name, "epoch": ev.get("epoch"), "epochs": ev.get("epochs"), "eta": ev.get("eta")}
                        break
                from ..core import worklist
                w = worklist.status()
                work = {"held": w["held"], "resume": w["resume"], "running": w["running"][:1],
                        "queued": sum(i["state"] in ("queued", "paused") for i in w["queue"]), "armed": w["armed"],
                        "start": w["start"], "start_at": w["settings"].get("start_at"),
                        "waits_until": w.get("waits_until"), "waits_for": w.get("waits_for")}   # B3: the strip says the wait
                from ..core import addons, gamepause, lowprofile, storage
                ga = gamepause.STATE.get("asking")   # the game pause's open question: every page and a paired phone show it
                work["game_ask"] = {**ga, "reason": gamepause.STATE.get("reason") or ""} if ga else None
                return self._json({**STATUS, "queue": GPU_QUEUE.qsize(), "stale": code_stamp() != STARTUP_STAMP,
                                   "auto_job": auto, "cover_job": cover, "training": training, "work": work,
                                   "ytdlp_updated": ytdlp_swapped(), "build": BUILD,
                                   "low_profile": lowprofile.status(),   # (absent = None: no card to share, the control hides)
                                   "tour": firstrun.tour_status(),   # the First assignment's spotlight tour (web/firstrun.js)
                                   "client": "remote" if self.afar else "phone" if self.remote else "pc",
                                   "device": self.device and self.device["name"],
                                   "afar": self.afar and {"person": self.afar["label"], "device": self.afar["name"],
                                                          "owner": self.afar["owner"], "full": self.afar["full"]},
                                   # things done from afar, for the PC only: its tray icon and its page say each new one
                                   "from_afar": None if self.remote or self.afar else remote_api.said(),
                                   # new browsers that ask to be added: for the PC's page and the owner's with full rights
                                   "new_browsers": remote_api.asking(self.afar) if self.afar or not self.remote else None,
                                   "moving": bool(storage.MOVING),   # (a Storage move: an upload refused meanwhile may arrive as a drop)
                                   "move": _move_state() if self.remote and not self.away else None,
                                   # which install answers (phase 25: setup's yt-dlp step waits only for its own server)
                                   "app_folder": None if self.remote or self.afar else str(ROOT),
                                   # how it's started again, said when it stops: the Start menu, or a source checkout's .bat
                                   "launcher": None if self.remote or self.afar else about.LAUNCHER})
            if p == "/api/voices":
                return self._json(voices_json())
            m = re.fullmatch(r"/api/voices/([a-z0-9-]+)/preview", p)
            if m:   # its "Go undercover as ..." line (core/voicepreview), made with the voice
                from ..core import voicepreview
                from ..core.voices import ModelError as _ME, get_voice as _gv
                try:
                    v = _gv(m.group(1))
                except _ME:
                    return self._error("Not found", 404)
                if not voicepreview.fresh(v):
                    return self._error("Its preview line isn't made yet.", 404)
                return self._send_file(voicepreview.clip(v), cache="no-store")
            if p == "/api/search":
                from ..core.voices import ModelError, search
                term = (q.get("q") or [""])[0]
                try:
                    res = search(term, limit=12)
                except ModelError as e:
                    return self._error(str(e))
                return self._json([{"n": i + 1, "name": r.name, "repo": r.repo, "file": r.file,
                                    "size": r.size, "url": r.url, "version": r.version, "sr": r.sr,
                                    "epochs": r.epochs, "steps": r.steps} for i, r in enumerate(res)])
            if p == "/api/jobs":   # running jobs + those finished in the last hour, newest first (the page's job feed)
                now, out = time.time(), []
                # the job sheet's log rides along while a job runs, and for the one that ended last (a failed job's last
                # lines are where people look), never for every finished job: phones and Remote poll this list
                ended = [j for j in list(JOBS.values()) if j.finished and j.ended and now - j.ended < LAST_LOG_S]
                last = max(ended, key=lambda j: j.ended).id if ended else None
                from ..core import guest, remote
                known = remote.guests()   # (whose each job is, by the name the owner gave them: Running's labels)
                for j in sorted(list(JOBS.values()), key=lambda j: -j.created):
                    if not j.finished or (j.ended and now - j.ended < 3600):
                        try:
                            out.append({**j.snapshot(log=not j.finished or j.id == last), **guest.said([j.by], known)})
                        except Exception:   # noqa: BLE001 - one odd job mustn't hide the others
                            out.append({"id": j.id, "kind": j.kind, "state": j.state, "title": j.title})
                return self._json(out)
            m = re.fullmatch(r"/api/jobs/(\w+)/events", p)
            if m:
                return self._sse(m.group(1))
            self._error("Not found", 404)
        except LookupError as e:
            self._error(str(e), 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_POST(self):
        if not self._gate("POST"):
            return
        p = urlparse(self.path).path
        before = set(JOBS)
        jobs.ORIGIN.h = self   # jobs made while answering this request remember it (a concurrent request's don't)
        try:
            if self.guest is not None:   # a guest's request: answered from the guest's own table, and by nothing below
                return guest_api.answer(self, "POST", p)
            m = re.fullmatch(r"/api/jobs/(\w+)/retry", p)
            if m:
                return self._retry(m.group(1))
            return self._route_post(p)
        except ClientError as e:
            self.close_connection = True
            self._error(str(e), e.status)
        except LookupError as e:
            self._error(str(e), 404)
        except jobs.TooManyJobs as e:   # (one phone's cap on work: the page says it as it is)
            self._error(str(e), 429)
        except Exception as e:
            self._error(friendly(e), 500)
        finally:
            jobs.ORIGIN.h = None
            self._remember_request(p, before)

    def _route_post(self, p: str):
        if p.startswith("/api/work/"):
            return self._work(p[len("/api/work/"):], self._body())
        if (train_api.handle(self, "POST", p) or safehouse_api.handle(self, "POST", p)
                or frontman_api.handle(self, "POST", p) or speakeasy_api.handle(self, "POST", p)
                or doctor_api.handle(self, "POST", p) or phone_api.handle(self, "POST", p)
                or remote_api.handle(self, "POST", p) or trash_api.handle(self, "POST", p) or themes_api.handle(self, "POST", p)
                or ear_api.handle(self, "POST", p) or vault_api.handle(self, "POST", p)
                or gamepause_api.handle(self, "POST", p) or lowprofile_api.handle(self, "POST", p)
                or firstrun_api.handle(self, "POST", p) or update_api.handle(self, "POST", p)):
            return
        if p == "/api/voices/install":
            return self._start_install(self._body())
        if p == "/api/voices/upload":
            return self._voice_upload()
        if p == "/api/open-folder":
            return self._open_folder(self._body())
        if p == "/api/restart":
            return self._restart()
        if p == "/api/quit":
            return self._quit()
        m = re.fullmatch(r"/api/jobs/(\w+)/cancel", p)
        if m:
            job = JOBS.get(m.group(1))
            if job and self.remote and _pc_only(job):
                return self._error(PC_ONLY_JOB, 403)
            if job:
                job.cancel = True
            return self._json({"ok": True})
        self._error("Not found", 404)

    # Retry (phase 10): a failed cover, speech, one-shot or voice install starts again from the request that started it
    RETRY_KINDS = ("cover", "speech", "auto", "install")

    def _remember_request(self, p: str, before: set):
        for jid in set(JOBS) - before:
            j = JOBS.get(jid)
            if j is not None and j.origin is self and j.kind in self.RETRY_KINDS and isinstance(self._read, dict) and not getattr(j, "editing", None):
                j.retry_req = (p, dict(self._read))
            if j is not None and j.origin is self:
                j.pc_only = phone_api.policy("POST", p)[0] == "pc"   # started by a PC-only route: the PC's to stop
                j.origin = None   # only needed until now: don't keep the request (and its connection) alive

    def _retry(self, job_id: str):
        job = JOBS.get(job_id)
        if job is None or not getattr(job, "retry_req", None):
            return self._error("That job can't be started again from here: start it from its module.", 404)
        if job.state != "error":
            return self._error("Only work that failed can be retried.")
        p, body = job.retry_req
        if self.remote and (_pc_only(job) or phone_api.policy("POST", p)[0] == "pc"):   # (the replay runs as the PC)
            return self._error(PC_ONLY_JOB, 403)
        if self.afar is not None and phone_api.remote_policy("POST", p)[0] not in ("yes", "owner" if self.afar["full"] else "yes"):
            return self._error(PC_ONLY_JOB, 403)   # (the replay skips the gate: the route it replays is held to Remote's rules here)
        r = _Replay(p, body)
        r.remote, r.device, r.afar = self.remote, self.device, self.afar   # (a phone's retry counts against its cap)
        before = set(JOBS)
        jobs.ORIGIN.h = r
        try:
            r._route_post(p)
        except LookupError as e:
            return self._error(str(e), 404)
        except jobs.TooManyJobs as e:
            return self._error(str(e), 429)
        finally:
            jobs.ORIGIN.h = self
        new = [JOBS[j] for j in set(JOBS) - before if j in JOBS and JOBS[j].origin is r]
        if r.status >= 400 or not new:
            return self._error((r.out or {}).get("error") or "It couldn't be started again.", r.status if r.status >= 400 else 409)
        for j in new:
            j.retry_req, j.origin, j.pc_only = (p, body), None, _pc_only(job)
        self._json({"ok": True, "job": new[0].id, "was": job_id})

    def do_DELETE(self):
        if not self._gate("DELETE"):
            return
        from ..core import trash
        from ..core.voices import ModelError, remove_to_aside
        p = urlparse(self.path).path
        try:
            if self.guest is not None:   # a guest's request: answered from the guest's own table, and by nothing below
                return guest_api.answer(self, "DELETE", p)
            if (train_api.handle(self, "DELETE", p) or safehouse_api.handle(self, "DELETE", p)
                    or speakeasy_api.handle(self, "DELETE", p) or themes_api.handle(self, "DELETE", p)):
                return
            m = re.fullmatch(r"/api/voices/([a-z0-9-]+)", p)
            if not m:
                return self._error("Not found", 404)
            # set aside, not deleted (Internal Affairs P5-1): POST /api/library/aside/<aside>/restore brings it back
            r = remove_to_aside(m.group(1))
            gpu.forget_voice(m.group(1))
            if r.get("with"):
                gpu.forget_voice(r["with"])
            self._json({"ok": True, **r})
        except ClientError as e:
            self.close_connection = True
            self._error(str(e), e.status)
        except ModelError as e:
            self._error(str(e))
        except LookupError as e:
            self._error(str(e), 404)
        except trash.AfarRefused as e:   # a delete for good was reached by a request from afar (core/trash.py)
            from ..core.doctor import log as doctor_log
            doctor_log(f"The trash: refused, nothing deleted. {e}")
            self._error("That would delete something for good, which is never done from afar. Nothing was deleted; do it at the PC.", 403)
        except PermissionError:
            # still open after fsutil.retry's ~3 s: usually a player streaming it, here or in another app
            self._error("Windows wouldn't let go of that file: something still has it open (a player on this page, or "
                        "another app such as a media player). Close it, wait a few seconds and try again.", 409)
        except Exception as e:
            self._error(friendly(e), 500)

    # static + files
    def _static(self, rel: str):
        """A page file, by its path under the page's folder. no-cache as before (the browser asks every time), now with
        an ETag: an unchanged file is a 304 with no body. Over the network (a phone) text files go gzipped when the
        browser takes it."""
        f = _inside(WEB, rel, strict=True)
        if f is None:
            return self._error("Not found", 404)
        f = f.resolve()
        if WEB.resolve() not in f.parents or not f.is_file():
            return self._error("Not found", 404)
        page = static_page(f)
        gz = self.remote and page.vary and takes_gzip(self.headers.get("Accept-Encoding"))
        etag = page.etag_gz if gz else page.etag
        match = self.headers.get("If-None-Match")
        fresh = match is not None and (match.strip() == "*" or etag in [t.strip().removeprefix("W/") for t in match.split(",")])
        self.send_response(304 if fresh else 200)
        if not fresh:
            body = page.gzipped() if gz else page.body
            self.send_header("Content-Type", page.ctype)
            self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        if page.vary:
            self.send_header("Vary", "Accept-Encoding")
        if gz and not fresh:
            self.send_header("Content-Encoding", "gzip")
        if page.csp:
            self.send_header("Content-Security-Policy", page.csp)
        self.end_headers()
        if not fresh:
            self.wfile.write(body)

    def _file(self, url_path: str, download: bool, may=None):
        """A file under one of the app's own folders. may: a guest's rule (app/guest_api.may_file), asked of the real
        path this request would open, resolved once here, and that same path is the one opened."""
        parts = url_path.split("/", 3)  # ['', 'files', root, rel]
        roots = _roots()
        if len(parts) < 4 or parts[2] not in roots:
            return self._error("Not found", 404)
        root = roots[parts[2]]
        f = _inside(root, unquote(parts[3]))
        if f is None:
            return self._error("That file no longer exists.", 404)
        f = f.resolve()
        if root not in f.parents or not f.is_file():
            return self._error("That file no longer exists.", 404)
        if self.remote and f.suffix.lower() not in AUDIO_EXT:   # a phone plays and downloads audio, nothing else (phase 11)
            return self._error("That file no longer exists.", 404)
        if may is not None and not may(f):   # (not theirs: answered as a file that isn't there)
            return self._error("That file no longer exists.", 404)
        self._send_file(f, download)

    def _send_file(self, f: Path, download: bool = False, cache: str | None = None):
        """A file the caller has already checked, with HTTP Range (audio seeks) and an optional Cache-Control."""
        size = f.stat().st_size
        start, end = 0, size - 1
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if rng and (rng.group(1) or rng.group(2)):
            if rng.group(1):
                start = int(rng.group(1))
                end = int(rng.group(2)) if rng.group(2) else size - 1
            else:  # suffix range: last N bytes
                start = max(0, size - int(rng.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(f.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if cache:
            self.send_header("Cache-Control", cache)
        if download:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(f.name)}")
        self.end_headers()
        with open(f, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    # SSE
    def _sse(self, job_id: str, job=None, through=None):
        """A job's events as they come. job, through: a guest's (app/guest_api.py): the job it already looked up as
        theirs, and what makes each event a guest's."""
        job = job or JOBS.get(job_id)
        if not job:
            return self._error("That job isn't running anymore.", 404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")       # proxies / security software: pass events on as they come
        self.send_header("Content-Encoding", "identity")
        self.end_headers()
        self.wfile.write(b":" + b" " * 2048 + b"\n\n")   # some filters hold a stream back until a few KB have passed
        self.wfile.flush()
        i = 0
        while True:
            if not self._still_in():   # removed, or the phone link (or Remote) turned off
                self.close_connection = True
                return
            with job.cond:
                if i >= len(job.events) and not job.finished:
                    job.cond.wait(timeout=15)
                new = job.events[i:]
                i += len(new)
                done = job.finished and i >= len(job.events)
            if not new:
                self.wfile.write(b": keepalive\n\n")
            for ev in new:
                self.wfile.write(f"data: {json.dumps(through(ev) if through else ev)}\n\n".encode())
            self.wfile.flush()
            if done:
                self.close_connection = True
                return

    # actions


    def _work(self, action: str, b: dict):
        """Pause / Resume and the overnight queue (core/worklist.py)."""
        from ..core import worklist
        from ..core.voices import ModelError
        try:
            if action == "pause":
                return self._json(worklist.pause_all())
            if action == "resume":
                return self._json(worklist.resume_all())
            if action == "to-queue":   # "Train tonight instead": a held entry becomes an overnight queue item
                return self._json(worklist.to_queue(str(b.get("id") or "")))
            if action == "forget":   # Dismiss the paused work instead of resuming it
                return self._json(worklist.forget_paused())
            if action == "add":
                # a project queued from the Deep path names it as "project" (the target is the project's id)
                return self._json(worklist.add(b.get("kind", ""), b.get("target") or b.get("project") or "", now=bool(b.get("now")),
                                               mode=b.get("mode") or None,
                                               options={k: b[k] for k in ("voice_name", "length", "sr") if k in b}))
            if action == "remove":
                return self._json(worklist.remove(b.get("id", "")))
            if action == "estimate":   # {kind, target, mode}: the one "how long" every page shows (P8-10)
                return self._json(worklist.estimate_for(b.get("kind", ""), b.get("target") or "", b.get("mode") or None))
            if action == "order":
                return self._json(worklist.reorder(b.get("ids") or []))
            if action == "start":   # {"at": "23:00"} or {} = now; {"stop": true} = don't start more
                return self._json(worklist.arm(False if b.get("stop") else (b.get("at") or None)))
            if action == "settings":
                return self._json(worklist.settings(**{k: b[k] for k in ("finish_by", "keep_awake", "start_at") if k in b}))
            if action == "dismiss":
                return self._json(worklist.dismiss_report())
        except (ModelError, LookupError) as e:
            return self._error(str(e))
        self._error("Not found", 404)


    def _start_install(self, body: dict):
        from ..core.voices import ModelError, download_and_install, last_search
        src, name = body.get("url"), body.get("name")
        n = body.get("n")   # legacy: position in the last search (pages from before 2026-10-09)
        if n and not src:
            res = last_search()
            if not 1 <= int(n) <= len(res):
                return self._error("Search again; those results are out of date.")
            src = res[int(n) - 1]
        if not src:
            return self._error("Paste a link or pick a search result.")
        from ..core import storage
        why = storage.start_writing()   # (a voice landing in the old folder mid-copy fails the move; once listed, the
        if why:                         # job holds a move back: the reservation covers the moment until then)
            return self._error(why, 409)
        try:
            job = Job("install", title=f"Installing {name or getattr(src, 'name', None) or 'a voice'}")
            JOBS[job.id] = job
        finally:
            storage.done_writing()

        def run():
            last, seen = [0.0], []

            def progress(done, total):
                if job.cancel:
                    raise Cancelled()
                if progress.file not in seen:
                    seen.append(progress.file)
                now = time.time()
                if now - last[0] > 0.25 or (total and done >= total):
                    last[0] = now
                    # each file is its own round, named (1.0.1: the button counted 0-100 % twice, the second time
                    # for the voice's index, with no word for it)
                    part = ("index" if progress.file.lower().endswith(".index") else "file") if len(seen) > 1 else ""
                    what = {"index": "its index", "file": "its next file"}.get(part)
                    job.push(stage="downloading", frac=round(done / total, 3) if total else None, part=part,
                             message=f"Downloading {what + ': ' if what else ''}{done / 1e6:.0f} MB"
                                     + (f" of {total / 1e6:.0f} MB" if total else ""))
            progress.file = ""   # (set by the download for each file it fetches)
            try:
                with job.cond:
                    job.state = "running"
                from ..core import voicepreview
                from ..core.voices import download_staged, slug, voices_dir
                if name and (voices_dir() / slug(name)).exists():   # (before the download, as a direct install said it)
                    raise ModelError(f"A voice called '{slug(name)}' is already installed. Pick another name or remove it first.")
                v = voicepreview.import_voice(lambda: download_staged(src, name, progress), job)
                from ..core.voices import display_name
                job.finish("done", message=f"Installed {display_name(v)}", voice=v.name)
            except Cancelled:
                job.finish("cancelled", message="Cancelled.")
            except ModelError as e:
                job.finish("error", message=str(e))
            except Exception as e:
                job.finish("error", message=friendly(e, "installing the voice"), plain=jobs.is_plain(e))

        threading.Thread(target=run, daemon=True).start()  # network-bound; doesn't need the GPU thread
        self._json({"job": job.id})

    def _restart(self):
        """Restart the server process to load updated code. {"now": true}: stop whatever is running (Stop, not Pause:
        the user's "the stop has to be a stop") and restart at once. Without it, any unfinished work that Pause doesn't
        set aside (a cover, a speech, a one-shot, a voice install, ...: _unfinished_work) is refused with what's running
        and "now_ok" (the page offers "Restart now (stops running work)"); voice work pauses first as before. Work that
        can't stop halfway (a Storage move, an add-on, Make smaller, the yt-dlp update) is refused even with "now"."""
        now = bool(self._body().get("now"))
        running = [j for j in JOBS.values() if not j.finished]
        blocking = _unfinished_work()
        whole = [j for j in blocking if j.kind in UNSTOPPABLE_KINDS]
        if whole:
            return self._json({"error": f"Running now: {', '.join(j.title or j.kind for j in whole)}. It can't be stopped "
                                        "halfway: wait for it to finish, then restart.",
                               "busy": [j.title or j.kind for j in whole]}, 409)
        if now and running:
            for j in running:
                j.cancel = True
                if j.control is not None:
                    j.control.stop = True
            try:
                from ..doubleagent.api import ACTIVE
                for a in list(ACTIVE.values()):
                    if a.get("control") is not None:
                        a["control"].stop = True
            except Exception:   # noqa: BLE001 - the restart ends them anyway
                pass
            self._json({"ok": True, "stopped": [j.title or j.kind for j in running]})
            RESTART.set()
            threading.Thread(target=SERVER.shutdown, daemon=True).start()
            return
        if blocking:
            what = ("A cover is still being made" if any(j.kind == "cover" for j in blocking)
                    else "Something is still being made")
            return self._json({"error": f"{what}. Wait for it to finish, or restart now (it stops).",
                               "busy": [j.title or j.kind for j in blocking], "now_ok": True}, 409)
        from ..core import worklist
        if worklist.active():
            # Voice work: pause it (training keeps its place), restart, and resume it automatically after (in the new
            # process: RESTARTING keeps this one's loop from resuming it meanwhile)
            worklist.RESTARTING.set()
            worklist.pause_all(resume_after_restart=True)

            def when_paused():
                t0 = time.time()
                while worklist.active() and time.time() - t0 < 180:
                    time.sleep(1)
                if not _wait_late_work():
                    print("The restart was called off: work started while voice work paused didn't finish in time.",
                          flush=True)
                    worklist.restart_abandoned()
                    return
                RESTART.set()
                SERVER.shutdown()
            threading.Thread(target=when_paused, daemon=True).start()
            return self._json({"ok": True, "pausing": True, "busy": [j.title or j.kind for j in running], "now_ok": True})
        self._json({"ok": True})
        RESTART.set()
        threading.Thread(target=SERVER.shutdown, daemon=True).start()  # makes serve_forever() return in main()

    def _quit(self):
        """Stop UnderCover (there may be no window to close when it was started by double-click). Refused while
        anything Pause doesn't set aside is unfinished (_unfinished_work: a cover, a speech, a Storage move, ...); voice
        work is paused first (it keeps its place for Resume next time)."""
        if _unfinished_work():
            return self._error("Something is still being made. Wait for it to finish (or cancel it), then quit.", 409)
        from ..core import worklist

        def stop():
            if worklist.active():
                worklist.pause_all()
                t0 = time.time()
                while worklist.active() and time.time() - t0 < 180:
                    time.sleep(1)
                if not _wait_late_work():   # (the voice work stays paused, kept for Resume, as Pause leaves it)
                    print("Quit was called off: work started while voice work paused didn't finish in time.", flush=True)
                    return
            SERVER.shutdown()   # serve_forever() returns in main(), which exits
        self._json({"ok": True, "pausing": worklist.active()})
        threading.Thread(target=stop, daemon=True).start()

    def _voice_upload(self):
        """Install a voice from a dropped .ucvoice/.zip/.pth file (body = raw file bytes)."""
        import tempfile
        from ..core.voices import ModelError, _guess_name, install
        n = self._length()
        fname = Path(unquote(self.headers.get("X-Filename") or "voice.zip")).name
        if Path(fname).suffix.lower() not in (".ucvoice", ".zip", ".pth"):
            return self._error("Drop a voice as a .ucvoice voice pack, or a model as a .zip or .pth file.")
        if not n or n > CONFIG["voices"]["max_download_gb"] * 1e9:
            return self._error("That file is empty or too large to be a voice model.")
        name = unquote(self.headers.get("X-Name") or "") or _guess_name("", fname)
        from ..core import storage
        why = storage.start_writing()   # (refused while a Storage move runs; a move waits for it)
        if why:
            self.close_connection = True   # (the body isn't read)
            return self._error(why, 409)
        work = None
        try:
            work = Path(tempfile.mkdtemp(prefix="vup_", dir=path("cache_dir")))
            f = work / fname
            with open(f, "wb") as out:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    out.write(chunk)
                    left -= len(chunk)
            try:   # staged, its preview line made there, then listed (rc-preview)
                from ..core import voicepack, voicepreview
                from ..core.voices import staged_name, staging_dir
                if f.suffix.lower() == voicepack.SUFFIX:   # (a voice pack: its manifest, sizes and SHA-256 first, 1.1)
                    v = voicepack.import_pack(f, wait=20.0)
                else:
                    v = voicepreview.import_voice(lambda: install(f, staged_name(name), source=f"file: {fname}", root=staging_dir()),
                                                  wait=20.0)   # (this request waits: past that the backfill makes it)
            except ModelError as e:
                return self._error(str(e))
            self._json({"voice": v.name})
        finally:
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)
            storage.done_writing()

    def _open_folder(self, body: dict):
        """Show a cover in the file manager (by history id), or open the output folder (core/platform)."""
        from ..frontman.pipeline import history
        hid = body.get("history_id")
        item = next((h for h in history() if h["id"] == hid), None) if isinstance(hid, str) else None
        vdir = path("voices_dir") / str(body.get("voice") or "")
        if body.get("voice") and re.fullmatch(r"[a-z0-9-]+", body["voice"]) and vdir.is_dir():
            platform.open_folder(vdir)
        elif item:
            platform.show_in_folder(item["output"])
        else:
            platform.open_folder(path("output_dir"))
        self._json({"ok": True})


class StaticPage:
    """A page file as served: its bytes, ETag, Content-Type, CSP (pages) and gzipped bytes (text files, for phones)."""
    GZIP_TYPES = (".html", ".js", ".css", ".json", ".svg", ".webmanifest", ".txt")
    GZIP_MIN = 1024   # (smaller files gain nothing)

    def __init__(self, f: Path, body: bytes):
        import hashlib
        self.body = body
        tag = hashlib.sha256(body).hexdigest()[:20]
        self.etag, self.etag_gz = f'"{tag}"', f'"{tag}-gz"'
        self.ctype = (mimetypes.guess_type(f.name)[0] or "application/octet-stream") + "; charset=utf-8"
        self.csp = csp(body) if f.suffix == ".html" else None
        text = f.suffix.lower() in self.GZIP_TYPES and len(body) >= self.GZIP_MIN
        self._gzip = None
        self.vary = text   # (a phone's answer differs by Accept-Encoding: every answer says so, for any cache between)

    def gzipped(self) -> bytes | None:
        """The gzipped bytes of a text file (made on a phone's first ask: the PC never needs them), else None. Two
        threads making them at once make the same bytes."""
        if self.vary and self._gzip is None:
            import gzip
            self._gzip = gzip.compress(self.body, compresslevel=6, mtime=0)
        return self._gzip


def takes_gzip(accept: str | None) -> bool:
    """Accept-Encoding names gzip, without q=0."""
    for part in (accept or "").split(","):
        name, *params = [x.strip().lower() for x in part.split(";")]
        if name == "gzip":
            q = next((p[2:] for p in params if p.startswith("q=")), "1")
            try:
                return float(q) > 0
            except ValueError:
                return False
    return False


_STATIC: dict = {}   # resolved path -> ((st_ino, st_mtime_ns, st_size), StaticPage): made once per change (perf2)
_STATIC_LOCK = threading.Lock()


def static_page(f: Path) -> StaticPage:
    """The StaticPage for a file under WEB, made again only when the file's stat changes (the stat comes before the
    read, so an edit racing it is seen on the next request). Holds at most the page files themselves (about 1 MB)."""
    st = f.stat()
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _STATIC_LOCK:
        hit = _STATIC.get(str(f))
    if hit and hit[0] == stamp:
        return hit[1]
    page = StaticPage(f, f.read_bytes())
    with _STATIC_LOCK:
        _STATIC[str(f)] = (stamp, page)
        while len(_STATIC) > 256:   # (only WEB's files come here; a bound all the same)
            _STATIC.pop(next(iter(_STATIC)))
    return page


def csp(html: bytes) -> str:
    """The pages' Content-Security-Policy (phase 14, for themes): scripts, styles, fonts and everything else from this
    origin only. Inline scripts are allowed by their hash (the head's theme script, the pairing page), inline styles
    because the pages use style attributes and the theme maker previews through a <style>; data: images for the favicon
    and the CSS masks. A theme's css can't fetch anything from elsewhere, even if a check missed a url()."""
    import base64
    import hashlib
    page = html.replace(b"\r\n", b"\n").replace(b"\r", b"\n")   # the HTML parser turns CRLF into LF before hashing
    hashes = " ".join(f"'sha256-{base64.b64encode(hashlib.sha256(m.group(1)).digest()).decode()}'"
                      for m in re.finditer(rb"<script>(.*?)</script>", page, re.S))
    return ("default-src 'self'; script-src 'self'" + (f" {hashes}" if hashes else "") + "; style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; img-src 'self' data:; media-src 'self'; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


class _Replay(Handler):
    """A request played again without a connection (Retry): the same routes, the answer kept instead of sent."""
    def __init__(self, p: str, body: dict):   # noqa: D107 - no socket, so BaseHTTPRequestHandler's own setup is skipped
        self.path, self._read, self.out, self.status = p, dict(body), None, 200
        self.headers = {"Content-Length": "0"}

    def _json(self, obj, status=200):
        self.out, self.status = obj, status

    def _error(self, message, status=400):
        self.out, self.status = {"error": message}, status


class _RemoteIn:
    """A remote request's body, as the routes read it: read(n) gives n bytes unless the body ends first."""
    def __init__(self, stream, length: int):
        self._s, self._left, self.n = stream, length, 0

    def read(self, size: int = -1) -> bytes:
        want = self._left if size is None or size < 0 else min(size, self._left)
        out = bytearray()
        while len(out) < want:
            chunk = self._s.read(want - len(out))
            if not chunk:
                break
            out += chunk
        self._left -= len(out)
        self.n += len(out)
        return bytes(out)


class _RemoteOut:
    """What a route writes (a status line, headers, a body), turned into the stream's answer. Only the headers a page
    needs pass (never Set-Cookie: Remote has no cookies); a job feed's keep-alive comments are dropped, because the
    relay's budget counts messages and the session itself says the PC is there."""
    PASS = {"content-type": "Content-Type", "content-length": "Content-Length", "content-range": "Content-Range",
            "accept-ranges": "Accept-Ranges", "cache-control": "Cache-Control", "content-disposition": "Content-Disposition",
            "etag": "ETag"}
    MAX_HEAD = 65536

    def __init__(self, stream):
        self._s, self._head, self._feed, self._held = stream, bytearray(), False, b""

    @property
    def answered(self) -> bool:
        return self._head is None

    def write(self, data) -> int:
        data = bytes(data)
        if self._head is None:
            self._body(data)
            return len(data)
        self._head += data
        end = self._head.find(b"\r\n\r\n")
        if end < 0:
            if len(self._head) > self.MAX_HEAD:
                raise OSError("a response without an end to its headers")
            return len(data)
        lines, rest = bytes(self._head[:end]).decode("iso-8859-1").split("\r\n"), bytes(self._head[end + 4:])
        self._head = None
        parts = lines[0].split(" ", 2)
        status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 500
        headers = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            name = self.PASS.get(k.strip().lower())
            if name:
                headers[name] = v.strip()
        self._feed = headers.get("Content-Type", "").startswith("text/event-stream")
        self._s.respond(status, headers)
        if rest:
            self._body(rest)
        return len(data)

    def _body(self, data: bytes):
        if not self._feed:
            return self._s.write(data)
        events = (self._held + data).split(b"\n\n")
        self._held = events.pop()   # (an event not finished yet)
        keep = [e for e in events if any(line and not line.startswith(b":") for line in e.split(b"\n"))]
        if keep:
            self._s.write(b"\n\n".join(keep) + b"\n\n")

    def flush(self):
        pass


class RemoteHandler(Handler):
    """A request that came through Remote's sealed session (core/remotelink.py): the same routes, with no socket. Who is
    asking was settled by the session (a known device key); nothing here reads an address, Host, Origin or a cookie,
    and the gates for this PC's own page and for phones are never asked: one that is reached is a fault, and refuses."""

    def __init__(self, req):   # noqa: D107 - no socket, so BaseHTTPRequestHandler's own setup is skipped
        from email.message import Message
        self.req = req
        self.command, self.path = req.method, req.path
        self.request_version, self.requestline = "HTTP/1.1", f"{req.method} {req.path} HTTP/1.1"
        self.headers = Message()
        for k, v in req.headers.items():
            self.headers[k] = v
        self.headers["Content-Length"] = str(req.length)
        self.client_address = ("remote", 0)   # a sentinel: never an address anything trusts
        self.server = None
        self.rfile, self.wfile = _RemoteIn(req.stream, req.length), _RemoteOut(req.stream)
        self.close_connection = True
        self.afar = dict(req.who)
        self.away, self._slow, self._shut = False, None, False

    def run(self):
        do = {"GET": self.do_GET, "POST": self.do_POST, "DELETE": self.do_DELETE}.get(self.command)
        if do is None:
            return self._error("Not found", 404)
        from ..core import trash
        rule, _, what = phone_api.remote_policy(self.command, urlparse(self.path).path)
        try:
            if rule == "bin":   # a delete with a trash form: from here to the answer this thread deletes nothing for
                trash.mark(self.afar, what)   # good (core/trash.py). Set before the gate: the mark only ever refuses
            do()
        finally:
            trash.clear()   # one request, this thread, whatever happened in it
        if not self.wfile.answered:   # (a route that returned without a word)
            self.req.stream.respond(500, {})

    def _no(self, message: str, status: int = 403) -> bool:
        self._json({"error": message}, status)
        return False

    def _gate(self, method: str) -> bool:
        """Remote's gate, alone (app/phone_api.ROUTES' fifth column): the device must still be on this PC; a route that
        isn't listed, or is the PC's, is refused for everyone; with full rights the owner's request is answered as the
        PC's own, without them as a phone's. Anyone else: _gate_guest."""
        self._read, self.set_cookie, self.device, self.guest = None, None, None, None
        who = self.req.still_valid()
        if who is None:
            return self._no("This device isn't on this PC any more.", 401)
        self.afar = who
        p = urlparse(self.path).path
        rule, pol, what = phone_api.remote_policy(method, p)
        if who["owner"] is not True:
            return self._gate_guest(method, p, who)
        if rule == "never":
            return self._no(f"That needs the PC ({what}): it can't be done from afar.")
        if rule == "trash":
            return self._no(f"That deletes something ({what}). From afar it waits for the trash; until then it's done at the PC.")
        if rule in ("owner", "bin") and not who["full"]:
            return self._no(f"Full rights from afar are switched off on this PC ({what}).")
        if rule == "bin":   # a delete with a trash form runs under the from-afar mark, or not at all (run() sets it)
            from ..core import trash
            if trash.marked() is None:
                return self._no(f"That deletes something ({what}); it's done at the PC.")
        self.remote = not who["full"]
        if self.remote:   # (a phone's rules: audio files only, its own cap on jobs)
            self.device = {"id": "remote-" + who["id"], "name": who["name"], "hash": None}
        if rule == "owner" and (method != "GET" or re.search(r"/(bundle|bundle\.zip|export)$", p)):
            remote_api.announce(who, what)
        from ..core import remote as remote_core
        remote_core.touch(who["id"])
        return True

    def _gate_guest(self, method: str, p: str, who: dict) -> bool:
        """A person the owner invited. Let in at all (core/remote.comes_in: sharing on, a mark of their own); the route
        is one a guest may have (app/phone_api.ROUTES' sixth column: every guest's, or their group's; a route that
        isn't "yes" from afar never is); then answered under a phone's rules and never as the PC's own, with their mark
        in self.guest, which sends the request to the guest's own table (app/guest_api.answer) and nowhere else."""
        from ..core import remote as remote_core
        if not remote_core.comes_in(who):
            return self._no(remote_core.NOT_SHARED if remote_core.SHARING else "Only this PC's owner can use it from afar for now.")
        need, groups = phone_api.guest_rule(method, p), who.get("groups")
        if need is None or (need != "all" and not (isinstance(groups, list) and need in groups)):
            return self._no(guest_api.NOT_A_GUESTS)
        self.remote, self.guest = True, who["pid"]
        self.device = {"id": "guest-" + who["pid"], "name": who["name"], "hash": None}   # (a phone's rules; the cap on jobs is the person's)
        remote_core.touch(who["id"])
        return True

    def _still_in(self) -> bool:
        return self.req.still_valid() is not None

    def _fault(self, *a, **kw):
        raise RuntimeError("a request from afar reached one of the PC's own checks")

    _gate_away = _guard_host = _guard_origin = _relayed = _cookie = _other_method = _fault


class ExclusiveServer(ThreadingHTTPServer):
    """On Windows, Python's default SO_REUSEADDR lets a SECOND server bind the same port, so two copies of
    UnderCover would answer requests at random. Bind exclusively so a second launch detects the first."""
    allow_reuse_address = False

    def _exclusive(self):
        platform.exclusive_bind(self.socket)

    def server_bind(self):
        self._exclusive()
        super().server_bind()

    def handle_error(self, request, client_address):
        """A client that went away mid-request (a closed tab, a phone that lost its signal, a kept-alive connection the
        browser let go) isn't a problem: nothing in the log. Anything else: Python's traceback, as before."""
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class PhoneServer(ExclusiveServer):
    """The second listener, on the home-network address, only while a phone paired there before the link still holds
    its LAN token (app/phone_api.py)."""
    phone = True   # every request it answers comes from the network
    daemon_threads = True
    MAX_LIVE = 32  # (1.1 hardening) connections open at once: past it, 503 and closed, nothing read

    def __init__(self, *a, **kw):
        self._live = threading.BoundedSemaphore(self.MAX_LIVE)
        super().__init__(*a, **kw)

    def process_request(self, request, client_address):
        if not self._live.acquire(blocking=False):
            try:
                request.settimeout(2)
                request.sendall(BUSY_503)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._live.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._live.release()

    def server_bind(self):
        """As ExclusiveServer, without HTTPServer's reverse DNS lookup of the address (getfqdn: ~5 s for an address
        with no name, so switching the phone's listener on hung that long)."""
        import socketserver
        self._exclusive()
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def _move_state() -> str:
    """For a phone paired on the home Wi-Fi before the one link (it answers on that listener, so it holds a LAN token):
    "ready" when the link is, so its Switch shows; "waiting" while the PC still has a setup step to do."""
    from ..core import tailnet
    return "ready" if phone.enabled() and tailnet.STATE["phase"] == "ready" else "waiting"


class AwayServer(PhoneServer):
    """The third listener (phase 20): loopback only, the one target of Tailscale Funnel; every request comes from the
    internet and passes _gate_away."""
    away = True


RELAYS = {platform.exe_name("tailscaled").lower()}   # programs that are never the PC's own client
_UNTOLD = [0.0]   # when the Doctor last said a connection's program couldn't be told


def _link_running() -> bool:
    from ..core import tailnet
    d = tailnet._P["daemon"]
    return bool(tailnet.STATE["want"]) or (d is not None and d.poll() is None)


def _relay_peer(client: tuple, local: tuple) -> bool:
    """Does a relay hold the client end of this local connection? When its program can't be told (the table or the
    program unreadable) while the link's daemon runs: yes (refused, said once in a while). Not on this OS: no."""
    try:
        pid = platform.tcp_client_pid(client, local)
    except platform.NotOnThisOS:
        return False
    if pid == os.getpid():
        return False
    if pid:
        from ..core import tailnet
        d = tailnet._P["daemon"]
        if d is not None and pid == d.pid:
            return True
        try:
            name = Path(platform.process_path(pid) or "").name.lower()
        except platform.NotOnThisOS:
            name = ""
        if name:
            return name in RELAYS
    if not _link_running():
        return False
    if time.time() - _UNTOLD[0] > 600:
        _UNTOLD[0] = time.time()
        from ..core.doctor import log
        log("Your phone: a connection to UnderCover on this PC couldn't be traced to a program while the phone link is on, "
            "so it was refused. If UnderCover's page on this PC won't load, turn the phone link off.")
    return True


def _loopback(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_loopback or bool(getattr(ip, "ipv4_mapped", None) and ip.ipv4_mapped.is_loopback)


def _clean_old_previews(max_age_h: float = 24):
    d = path("cache_dir") / "previews"
    if d.exists():
        for sub in d.iterdir():
            if sub.is_dir() and time.time() - sub.stat().st_mtime > max_age_h * 3600:
                shutil.rmtree(sub, ignore_errors=True)


def who_has_port(host: str, port: int, timeout: float = 2.0) -> dict:
    """The port UnderCover wants is taken: by whom. Asks the holder's /api/status, which an UnderCover answers with its
    app_folder. -> {"kind": "this"} (this same copy: open it), {"kind": "other", "folder"} (another copy of UnderCover:
    never open it as if it were this one) or {"kind": "foreign", "owner"} (another program; its name when the OS says)."""
    import urllib.request
    probe = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    st = None
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never through a proxy
        with opener.open(f"http://{probe}:{port}/api/status", timeout=timeout) as r:
            st = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:   # noqa: BLE001 - not answering, or not with JSON: not an UnderCover
        st = None
    if isinstance(st, dict) and "build" in st:
        folder = st.get("app_folder")
        if folder and os.path.normcase(os.path.realpath(folder)) == os.path.normcase(os.path.realpath(str(ROOT))):
            return {"kind": "this"}
        return {"kind": "other", "folder": folder or ""}
    owner = None
    try:
        owner = platform.port_owner(port)
    except Exception:   # noqa: BLE001 - NotOnThisOS, or a tool that failed: the page doesn't name it
        owner = None
    return {"kind": "foreign", "owner": owner}


def port_taken_text(port: int, who: dict) -> tuple[str, str]:
    """(the headline, what to do) for a port another copy or another program holds: plain words, for the page and log."""
    if who["kind"] == "other":
        where = f" ({who['folder']})" if who.get("folder") else ""
        return (f"Another copy of UnderCover is already running{where}.",
                "Only one copy can run at a time. Quit that one first (in its page: SafeHouse, then Quit UnderCover; or "
                "from its tray icon), then start this one again. Or open that one instead.")
    owner = f" ({who['owner']})" if who.get("owner") else ""
    return (f"Another program{owner} is using port {port}, the one UnderCover needs.",
            "Close that program, or restart the PC, then start UnderCover again. If it keeps happening, UnderCover can "
            "use another port: change port in the [ui] part of config.toml in the UnderCover folder.")


def port_taken_page(port: int, who: dict) -> str:
    """The small page a start opens instead of someone else's: what's going on and what to do."""
    import html
    head, advice = port_taken_text(port, who)
    link = (f'<p><a class="b" href="http://127.0.0.1:{port}/">Open that copy</a></p>' if who["kind"] == "other" else "")
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>UnderCover can't start</title>"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"><style>"
            ":root{color-scheme:light dark;--bg:#14161a;--fg:#e8e6e1;--mute:#9a978f;--acc:#c9a227}"
            "@media (prefers-color-scheme: light){:root{--bg:#f6f4ef;--fg:#1d1c1a;--mute:#5d5a54;--acc:#8a6d12}}"
            "body{background:var(--bg);color:var(--fg);font:16px/1.55 system-ui,sans-serif;margin:0;padding:12vh 20px}"
            "main{max-width:34rem;margin:auto}h1{font-size:1.35rem;margin:0 0 .3rem}.k{color:var(--mute);margin:0 0 1.4rem}"
            ".b{display:inline-block;padding:.55rem 1rem;border:1px solid var(--acc);color:var(--acc);border-radius:6px;"
            "text-decoration:none}</style></head><body><main>"
            "<p class=\"k\">UnderCover couldn't take its line.</p>"
            f"<h1>{html.escape(head)}</h1><p>{html.escape(advice)}</p>{link}</main></body></html>")


def _say_port_taken(host: str, port: int):
    """A start that can't bind: this same copy already running is opened; anything else is said, never opened as if it
    were this copy (a fresh install once opened the user's everyday copy, and they thought the new one was broken)."""
    url = f"http://{host}:{port}/"
    who = who_has_port(host, port)
    if who["kind"] == "this":
        print(f"UnderCover is already running at {url}. Opening it.", flush=True)
        if UCFG["open_browser"]:
            webbrowser.open(url)
        return
    head, advice = port_taken_text(port, who)
    print(f"{head} {advice}", flush=True)
    if UCFG["open_browser"] and "--no-browser" not in sys.argv:
        try:
            page = path("logs_dir") / "cant-start.html"
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(port_taken_page(port, who), encoding="utf-8")
            webbrowser.open(page.as_uri())
        except OSError as e:
            print(f"The page saying so couldn't be opened: {e}", flush=True)


def _record_origins(every: float = 30.0, give_up: float = 6 * 3600):
    """Where each thing came from (core/origin.py), filled once per start for things from before records were kept,
    recorded later: covers and speech at once (each under its store's own lock), then voices and stem sets once no
    work runs or waits and no Storage move is under way (they have no lock of their own). Never in smoke's sandbox
    (UNDERCOVER_NO_BACKFILL: its checks expect the records they left); unit checks run each fill themselves."""
    if os.environ.get("UNDERCOVER_NO_BACKFILL"):
        return
    from ..core import separate, storage, voices as voices_mod
    from ..frontman import history as cover_history
    from ..speakeasy import speak as speak_mod

    def fill(what, fn):
        if storage.start_writing():   # a Storage move is under way: the next start fills it (a move waits for this one)
            return
        try:
            fn()
        except Exception as e:   # noqa: BLE001 - never stops the server; the next start tries again
            print(f"Couldn't record where the {what} came from: {type(e).__name__}: {e}", flush=True)
        finally:
            storage.done_writing()

    def quiet() -> bool:
        return (not storage.MOVING and jobs.CURRENT[0] is None
                and not any(not j.finished for j in list(jobs.JOBS.values())))

    def run():
        fill("covers", cover_history.backfill_origin)
        fill("speech", speak_mod.backfill_origin)
        end = time.time() + give_up
        while not quiet() and time.time() < end:
            time.sleep(every)
        if quiet():
            done = []
            fill("voices", lambda: done.extend(voices_mod.backfill_origin()))
            if done:
                print(f"origin (voices): recorded later for {len(done)} voices", flush=True)
            fill("stem sets", separate.backfill_origin)
    threading.Thread(target=run, daemon=True, name="origins").start()


def _relaunch(extra_args: list[str]):
    """Hand off to undercover/core/relaunch.py, which waits for THIS process to exit before starting a fresh,
    windowless server (output in logs/server.log). Starting the new server while this one is still releasing
    the GPU leaves this process stuck in the driver."""
    platform.start_detached([sys.executable, "-m", "undercover.core.relaunch", str(os.getpid()),
                             "--no-browser", "--restarted", *extra_args], cwd=ROOT)


def main():
    global SERVER
    from ..core.quiet import known_warnings
    known_warnings()   # (two library warnings that only hide what matters in the log)
    try:   # the app folder may have been moved or renamed: fix stored paths before anything reads them
        from ..core import relocate
        relocate.check_and_fix()
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"Couldn't check the app folder location: {e}", flush=True)
    try:   # voices trained here learn whose they are once (extra.person; each meta.json is copied first)
        from ..core import voices as voices_mod
        voices_mod.backfill_person()
    except Exception as e:   # noqa: BLE001
        print(f"Couldn't add the person to the trained voices: {e}", flush=True)
    try:   # the yt-dlp pair to use (phase 16): a side pair goes first on sys.path before anything imports yt_dlp
        from ..core import ytdlp
        p = ytdlp.activate()
        print(f"YouTube downloader: yt-dlp {p['yt']} + solver {p.get('ejs') or 'missing'} ({p['source']})", flush=True)
    except Exception as e:   # noqa: BLE001 - never block startup: the venv's pair is used
        print(f"Couldn't choose the YouTube downloader: {e}", flush=True)
    try:   # the first run: once per install, an existing one is marked, a fresh one gets the sample song and Agent Smoke
        firstrun.first_run()
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"Couldn't set up the first run: {e}", flush=True)
    try:   # covers get permanent ids once (a copy of the old history file is kept next to it)
        from ..frontman import history as cover_history
        cover_history.migrate()
    except Exception as e:   # noqa: BLE001
        print(f"Couldn't check the cover history: {e}", flush=True)
    host, port = UCFG["host"], UCFG["port"]
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    srv = None
    for _ in range(40 if "--restarted" in sys.argv else 1):  # after a restart, wait for the old process to free the port
        try:
            srv = ExclusiveServer((host, port), Handler)
            break
        except OSError:
            time.sleep(0.5)
    if srv is None:
        _say_port_taken(host, port)
        return
    srv.daemon_threads = True
    SERVER = srv
    jobs.PORT = srv.server_address[1]
    try:   # the Doctor's startup check and its safe steps (< 2 s; downloads and the first install record in the background)
        from ..core import doctor, storage
        hb = path("logs_dir") / ("heartbeat.jsonl" if jobs.PORT == UCFG["port"] else f"heartbeat-{jobs.PORT}.jsonl")
        doctor.heal_at_startup(hb, STATUS, hash_new_manifest=storage.ALLOWED_ROOTS is None)
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"The Doctor's startup check failed: {e}", flush=True)
    try:   # candidates a check left in voices\.staging when the app stopped mid-check (Storage counted them): only inside
        # .staging, through storage.remove_files, once the port is ours; only ones staged hours ago (a check takes
        # minutes), so a server on another port with the same folders keeps the one it's checking
        from ..core import voices as voices_mod
        voices_mod.discard_staged(older_than=6 * 3600)
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"Couldn't clear the voice check's leftovers: {e}", flush=True)
    try:   # in-place updates (1.3): what the last one did (said once in the System room), then the daily check (only on
        # UnderCover's own port, never in test mode)
        from ..core import update
        last = update.after_start()
        if last:
            print(f"Update {last['from']} -> {last['to']}: {'done' if last['ok'] else 'did not take'}"
                  f"{' (the running version was put back)' if last['rolled_back'] else ''}", flush=True)
        update.daily(jobs.PORT, UCFG["port"])
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"Couldn't start the update check: {e}", flush=True)
    _install_console_handler()
    _clean_old_previews()
    threading.Thread(target=gpu_worker, daemon=True, name="gpu").start()
    from ..core import vault, voicepreview, worklist
    from ..speakeasy import speak as speak_mod
    voicepreview.RENDER[0] = speak_mod.render_line   # (core and DoubleAgent add voices; only the app may reach SpeakEasy)
    from ..core import voicepack
    from ..doubleagent import service as da_service
    voicepack.PRINT[0] = da_service.person_print   # (a pack's voice print, when the exporter ticks it: DoubleAgent's)
    voicepreview.start()   # voices from before get their preview line, one at a time, only while nothing else runs
    _record_origins()      # things from before records were kept get one, recorded later (core/origin.py)
    speak_mod.start_warm_up()   # the speech engine ready before the first speech, once idle (1.0.1)
    worklist.start()
    vault.start()   # Vaulting: quiet backups when the GPU queue is idle (off until a vault folder is picked)
    try:   # phase 24: the full indexes kept 30 days after an export go when their time is up (daily)
        from ..safehouse import smaller
        smaller.start_expiry()
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"The kept full indexes couldn't be checked: {e}", flush=True)
    from ..core import gamepause
    gamepause.start()   # the game pause: asks before UnderCover's GPU work competes with a game
    threading.Thread(target=heartbeat_loop, daemon=True, name="heartbeat").start()
    try:   # Your phone (phase 11; one link since 1.2.1): the link's listener, and the home-network one while it's needed
        phone_api.setup(lambda a, p: PhoneServer((a, p), Handler), port, lambda a, p: AwayServer((a, p), Handler))
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"Your phone's link couldn't start: {e}", flush=True)
    try:   # Remote: this PC connects out to its relay while Remote is on and linked (no port opens here)
        remote_api.setup(lambda req: RemoteHandler(req).run(), about.VERSION)
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"Remote couldn't start: {e}", flush=True)
    try:   # the trash: what deletes from afar left; a take that was cut short is settled, nothing is ever emptied here
        trash_api.setup()
    except Exception as e:   # noqa: BLE001 - never block startup
        print(f"The trash couldn't be looked at: {e}", flush=True)
    _start_tray(port)
    url = f"http://{host}:{port}/"
    print(f"UnderCover is running at {url}\nKeep this window open while you use it. Press Ctrl+C to stop.")
    if phone.enabled():
        print("Your phone's link is on: phones you've connected can use UnderCover.", flush=True)
    if UCFG["open_browser"] and "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
        _hb_write({"event": "stop"})
        _hard_exit()   # a normal exit can hang forever in the GPU runtime's DLL teardown
    if RESTART.is_set():
        _hb_write({"event": "stop", "reason": "restart"})
        srv.server_close()  # free the port for the new process
        _relaunch(["--port", str(port)] if "--port" in sys.argv else [])
        print("Restarting UnderCover...", flush=True)
        _hard_exit()
    print("UnderCover stopped (Quit).", flush=True)   # /api/quit
    _hb_write({"event": "stop", "reason": "quit"})
    _hard_exit()


def _start_tray(port: int):
    """The tray icon (phase 18): its own light process, for the user's server only (never a sandbox or test server, not
    with --no-tray or [ui] tray = false). A restart starts it again; a second one just exits (one per user)."""
    from ..core import storage
    if ("--no-tray" in sys.argv or not UCFG.get("tray", True) or port != UCFG["port"]
            or storage.ALLOWED_ROOTS is not None or not platform.supports("tray")[0]):
        return
    try:
        platform.start_detached([platform.windowless_python(), "-m", "undercover.tray"], cwd=ROOT)
    except OSError as e:
        print(f"The tray icon couldn't start: {e}", flush=True)


def _install_console_handler():
    """Closing the UnderCover window (or logging off / shutting down) skips Python's Ctrl+C path: catch it, write the
    heartbeat's clean "stop" and exit at once (a normal exit can hang in the GPU driver). core/platform does the OS part."""
    def closing(reason: str):
        _hb_write({"event": "stop", "reason": reason})
        _hard_exit()
    platform.on_console_close(closing)


def _hard_exit():
    """End this process immediately (core/platform.hard_exit: a normal exit can hang in the GPU runtime's teardown).
    The phone link's Tailscale daemon is ours: it goes too (a restart starts it again)."""
    try:
        from ..core import tailnet
        tailnet.at_exit()
    except Exception:   # noqa: BLE001 - exiting regardless
        pass
    platform.hard_exit(0)


if __name__ == "__main__":
    main()
