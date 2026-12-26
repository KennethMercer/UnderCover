"""UnderCover Remote's shell (remote/web) end to end, in headless Chrome at its real origin, with stand-ins for the
sign-in service, the relay and the PC.

The shell runs only at https://goundercover.app (remote/web/store.js onSite), so this serves remote/web over TLS
on 127.0.0.1 with a throwaway certificate for that name (made here, in a temp folder deleted at the end), and Chrome is
told to resolve the site, the sign-in service and example.invalid to this server and to accept the certificate.
Nothing here reaches the network or the app's data folders.

The stand-in PC speaks the real session protocol (core/noise.py as the responder, core/relaywire.py batches, frames as
core/remotelink.py builds them): the handshake, HELLO, one ENROL, streams with windows both ways, and pushed status
(HELLO's "watch", WATCH, one STATE with the whole state).

  python tests/remote_e2e.py --check          the checks; the last line starts with PASS or FAIL
  python tests/remote_e2e.py --check --shots DIR
                                              also keeps a screenshot of the shell showing the PC's page
  python tests/remote_e2e.py --shots DIR      stills of every state of the shell (<state>-desktop.png, <state>-phone.png)
  python tests/remote_e2e.py --forward http://127.0.0.1:PORT --headed
                                              links a visible Chrome to a stand-in PC that passes every request to an
                                              UnderCover sandbox server at that address, then waits until the window
                                              is closed (or Ctrl+C), to walk the real page by hand
"""
from __future__ import annotations

import argparse
import base64
import collections
import datetime
import hashlib
import http.client
import http.server
import io
import json
import math
import os
import re
import secrets
import select
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from undercover.core import noise, relaywire, remote, wsclient   # noqa: E402
from undercover.core.remotelink import ASK, ASKED   # noqa: E402

WEB = ROOT / "remote" / "web"
SITE_HOST = "goundercover.app"
SITE = "https://" + SITE_HOST
SUPA_HOST = "raydsuowrphalwtaiaog.supabase.co"
LEAVE_HOST = "example.invalid"
OFF_HOST = "undercover.example"   # the same files served without our headers, where the shell must not run
CODE = "TESTCODE"

HELLO, ENROL, ERROR, READY, REQ, BODY, END, RES, CANCEL, CREDIT = 0x01, 0x02, 0x03, 0x04, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15
WATCH, STATE = 0x20, 0x21
HEAD = 5
MAX_CHUNK = noise.MAX_MSG - noise.TAG - HEAD   # 65514 body bytes in one frame
OUT_WINDOW = 2 << 20     # what the stand-in PC may send on a stream before the browser grants more
IN_WINDOW = 1 << 20      # what the browser may send on a stream before the PC grants more
METHODS = ("GET", "POST", "DELETE")
HEADERS_IN = {"content-type": "Content-Type", "range": "Range", "if-none-match": "If-None-Match", "x-filename": "X-Filename", "x-name": "X-Name"}
RES_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges", "cache-control", "content-disposition", "etag")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".json": "application/json", ".txt": "text/plain; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
         ".woff2": "font/woff2", ".ico": "image/x-icon"}
WOULD_BLOCK = (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError)


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def frame(kind: int, sid: int, payload: bytes = b"") -> bytes:
    return struct.pack(">BI", kind, sid) + payload


def jbytes(o) -> bytes:
    return json.dumps(o, separators=(",", ":")).encode("utf-8")


class Gone(Exception):
    """The stream or the session ended while a request was being answered."""


def site_headers() -> list[tuple[str, str]]:
    """remote/web/_headers, as Cloudflare Pages sends it on every answer (one "/*" block)."""
    lines = (WEB / "_headers").read_text(encoding="utf-8").splitlines()
    assert lines and lines[0].strip() == "/*", "_headers isn't one /* block"
    return [tuple(line.strip().split(": ", 1)) for line in lines[1:] if line.strip()]


def tone_wav() -> bytes:
    sr = 22050
    pcm = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / sr))) for i in range(sr))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)
    return buf.getvalue()


def make_cert(folder: Path) -> tuple[Path, Path]:
    """A throwaway self-signed certificate for the three names this server answers as."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, SITE_HOST)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in (SITE_HOST, SUPA_HOST, LEAVE_HOST, OFF_HOST)]), critical=False)
            .sign(key, hashes.SHA256()))
    cp, kp = folder / "cert.pem", folder / "key.pem"
    cp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cp, kp


def free_port() -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if not 7860 <= port <= 7869:
            return port


# ---------------------------------------------------------------- the world: what every stand-in knows and records

class World:
    def __init__(self, forward: str | None = None):
        self.pc_priv = noise.private_key()
        self.pc_pub = noise.public_bytes(self.pc_priv)
        self.pcid = secrets.token_hex(16)
        self.code = b64u(secrets.token_bytes(16))
        self.secret = secrets.token_bytes(32)
        self.secret_hash = hashlib.sha256(self.secret).hexdigest()
        self.link = f"{SITE}/link#{self.pcid}.{b64u(self.pc_pub)}.{self.code}.{self.secret_hash}"
        self.version = (ROOT / "undercover" / "VERSION").read_text(encoding="utf-8").strip()
        self.forward = forward
        self.user_id = str(uuid.uuid4())
        self.lock = threading.Lock()
        self.challenge: str | None = None
        self.tokens: set[str] = set()
        self.tickets: set[str] = set()
        self.registered: list[str] = []
        self.unregistered: list[str] = []
        self.asserts: list[tuple[str, str]] = []     # (cnf, assertion)
        self.code_used = False
        self.devices: dict[bytes, str] = {}          # device key -> its name, once enrolled
        self.sessions: list[dict] = []
        self.served: list[tuple[str, str, int]] = []  # (method, path, status) the stand-in PC answered
        self.requests: list[tuple[str, str, str]] = []  # (host, method, path) every HTTP request this server saw
        self.ws_refused = 0
        self.sni: list[str] = []        # every TLS server name asked of this server (a preconnect sends no request)
        self.udp: list[tuple] = []      # every UDP packet to the stand-in STUN server (WebRTC)
        self.errors: list[str] = []
        self.wav = tone_wav()
        self.started = time.time()
        self.verbose = False
        self.offline = 0         # (--shots) the next sockets the relay closes with 4001, the PC offline
        self.hold_hello = 0.0    # (--shots) seconds the PC waits before its HELLO
        self.mine: dict | None = None   # this account's PC as /relay/pcs lists it ({on, key, seen}); None: it lists none
        self.listed = 0          # how many times that list was asked for
        self.list_shut = False   # the relay answers no more lists this hour
        self.list_down = False   # ... or is out of order for a moment
        self.takes_asks = True   # HELLO offers an ask to a browser the PC doesn't know
        self.drop_asks = 0       # the next asks the relay drops before the PC's answer
        self.asks: list[tuple[bytes, str]] = []   # (device key, the number the PC waits for)
        self.readies = 0         # READY frames seen (a known device sends one after HELLO)

    def note(self, text: str):
        if self.verbose:
            print("  ..", text, flush=True)

    # ---- the stand-in PC's routes

    def status(self) -> dict:
        return {"models": "ready", "gpu": "Stand-in GPU", "vram_gb": 16, "cpu_mode": False, "gpu_problem": None,
                "started": self.started, "queue": 0, "stale": False, "auto_job": None, "cover_job": None, "training": None,
                "work": {"held": False, "resume": [], "running": [], "queued": 0, "armed": False, "start": None, "start_at": None,
                         "waits_until": None, "waits_for": None, "game_ask": None},
                "ytdlp_updated": None, "build": "e2e", "low_profile": None, "tour": None, "client": "remote", "device": None,
                "moving": False, "move": None, "app_folder": None, "launcher": None}

    def serve(self, m: str, p: str, h: dict, s: "PcStream"):
        path = p.split("?", 1)[0]
        if self.forward:
            return self._forward(m, p, h, s)
        if m == "GET" and path == "/api/status":
            return self._json(s, m, p, 200, self.status())
        if m == "GET" and path == "/api/jobs":
            return self._json(s, m, p, 200, [])
        if m == "GET" and path == "/api/test/audio.wav":
            self.served.append((m, p, 200))
            s.respond(200, {"Content-Type": "audio/wav", "Content-Length": str(len(self.wav))})
            return s.write(self.wav)
        if m == "POST" and path == "/api/test/upload":
            n = 0
            while True:
                d = s.read(65536)
                if not d:
                    break
                n += len(d)
            return self._json(s, m, p, 200, {"bytes": n})
        if m == "GET" and path in STARTUP:
            return self._json(s, m, p, 200, STARTUP[path])
        return self._json(s, m, p, 404, {"error": "Not found"})

    def _json(self, s: "PcStream", m: str, p: str, status: int, obj):
        self.served.append((m, p, status))
        body = jbytes(obj)
        s.respond(status, {"Content-Type": "application/json", "Content-Length": str(len(body))})
        s.write(body)

    def _forward(self, m: str, p: str, h: dict, s: "PcStream"):
        """Q's walk: the request to a real UnderCover sandbox server, its answer streamed back (allowed headers only)."""
        u = urlsplit(self.forward)
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=600)
        try:
            conn.putrequest(m, p, skip_accept_encoding=True)
            for k, v in h.items():
                conn.putheader(k, v)
            if s.length or m != "GET":
                conn.putheader("Content-Length", str(s.length))
            conn.endheaders()
            while s.length:
                d = s.read(65536)
                if not d:
                    break
                conn.send(d)
            r = conn.getresponse()
            self.served.append((m, p, r.status))
            s.respond(r.status, {k: v for k, v in r.getheaders() if k.lower() in RES_HEADERS})
            while True:
                d = r.read1(65536)
                if not d:
                    break
                s.write(d)
        finally:
            conn.close()


# The other GETs the page makes as it starts (undercover/web/*.js), each answered with an empty, plausible JSON.
STARTUP = {
    "/api/config": {"key": 0, "octave": 0, "index_ratio": 0.75, "protect": 0.33, "volume_envelope": 0.25, "quality": "high",
                    "dereverb": True, "karaoke": False, "reverb": "auto", "format": "mp3", "backing_voice": "", "backing_octave": 0,
                    "backing_db": 0.0, "pitch_cleanup": True, "pitch_correction": 0.0, "polish": True, "fit": False, "duet_voice": "",
                    "duet_way": "turns", "duet_backing": "singers"},
    "/api/voices": [], "/api/history": [], "/api/library/summary": {}, "/api/library/voices": [],
    "/api/library/songs": [], "/api/library/aside": [], "/api/train/projects": [], "/api/addons": {}, "/api/speak/voices": [],
    "/api/speak/readers": [], "/api/ear": {}, "/api/firstrun": {}, "/api/work": {"queue": [], "held": [], "running": []},
    "/api/lowprofile": {}, "/api/storage": {}, "/api/phone": {}, "/api/themes": [], "/api/auto": {},
}


# ---------------------------------------------------------------- the stand-in PC: one session on one WebSocket

class PcStream:
    """One request and its answer, as core/remotelink.py's Stream: a 2 MiB send window that honours CREDIT, 1 MiB
    granted to an upload, CREDIT sent as the body is read."""

    def __init__(self, session: "PcSession", sid: int, length: int):
        self.session, self.id, self.length = session, sid, length
        self.cv = threading.Condition()
        self.inq: collections.deque[bytes] = collections.deque()
        self.held = self.got = self.unpaid = 0
        self.in_done = length == 0
        self.credit = OUT_WINDOW
        self.cancelled = False
        self.done = False

    def take(self, data: bytes) -> bool:
        with self.cv:
            if self.in_done or self.got + len(data) > self.length or self.held + len(data) > IN_WINDOW:
                return False
            self.inq.append(data)
            self.held += len(data)
            self.got += len(data)
            self.cv.notify_all()
            return True

    def take_end(self) -> bool:
        with self.cv:
            if self.got != self.length:
                return False
            self.in_done = True
            self.cv.notify_all()
            return True

    def add_credit(self, n: int):
        with self.cv:
            self.credit = min(self.credit + n, OUT_WINDOW)
            self.cv.notify_all()

    def cancel(self):
        with self.cv:
            self.cancelled = True
            self.cv.notify_all()

    def read(self, n: int) -> bytes:
        grant = 0
        with self.cv:
            while not self.inq and not self.in_done and not self.cancelled:
                if not self.cv.wait(30.0):
                    raise Gone("the upload stopped")
            if self.cancelled:
                raise Gone("cancelled")
            if not self.inq:
                return b""
            data = self.inq[0]
            if len(data) > n:
                data, self.inq[0] = data[:n], data[n:]
            else:
                self.inq.popleft()
            self.held -= len(data)
            self.unpaid += len(data)
            if self.unpaid >= IN_WINDOW // 4 and not self.in_done:
                grant, self.unpaid = self.unpaid, 0
        if grant:
            self.session.send(CREDIT, self.id, struct.pack(">I", grant))
        return data

    def respond(self, status: int, headers: dict):
        self.session.send(RES, self.id, jbytes({"s": int(status), "h": headers}))

    def write(self, data: bytes):
        view = memoryview(data)
        while view:
            with self.cv:
                deadline = time.monotonic() + 30.0
                while self.credit <= 0 and not self.cancelled:
                    if not self.cv.wait(max(0.0, deadline - time.monotonic())) and time.monotonic() >= deadline:
                        self.cancelled = True
                if self.cancelled:
                    raise Gone("the browser stopped listening")
                n = min(len(view), MAX_CHUNK, self.credit)
                self.credit -= n
            self.session.send(BODY, self.id, bytes(view[:n]))
            view = view[n:]

    def end(self):
        if not self.done:
            self.done = True
            self.session.send(CANCEL if self.cancelled else END, self.id)


class PcSession:
    def __init__(self, world: World, conn: "WsConn"):
        self.w, self.conn = world, conn
        self.hs = noise.Handshake(False, world.pc_priv, noise.prologue(world.pcid))
        self.t: noise.Transport | None = None
        self.state = "handshake"
        self.lock = threading.Lock()      # seal and queue as one step
        self.streams: dict[int, PcStream] = {}
        self.last = 0
        self.key: bytes | None = None
        self.record = {"enrolled": False, "hello": None, "enrol_asked": False, "watches": []}
        with world.lock:
            world.sessions.append(self.record)

    def send(self, kind: int, sid: int, payload: bytes = b""):
        with self.lock:
            if self.state == "closed" or self.t is None:
                raise Gone("the session ended")
            self.conn.send(relaywire.pack([self.t.seal(frame(kind, sid, payload))]))

    def close(self, error: str | None = None):
        if self.state == "closed":
            return
        if error and self.t is not None:
            try:
                self.send(ERROR, 0, jbytes({"error": error}))
            except Gone:
                pass
        self.state = "closed"
        for s in list(self.streams.values()):
            s.cancel()
        self.streams.clear()
        self.conn.shutdown()

    def feed(self, batch: bytes):
        for m in relaywire.unpack(batch):
            if self.state == "closed":
                return
            self._one(m)

    def _one(self, msg: bytes):
        w = self.w
        if self.state == "handshake":
            if self.hs.read_message(msg) != b"":
                raise noise.NoiseError("a first message with a payload")
            m2 = self.hs.write_message(b"")
            self.key = self.hs.remote_static
            with self.lock:
                self.conn.send(relaywire.pack([m2]))
                self.t = noise.Transport(*self.hs.split())
            self.hash = self.hs.handshake_hash
            self.hs = None
            self.record["device_key"] = self.key
            if self.key in w.devices:
                return self._open()
            self.state = "enrol"
            self.record["enrol_asked"] = True
            self.part = secrets.token_bytes(32)
            return self.send(HELLO, 0, jbytes({"v": 1, "enrol": True, **({"ask": b64u(remote.ask_commit(self.part))} if w.takes_asks else {})}))
        plain = self.t.open(msg)
        if len(plain) < HEAD:
            return self.close()
        kind, sid = struct.unpack(">BI", plain[:HEAD])
        body = plain[HEAD:]
        if self.state == "enrol":
            return self._enrol(body) if kind == ENROL and sid == 0 else self._ask(body) if kind == ASK and sid == 0 else self.close()
        if kind == READY and sid == 0 and not body:   # a known device's first sealed frame
            w.readies += 1
            return
        if kind == WATCH and sid == 0 and not w.forward:   # pushed status: the whole state at once, as the PC does
            try:
                wt = json.loads(body.decode("utf-8"))
            except ValueError:
                wt = None
            if not isinstance(wt, dict) or any(type(wt.get(k, True)) is not bool for k in ("on", "hidden")):
                w.errors.append(f"a WATCH this PC couldn't read: {body[:64]!r}")
                return self.close()
            first = not any(x.get("on", True) for x in self.record["watches"])
            self.record["watches"].append(wt)
            if wt.get("on", True) and first:
                self.send(STATE, 0, jbytes({"status": {**w.status(), "pushed": True}, "jobs": []}))
            return
        if kind == REQ:
            return self._request(sid, body)
        s = self.streams.get(sid)
        if s is None:
            return
        if kind == BODY:
            if not s.take(body):
                w.errors.append(f"stream {sid}: more body than said or allowed")
                self.close(error="a request sent more than it said")
        elif kind == END:
            if not s.take_end():
                w.errors.append(f"stream {sid}: ended early")
                self.close(error="a request ended early")
        elif kind == CREDIT and len(body) == 4:
            s.add_credit(struct.unpack(">I", body)[0])
        elif kind == CANCEL:
            s.cancel()
        else:
            w.errors.append(f"an unknown frame {kind:#x}")
            self.close()

    def _ask(self, body: bytes):
        w = self.w
        b = json.loads(body.decode("utf-8"))
        cnf = b64u(hashlib.sha256(self.key).digest())
        if not w.takes_asks or not any(c == cnf and a == b.get("proof") for c, a in w.asserts):
            w.errors.append(f"an ASK refused: {str(b)[:200]}")
            return self.close(error="That proof of who you are wasn't accepted.")
        w.asks.append((self.key, remote.ask_number(self.hash, remote.unb64u(b["r"]), self.part)))
        self.record["asked"] = True
        if w.drop_asks > 0:
            w.drop_asks -= 1
            return self.close()
        self.send(ASKED, 0, jbytes({"r": b64u(self.part), "left": 600}))
        self.close()

    def _enrol(self, body: bytes):
        w = self.w
        try:
            b = json.loads(body.decode("utf-8"))
        except ValueError:
            b = None
        cnf = b64u(hashlib.sha256(self.key).digest())   # as core/remote.verify_assertion checks it
        ok = (isinstance(b, dict) and not w.code_used and b.get("code") == w.code
              and any(c == cnf and a == b.get("proof") for c, a in w.asserts))
        if not ok:
            w.errors.append(f"an ENROL refused: {str(b)[:200]}")
            return self.close(error="That link didn't work. Ask the PC for a new one.")
        w.code_used = True
        w.devices[self.key] = str(b.get("name") or "")[:60]
        self.record["enrolled"] = True
        self._open()

    def _open(self):
        if self.w.hold_hello:
            self.state = "held"
            return threading.Timer(self.w.hold_hello, self._hello).start()
        self._hello()

    def _hello(self):
        if self.state == "closed":
            return
        self.state = "open"
        hello = {"v": 1, "app": self.w.version, "pc": "TESTPC", "person": "Tester", "device": self.w.devices[self.key],
                 "owner": True, "full": True, "groups": []}
        if not self.w.forward:   # (forwarding to a sandbox, the stand-in has no status of its own to push)
            hello["watch"] = 60
        self.record["hello"] = hello
        try:
            self.send(HELLO, 0, jbytes(hello))
        except Gone:
            pass

    def _request(self, sid: int, body: bytes):
        try:
            r = json.loads(body.decode("utf-8"))
        except ValueError:
            r = None
        ok = (isinstance(r, dict) and sid > self.last and r.get("m") in METHODS and isinstance(r.get("p"), str)
              and r["p"].startswith("/") and type(r.get("n", 0)) is int and r.get("n", 0) >= 0 and isinstance(r.get("h", {}), dict))
        if not ok:
            self.w.errors.append(f"a REQ this PC couldn't read: {body[:200]!r}")
            return self.close(error="a request this PC couldn't read")
        self.last = sid
        headers = {HEADERS_IN[k.lower()]: v for k, v in r.get("h", {}).items()
                   if isinstance(k, str) and k.lower() in HEADERS_IN and isinstance(v, str) and len(v) <= 1024}
        s = PcStream(self, sid, r.get("n", 0))
        self.streams[sid] = s
        self.w.note(f"PC: {r['m']} {r['p']} ({s.length} bytes)")
        threading.Thread(target=self._answer, args=(r["m"], r["p"], headers, s), daemon=True).start()

    def _answer(self, m: str, p: str, h: dict, s: PcStream):
        try:
            self.w.serve(m, p, h, s)
        except Gone:
            s.cancelled = True
        except Exception as e:   # noqa: BLE001 - recorded, and the stream is cancelled
            self.w.errors.append(f"{m} {p}: {type(e).__name__}: {e}")
            s.cancelled = True
        finally:
            try:
                s.end()
            except Gone:
                pass
            if self.streams.get(s.id) is s:
                del self.streams[s.id]


class WsConn:
    """The server's end of one WebSocket (RFC 6455): only this thread touches the socket (TLS objects aren't for two
    threads at once); other threads queue whole frames."""

    def __init__(self, sock, world: World):
        self.sock, self.w = sock, world
        self.out: collections.deque[bytes] = collections.deque()
        self.cur = b""
        self.lock = threading.Lock()
        self.closed = False
        self.ending = False
        self.pc = PcSession(world, self)

    def send(self, batch: bytes, op: int = wsclient.BINARY):
        with self.lock:
            if self.closed:
                raise Gone("the socket is closed")
            self.out.append(wsclient.frame(op, batch, mask=False))

    def shutdown(self, code: int = 1000, reason: str = ""):
        with self.lock:
            if not self.closed and not self.ending:
                self.out.append(wsclient.frame(wsclient.CLOSE, struct.pack(">H", code) + reason.encode("utf-8")[:123], mask=False))
                self.ending = True

    def _write(self) -> bool:
        while True:
            if not self.cur:
                with self.lock:
                    if not self.out:
                        return False
                    self.cur = self.out.popleft()
            try:
                n = self.sock.send(self.cur[:65536])
            except WOULD_BLOCK:
                return True
            self.cur = self.cur[n:]

    def run(self):
        parser = wsclient.Parser(max_message=relaywire.MAX_RELAY + 64, from_client=True)
        self.sock.setblocking(False)
        done = False
        try:
            while not done:
                pending = self._write()
                if self.ending and not pending and not self.cur:
                    break
                while not done:
                    try:
                        data = self.sock.recv(65536)
                    except WOULD_BLOCK:
                        break
                    if not data:
                        done = True
                        break
                    for op, payload in parser.feed(data):
                        if op == wsclient.BINARY:
                            try:
                                self.pc.feed(payload)
                            except Gone:
                                pass
                            except Exception as e:   # noqa: BLE001 - a protocol fault ends this session
                                self.w.errors.append(f"PC session: {type(e).__name__}: {e}")
                                self.pc.close()
                        elif op == wsclient.PING:
                            self.send(payload, wsclient.PONG)
                        elif op == wsclient.CLOSE:
                            self.shutdown(struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1000)
                            self._write()
                            done = True
                select.select([self.sock], [self.sock] if (self.cur or self.out) else [], [], 0.02)
        except (OSError, ValueError, wsclient.WsError):
            pass
        finally:
            with self.lock:
                self.closed = True
            self.pc.state = "closed"
            for s in list(self.pc.streams.values()):
                s.cancel()


# ---------------------------------------------------------------- the HTTPS server: the site, the sign-in, the relay

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    world: World = None
    headers_site: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_OPTIONS(self):
        self._route("OPTIONS")

    def _send(self, status: int, body: bytes = b"", ctype: str | None = None, headers=()):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, status: int, obj, headers=()):
        self._send(status, jbytes(obj), "application/json", headers)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            raise ValueError("a body too large")
        try:
            b = json.loads(self.rfile.read(n) or b"null")
        except ValueError:
            return {}
        return b if isinstance(b, dict) else {}

    def _route(self, m: str):
        w = self.world
        host = (self.headers.get("Host") or "").lower().split(":")[0]
        w.requests.append((host, m, self.path))
        w.note(f"{host} {m} {self.path[:100]}")
        url = urlsplit(self.path)
        try:
            if host == SUPA_HOST:
                return self._supabase(m, url)
            if host == OFF_HOST and m == "GET" and url.path.startswith("/undercover/"):
                return self._static(url.path[len("/undercover"):], site=False)
            if host != SITE_HOST:
                return self._send(421)
            if url.path.startswith("/relay/"):
                return self._relay(m, url.path)
            if m == "GET":
                return self._static(url.path)
            return self._send(405, headers=self.headers_site)
        except (ConnectionError, ssl.SSLError):
            self.close_connection = True

    def _static(self, path: str, site: bool = True):
        """What Cloudflare Pages serves: the folder, /link rewritten to the page (_redirects), _headers on every answer.
        site=False: the same files somewhere else, without our headers."""
        path = {"/": "/index.html", "/link": "/index.html"}.get(path, path)
        rel = path.lstrip("/")
        parts = rel.split("/")
        f = WEB.joinpath(*parts)
        if not rel or "\\" in rel or any(p in ("", ".", "..") or p.startswith("_") for p in parts) or not f.is_file():
            return self._send(404, b"Not found", "text/plain; charset=utf-8", self.headers_site if site else ())
        self._send(200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream"), self.headers_site if site else ())

    def _supabase(self, m: str, url):
        w = self.world
        cors = [("Access-Control-Allow-Origin", SITE), ("Vary", "Origin")]
        if m == "OPTIONS":
            return self._send(204, headers=cors + [("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                                                   ("Access-Control-Allow-Headers", "content-type, apikey, authorization"),
                                                   ("Access-Control-Max-Age", "600")])
        q = parse_qs(url.query)
        one = lambda k: (q.get(k) or [""])[0]
        if m == "GET" and url.path == "/auth/v1/authorize":
            back = one("redirect_to")
            if one("provider") != "discord" or not back.startswith(SITE + "/") or not one("code_challenge") or one("code_challenge_method") != "s256":
                return self._send(400, b"bad authorize", "text/plain")
            w.challenge = one("code_challenge")
            return self._send(302, headers=[("Location", back + ("&" if "?" in back else "?") + "code=" + CODE)])
        if m == "POST" and url.path == "/auth/v1/token":
            if not self.headers.get("apikey"):
                return self._json(401, {"error": "no apikey"}, cors)
            b = self._body()
            grant = one("grant_type")
            ok = False
            if grant == "pkce":
                verifier = b.get("code_verifier")
                ok = (b.get("auth_code") == CODE and isinstance(verifier, str) and w.challenge is not None
                      and b64u(hashlib.sha256(verifier.encode("ascii")).digest()) == w.challenge)
                w.challenge = None
            elif grant == "refresh_token":
                ok = b.get("refresh_token") == "r"
            if not ok:
                return self._json(400, {"error": "invalid_grant"}, cors)
            tok = "tok-" + secrets.token_hex(16)
            w.tokens.add(tok)
            return self._json(200, {"access_token": tok, "token_type": "bearer", "refresh_token": "r", "expires_in": 3600,
                                    "user": {"id": w.user_id, "user_metadata": {"full_name": "Tester"}}}, cors)
        if m == "POST" and url.path == "/auth/v1/logout":
            self._body()
            return self._send(204, headers=cors)
        return self._json(404, {"error": "not found"}, cors)

    def _relay(self, m: str, path: str):
        w = self.world
        if m == "GET" and path.startswith("/relay/c/"):
            return self._ws(path[len("/relay/c/"):])
        if m != "POST":
            return self._json(405, {"error": "bad"})
        b = self._body()
        known = b.get("token") in w.tokens
        if path == "/relay/ticket":
            if self.headers.get("Origin") != SITE or not known or b.get("pcid") != w.pcid:
                return self._json(403, {"error": "refused"})
            t = "tk." + secrets.token_urlsafe(24) + ".sg"   # JWS-shaped, as door.js checks (two characters a part at least)
            w.tickets.add(t)
            return self._json(200, {"ticket": t})
        if not known:
            return self._json(403, {"error": "refused"})
        if path == "/relay/pcs":
            w.listed += 1
            if w.list_down:
                return self._json(500, {"error": "down"})
            if w.list_shut:
                return self._json(503, {"error": "slow", "until": int(time.time() * 1000) + 600000})
            return self._json(200, {"pcs": [] if w.mine is None else [{"pcid": w.pcid, "on": True, "seen": 0, "key": b64u(w.pc_pub), **w.mine}]})
        if b.get("pcid") != w.pcid:
            return self._json(400, {"error": "bad"})
        if path == "/relay/register":
            if b.get("secret_hash") != w.secret_hash:
                return self._json(400, {"error": "bad"})
            w.registered.append(b["pcid"])
            return self._json(200, {"ok": True})
        if path == "/relay/unregister":
            if b.get("secret_hash") != w.secret_hash:   # (a login alone unlinks nothing)
                return self._json(403, {"error": "refused"})
            w.unregistered.append(b["pcid"])
            return self._json(200, {"ok": True})
        if path == "/relay/assert":
            cnf = b.get("cnf")
            if not isinstance(cnf, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", cnf):
                return self._json(400, {"error": "bad"})
            a = "as." + secrets.token_urlsafe(24) + ".sg"
            w.asserts.append((cnf, a))
            return self._json(200, {"assertion": a})
        return self._json(404, {"error": "bad"})

    def _ws(self, pcid: str):
        w = self.world
        offered = [p.strip() for p in (self.headers.get("Sec-WebSocket-Protocol") or "").split(",")]
        tickets = [p[len("ticket."):] for p in offered if p.startswith("ticket.")]
        key = self.headers.get("Sec-WebSocket-Key") or ""
        if ((self.headers.get("Upgrade") or "").lower() != "websocket" or not key or "undercover.v1" not in offered
                or len(tickets) != 1 or tickets[0] not in w.tickets or pcid != w.pcid):
            w.ws_refused += 1
            return self._json(403, {"error": "refused"})
        w.tickets.discard(tickets[0])   # one use
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", wsclient.accept_key(key))
        self.send_header("Sec-WebSocket-Protocol", "undercover.v1")
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        conn = WsConn(self.connection, w)
        if w.offline > 0:   # the relay's word that the PC isn't there, and when it last was
            w.offline -= 1
            conn.shutdown(4001, "last seen %d" % ((int(time.time()) - 3 * 3600) * 1000))   # as the relay says it
        conn.run()


def start_server(world: World, cert: Path, key: Path) -> tuple[http.server.ThreadingHTTPServer, int]:
    handler = type("H", (Handler,), {"world": world, "headers_site": site_headers()})
    port = free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    srv.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.sni_callback = lambda sock, name, c: world.sni.append(name or "")
    # the TLS handshake happens in each request's thread, not in the accepting one
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


# ---------------------------------------------------------------- Chrome, through the DevTools protocol

class Cdp:
    def __init__(self, url: str):
        self.ws = wsclient.connect(url, max_message=64 << 20)
        self.n = 0
        self.cv = threading.Condition()
        self.results: dict[int, dict] = {}
        self.events: list[dict] = []
        self.alive = True
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        try:
            while True:
                d = json.loads(self.ws.recv())
                with self.cv:
                    if "id" in d:
                        self.results[d["id"]] = d
                    else:
                        self.events.append(d)
                    self.cv.notify_all()
        except Exception:   # noqa: BLE001 - the browser went away
            with self.cv:
                self.alive = False
                self.cv.notify_all()

    def call(self, method: str, params: dict | None = None, session: str | None = None, timeout: float = 30.0) -> dict:
        with self.cv:
            self.n += 1
            i = self.n
        msg = {"id": i, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.ws.send(json.dumps(msg))
        end = time.monotonic() + timeout
        with self.cv:
            while i not in self.results:
                left = end - time.monotonic()
                if left <= 0 or not self.alive:
                    raise TimeoutError(f"{method}: no answer")
                self.cv.wait(left)
            d = self.results.pop(i)
        if "error" in d:
            raise RuntimeError(f"{method}: {d['error'].get('message')}")
        return d.get("result", {})

    def close(self):
        try:
            self.ws.close()
        except Exception:   # noqa: BLE001
            pass


class Page:
    """One tab: JavaScript in its top document or in a frame's main world."""

    def __init__(self, cdp: Cdp, target: str):
        self.cdp = cdp
        self.s = cdp.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        for m in ("Page.enable", "Runtime.enable"):
            cdp.call(m, session=self.s)
        cdp.call("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}, session=self.s)

    def js(self, expr: str, ctx: tuple[str, int | None] | None = None, timeout: float = 30.0):
        session, cid = ctx if ctx else (self.s, None)
        p = {"expression": expr, "awaitPromise": True, "returnByValue": True}
        if cid is not None:
            p["contextId"] = cid
        r = self.cdp.call("Runtime.evaluate", p, session=session, timeout=timeout)
        if "exceptionDetails" in r:
            ex = r["exceptionDetails"]
            raise RuntimeError((ex.get("exception") or {}).get("description") or ex.get("text") or "an exception")
        return r.get("result", {}).get("value")

    def until(self, expr: str, what: str, timeout: float = 20.0, ctx=None, stop: str | None = None):
        """Polls expr until it's truthy; stop: an expression that, when truthy, ends the wait at once (its value is
        the failure)."""
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            try:
                v = self.js(expr, ctx, timeout=10)
                if v:
                    return v
                if stop:
                    bad = self.js(stop, ctx, timeout=10)
                    if bad:
                        raise AssertionError(f"{what}: {bad}")
            except (RuntimeError, TimeoutError) as e:   # a navigation in between, or a context going away
                last = e
            time.sleep(0.15)
        raise AssertionError(f"timed out: {what}" + (f" ({last})" if last else ""))

    def frame_ctx(self, frame_id: str, timeout: float = 15.0) -> tuple[str, int | None]:
        """The main world of a child frame: its own target when Chrome put it out of process, else its default context
        in this tab."""
        end = time.monotonic() + timeout
        enabled = set()
        while time.monotonic() < end:
            with self.cdp.cv:
                evs = list(self.cdp.events)
            for e in evs:
                if e.get("method") == "Target.attachedToTarget" and e["params"]["targetInfo"]["targetId"] == frame_id:
                    sid = e["params"]["sessionId"]
                    if sid not in enabled:
                        enabled.add(sid)
                        self.cdp.call("Runtime.enable", session=sid)
                    return sid, None
            gone = {e["params"]["executionContextId"] for e in evs if e.get("method") == "Runtime.executionContextDestroyed"
                    and e.get("sessionId") == self.s}
            ctxs = [e["params"]["context"] for e in evs if e.get("method") == "Runtime.executionContextCreated" and e.get("sessionId") == self.s]
            mine = [c for c in ctxs if (c.get("auxData") or {}).get("frameId") == frame_id and (c.get("auxData") or {}).get("isDefault")
                    and c["id"] not in gone]
            if mine:
                return self.s, mine[-1]["id"]
            time.sleep(0.1)
        raise AssertionError("the frame's main world never appeared")


def find_chrome() -> str | None:
    import shutil
    return shutil.which("chrome") or shutil.which("google-chrome") or next(
        (c for c in (r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe")
         if Path(c).is_file()), None)


def launch_chrome(exe: str, profile: Path, port: int, headed: bool) -> tuple[subprocess.Popen, Cdp]:
    rules = ", ".join([f"MAP {h} 127.0.0.1:{port}" for h in (SITE_HOST, SUPA_HOST, LEAVE_HOST, OFF_HOST)]
                      + [f"MAP *.{LEAVE_HOST} 127.0.0.1:{port}", "MAP * ~NOTFOUND"])
    args = [exe, f"--user-data-dir={profile}", "--remote-debugging-port=0", f"--host-resolver-rules={rules}",
            "--ignore-certificate-errors", "--mute-audio", "--autoplay-policy=no-user-gesture-required", "--no-first-run",
            "--no-default-browser-check", "--disable-background-networking", "--disable-component-update", "--disable-sync",
            "--disable-extensions", "--window-size=1280,860", "about:blank"]
    if not headed:
        args[1:1] = ["--headless=new", "--disable-gpu"]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    marker = profile / "DevToolsActivePort"
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if marker.is_file():
            lines = marker.read_text(encoding="utf-8").split()
            if len(lines) >= 2:
                return proc, Cdp(f"ws://127.0.0.1:{lines[0]}{lines[1]}")
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    stop_chrome(proc, None)
    raise RuntimeError("Chrome didn't open its DevTools port")


def stop_chrome(proc: subprocess.Popen, cdp: Cdp | None):
    if cdp is not None:
        try:
            cdp.call("Browser.close", timeout=5)
        except Exception:   # noqa: BLE001 - it may already be closing
            pass
        cdp.close()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        if os.name == "nt":   # the browser and its helper processes, by the PID we started
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.kill()
        proc.wait(10)


# ---------------------------------------------------------------- the run

class Run:
    def __init__(self):
        self.passed: list[str] = []
        self.skipped: list[str] = []

    def ok(self, cond, what: str, detail=""):
        if not cond:
            raise AssertionError(f"{what}" + (f": {detail}" if detail != "" else ""))
        self.passed.append(what)
        print(f"  ok    {what}", flush=True)

    def skip(self, what: str, why: str):
        self.skipped.append(what)
        print(f"  skip  {what}: {why}", flush=True)


# whether an element is on screen: its attribute and the CSS both (a [hidden] the stylesheet overrides still shows)
SHOWN = "(() => {{ const e = document.getElementById('{}'); return !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden'; }})()"
SHELL_STATE = "(() => { const b = document.getElementById('pc-bar'); return b && b.dataset.state === 'ended' ? document.getElementById('pc-state').textContent : ''; })()"


def link_and_open(run: Run, page: Page, w: World):
    """The link, Continue, the sign-in round trip, then the shell on its own: register, assert, ticket, the socket,
    the handshake, ENROL, HELLO and the sealed frame."""
    if not w.registered:   # a browser that knows nothing yet: the sign-in is offered on the plain page (LIVE)
        page.cdp.call("Page.navigate", {"url": SITE + "/"}, session=page.s)
        page.until("(() => { const s = document.getElementById('signed-out'); return !!s && !s.hidden; })()",
                   "a first visit offers the sign-in (LIVE)")
        run.ok(page.js(SHOWN.format("sign-in")), "the Sign in button is on screen on a first visit")
    page.cdp.call("Page.navigate", {"url": w.link}, session=page.s)
    page.until("(() => { const l = document.getElementById('linking'); return !!l && !l.hidden; })()", "the shell shows the pending link")
    run.ok(page.js("location.pathname + location.hash") == "/", "the link's code leaves the address bar at once")
    if not w.registered:   # a plain Sign in with a link waiting signs in and leaves the link waiting
        page.js("document.getElementById('sign-in').click()")
        page.until("(() => { const s = document.getElementById('signed-in'); return !!s && !s.hidden; })()", "signed in by the plain button", timeout=40)
        time.sleep(1.0)
        run.ok(not w.registered and not w.asserts and page.js(SHOWN.format("linking")),
               "a plain sign-in carries no link out: nothing registered, the link still waits for Continue", w.registered)
        page.js("document.getElementById('sign-out').click()")
        page.until("(() => { const s = document.getElementById('signed-out'); return !!s && !s.hidden; })()", "signed out again")
    page.js("document.getElementById('link-go').click()")
    page.until("document.body.classList.contains('in-pc') && document.getElementById('pc-state').textContent === 'Connected'",
               "Connected after the sign-in (no second click)", timeout=40, stop=SHELL_STATE)


def first_visit(run: Run, page: Page, w: World, shots: Path | None, frame_checks: bool):
    link_and_open(run, page, w)
    run.ok(page.js("location.pathname + location.search + location.hash") == "/", "the sign-in's code leaves the address bar")
    run.ok(page.js("sessionStorage.getItem('uc-remote-link')") is None, "the used link is dropped from the tab")
    run.ok(w.registered == [w.pcid], "registered the PC once, with the secret's hash", w.registered)
    run.ok(len(w.sessions) >= 1 and w.sessions[-1]["enrolled"], "the PC asked for ENROL and accepted the code and the assertion", w.errors)
    dev = w.sessions[-1].get("device_key")
    run.ok(dev is not None and [c for c, _ in w.asserts] == [b64u(hashlib.sha256(dev).digest())],
           "the assertion was asked for this browser's device key, as its SHA-256 (as the PC checks it)")
    run.ok(page.js("document.body.classList.contains('in-pc')"), "body has in-pc")
    run.ok(page.js("document.getElementById('pc-state').textContent") == "Connected", "#pc-state says Connected")
    run.ok(page.js("document.getElementById('pc-name').textContent") == "\u201cTESTPC\u201d",
           "the bar shows the PC's own name for itself as its words, in quotes (CI-106)")
    run.ok(page.js(SHOWN.format("pc-retry")) is False and page.js(SHOWN.format("pc-gone")) is False,
           "no Try again and no ended panel while connected (on screen, not just the attribute)")
    frames = page.js("[...document.querySelectorAll('iframe')].map(f => f.getAttribute('sandbox'))")
    run.ok(frames == ["allow-scripts allow-forms allow-downloads"], "one iframe, sandbox allow-scripts allow-forms allow-downloads", frames)
    run.ok("allow-same-origin" not in frames[0], "the frame has no allow-same-origin")
    end = time.monotonic() + 20
    while time.monotonic() < end and not any(m == "GET" and p.split("?")[0] == "/api/status" for m, p, _ in w.served):
        time.sleep(0.1)
    run.ok(any(m == "GET" and p.split("?")[0] == "/api/status" for m, p, _ in w.served),
           "the port was handed over: the PC served GET /api/status to the frame", w.served[:5])

    if not frame_checks:
        run.skip("the page inside the frame (title, nav, upload, audio, leaving)", "remote/web/shim.js isn't there yet")
        return
    # the frame: in this tab's frame tree, or (sandboxed frames are often put in a process of their own) its own target
    tree = page.cdp.call("Page.getFrameTree", session=page.s)["frameTree"]
    kids = [k["frame"]["id"] for k in tree.get("childFrames") or []]
    with page.cdp.cv:
        oop = [e["params"]["targetInfo"]["targetId"] for e in page.cdp.events
               if e.get("method") == "Target.attachedToTarget" and e["params"]["targetInfo"]["type"] == "iframe"]
    found = kids or oop[-1:]
    run.ok(len(found) == 1, "DevTools finds the one frame" + (" (out of process)" if not kids else ""), (kids, oop))
    ctx = page.frame_ctx(found[0])
    page.until("document.title === 'UnderCover' && !!document.querySelector('nav.mods')", "the PC's page rendered in the frame", ctx=ctx)
    nav = page.js("document.querySelector('nav.mods').textContent.replace(/\\s+/g, ' ').trim()", ctx)
    run.ok(all(n in nav for n in ("FrontMan", "DoubleAgent", "SpeakEasy", "SafeHouse")), "the page's nav rendered: " + nav)
    where = page.js("[location.protocol + location.pathname, origin]", ctx)
    run.ok(where == ["about:srcdoc", "null"], "the frame is the srcdoc, with an opaque origin", where)
    watches = w.sessions[-1]["watches"]
    run.ok(watches[:1] == [{}], "the browser asked for pushed status (WATCH {}) from a PC that offered it", watches)
    polls = lambda: sum(1 for m, p, _ in w.served if m == "GET" and p == "/api/status")
    before = polls()
    pushed = page.js("fetch('/api/status').then(r => r.json()).then(j => j.pushed === true && j.client === 'remote')", ctx)
    run.ok(pushed is True and polls() == before, "the frame's GET /api/status was answered from the pushed state, with no traffic",
           (pushed, before, polls()))
    leaks(run, page, w, ctx)
    if shots:
        time.sleep(1.0)
        png = base64.b64decode(page.cdp.call("Page.captureScreenshot", {"format": "png"}, session=page.s)["data"])
        shots.mkdir(parents=True, exist_ok=True)
        (shots / "remote-e2e.png").write_bytes(png)
        print(f"  shot  {shots / 'remote-e2e.png'}", flush=True)
    got = page.js("fetch('/api/test/upload', {method: 'POST', body: new Uint8Array(3 * 1024 * 1024)}).then(r => r.json())", ctx, timeout=40)
    run.ok(got == {"bytes": 3145728}, "a 3 MiB upload from the frame arrives whole (windows and CREDIT both ways)", got)
    src = page.js("new Promise((res, rej) => { const a = new Audio('/api/test/audio.wav'); a.play().catch(() => {});"
                  " const t0 = Date.now(); (function tick() { if (a.currentSrc.startsWith('blob:')) return res(a.currentSrc);"
                  " if (Date.now() - t0 > 15000) return res('still ' + a.currentSrc); setTimeout(tick, 50); })(); })", ctx, timeout=30)
    run.ok(isinstance(src, str) and src.startswith("blob:"), "new Audio() plays from a blob: URL (currentSrc; the shim keeps .src as the page set it)", src)
    run.ok(("GET", "/api/test/audio.wav", 200) in w.served, "the audio came through the tunnel")
    run.ok(polls() == before, "while pushed, the page's own status polls never reached the PC", (before, polls()))
    try:
        page.js("location = 'https://example.invalid/?x'; 'sent'", ctx, timeout=5)
    except (RuntimeError, TimeoutError):
        pass   # the frame's context may go with it
    page.until(SHOWN.format("pc-gone-retry"), "the shell ends the session when the frame tries to leave: the ended panel's Try again on screen", timeout=15)
    state = page.js("document.getElementById('pc-state').textContent")
    why = page.js("document.getElementById('pc-gone-why').textContent")
    run.ok("tried to go somewhere else" in state and why == state, "the shell says the page tried to leave, in the bar and the panel", (state, why))
    run.ok(page.js("document.querySelectorAll('iframe').length") == 0, "the frame is gone")
    time.sleep(0.5)
    run.ok(not [r for r in w.requests if r[0] == LEAVE_HOST],
           "nothing ever asked for example.invalid")


def leaks(run: Run, page: Page, w: World, ctx):
    """What the frame's "no network" must also cover (the maintainers' notes, CounterIntelligence, CI-107): resource
    hints and WebRTC, tried from script inside the frame as a taken-over page would. Every name points at this server
    (*.example.invalid) or at a UDP port of ours, so anything that leaves is seen here."""
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.settimeout(0.2)
    uport = udp.getsockname()[1]
    stop = threading.Event()

    def listen():
        while not stop.is_set():
            try:
                w.udp.append(udp.recvfrom(2048))
            except OSError:
                pass
    threading.Thread(target=listen, daemon=True).start()
    try:
        made = page.js("""(() => {
            // markup, as data from the PC put into the page's HTML would make it: every way the page can parse HTML text
            const link = (rel, host) => `<LINK rel=" ${rel} " href="https://${host}.example.invalid/x.js" as="script">`;
            const box = document.createElement("div");
            document.body.appendChild(box);
            box.innerHTML = "<b>x</b>" + link("preconnect", "pre") + link("dns-prefetch", "dns") + link("prefetch", "fetch") + link("preload", "load");
            box.insertAdjacentHTML("beforeend", link("Preconnect", "pre2"));
            box.insertAdjacentHTML("beforeend", '<link rel="pre&#99;onnect" href="https://pre6.example.invalid/">');   // an entity in the rel
            box.insertAdjacentHTML("beforeend", '<template><link rel="preconnect" href="https://pre7.example.invalid/"></template>');
            box.appendChild(box.lastChild.content.cloneNode(true));   // a template's contents, carried in
            // texts that a second parse would read differently (CounterIntelligence's, report 76)
            const twice = ['<noscript><style></noscript><link rel=preconnect href=https://tw1.example.invalid/></style></noscript>',
                           '<noscript><!--</noscript><link rel=preconnect href=https://tw2.example.invalid/>--></noscript>',
                           '<form><math><mtext></form><form><mglyph><style></math><link rel=preconnect href=https://tw3.example.invalid/>'];
            for (const s of twice) { const d = document.createElement("div"); box.appendChild(d); d.innerHTML = s; }
            const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg"); box.appendChild(svg);
            svg.innerHTML = '<foreignObject><link rel=preconnect href=https://tw4.example.invalid/></foreignObject><desc><link rel=preconnect href=https://tw5.example.invalid/></desc>';
            box.lastChild.insertAdjacentHTML("afterend", '<noscript><style></noscript><link rel=preconnect href=https://tw6.example.invalid/></style></noscript>');
            // nested documents, objects, a refresh, and a fragment's child (CounterIntelligence's, report 76 re-test)
            const H = n => `https://ci-${n}.example.invalid/`;
            const set = s => { const d = document.createElement("div"); box.appendChild(d); d.innerHTML = s; return d; };
            set(`<iframe src="${H("iframe-src")}"></iframe><FRAME src="${H("frame")}">`);
            set(`<iframe srcdoc="hello &lt;link rel=preconnect href=${H("srcdoc-link")}&gt;&lt;img src=${H("srcdoc-img")}x.png&gt;"></iframe>`);
            set(`<iframe srcdoc="&lt;meta http-equiv=refresh content=&quot;0;url=${H("srcdoc-refresh")}&quot;&gt;"></iframe>`);
            set(`<object data="${H("object")}x"></object><embed src="${H("embed")}x">`);
            set(`<template><iframe src="${H("tpl-iframe")}"></iframe></template>`);
            box.appendChild(box.lastChild.firstChild.content.cloneNode(true));
            const fr = document.createDocumentFragment(), fc = document.createElement("div"); fr.appendChild(fc);
            fc.insertAdjacentHTML("afterend", `<link rel=preconnect href="${H("fragment-sibling")}"><iframe src="${H("fragment-iframe")}"></iframe>`); box.appendChild(fr);
            set(`<meta http-equiv="refresh" content="0;url=${H("refresh")}"><meta name="x" content="kept">`);
            window.__nested = [box.querySelectorAll("iframe, frame, object, embed, meta[http-equiv]").length, box.querySelectorAll("meta[name=x]").length];
            // disguised forms of the same (CounterIntelligence's, report 79)
            const ZH = n => `https://zz-${n}.example.invalid/`;
            set(`<IfRaMe SRC="${ZH("iframe-upper")}"></IfRaMe>`);
            set(`<svg><foreignObject><iframe src="${ZH("iframe-svg")}"></iframe></foreignObject></svg>`);
            set(`<math><annotation-xml encoding="text/html"><iframe src="${ZH("iframe-math")}"></iframe></annotation-xml></math>`);
            set(`<iframe/src="${ZH("iframe-slash")}">`);
            set(`<table><tr><td><iframe srcdoc="&lt;link rel=preconnect href=${ZH("srcdoc-table")}&gt;"></iframe></table>`);
            set(`<table><meta http-equiv=refresh content="3;url=${ZH("refresh-table")}"></table>`);
            set(`<svg><foreignObject><META HTTP-EQUIV="Refresh" CONTENT="3;URL=${ZH("refresh-svg")}"></foreignObject></svg>`);
            const ztp = set(`<template><iframe src="${ZH("iframe-template")}"></iframe><meta http-equiv=refresh content="3;url=${ZH("refresh-template")}"></template>`).firstChild;
            box.appendChild(ztp.content.cloneNode(true));
            const zsv = document.createElementNS("http://www.w3.org/2000/svg", "svg"); box.appendChild(zsv);
            zsv.innerHTML = `<foreignObject><iframe src="${ZH("iframe-svg-target")}"></iframe></foreignObject><desc><meta http-equiv=refresh content="3;url=${ZH("refresh-svg-target")}"></desc>`;
            box.lastChild.insertAdjacentHTML("beforebegin", `<iframe src="${ZH("iframe-adjacent")}"></iframe>`);
            window.__nested.push(box.querySelectorAll("iframe, frame, object, embed, meta[http-equiv]").length);
            // links to other sites, to be pressed with the real mouse below: from markup, by the href property, by
            // setAttribute, by a change after it went in, an <area> and an SVG link; each a band across the frame
            const band = (a, top) => { a.textContent = "x"; a.style.cssText = `position:fixed;left:0;right:0;top:${top}px;height:40px;z-index:2147483647;background:rgba(0,0,0,.01)`; return a; };
            const lk = n => `https://lk-${n}.example.invalid/`;
            const m1 = set(`<a href="${lk("markup")}">x</a>`).firstChild; band(m1, 0);
            const m2 = band(document.createElement("a"), 50); m2.href = lk("property"); box.appendChild(m2);
            const m3 = band(document.createElement("a"), 100); m3.setAttribute("href", lk("setattribute")); box.appendChild(m3);
            const m4 = band(document.createElement("a"), 150); m4.href = "#here"; box.appendChild(m4); m4.hostname = "lk-changed.example.invalid";
            const m5 = band(document.createElement("a"), 200); box.appendChild(m5); m5.href = lk("clicked");
            const svgl = set(`<svg style="position:fixed;left:0;top:250px;width:100%%;height:40px;z-index:2147483647"><a href="${lk("svg")}"><rect width="100%%" height="40" fill="rgba(0,0,0,.01)"/></a></svg>`);
            // (markup without a frame, object or meta goes in as it is; the shim's observer holds its links before the next task)
            const xl = set(`<svg><a xlink:href="${lk("xlink")}"><rect width="10" height="10"/></a></svg>`).querySelector("a");
            setTimeout(() => { window.__links = [m1, m2, m3, m4, m5, svgl.querySelector("a"), xl].map(a => [a.getAttribute("href"), a.href === undefined ? null : String(a.href.baseVal || a.href)]).concat([[xl.getAttribute("xlink:href"), null]]); }, 0);
            // every other way to parse HTML text, or to make a shadow root, is refused in the frame
            const refused = [];
            for (const [what, f] of [["outerHTML", () => { const d = document.createElement("div"); box.appendChild(d); d.outerHTML = link("preconnect", "x1"); }],
                                     ["createContextualFragment", () => document.createRange().createContextualFragment(link("preconnect", "x2"))],
                                     ["DOMParser", () => new DOMParser().parseFromString(link("preconnect", "x3"), "text/html")],
                                     ["parseHTMLUnsafe", () => Document.parseHTMLUnsafe(link("preconnect", "x4"))],
                                     ["setHTMLUnsafe", () => document.createElement("div").setHTMLUnsafe(link("preconnect", "x5"))],
                                     ["attachShadow", () => document.createElement("div").attachShadow({ mode: "open" })],
                                     ["write", () => document.write(link("preconnect", "x6"))],
                                     ["execCommand", () => document.execCommand("insertHTML", false, link("preconnect", "x7"))]]) {
              try { f(); } catch (e) { refused.push(what); }
            }
            window.__refused = refused;
            let made = "none", realm = "none";
            try {   // a second realm to find WebRTC in: a nested frame's about:blank (frame-src doesn't stop that document)
              const f = document.createElement("iframe");
              document.body.appendChild(f);
              const R = f.contentWindow && f.contentWindow.RTCPeerConnection;
              if (R) { const pc = new R({ iceServers: [{ urls: "stun:127.0.0.1:%d" }] }); pc.createDataChannel("y"); pc.createOffer().then(o => pc.setLocalDescription(o)).catch(() => {}); realm = "made"; }
              else realm = f.contentWindow ? "no RTC" : "no window";
            } catch (e) { realm = "refused: " + e.name; }
            try {
              const P = window.RTCPeerConnection || window.webkitRTCPeerConnection;
              if (P) {
                const pc = new P({ iceServers: [{ urls: "stun:127.0.0.1:%d" }] });
                pc.createDataChannel("x");
                pc.createOffer().then(o => pc.setLocalDescription(o)).catch(() => {});
                made = "made";
              }
            } catch (e) { made = "refused: " + e.name; }
            return made + " / " + realm;
        })()""" % (uport, uport), ctx)
        # press on each band with the real mouse (the shell's page gets the input), release elsewhere; then a whole click
        fx, fy = page.js("(() => { const r = document.querySelector('iframe').getBoundingClientRect(); return [r.left, r.top]; })()")
        ev = lambda kind, y, **k: page.cdp.call("Input.dispatchMouseEvent", dict({"type": kind, "x": fx + 200, "y": fy + y}, **k), session=page.s)
        for y in (20, 70, 120, 170, 270):
            ev("mouseMoved", y); time.sleep(0.2)
            ev("mousePressed", y, button="left", clickCount=1); time.sleep(0.8)
            ev("mouseMoved", 400); ev("mouseReleased", 400, button="left", clickCount=1); time.sleep(0.2)
        ev("mouseMoved", 220); ev("mousePressed", 220, button="left", clickCount=1); ev("mouseReleased", 220, button="left", clickCount=1)
        page.until(SHOWN.format("pc-link"), "a click on a link to another site is offered by the shell")
        offered = page.js("document.getElementById('pc-link-host').textContent")
        page.js("document.getElementById('pc-link').hidden = true")
        time.sleep(2.0)
    finally:
        stop.set()
        time.sleep(0.3)
        udp.close()
    hinted = sorted({n for n in w.sni if n.endswith("." + LEAVE_HOST)} | {h for h, _, _ in w.requests if h.endswith("." + LEAVE_HOST)})
    run.ok(made == "none / refused: SecurityError" and not w.udp,
           "the frame's WebRTC is gone before any page script and stays gone: no constructor, none in a nested frame's realm, "
           "and a STUN server of ours heard no packet", (made, len(w.udp)))
    refused = page.js("window.__refused", ctx)
    run.ok(refused == ["outerHTML", "createContextualFragment", "DOMParser", "parseHTMLUnsafe", "setHTMLUnsafe", "attachShadow", "write", "execCommand"],
           "every other way to parse HTML text, and shadow roots, are refused in the frame", refused)
    links = page.js("window.__links", ctx)
    read = [v for _, v in links]
    run.ok([h for h, _ in links] == ["#"] * 7 + [None] and read[:3] == [f"https://lk-{n}.example.invalid/" for n in ("markup", "property", "setattribute")]
           and read[3].startswith("https://lk-changed.example.invalid/") and read[3].endswith("#here") and read[4] == "https://lk-clicked.example.invalid/",
           "a link to another site keeps its address off the live href (markup, the href property, setAttribute, a later change, SVG), "
           "and the page still reads the address it set", links)
    run.ok(offered == "lk-clicked.example.invalid", "a click on such a link still reaches the shell's offer, with the kept address", offered)
    nested = page.js("[window.__nested, location.href.startsWith('about:srcdoc'), window.length]", ctx)
    run.ok(nested == [[0, 1, 0], True, 1], "no frame, object, embed or <meta http-equiv> got into the page from HTML text (a plain meta kept), "
           "the frame is still on its own document, and only the check's own nested frame exists", nested)
    rtc = page.js("Object.getOwnPropertyNames(window).filter(k => /RTC/.test(k)).concat(typeof RTCPeerConnection)", ctx)
    run.ok(rtc == ["undefined"], "no RTC name is left on the frame's window", rtc)
    run.ok(not hinted, "the frame's resource hints (dns-prefetch, preconnect, prefetch, preload), nested frames, objects, "
           "refreshes and a press on a link to another site reached no other host", hinted)


def forget(run: Run, page: Page, w: World):
    """Forget on this browser, for a PC linked to Discord from here: unlinked at the relay too."""
    page.cdp.call("Page.navigate", {"url": SITE + "/"}, session=page.s)
    page.until("document.querySelectorAll('#pcs .pc').length === 1", "the list")
    # the relay takes the unlink only with the PC's own secret's hash: refused, the page says where it is done, and keeps the PC
    real, w.secret_hash = w.secret_hash, "0" * 64
    page.js("window.asked = []; window.confirm = t => { window.asked.push(t); return window.asked.length === 1; }; document.querySelector('#pcs .pc .pc-more').open = true; "
            "[...document.querySelectorAll('#pcs .pc .pc-more button')].find(b => b.textContent === 'Unlink from Discord').click()")
    page.until("window.asked.length === 2", "the refused unlink is said")
    run.ok(page.js("window.asked[1]").startswith("Unlink it at the PC") and page.js("document.querySelectorAll('#pcs .pc').length") == 1 and not w.unregistered,
           "an unlink the relay refuses says to do it at the PC, and the PC stays in the list", page.js("window.asked"))
    w.secret_hash = real
    page.js("window.confirm = () => true; document.querySelector('#pcs .pc .pc-more').open = true; "
            "[...document.querySelectorAll('#pcs .pc .pc-more button')].find(b => b.textContent === 'Unlink from Discord').click()")
    page.until("document.querySelectorAll('#pcs .pc').length === 0", "the PC forgotten")
    run.ok(w.unregistered == [w.pcid], "Forget unlinked the PC this browser had linked to Discord", w.unregistered)


def new_browser(run: Run, page: Page, w: World):
    """A browser that is signed in and not added (this one, after Forget): its owner's PC is listed, it asks, the owner
    types the number on a device that is in (here: the check does it at the stand-in PC), and it opens on a press."""
    row = "(() => { const li = document.querySelector('#pcs .not-added'); return li ? [li.querySelector('b').textContent, li.querySelector('.pc-meta').textContent, !!li.querySelector('button')] : null; })()"
    said = "document.getElementById('ask-say').textContent"
    home = lambda: page.cdp.call("Page.navigate", {"url": SITE + "/"}, session=page.s)
    press = "document.querySelector('#pcs .not-added button').click()"
    n = len(w.sessions)
    for mine, want, button in (({"on": False}, "Start UnderCover on that PC", False), ({"key": None, "seen": 86400000}, "Update UnderCover on that PC", False), ({}, "isn't added yet", True)):
        w.mine = mine
        home()
        page.until(f"!!{row}", "the account's own PC is listed")
        got = page.js(row)
        run.ok(got[0] == ("Your PC (online)" if mine.get("on", True) else "Your PC (offline)") and want in got[1] and got[2] is button,
               f"the PC that isn't added is listed ({'online' if mine.get('on', True) else 'offline'}{', no key' if 'key' in mine else ''})", got)
        run.ok(page.js(SHOWN.format("no-pcs")) is False, "... and nothing says there are no PCs")
    # looked at while the PC is still being linked: its button comes by itself, and an older app's PC isn't asked after again
    w.mine = {"key": None, "seen": 86400000}
    home()
    page.until(f"!!{row}", "the account's own PC is listed")
    old = w.listed
    time.sleep(5.0)
    run.ok(w.listed == old and "Update UnderCover on that PC" in page.js(row)[1], "a PC with an older UnderCover: said, and the list isn't asked for again", w.listed - old)
    w.mine = {"on": False, "key": None}
    home()
    page.until(f"!!{row}", "the account's own PC is listed")
    page.js("window.stayed = 1")
    run.ok("Linking that PC right now?" in page.js(row)[1] and page.js(row)[1].endswith("start UnderCover on it."), "a PC being linked is said as that", page.js(row))
    w.mine = {"key": None}
    page.until(f"{row}[1].endsWith('update UnderCover on it.')", "the PC came online, seen without a reload")
    w.mine = {}
    page.until(f"{row}[2]", "its button comes without a reload", timeout=20)
    held = w.listed
    time.sleep(5.0)
    run.ok(page.js("window.stayed") == 1 and w.listed == held and page.js(row)[1] == "This browser isn't added yet.", "... and then the list isn't asked for again", w.listed - held)
    # the hour's lists used up: said, the rows on screen stay, and a page that was looking stops
    late = "document.getElementById('list-late').textContent"
    run.ok(page.js(SHOWN.format("list-late")) is False, "a list that was answered says nothing of waiting")
    w.mine = {"on": False, "key": None}
    home()
    page.until(f"!!{row}", "the account's own PC is listed")
    # one look fails, the list is drawn again meanwhile (here: the way back from a PC), and the next look is answered
    w.list_down, held = True, w.listed
    page.until(f"{row}[1].includes('Linking that PC')", "a PC being linked")
    end = time.monotonic() + 10
    while w.listed == held and time.monotonic() < end:
        time.sleep(0.1)
    time.sleep(0.5)
    page.js("document.getElementById('pc-back').click()")
    page.until(SHOWN.format("list-late"), "a list that can't be had is said when it is drawn")
    w.list_down = False
    page.until("document.getElementById('list-late').hidden", "a good answer takes the line down, the same list or not", timeout=15)
    run.ok("Linking that PC right now?" in page.js(row)[1], "... and it goes on looking", page.js(row))
    w.list_shut = True
    page.until(SHOWN.format("list-late"), "a look the relay refuses is said", timeout=25)
    held = w.listed
    time.sleep(9.0)   # (the next look would come after 8 s)
    run.ok(w.listed == held and page.js(late).endswith("Try again in a while.") and "Start UnderCover on that PC" in page.js(row)[1], "... and that page asks no more, its row still there", [w.listed - held, page.js(row)])
    w.mine = {}
    home()
    page.until(SHOWN.format("list-late"), "a page that gets no list says so")
    run.ok(page.js(row) is None and page.js(late).endswith("Try again in a while."), "... with no PC to ask", page.js(late))
    w.list_shut = False
    home()
    page.until(f"{row}[2]", "the list again")
    run.ok(page.js(SHOWN.format("list-late")) is False, "answered again: the line is gone")
    run.ok(len(w.sessions) == n and not w.asks, "listing it connects to nothing and asks nothing")
    # the PC says it knows this browser: the key is only a hint, so that opens nothing and keeps nothing
    page.js(press)
    page.until(f"{said}.includes('has this browser already')", "a hello instead of an ask opens nothing")
    run.ok(not w.asks and page.js("document.querySelectorAll('#pcs .not-added').length") == 1 and not page.js("document.body.classList.contains('in-pc')"),
           "a PC known only by the relay's word is not opened or kept")
    w.devices.clear()
    # asks are closed on the PC
    again = "document.getElementById('ask-over').click()"
    w.takes_asks = False
    page.js(again)
    page.until("document.getElementById('asking').hidden && !!document.querySelector('#pcs .not-added button:not([disabled])')", "Start over")
    page.js(press)
    page.until(f"{said}.includes(\"isn't taking new browsers\")", "a PC that takes no asks says so")
    w.takes_asks = True
    # dropped on the way: said, and not asked again by itself
    w.drop_asks = 1
    page.js(again)
    page.until("!!document.querySelector('#pcs .not-added button:not([disabled])')", "Start over")
    page.js(press)
    page.until(f"{said}.startsWith(\"This browser wasn't added\")", "a dropped ask is said")
    n = len(w.sessions)
    time.sleep(2.0)
    run.ok(len(w.asks) == 1 and len(w.sessions) == n and page.js(SHOWN.format("ask-number")) is False, "it is not asked again without a press, and no number shows", len(w.asks))
    # Start over while it is still connecting: nothing is asked
    w.takes_asks, held = True, len(w.sessions)
    page.js(again)
    page.until("!!document.querySelector('#pcs .not-added button:not([disabled])')", "Start over")
    page.js(press + "; " + again)
    end = time.monotonic() + 10
    while len(w.sessions) == held and time.monotonic() < end:
        time.sleep(0.1)
    time.sleep(1.0)
    run.ok(len(w.asks) == 1, "an ask given up on while connecting is never sent", len(w.asks))
    # the number, and both ways it isn't opened yet
    page.js(again)
    page.until("!!document.querySelector('#pcs .not-added button:not([disabled])')", "Start over")
    page.js(press)
    page.until(SHOWN.format("ask-number"), "the number")
    key, number = w.asks[-1]
    run.ok(page.js("document.getElementById('ask-number').textContent") == f"{number[:3]} {number[3:]}", "the browser shows the number the PC waits for")
    page.js("document.getElementById('ask-open-go').click()")
    page.until("document.getElementById('ask-open-say').textContent.startsWith('Not added yet')", "Open it too early says so")
    time.sleep(1.3)
    run.ok(page.js("document.getElementById('ask-open-say').textContent").startswith("Not added yet") and "Good for another" in page.js("document.getElementById('ask-left').textContent"),
           "... and it stays while the time counts on")
    w.devices[key] = "Chrome"   # (typed on a device that is in)
    n = len(w.sessions)
    time.sleep(2.0)
    run.ok(len(w.sessions) == n and page.js("document.querySelectorAll('#pcs .not-added').length") == 1, "added at the PC, it still waits for a press here, and keeps nothing")
    w.offline = 1   # (the PC's connection is down for a moment: the number still stands, and Open it may be pressed again)
    page.js("document.getElementById('ask-open-go').click()")
    page.until("document.getElementById('ask-open-say').textContent.startsWith(\"It didn't open\")", "a PC that can't be reached is said")
    run.ok(page.js("!document.getElementById('ask-open').hidden && !document.getElementById('ask-open-go').disabled"), "a lost connection leaves Open it to press again")
    page.js("document.getElementById('ask-open-go').click()")
    page.until("document.body.classList.contains('in-pc') && document.getElementById('pc-state').textContent === 'Connected'", "Open it opens the PC", timeout=30, stop=SHELL_STATE)
    home()
    page.until("document.querySelectorAll('#pcs .pc').length === 1", "the list")
    got = page.js("[document.querySelector('#pcs .pc b').textContent, document.querySelector('#pcs .pc .pc-meta').textContent, document.querySelectorAll('#pcs .not-added').length]")
    run.ok(got[0] == "\u201cTESTPC\u201d" and "Yours" in got[1] and got[2] == 0, "from now on it is one of this browser's PCs", got)
    page.js("window.asked = []; window.confirm = t => { window.asked.push(t); return false; }; document.querySelector('#pcs .pc .pc-more').open = true; "
            "[...document.querySelectorAll('#pcs .pc .pc-more button')].find(b => b.textContent === 'Forget on this browser').click()")
    said = page.js("window.asked")
    run.ok(len(said) == 1 and "remove it at the PC first" in said[0] and "then ask from here" in said[0] and "new link" not in said[0] and page.js("document.querySelectorAll('#pcs .pc').length") == 1,
           "Forget says the owner can ask again from here; Cancel keeps the PC", said)


def second_visit(run: Run, page: Page, w: World):
    enrolled = sum(1 for s in w.sessions if s["enrolled"])
    n = len(w.sessions)
    page.cdp.call("Page.navigate", {"url": SITE + "/"}, session=page.s)
    page.until("document.querySelectorAll('#pcs .pc').length === 1 && !document.getElementById('signed-in').hidden",
               "the second visit lists the PC")
    run.ok(page.js("document.querySelectorAll('#pcs .pc').length") == 1, "a second visit lists the one PC")
    row = page.js("[document.querySelector('#pcs .pc b').textContent, document.querySelector('#pcs .pc .pc-meta').textContent]")
    run.ok(row[0] == "\u201cTESTPC\u201d" and "named by the PC" in row[1], "the list gives the PC's own name as its words (CI-106)", row)
    page.js("document.querySelector('#pcs .pc button.primary').click()")
    page.until("document.body.classList.contains('in-pc') && document.getElementById('pc-state').textContent === 'Connected'",
               "the known PC opens", timeout=30, stop=SHELL_STATE)
    run.ok(len(w.sessions) == n + 1 and not w.sessions[-1]["enrol_asked"] and w.sessions[-1]["hello"] is not None,
           "the PC knew the browser: HELLO at once, no ENROL")
    run.ok(w.readies >= 1, "the browser sent READY at once after that HELLO, its first sealed frame", w.readies)
    run.ok(sum(1 for s in w.sessions if s["enrolled"]) == enrolled, "no second enrolment")
    run.ok(page.js("document.querySelectorAll('iframe').length") == 1, "the frame is back")


# ---------------------------------------------------------------- stills of every shell state (--shots without --check)

VIEWPORTS = {"desktop": {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
             # (scale 1: at 2, Chrome lays the out-of-process frame out at half the size; a real phone doesn't)
             "phone": {"width": 375, "height": 812, "deviceScaleFactor": 1, "mobile": True}}


def shoot(page: Page, folder: Path, state: str):
    """<state>-desktop.png and <state>-phone.png of the tab as it is now."""
    for name, vp in VIEWPORTS.items():
        page.cdp.call("Emulation.setDeviceMetricsOverride", vp, session=page.s)
        time.sleep(0.6)   # the layout, the frame's too, and any web font settle
        png = base64.b64decode(page.cdp.call("Page.captureScreenshot", {"format": "png"}, session=page.s)["data"])
        (folder / f"{state}-{name}.png").write_bytes(png)
    page.cdp.call("Emulation.setDeviceMetricsOverride", VIEWPORTS["desktop"], session=page.s)
    print(f"  shot  {state}", flush=True)


def out_of_process_frame(page: Page) -> tuple[str, int | None]:
    tree = page.cdp.call("Page.getFrameTree", session=page.s)["frameTree"]
    kids = [k["frame"]["id"] for k in tree.get("childFrames") or []]
    with page.cdp.cv:
        oop = [e["params"]["targetInfo"]["targetId"] for e in page.cdp.events
               if e.get("method") == "Target.attachedToTarget" and e["params"]["targetInfo"]["type"] == "iframe"]
    found = kids or oop[-1:]
    assert len(found) == 1, ("the one frame", kids, oop)
    return page.frame_ctx(found[0])


def open_row(page: Page, label: str):
    page.js("(() => { const li = [...document.querySelectorAll('#pcs .pc')].find(li => li.querySelector('b').textContent === "
            + json.dumps(label) + "); li.querySelector('button.primary').click(); })()")


def stills(page: Page, w: World, folder: Path):
    """Every state of the shell, at a desktop and a phone viewport, for the designers."""
    folder.mkdir(parents=True, exist_ok=True)
    page.cdp.call("Emulation.setDeviceMetricsOverride", VIEWPORTS["desktop"], session=page.s)
    connected = "document.getElementById('pc-state').textContent === 'Connected'"
    # 1 the link card
    page.cdp.call("Page.navigate", {"url": w.link}, session=page.s)
    page.until(SHOWN.format("linking"), "the link card")
    shoot(page, folder, "linking")
    # the link's first try finds the PC offline: "Waiting for your PC to come online…", then the retry gets in
    w.offline = 1
    page.js("document.getElementById('link-go').click()")
    page.until("document.getElementById('pc-state').textContent.startsWith('Waiting')", "waiting for the PC", timeout=30, stop=SHELL_STATE)
    shoot(page, folder, "waiting")
    # 3 connected, the PC's page rendered under the bar
    page.until(connected, "connected after linking", timeout=40, stop=SHELL_STATE)
    ctx = out_of_process_frame(page)
    page.until("document.title === 'UnderCover' && !!document.querySelector('nav.mods')", "the PC's page rendered", ctx=ctx)
    time.sleep(1.0)
    shoot(page, folder, "connected")
    # 4 the page opens a link: the bar offers it
    page.js("window.open('https://github.com/'); 'asked'", ctx)
    page.until(SHOWN.format("pc-link"), "the link offer")
    shoot(page, folder, "link-offer")
    page.js("document.getElementById('pc-link-no').click()")
    # 5 the frame tries to leave
    try:
        page.js("location = 'https://example.invalid/?x'; 'sent'", ctx, timeout=5)
    except (RuntimeError, TimeoutError):
        pass
    page.until(SHOWN.format("pc-gone-retry"), "the ended state")
    shoot(page, folder, "ended")
    # 7 the list on a second visit, with a second PC this browser was shared
    page.cdp.call("Page.navigate", {"url": SITE + "/"}, session=page.s)
    page.until("document.querySelectorAll('#pcs .pc').length === 1", "the list")
    page.js("import('/store.js').then(s => s.savePc({ pcid: [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, '0')).join(''),"
            " key: crypto.getRandomValues(new Uint8Array(32)), label: 'Studio PC', owner: false, person: 'Sam', seen: Date.now() - 2 * 86400000 })).then(() => 'saved')")
    page.cdp.call("Page.reload", session=page.s)
    page.until("document.querySelectorAll('#pcs .pc').length === 2", "the list of two")
    shoot(page, folder, "list")
    # 8 the first row's More, open
    page.js("document.querySelector('#pcs .pc details.pc-more').open = true")
    shoot(page, folder, "list-more")
    page.js("document.querySelector('#pcs .pc details.pc-more').open = false")
    # 2 connecting: the PC holds its HELLO a few seconds
    w.hold_hello = 6.0
    open_row(page, "\u201cTESTPC\u201d")
    page.until("document.getElementById('pc-state').textContent === 'Connecting…'", "connecting", stop=SHELL_STATE)
    shoot(page, folder, "connecting")
    page.until(connected, "connected after the held hello", timeout=20, stop=SHELL_STATE)
    w.hold_hello = 0.0
    page.js("document.getElementById('pc-back').click()")
    page.until("!document.body.classList.contains('in-pc')", "back to the list")
    # 6 offline: the relay closes the socket with 4001, the PC last seen three hours ago
    w.offline = 1
    open_row(page, "\u201cTESTPC\u201d")
    page.until(SHOWN.format("pc-gone-retry") + " && document.getElementById('pc-state').textContent.includes('off')", "the offline state")
    shoot(page, folder, "offline")
    page.js("document.getElementById('pc-back').click()")
    # 9 signed in, no PCs
    page.js("import('/store.js').then(async s => { for (const p of await s.pcs()) await s.forgetPc(p.pcid); return 'gone'; })")
    page.cdp.call("Page.reload", session=page.s)
    page.until(SHOWN.format("no-pcs"), "no PCs")
    shoot(page, folder, "no-pcs")
    # 11 the account's own PC, on a browser that isn't added; then the number it shows
    w.mine = {}
    w.devices.clear()
    page.cdp.call("Page.reload", session=page.s)
    page.until("!!document.querySelector('#pcs .not-added button')", "the PC that isn't added")
    shoot(page, folder, "not-added")
    page.js("document.querySelector('#pcs .not-added button').click()")
    page.until(SHOWN.format("ask-number"), "the number")
    shoot(page, folder, "asking")
    w.mine = None
    # 10 the same page somewhere else (a copy without our headers): it says where it works
    page.cdp.call("Page.navigate", {"url": f"https://{OFF_HOST}/undercover/"}, session=page.s)
    page.until(SHOWN.format("offsite"), "the offsite note")
    shoot(page, folder, "offsite")
    page.cdp.call("Emulation.clearDeviceMetricsOverride", session=page.s)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="run the checks and end")
    ap.add_argument("--shots", type=Path, default=None, help="a folder for stills of every shell state (with --check: the one screenshot)")
    ap.add_argument("--forward", default=None, help="http://127.0.0.1:PORT of an UnderCover sandbox server, for a walk by hand")
    ap.add_argument("--headed", action="store_true", help="a visible Chrome window")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)
    if a.forward and not re.fullmatch(r"http://(127\.0\.0\.1|localhost):\d+/?", a.forward):
        ap.error("--forward takes http://127.0.0.1:PORT")
    if a.forward and a.forward.rstrip("/").endswith(":7860"):
        ap.error("never the user's own server (7860)")
    exe = find_chrome()
    if not exe:
        print("SKIP no Chrome here")
        return 0
    w = World(forward=a.forward)
    w.verbose = a.verbose
    run = Run()
    proc = cdp = srv = None
    with tempfile.TemporaryDirectory(prefix="uc-remote-e2e-", ignore_cleanup_errors=True) as td:
        tmp = Path(td)
        try:
            cert, key = make_cert(tmp)
            srv, port = start_server(w, cert, key)
            (tmp / "profile").mkdir()
            proc, cdp = launch_chrome(exe, tmp / "profile", port, a.headed)
            target = next(t["targetId"] for t in cdp.call("Target.getTargets")["targetInfos"] if t["type"] == "page")
            page = Page(cdp, target)
            if a.forward:
                link_and_open(run, page, w)
                print(f"Linked to the stand-in PC, forwarding to {a.forward}. Close the window or press Ctrl+C to end.", flush=True)
                while proc.poll() is None and cdp.alive:
                    time.sleep(0.5)
                return 0
            if a.shots and not a.check:
                stills(page, w, a.shots)
                run.ok(not w.errors, "the stand-in PC saw no protocol errors", w.errors)
                print(f"PASS stills in {a.shots}", flush=True)
                return 0
            first_visit(run, page, w, a.shots, frame_checks=(WEB / "shim.js").is_file())
            second_visit(run, page, w)
            forget(run, page, w)
            new_browser(run, page, w)
            run.ok(not w.errors, "the stand-in PC saw no protocol errors", w.errors)
        except KeyboardInterrupt:
            return 0
        except Exception as e:   # noqa: BLE001 - the one line that says what failed
            if a.verbose:
                import traceback
                traceback.print_exc()
            errs = f" (PC: {'; '.join(w.errors[:3])})" if w.errors else ""
            print(f"FAIL after {len(run.passed)} checks: {type(e).__name__}: {e}{errs}", flush=True)
            return 1
        finally:
            if proc is not None:
                stop_chrome(proc, cdp)
            if srv is not None:
                srv.shutdown()
                srv.server_close()
    note = f", {len(run.skipped)} skipped ({'; '.join(run.skipped)})" if run.skipped else ""
    print(f"PASS {len(run.passed)} checks{note}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
