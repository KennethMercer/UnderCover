"""UnderCover Remote on the PC: the connection to the relay and the sessions that come through it (the maintainers'
notes, Remote). core/remote.py says who may come in; app/remote_api.py answers their requests.

No port opens on this PC. It connects OUT to the relay (one WebSocket, core/wsclient.py, certificates checked), shows a
one-minute ticket it got for its secret or its pass, and waits. A browser that connects to the relay for this PC becomes
a numbered session; what it sends arrives here sealed (Noise IK, core/noise.py), and the relay can't read or change it.

A session, in order:
  1. the browser's handshake message; ours back. Its static key is now known and proven.
  2. a key this PC knows: the relay is told the session is good ("auth"), and HELLO says who they are and what they may
     do. A key it doesn't know: HELLO {enrol: true}, and the one thing the session may then send is ENROL {code, proof,
     name} (core/remote.enrol). One try; a refusal ends the session. Or, when HELLO carries "ask" (this PC's commitment
     to a random part), it may send ASK {proof, name, r} instead: a browser of the owner's that has no code asks to be
     added. ASKED {r, left} gives this PC's part, both ends work out the number, and the session ends: nobody is let in
     by it. The owner types that number at the PC or on a device that is in (core/remote.new_ask, answer_ask).
  3. requests. Each is a stream: REQ {m, p, h, n} then n bytes of BODY and END from the browser; RES {s, h}, BODY, END
     from here. CANCEL ends a stream from either side. CREDIT {bytes} lets the other side send that many more body
     bytes on the stream (each side starts with a window), so neither end can be made to hold more than a window.
  4. pushed status, if the browser asks: WATCH {on, hidden} (stream 0), and from then on this PC sends STATE (stream 0)
     when what GET /api/status or GET /api/jobs would answer that device has changed: {"status": ..., "jobs": ...}
     with only the part that changed, {} once a minute when nothing did, {"ask": [part]} for a part too large for one
     frame (the page asks for it itself), {"off": true} when watching ended here. Each part is asked the way a request
     is (serve(), as that device), so the gate that answers its requests decides this too. An open page then asks for
     neither, which is most of what a page costs the relay.

A frame is one sealed Noise message: [type u8][stream u32][payload]. Frames for a session are sealed and queued under
one lock, so the order on the wire is the order of the nonces. What is queued goes out in batches (core/relaywire.py):
20 ms after the first frame, or 100 ms for an event feed, because the relay's budget counts messages, not bytes.

Every refusal here is a closed session or a plain status; nothing about this PC's files or settings is said to a
session that hasn't shown a known key.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import struct
import threading
import time
import urllib.error
import urllib.request
from collections import deque

from . import relaywire, remote, tls, wsclient

HELLO, ENROL, ERROR, REQ, BODY, END, RES, CANCEL, CREDIT = 0x01, 0x02, 0x03, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15
READY = 0x04   # the browser's answer to HELLO (stream 0, nothing in it): its first sealed frame. A handshake's first
#                message can be sent again by whoever carried it; a frame that opens can only come from the key's holder,
#                so a known device is vouched for, listed and marked as used on that frame and not before.
ASK, ASKED = 0x05, 0x06   # a new browser asks to be added, and this PC's answer (both stream 0, JSON)
WATCH, STATE = 0x20, 0x21   # pushed status: WATCH from the browser, STATE from here (both stream 0, JSON)
HEAD = 5                       # type and stream number
MAX_PLAIN = 65535 - 16         # one Noise message, less its tag
MAX_CHUNK = MAX_PLAIN - HEAD   # body bytes in one frame
OUT_WINDOW = 2 << 20           # body bytes we may send on a stream before the browser grants more
OUT_QUEUE = 8 << 20            # sealed bytes waiting for the connection, all sessions together: past it, an answer's body waits
IN_WINDOW = 1 << 20            # body bytes a browser may send on a stream before we grant more
MAX_STREAMS = 16               # requests in flight per session
MAX_UPLOADS = 4                # of those, requests with a body
MAX_REFUSALS = 64              # requests refused for being too many, in a row: the next one ends the session
FULL_REFUSALS = 4              # ... and this few while enough is already waiting for the connection (OUT_QUEUE)
MAX_REQ = 16384                # a REQ's JSON
MAX_PATH = 2048
MAX_WATCH = 64                 # a WATCH's JSON
MAX_ASK = 3072                 # an ASK's JSON (the relay carries 4096 bytes before a page is let in, its handshake's included)
HANDSHAKE_S = 10.0             # from "open" to a finished handshake, and from HELLO to ENROL or to a first frame
WAITING = 4                    # sessions not yet vouched for: a stranger's (the relay says nothing of who it is)
LANE_WAITING = 2               # and as many again for the owner's pages, and for an account let in here before, each
                               # (the relay's open note says own or known): strangers can't keep them waiting. Only
                               # waiting: who gets in is still the device key and this PC's record
SESSIONS = 8                   # vouched sessions (the relay's own number)
# guests (sharing): what they may take of the connection, so the owner is never shut out of their own PC by them
GUEST_SESSIONS = 2             # one guest's pages at once: a third ends their oldest
GUESTS_SESSIONS = 6            # all guests' pages together, of SESSIONS; and the owner is let in even then (vouch)
GUEST_DAY = 1000               # what the relay takes from this PC's day because of one guest (the relay's day: UTC),
GUESTS_DAY = 4000              # and because of all guests together: half of what it carries for a PC, the rest the owner's
LET_IN = 8                     # what the relay takes for a page this PC lets in (remote/worker/config.js CLIENT_COST)
SLICE = 200                    # how many messages the relay may pass on from a guest's page beyond what this PC has counted
ENDED_KEPT = 256               # guests' pages ended here whose numbers are remembered, newest first to stay (Link._ended)
GUEST_QUEUE = 1 << 20          # sealed bytes of one guest's waiting for the connection, past it their body waits,
GUESTS_QUEUE = 2 << 20         # and of all guests' together: the most an answer of the owner's is ever queued behind
FULL = "This PC is full. Try again in a moment."
ELSEWHERE = "You opened this PC on another page, so this one closed."
DAY_SPENT = "That's a guest's share of this PC's connection for today."


def day_spent() -> str:
    """DAY_SPENT, and how long until the share starts again: the relay's day turns at 00:00 UTC, which for the one
    reading may be this evening, so it is said as time to go."""
    left = 86400 - time.time() % 86400
    hours = round(left / 3600)
    return f"{DAY_SPENT} It starts again in " + ("under an hour." if left < 3600 else f"about {hours} hour{'s' if hours != 1 else ''}.")
FAST_S, FEED_S = 0.02, 0.1     # how long a frame waits for company
CREDIT_STALL_S = 120.0         # a response the browser stopped taking
PING_S, QUIET_S = 45.0, 150.0  # keep-alive; nothing heard this long means the connection is dead
SITES_EVERY = 6 * 3600.0       # how often the relay's site list is asked for
STATE_EVERY = 5.0              # a watching page hears of a change within this long,
STATE_SOON = 1.0               # or this long after a request of its own that changed something;
STATE_IDLE = 60.0              # with nothing new it hears "still so" this often (HELLO's "watch"), and a hidden tab hears
#                                of changes this often too
STATE_PARTS = (("status", "/api/status"), ("jobs", "/api/jobs"))
STATE_PART = MAX_CHUNK - 64    # one part's JSON: it shares a frame with its name
STATE_KEEP = 3 * STATE_PART    # an answer is kept up to this long, to see whether it fits a frame once written with nothing spare
STATE_ASK = 15.0               # a part too long for a frame is named for the page to fetch at most this often: each time
#                                costs three relay messages (the naming, the page's request, its answer) where a part costs one
POLL_LINKING = (15.0, 10.0, 120.0, 30.0)  # while a Link code is out and nobody is linked, the relay is asked whether this
#                                           PC is registered yet: first after 15 s (the link has to be opened and
#                                           signed in to), every 10 s until two minutes, then every 30 s. Each try
#                                           counts at the relay, per address: about 27 for a code's ten minutes.
HEADERS_IN = {"content-type": "Content-Type", "range": "Range", "if-none-match": "If-None-Match", "x-filename": "X-Filename", "x-name": "X-Name"}
METHODS = ("GET", "POST", "DELETE")
AGENT = "UnderCover"   # what this PC calls itself in every request to a relay (User-Agent). A relay's host may turn away
#                        a client that gives a library's name or none, before the relay hears of it. No version: a relay
#                        needs none.


def frame(kind: int, stream: int, payload: bytes = b"") -> bytes:
    return struct.pack(">BI", kind, stream) + payload


def unregister(old: dict):
    """Unlink: ask the relay to forget this PC's old name ({pcid, secret, profile} from core/remote.unlink). Best
    effort: the old name is useless without the key that went with it."""
    try:
        if not _reachable(old["profile"]):
            return
        req = urllib.request.Request(old["profile"]["relay"] + "/unregister",
                                     data=json.dumps({"pcid": old["pcid"], "secret": old["secret"]}).encode("ascii"),
                                     headers={"Content-Type": "application/json", "User-Agent": AGENT}, method="POST")
        with tls.urlopen_direct(req, timeout=20) as r:
            r.read(1024)
    except (OSError, ValueError, KeyError, TypeError):
        pass


def _reachable(prof: dict) -> bool:
    """A copy run by the tests (or a sandbox) connects only to a relay on this machine, or to the one host its config's
    staging switch names (remote.chosen_host), never to any other on the internet."""
    if not remote._test_mode() or prof["relay"].startswith("http://127.0.0.1"):
        return True
    try:
        return prof == remote.chosen_host()
    except remote.RemoteError:
        return False


class _Later(Exception):
    """Not now: try again in `seconds`, and say `state` meanwhile."""
    def __init__(self, seconds: float, state: str, text: str = ""):
        super().__init__(text)
        self.seconds, self.state, self.text = seconds, state, text


class Gone(Exception):
    """The stream, its session or the connection ended while a request was being answered."""


class Stream:
    """One request and its answer. The reader thread feeds it; the thread answering the request reads and writes."""

    def __init__(self, session: "Session", sid: int, length: int):
        self.session, self.id, self.length = session, sid, length
        self._cv = threading.Condition()
        self._in: deque[bytes] = deque()
        self._held = 0            # body bytes received and not yet read
        self._got = 0             # body bytes received in all
        self._unpaid = 0          # read since the last CREDIT we sent
        self._in_done = length == 0
        self._credit = OUT_WINDOW
        self.cancelled = False
        self.done = False         # our END (or CANCEL) has gone
        self.feed_s = FAST_S

    # ---- the reader thread
    def take(self, data: bytes) -> bool:
        """Body bytes from the browser. False: it sent more than it said, or more than its window."""
        with self._cv:
            if self._in_done or self._got + len(data) > self.length or self._held + len(data) > IN_WINDOW:
                return False
            self._in.append(data)
            self._held += len(data)
            self._got += len(data)
            self._cv.notify_all()
            return True

    def take_end(self) -> bool:
        with self._cv:
            if self._got != self.length:
                return False
            self._in_done = True
            self._cv.notify_all()
            return True

    def add_credit(self, n: int):
        with self._cv:
            self._credit = min(self._credit + n, OUT_WINDOW)
            self._cv.notify_all()

    def cancel(self):
        with self._cv:
            self.cancelled = True
            self._cv.notify_all()

    # ---- the thread answering the request
    def read(self, n: int) -> bytes:
        """Up to n body bytes; b"" at the body's end. Raises Gone if the browser gave up."""
        grant = 0
        with self._cv:
            while not self._in and not self._in_done and not self.cancelled:
                if not self._cv.wait(60.0):
                    raise Gone("the upload stopped")
            if self.cancelled:
                raise Gone("cancelled")
            if not self._in:
                return b""
            data = self._in[0]
            if len(data) > n:
                data, self._in[0] = data[:n], data[n:]
            else:
                self._in.popleft()
            self._held -= len(data)
            self._unpaid += len(data)
            if self._unpaid >= IN_WINDOW // 4 and not self._in_done:
                grant, self._unpaid = self._unpaid, 0
        if grant:
            self.session.send(CREDIT, self.id, struct.pack(">I", grant))
        return data

    def respond(self, status: int, headers: dict):
        if headers.get("Content-Type", "").startswith("text/event-stream"):
            self.feed_s = FEED_S
        self.session.send(RES, self.id, json.dumps({"s": int(status), "h": headers}, separators=(",", ":")).encode("utf-8"), self.feed_s)

    def write(self, data: bytes):
        view = memoryview(data)
        while view:
            self.session.link.room(self)   # (credit says the browser will take it; this says the connection has)
            with self._cv:
                deadline = time.monotonic() + CREDIT_STALL_S
                while self._credit <= 0 and not self.cancelled:
                    if not self._cv.wait(max(0.0, deadline - time.monotonic())) and time.monotonic() >= deadline:
                        self.cancelled = True
                if self.cancelled:
                    raise Gone("the browser stopped listening")
                n = min(len(view), MAX_CHUNK, self._credit)
                self._credit -= n
            self.session.send(BODY, self.id, bytes(view[:n]), self.feed_s)
            view = view[n:]

    def end(self):
        if not self.done:
            self.done = True
            self.session.send(CANCEL if self.cancelled else END, self.id, b"", self.feed_s)


class Request:
    """What app/remote_api answers: who is asking (as core/remote.still_valid gives it), the request, and its stream."""
    def __init__(self, who: dict, method: str, path: str, headers: dict, length: int, stream: Stream):
        self.who, self.method, self.path, self.headers, self.length, self.stream = who, method, path, headers, length, stream

    def still_valid(self) -> dict | None:
        s = self.stream.session
        return None if self.stream.cancelled or s.state != "open" else remote.still_valid(self.who["id"], s.key)


class Kept:
    """A stream that keeps its answer and sends nothing: how this PC asks itself what a device would be told (pushed
    status). It has no body to read. An answer too long to become a part (STATE_KEEP) is measured and not kept."""

    def __init__(self, session: "Session"):
        self.session, self.id, self.length = session, 0, 0
        self.cancelled, self.done, self.feed_s = False, False, FAST_S
        self.status, self.headers, self.body, self.over = 0, {}, bytearray(), False
        self._sum = hashlib.blake2b(digest_size=16)

    def read(self, n: int) -> bytes:
        return b""

    def respond(self, status: int, headers: dict):
        self.status, self.headers = status, dict(headers)

    def write(self, data: bytes):
        self._sum.update(data)
        if self.over or len(self.body) + len(data) > STATE_KEEP:
            self.over = True
            self.body.clear()
        else:
            self.body += data

    def end(self):
        self.done = True

    def digest(self) -> bytes:
        return self._sum.digest()


def _compact(raw: bytes) -> bytes | None:
    """An answer's JSON written again with nothing spare (no spaces, text as UTF-8 and not as escapes): the same value
    in fewer bytes. None when it isn't a part: not JSON, or still too long for a frame."""
    try:
        out = json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError):
        return None
    return out if len(out) <= STATE_PART else None


class Session:
    def __init__(self, link: "Link", number: int, handshake):
        self.link, self.n, self._hs = link, number, handshake
        self.state = "handshake"          # handshake -> (enrol | proving ->) open -> closed
        self.t0 = time.monotonic()
        self.transport = None
        self.key: bytes | None = None     # the browser's static key, once the handshake proved it
        self.hash: bytes | None = None    # ... and that handshake's hash
        self.part: bytes | None = None    # this PC's random part of an ask's number, until the ask is here
        self.device: dict | None = None
        self.streams: dict[int, Stream] = {}
        self._out = threading.Lock()      # seal and queue as one step
        self._last = 0                    # the highest stream number seen (they only go up)
        self._refused = 0                 # requests refused in a row for being too many (a refusal is a frame too)
        self.watch: dict | None = None    # pushed status, once the browser asked: {on, hidden, soon, sent, at, said}
        self.vouched = False              # let in at the relay (Link.vouch): from then the relay charges this PC for it
        self.lane = None                  # while it waits: "own", "known" or None (a stranger), as the relay's open note said
        self.arrived = 0                  # relay messages from this page since it was let in, and how many in all the
        self.allowed = None               # relay has been told it may pass on (a guest's page; None: no limit)

    @property
    def guest(self) -> str | None:
        """Whose session this is when it is a guest's (the person's account), None for the owner's or one not known yet."""
        d = self.device
        return None if d is None or d.get("owner") is True else str(d.get("sub") or "")

    # ---- out
    def send(self, kind: int, stream: int, payload: bytes = b"", wait: float = FAST_S):
        with self._out:
            if self.state == "closed" or self.transport is None:
                raise Gone("the session ended")
            try:
                sealed = self.transport.seal(frame(kind, stream, payload))
            except Exception as e:   # (the session's nonces ran out, or it died: either way it is over)
                raise Gone(str(e)) from e
            self.link.queue(self, sealed, wait)

    def close(self, tell: bool = True, error: str | None = None):
        """End the session: its streams stop, and (tell) the relay drops it. error: said to the browser first."""
        if self.state == "closed":
            return
        if error and self.transport is not None:
            try:
                self.send(ERROR, 0, json.dumps({"error": error}).encode("utf-8"))
            except Gone:
                pass
        self.state = "closed"
        for s in list(self.streams.values()):
            s.cancel()
        self.streams.clear()
        self.link.forget(self, tell)

    # ---- in (the reader thread)
    def feed(self, msg: bytes):
        """One sealed message from the browser. Whatever is wrong with it ends this session and nothing else."""
        from . import noise
        try:
            self._feed(msg)
        except (noise.NoiseError, Gone):
            self.close()
        except Exception:   # (a fault of ours: the session ends, the connection and the other sessions go on)
            self.close()

    def _feed(self, msg: bytes):
        if self.state == "handshake":
            return self._handshake(msg)
        if self.state == "closed":
            return
        plain = self.transport.open(msg)
        if len(plain) < HEAD:
            return self.close()
        kind, sid = struct.unpack(">BI", plain[:HEAD])
        body = plain[HEAD:]
        if self.state == "enrol":
            return self._enrol(body) if kind == ENROL and sid == 0 else self._ask(body) if kind == ASK and sid == 0 else self.close()
        if self.state == "proving" and not self._open():
            return
        if self.state != "open":
            return
        if kind == READY:
            return
        if kind == REQ:
            return self._request(sid, body)
        if kind == WATCH:
            return self._watch(body) if sid == 0 else self.close()
        s = self.streams.get(sid)
        if s is None:   # a frame for a stream that has ended: late, and harmless
            return
        if kind == BODY:
            if not s.take(body):
                self.close(error="a request sent more than it said")
        elif kind == END:
            if not s.take_end():
                self.close(error="a request ended early")
        elif kind == CREDIT and len(body) == 4:
            s.add_credit(struct.unpack(">I", body)[0])
        elif kind == CANCEL:
            s.cancel()
        else:
            self.close()

    def _handshake(self, msg: bytes):
        from . import noise
        if self._hs.read_message(msg) != b"":   # (the first message carries nothing)
            raise noise.NoiseError("a first message with a payload")
        m2 = self._hs.write_message(b"")
        self.key = self._hs.remote_static
        self.transport = noise.Transport(*self._hs.split())
        self.hash = self._hs.handshake_hash
        self._hs = None
        self.link.queue(self, m2, FAST_S)
        self.device = remote.lookup(self.key) if remote.enabled() else None
        self.t0 = time.monotonic()
        if self.device is None:
            self.state = "enrol"
            hello = {"v": 1, "enrol": True}
            if remote.asks_open():
                self.part = secrets.token_bytes(32)   # this PC's random part: only its commitment is said until the browser's is here
                hello["ask"] = remote.b64u(remote.ask_commit(self.part))
            return self.send(HELLO, 0, json.dumps(hello).encode("utf-8"))
        self.state = "proving"   # (HELLO is sealed for the key's holder; nobody else can read it or answer it)
        self._hello()

    def _hello(self):
        d = self.device
        self.send(HELLO, 0, json.dumps({"v": 1, "app": self.link.version, "pc": remote.pc_name(), "person": d["label"], "device": d["name"],
                                        "owner": d["owner"], "full": d["full"], "groups": d["groups"],
                                        # pushed status is on offer: the longest this PC stays silent to a page that watches
                                        "watch": int(STATE_IDLE)}).encode("utf-8"))

    def _open(self) -> bool:
        """A frame from this device opened: it holds its key. Vouch for it at the relay, list it, mark it as used."""
        who = remote.still_valid(self.device["id"], self.key)
        if who is None:
            self.close()
            return False
        if not remote.comes_in(who):   # (not the owner, and nobody this PC makes things for: never vouched for)
            self.close(error=remote.NOT_SHARED)
            return False
        why = self.link.vouch(self)
        if why:
            self.close(error=why)
            return False
        self.state = "open"
        remote.touch(self.device["id"])
        return True

    def _enrol(self, body: bytes):
        try:
            b = json.loads(body.decode("utf-8")) if len(body) <= MAX_REQ else None
        except ValueError:
            b = None
        if not isinstance(b, dict):
            return self.close()
        try:
            self.device = remote.enrol(b.get("code"), b.get("proof"), self.key, b.get("name"))
        except remote.RemoteError as e:
            return self.close(error=str(e))
        except Exception:   # (remote.json couldn't be written, cryptography missing: nobody is let in)
            return self.close(error="This PC couldn't finish that. Look at Remote on the PC.")
        self.link.notify("enrolled", self.device)
        if self.device.get("linked"):   # (Link registers this PC again at the relay, which forgets the key it had)
            self.link.say_key()
        if self._open():   # (ENROL was a sealed frame: the key's holder sent it)
            self._hello()

    def _ask(self, body: bytes):
        """ASK {proof, name, r}: a browser with no code asks to be added. It is told this PC's random part once its own is
        here and its proof is good, and then this session is over, whatever the owner answers."""
        part, self.part = self.part, None   # (one ask a session)
        try:
            b = json.loads(body.decode("utf-8")) if part is not None and len(body) <= MAX_ASK else None
            theirs = remote.unb64u(b.get("r")) if isinstance(b, dict) else b""
        except (ValueError, remote.RemoteError):
            b, theirs = None, b""
        if len(theirs) != 32:
            return self.close()
        try:
            got = remote.new_ask(b.get("proof"), b.get("name"), self.key, remote.ask_number(self.hash, theirs, part))
        except remote.RemoteError as e:
            self.link.notify("ask-refused", {"name": remote.clean_name(b.get("name"), "a browser"), "why": str(e)})
            return self.close(error=str(e))
        except Exception:   # (cryptography missing, a fault of ours: nothing is taken)
            return self.close(error="This PC couldn't finish that. Look at Remote on the PC.")
        self.send(ASKED, 0, json.dumps({"r": remote.b64u(part), "left": max(1, int(got["until"] - time.time()))}).encode("utf-8"))
        self.link.notify("asked", got)
        self.close()
        for s in list(self.link._sessions.values()):   # (the owner's open pages hear of it now)
            if s.guest is None:
                s.nudge()

    def _watch(self, body: bytes):
        """WATCH {on, hidden}: the page wants to be told when its status or its jobs change (or, on: false, no longer
        does). hidden: its tab isn't shown, so once a minute will do. Sent again whenever either changes; what the page
        was last told is kept, so a second WATCH never brings the whole state again."""
        try:
            w = json.loads(body.decode("utf-8")) if len(body) <= MAX_WATCH else None
        except ValueError:
            w = None
        if not isinstance(w, dict) or type(w.get("on", True)) is not bool or type(w.get("hidden", False)) is not bool:
            return self.close(error="a request this PC couldn't read")
        old = self.watch or {"on": False, "hidden": False, "soon": False, "sent": {}, "asked": {}, "at": 0.0, "said": 0.0}
        on, hidden = w.get("on", True), w.get("hidden", False)
        if not on:
            self.watch = {**old, "on": False, "sent": {}, "asked": {}}   # (watching again later starts from the whole state)
            return
        self.watch = {**old, "on": True, "hidden": hidden, "soon": old["soon"] or not old["on"] or (old["hidden"] and not hidden)}
        self.link.watching()

    def nudge(self):
        """Something this session did may have changed what it watches: it hears soon, not at the next look."""
        w = self.watch
        if w is not None and w["on"]:
            w["soon"] = True
            self.link.watching()

    def _request(self, sid: int, body: bytes):
        try:
            r = json.loads(body.decode("utf-8")) if len(body) <= MAX_REQ else None
        except ValueError:
            r = None
        ok = (isinstance(r, dict) and sid > self._last and r.get("m") in METHODS and isinstance(r.get("p"), str)
              and r["p"].startswith("/") and len(r["p"]) <= MAX_PATH and r["p"].isprintable() and " " not in r["p"]
              and type(r.get("n", 0)) is int and r.get("n", 0) >= 0 and isinstance(r.get("h", {}), dict))
        if not ok:
            return self.close(error="a request this PC couldn't read")
        self._last = sid
        length = r.get("n", 0)
        headers = {}
        for k, v in r.get("h", {}).items():
            name = HEADERS_IN.get(k.lower()) if isinstance(k, str) else None
            if name and isinstance(v, str) and len(v) <= 1024 and v.isprintable():
                headers[name] = v
        s = Stream(self, sid, length)
        who = remote.still_valid(self.device["id"], self.key)
        if who is None:
            return self.close()
        if self.link.spent(self.guest):   # (a guest's share of the relay's day is used up: nothing more is answered today)
            return self.close(error=day_spent())
        live = list(self.streams.values())   # (a snapshot: request threads remove their streams as they finish)
        busy = len(live) >= MAX_STREAMS or (length and sum(1 for x in live if x.length) >= MAX_UPLOADS)
        if busy:   # a refusal is a frame like any other, and nothing holds it back: a session that keeps asking is ended
            self._refused += 1
            if self._refused > (FULL_REFUSALS if self.link.full(self.guest) else MAX_REFUSALS):
                return self.close()
            try:
                s.respond(429, {"Content-Type": "application/json"})
                self.send(BODY, sid, b'{"error": "Too many requests at once from this page."}')
                s.end()
            except Gone:
                pass
            return
        self._refused = 0
        self.streams[sid] = s
        req = Request(who, r["m"], r["p"], headers, length, s)
        threading.Thread(target=self._answer, args=(req,), daemon=True, name=f"remote-{self.n}-{sid}").start()

    def _answer(self, req: Request):
        s = req.stream
        try:
            self.link.serve(req)
        except Gone:
            s.cancelled = True
        except Exception:   # (the route's own errors are answered by the handler; this is something below it)
            s.cancelled = True
        finally:
            try:
                s.end()
            except Gone:
                pass
            if self.streams.get(s.id) is s:
                del self.streams[s.id]
            if req.method != "GET":
                self.nudge()


class Link:
    """The connector. serve(Request) answers one request (in its own thread); notify(kind, info) hears what happened
    ("enrolled"); version is said in HELLO."""

    def __init__(self, serve, notify=None, version: str = ""):
        self.serve, self._notify, self.version = serve, notify, version
        self._stop, self._wake = threading.Event(), threading.Event()
        self._thread: threading.Thread | None = None
        self._ws = None
        self._sessions: dict[int, Session] = {}
        self._cv = threading.Condition()   # the out queue
        self._queue: deque = deque()       # ("data", session number, sealed, the guest whose it is or None) | ("note", text)
        self._due: float | None = None
        self._queued = 0
        self._waiting = 0                  # sealed bytes queued or on their way into the connection (room())
        self._waiting_g: dict = {}         # ... of those, each guest's
        self._day_lock = threading.Lock()
        self._day: tuple = ("", {})        # the relay's day, and what it took in it because of each guest (_charge)
        self._ended: dict = {}             # a guest's let-in page ended here: its number -> the guest, until the relay
        #                                    opens or closes that number or the connection ends. Until the relay has our
        #                                    drop note it still passes on, and takes one for, what that page sends
        self._polls = 0                    # tries since a Link code went out
        self._sites = ("", 0.0)            # the relay whose site list was asked for, and when it may be asked again
        self._poll_t0 = time.monotonic()   # ... and when it did
        self._status = {"state": "off", "text": "", "until": None, "since": time.time()}
        self._wcv = threading.Condition()  # the watcher's (pushed status): its thread, and "look again"
        self._watcher: threading.Thread | None = None
        self._wkick = 0

    # ---- for the app
    def start(self):
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, daemon=True, name="remote-link")
            self._thread.start()

    def stop(self):
        self._stop.set()
        with self._wcv:
            self._wcv.notify_all()
        self.poke()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(5)

    def poke(self):
        """Something changed (Remote on or off, a Link code, Unlink): look again now, and a Link code is asked after
        quickly again."""
        self._polls, self._poll_t0 = 0, time.monotonic()
        self._wake.set()

    def status(self) -> dict:
        live = [s for s in list(self._sessions.values()) if s.state == "open"]
        return {**self._status, "sessions": [{"device": s.device["id"], "person": s.device["label"], "name": s.device["name"]} for s in live]}

    def drop_devices(self, ids):
        """These devices were removed: their sessions end now."""
        ids = set(ids)
        for s in list(self._sessions.values()):
            if s.device is not None and s.device["id"] in ids:
                s.close()

    def drop_all(self):
        for s in list(self._sessions.values()):
            s.close()

    def notify(self, kind: str, info: dict):
        if self._notify is not None:
            try:
                self._notify(kind, info)
            except Exception:
                pass

    def say_key(self):
        """Tell the relay this PC's public key, for the owner's other browsers: a browser signed in as the owner is handed it
        as a hint and can start a handshake with it (a wrong one gives a wrong number, or no handshake at all). An older
        relay does nothing with the note."""
        who = remote.identity()
        if who is not None and remote.linked():
            self._note({"t": "key", "k": remote.b64u(who["public"])})

    # ---- for sessions
    def queue(self, session: Session, sealed: bytes, wait: float):
        g = session.guest
        with self._cv:
            self._queue.append(("data", session.n, sealed, g))
            self._queued += len(sealed)
            self._waiting += len(sealed)
            if g is not None:
                self._waiting_g[g] = self._waiting_g.get(g, 0) + len(sealed)
            due = time.monotonic() + (0 if self._queued >= relaywire.MAX_BATCH // 2 else wait)
            if self._due is None or due < self._due:
                self._due = due
            self._cv.notify_all()

    def _full(self, g: str | None) -> bool:
        """(under _cv) Enough is waiting already, for whose answer this is. A guest's: their own share, all guests'
        share, or the whole. The owner's: the owner's own bytes only, so what guests have waiting never holds an
        answer of the owner's back (it is queued behind at most GUESTS_QUEUE of theirs)."""
        guests = sum(self._waiting_g.values())
        if g is None:
            return self._waiting - guests > OUT_QUEUE
        return self._waiting_g.get(g, 0) > GUEST_QUEUE or guests > GUESTS_QUEUE or self._waiting > OUT_QUEUE

    def full(self, g: str | None = None) -> bool:
        """More than the cap is waiting for the connection already (g: for a guest, their share of it)."""
        with self._cv:
            return self._full(g)

    def spent(self, g: str | None, more: int = 0) -> bool:
        """Whether a guest's share of the relay's day is used up (more: or would be, by this much): theirs, or all
        guests' together. The relay takes from this PC's day for everything a let-in page causes, so a guest inside
        their own allowance could otherwise spend the owner's and lock them out until the day turns. Counted
        here (_charge), in memory, by the relay's day (UTC)."""
        if g is None:
            return False
        today = time.strftime("%Y-%m-%d", time.gmtime())
        with self._day_lock:
            day, by = self._day
            return day == today and (by.get(g, 0) + more >= GUEST_DAY or sum(by.values()) + more >= GUESTS_DAY)

    def left(self, g: str) -> int:
        """What is left of a guest's share of the relay's day, theirs or all guests', the smaller; never below
        nothing. A slice of it goes with the vouch for a page of theirs ({"t":"auth","s":N,"left":M}): how many
        messages the relay may pass on from the page before it ends it as if this PC had dropped it, so the share
        is kept where the messages are taken as well as here; _more raises it as the page uses it. The owner's
        vouch carries no such field: no limit."""
        today = time.strftime("%Y-%m-%d", time.gmtime())
        with self._day_lock:
            day, by = self._day
            mine, everyone = (by.get(g, 0), sum(by.values())) if day == today else (0, 0)
        return max(0, min(GUEST_DAY - mine, GUESTS_DAY - everyone))

    def _charge(self, g: str | None, n: int = 1):
        """Count what the relay takes from this PC's day because of a guest: one for each relay message sent for
        their page (_sender), one for each that arrives from it (_relay_data: a page can send without end frames
        that ask for nothing), LET_IN each time a page of theirs is let in (vouch: a third page ends the oldest, so
        they can come in again and again) and one for the note that drops it (forget). At the share their open
        pages end then, not at their next request: a page that only sends never asks."""
        if g is None:
            return
        today = time.strftime("%Y-%m-%d", time.gmtime())
        with self._day_lock:
            if self._day[0] != today:
                self._day = (today, {})
            by = self._day[1]
            by[g] = by.get(g, 0) + n
            over = by[g] >= GUEST_DAY or sum(by.values()) >= GUESTS_DAY
        if over:
            for s in list(self._sessions.values()):
                if s.state == "open" and self.spent(s.guest):
                    s.close(error=day_spent())

    def room(self, stream: Stream):
        """An answer's body waits here while enough is already waiting for the connection. A browser can grant credit
        faster than the connection carries bytes, and a file is read faster still: without this, what is queued would
        grow as fast as the disk reads. A connection that takes nothing for too long ends the stream."""
        g = stream.session.guest
        if self.spent(g):   # (a guest's share of the day ran out while their answer was on its way: it stops here,
            stream.cancelled = True   # not only at their next request: sixteen long answers would run far past it)
            stream.session.close(error=day_spent())
            raise Gone("a guest's share of the day is used up")
        with self._cv:
            deadline = time.monotonic() + CREDIT_STALL_S
            while self._full(g) and not stream.cancelled and stream.session.state != "closed":
                if time.monotonic() >= deadline:
                    stream.cancelled = True
                    break
                self._cv.wait(min(1.0, max(0.01, deadline - time.monotonic())))
        if stream.cancelled:
            raise Gone("the connection stopped taking bytes")

    def _note(self, note: dict):
        with self._cv:
            self._queue.append(("note", json.dumps(note, separators=(",", ":"))))
            self._due = time.monotonic()
            self._cv.notify_all()

    # ---- pushed status
    def watching(self):
        """A session watches, or something one watches may have changed: the watcher looks now. Its thread lives only
        while some session watches."""
        with self._wcv:
            self._wkick += 1
            if self._watcher is None or not self._watcher.is_alive():
                self._watcher = threading.Thread(target=self._watch_loop, daemon=True, name="remote-watch")
                self._watcher.start()
            self._wcv.notify_all()

    def _watch_loop(self):
        while True:
            with self._wcv:
                kick = self._wkick
            nxt = None
            for s in list(self._sessions.values()):
                w = s.watch
                if self._stop.is_set() or s.state != "open" or w is None or not w["on"]:
                    continue
                due = w["at"] + (STATE_SOON if w["soon"] else STATE_IDLE if w["hidden"] else STATE_EVERY)
                if time.monotonic() >= due:
                    try:
                        self._tell(s, w)
                    except Gone:
                        pass
                    except Exception:   # (a fault of ours: this session's watching ends and it is told; the others' goes on)
                        w["on"], w["sent"], w["asked"] = False, {}, {}
                        try:
                            s.send(STATE, 0, b'{"off":true}')
                        except Gone:
                            pass
                    due = time.monotonic() + (STATE_IDLE if w["hidden"] else STATE_EVERY)
                if w["on"] and s.state == "open":
                    nxt = due if nxt is None else min(nxt, due)
            with self._wcv:
                if self._wkick != kick:
                    continue
                if nxt is None or self._stop.is_set():
                    self._watcher = None
                    return
                self._wcv.wait(max(0.05, nxt - time.monotonic()))

    def _tell(self, s: Session, w: dict):
        """Tell one watching session what changed since it was last told. Each part is what its own GET would answer
        this device now, asked through serve() as a request is, so nothing is said that a request wouldn't be; an answer
        that isn't a plain 200 ends the watching, and the page asks for itself again."""
        w["soon"], w["at"] = False, time.monotonic()
        if self.spent(s.guest):   # (a page that only watches is sent to as well)
            return s.close(error=day_spent())
        new, parts, ask = {}, [], []
        for name, path in STATE_PARTS:
            who = remote.still_valid(s.device["id"], s.key)
            if who is None:
                return s.close()
            kept = Kept(s)
            self.serve(Request(who, "GET", path, {}, 0, kept))
            if s.watch is not w or not w["on"] or s.state != "open":   # (it stopped watching, or left, meanwhile)
                return
            if kept.status != 200 or not kept.headers.get("Content-Type", "").startswith("application/json"):
                w["on"], w["sent"], w["asked"] = False, {}, {}
                return s.send(STATE, 0, b'{"off":true}')
            if kept.digest() == w["sent"].get(name):
                continue
            body = None if kept.over else _compact(bytes(kept.body))
            if body is None:   # too long for a frame: the page is told to fetch it, and no more often than STATE_ASK
                if name in w["asked"] and w["at"] - w["asked"][name] < STATE_ASK:
                    continue   # (not marked as sent: it is named when its turn comes, as it is then)
                w["asked"][name] = w["at"]
                ask.append(name)
            else:
                parts.append(b'"' + name.encode() + b'":' + body)
            new[name] = kept.digest()
        if ask:
            parts.append(b'"ask":' + json.dumps(ask).encode())
        if not parts and w["at"] - w["said"] < STATE_IDLE - STATE_EVERY:   # (so the silence never outlasts what HELLO said)
            return
        whole = b"{" + b",".join(parts) + b"}"
        for payload in ([whole] if len(whole) <= MAX_CHUNK else [b"{" + p + b"}" for p in parts]):
            s.send(STATE, 0, payload)
        w["sent"].update(new)
        w["said"] = w["at"]

    def vouch(self, session: Session) -> str:
        """Let a session in at the relay -> "" , or the sentence that says why not. The relay holds SESSIONS places.
        A guest has GUEST_SESSIONS of them (their oldest page ends for a newer one) and guests together
        GUESTS_SESSIONS; the owner is always let in while a guest holds a place (the guest's page open longest
        ends, told only that the PC is full: not that the owner has just come in). A guest whose share of the
        relay's day is used up, or would be by coming in, is not let in."""
        opened = sorted((s for s in list(self._sessions.values()) if s.state == "open" and s is not session), key=lambda s: s.n)
        guests = [s for s in opened if s.guest is not None]
        g = session.guest
        if g is None:
            if len(opened) >= SESSIONS:
                if not guests:
                    return FULL
                guests[0].close(error=FULL)
        else:
            if self.spent(g, LET_IN):
                return day_spent()
            mine = [s for s in guests if s.guest == g]
            for old in mine[:max(0, len(mine) - GUEST_SESSIONS + 1)]:
                old.close(error=ELSEWHERE)
                opened.remove(old)
                guests.remove(old)
            if len(guests) >= GUESTS_SESSIONS or len(opened) >= SESSIONS:
                return FULL
        session.vouched = True
        if g is not None:   # (a first slice, never the whole of what is left: every page of theirs would be given it)
            session.allowed = min(SLICE, max(0, self.left(g) - LET_IN))
        self._note({"t": "auth", "s": session.n} if g is None else {"t": "auth", "s": session.n, "left": session.allowed})
        self._charge(g, LET_IN)
        return ""

    def _more(self, s: Session):
        """A guest's page has used most of what the relay was told it may pass on: tell it a new total
        ({"t":"left","s":N,"left":M}, M counted from when the page was let in), a slice beyond what has arrived and
        never beyond what is left of the guest's share. So what the relay can pass on before this PC has counted it
        is a slice a page, however many pages a guest opens and ends."""
        if s.allowed is None or s.state != "open" or s.allowed - s.arrived > SLICE // 2:
            return
        total = s.arrived + min(SLICE, max(0, self.left(s.guest) - 1))   # (less the note's own cost)
        if total > s.allowed:
            s.allowed = total
            self._note({"t": "left", "s": s.n, "left": total})
            self._charge(s.guest)

    def forget(self, session: Session, tell: bool):
        if self._sessions.get(session.n) is session:
            del self._sessions[session.n]
        if tell:
            self._note({"t": "drop", "s": session.n})
            if session.vouched:   # (a page never let in is paid for by the visitor's own share at the relay, not this PC's)
                g = session.guest
                if g is not None:
                    with self._day_lock:
                        self._ended.pop(session.n, None)
                        self._ended[session.n] = g
                        while len(self._ended) > ENDED_KEPT:
                            self._ended.pop(next(iter(self._ended)))
                self._charge(g)

    # ---- the connection
    def _set(self, state: str, text: str = "", until: float | None = None):
        if self._status["state"] != state or self._status["text"] != text:
            self._status = {"state": state, "text": text, "until": until, "since": time.time()}
        elif self._status["until"] != until:
            self._status = {**self._status, "until": until}

    def _wanted(self):
        """(identity, profile) when this PC should be connected: Remote on, and linked or being linked."""
        if not remote.enabled() or not (remote.linked() or remote.linking()):
            return None
        ident = remote.identity()
        return (ident, remote.profile()) if ident else None

    def _run(self):
        backoff = 1.0
        while not self._stop.is_set():
            self._wake.clear()
            wait = 5.0
            try:
                want = self._wanted()
                if want is None:
                    self._set("off" if not remote.enabled() else "unlinked")
                else:
                    started = time.monotonic()
                    try:
                        self._connect(*want)
                    finally:
                        if time.monotonic() - started > 60:
                            backoff = 1.0
                    wait, backoff = backoff, min(backoff * 2, 60.0)
                    self._set("connecting", "The connection dropped. Trying again.")
            except _Later as e:
                wait = e.seconds
                self._set(e.state, e.text, time.time() + e.seconds)
            except ImportError:   # (an install from before Remote: its packages need an update)
                wait = 600.0
                self._set("needs_update", "Remote needs an update of the app's packages. Run the updater.")
            except (wsclient.WsError, OSError, ValueError) as e:
                wait, backoff = backoff, min(backoff * 2, 60.0)
                self._set("connecting", f"The relay can't be reached ({type(e).__name__}). Trying again.")
            except Exception as e:   # (never let the thread die: Remote would stay dark until a restart)
                wait = 60.0
                self._set("connecting", f"Something went wrong ({type(e).__name__}). Trying again.")
            if not self._stop.is_set():
                self._wake.wait(wait)
        self._set("off")

    def _ask_sites(self, prof: dict):
        """The relay's signed site list, asked for as this PC connects: at most every SITES_EVERY seconds per relay,
        an hour after a try that got nothing. Whatever goes wrong, the list this PC has stays (core/remote.keep_sites)."""
        relay, due = self._sites
        if relay == prof["relay"] and time.monotonic() < due:
            return
        self._sites = (prof["relay"], time.monotonic() + 3600.0)
        try:
            req = urllib.request.Request(prof["relay"] + "/sites", headers={"Accept": "application/jose", "User-Agent": AGENT})
            with tls.urlopen_direct(req, timeout=10) as r:
                raw = r.read(remote.MAX_JWS + 1)
            remote.keep_sites(raw.decode("ascii").strip(), prof["relay"])
            self._sites = (prof["relay"], time.monotonic() + SITES_EVERY)
        except urllib.error.HTTPError as e:
            if e.code not in (404, 429, 503):   # (no list: the pinned site is the only one; busy or resting: the ticket says so)
                self.notify("sites", {"why": f"the relay answered {e.code}"})
        except remote.RemoteError as e:
            self.notify("sites", {"why": str(e)})
        except (OSError, ValueError):   # (unreachable: the ticket says so next)
            pass

    def _ticket(self, ident: dict, prof: dict) -> str:
        """A one-minute ticket from the relay, for this PC's pass (no secret shown) or its secret."""
        held = remote.relay_pass()
        for attempt in ("pass", "secret") if held else ("secret",):
            body = {"pcid": ident["pcid"], **({"pass": held} if attempt == "pass" else {"secret": ident["secret"]})}
            req = urllib.request.Request(prof["relay"] + "/ticket", data=json.dumps(body).encode("ascii"),
                                         headers={"Content-Type": "application/json", "User-Agent": AGENT}, method="POST")
            try:
                with tls.urlopen_direct(req, timeout=20) as r:   # (never redirected: the body holds this PC's secret or pass)
                    got = json.loads(r.read(8192))
            except urllib.error.HTTPError as e:
                try:
                    why = json.loads(e.read(2048))
                except (ValueError, OSError):
                    why = {}
                why = why if isinstance(why, dict) else {}
                if e.code == 403 and not isinstance(why.get("error"), str):
                    # not the relay's own no (it answers in JSON, with its word for it): something between this PC and
                    # the relay turned the request away. The pass stays, and nobody is told this PC is unknown
                    raise OSError("the request was turned away before the relay") from None
                if e.code == 403 and attempt == "pass":   # the pass is out of date, or this PC was unlinked: ask with the secret
                    remote.set_relay_pass(None)
                    continue
                if e.code == 403:
                    raise self._unknown() from None
                if e.code == 503:
                    until = why.get("until")
                    secs = (until / 1000 - time.time()) if isinstance(until, (int, float)) else 600.0
                    secs = min(max(secs, 60.0), 86400.0)   # (nothing is asked until then)
                    at = time.strftime("%H:%M", time.localtime(time.time() + secs))
                    if why.get("error") == "slow":   # too many tries from this address
                        raise _Later(secs, "resting", f"The relay has had too many tries from this network. Trying again after {at}.") from None
                    raise _Later(secs, "resting", f"The relay is resting until {at}; trying again then.") from None
                if e.code == 429:
                    raise _Later(30.0, "connecting", "The relay asked this PC to slow down.") from None
                raise OSError(f"the relay answered {e.code}") from None
            if not isinstance(got, dict) or not isinstance(got.get("ticket"), str) or len(got["ticket"]) > 2048:
                raise OSError("the relay's answer couldn't be read")
            if isinstance(got.get("pass"), str):
                remote.set_relay_pass(got["pass"])
            return got["ticket"]
        raise OSError("no ticket")

    def _connect(self, ident: dict, prof: dict):
        from . import noise   # (ImportError here: cryptography isn't installed)
        if not _reachable(prof):
            raise _Later(600.0, "off", "A test copy connects only to a relay on this machine (or its staging switch's).")
        if self._polls == 0 and remote.linking() and not remote.linked():   # a first Link: nobody can have opened it yet
            self._polls = 1
            raise _Later(POLL_LINKING[0], "linking", "Waiting for the link to be opened.")
        if self._status["state"] not in ("linking", "resting", "unregistered"):   # (asking again says what it said, until answered)
            self._set("connecting")
        self._ask_sites(prof)
        ticket = self._ticket(ident, prof)
        url = ("wss:" if prof["relay"].startswith("https://") else "ws:") + prof["relay"].split(":", 1)[1] + "/pc/" + ident["pcid"]
        ws = wsclient.connect(url, protocols=["undercover.v1", "ticket." + ticket], headers={"User-Agent": AGENT}, context=tls.context())
        self._ws = ws
        sender = threading.Thread(target=self._sender, args=(ws,), daemon=True, name="remote-out")
        try:
            try:
                first = ws.recv(timeout=20)
            except wsclient.WsClosed as e:   # refused with a reason (a share used up, unknown, replaced)
                return self._closed(e.code)
            try:
                ready = isinstance(first, str) and len(first) <= 256 and json.loads(first).get("t") == "ready"
            except (ValueError, AttributeError):
                ready = False
            if not ready:
                raise wsclient.WsError("the relay didn't say ready")
            self._set("connected")
            self._polls = 1   # (connected once: a drop while the link is being opened is asked after at once)
            sender.start()
            self.say_key()
            key, prologue = noise.private_key(ident["key"]), noise.prologue(ident["pcid"])
            pinged = swept = time.monotonic()
            while not self._stop.is_set():
                try:
                    msg = ws.recv(timeout=1.0)
                except TimeoutError:
                    msg = None
                except wsclient.WsClosed as e:
                    return self._closed(e.code)
                now = time.monotonic()
                if isinstance(msg, str):
                    self._relay_note(msg, key, prologue)
                elif msg is not None:
                    self._relay_data(msg)
                if now - swept >= 1.0:
                    swept = now
                    for s in list(self._sessions.values()):
                        if s.state in ("handshake", "enrol", "proving") and now - s.t0 > HANDSHAKE_S:
                            s.close()
                    want = self._wanted()
                    if want is None or want[0]["pcid"] != ident["pcid"]:   # switched off, or unlinked, at the PC
                        raise _Later(0.2, "off")
                    if now - ws.heard > QUIET_S:
                        raise wsclient.WsError("nothing heard from the relay")
                    if now - pinged >= PING_S:
                        pinged = now
                        ws.ping()
        finally:
            self._ws = None
            for s in list(self._sessions.values()):
                s.close(tell=False)
            self._sessions.clear()
            with self._cv:
                self._queue.clear()
                self._queued, self._due, self._waiting = 0, None, 0
                self._waiting_g.clear()
                self._cv.notify_all()
            with self._day_lock:   # (the numbers were this connection's: the next one starts them again)
                self._ended.clear()
            ws.close()

    def _closed(self, code: int):
        """The relay closed the connection, and said why."""
        if code in (4290, 4291):
            tomorrow = 86400 - time.time() % 86400
            wait = min(tomorrow + 5, 86400.0)
            at = time.strftime("%H:%M", time.localtime(time.time() + wait))
            text = (f"The relay is resting until {at}; trying again then." if code == 4290
                    else f"This account's PCs have used today's share of the relay. Trying again at {at}.")
            raise _Later(wait, "resting", text)
        if code == 4004:
            remote.set_relay_pass(None)
            raise self._unknown()
        if code == 4000:
            raise _Later(60.0, "connecting", "Another copy of UnderCover connected as this PC.")

    def _unknown(self) -> _Later:
        """The relay doesn't know this PC. With a Link code out that's expected: the owner hasn't opened the link yet."""
        if remote.linking():
            self._polls += 1
            _, fast, until, slow = POLL_LINKING
            return _Later(fast if time.monotonic() - self._poll_t0 < until else slow, "linking", "Waiting for the link to be opened.")
        return _Later(600.0, "unregistered", "The relay doesn't know this PC any more. Link it again at the PC.")

    def _relay_note(self, text: str, key, prologue: bytes):
        from . import noise
        try:
            note = json.loads(text) if len(text) <= 256 else None
        except ValueError:
            note = None
        if not isinstance(note, dict) or type(note.get("s")) is not int or not 0 < note["s"] < 2**32:
            return
        n, old = note["s"], self._sessions.get(note["s"])
        if note.get("t") in ("close", "open"):   # (the relay has done with that number, or gives it out anew)
            with self._day_lock:
                self._ended.pop(n, None)
        if note.get("t") == "close":
            if old is not None:
                old.close(tell=False)
        elif note.get("t") == "open":
            if old is not None:
                old.close(tell=False)
            own, known = note.get("own") is True, note.get("known") is True
            lane = "own" if own and not known else "known" if known and not own else None   # (anything else: a stranger)
            waiting = sum(1 for s in list(self._sessions.values()) if s.state != "open" and s.lane == lane)
            if waiting >= (WAITING if lane is None else LANE_WAITING) or len(self._sessions) >= SESSIONS + WAITING + 2 * LANE_WAITING:
                return self._note({"t": "drop", "s": n})
            s = Session(self, n, noise.Handshake(False, key, prologue))
            s.lane = lane
            self._sessions[n] = s

    def _relay_data(self, message: bytes):
        try:
            n, batch = relaywire.split_session(message)
        except relaywire.WireError:   # (the relay's own framing: only the relay could send this, so the connection ends)
            raise wsclient.WsError("a relay message that couldn't be read") from None
        try:
            msgs = relaywire.unpack(batch)
        except relaywire.WireError:   # (a page's own bytes, passed through as it sent them: that page's session ends, nothing else)
            msgs = None
        s = self._sessions.get(n)
        if s is not None and s.vouched:   # (one relay message from a let-in page, whatever is in it: the relay took one for it)
            s.arrived += 1
            self._charge(s.guest)
            self._more(s)
        elif s is None:   # a guest's page ended here a moment ago: the relay took one for this too. Counted, and nothing is fed
            with self._day_lock:
                g = self._ended.get(n)
            return self._charge(g)
        if msgs is None:
            s = self._sessions.get(n)
            if s is not None:
                s.close()   # (and the relay is told to drop it)
            return
        for m in msgs:
            s = self._sessions.get(n)
            if s is None:
                return
            s.feed(m)

    def _sender(self, ws):
        """Everything queued goes out in order: a session's frames in batches, the relay's notes between them."""
        while self._ws is ws and not ws.closed:
            with self._cv:
                while self._ws is ws and (not self._queue or (self._due is not None and time.monotonic() < self._due)):
                    self._cv.wait(1.0 if not self._queue else max(0.001, self._due - time.monotonic()))
                if self._ws is not ws:
                    return
                items, self._queue = list(self._queue), deque()
                self._queued, self._due = 0, None
            taken, taken_g = sum(len(i[2]) for i in items if i[0] == "data"), {}
            for i in items:
                if i[0] == "data" and i[3] is not None:
                    taken_g[i[3]] = taken_g.get(i[3], 0) + len(i[2])
            try:
                run_n, run, run_g = None, [], None
                for item in items + [("end",)]:
                    if item[0] == "data" and (run_n is None or item[1] == run_n):
                        run_n, run_g = item[1], item[3]
                        run.append(item[2])
                        continue
                    for batch in (relaywire.batches(run) if run else []):
                        ws.send(relaywire.with_session(run_n, batch))
                        self._charge(run_g)   # (one message at the relay, taken from this PC's day)
                    run_n, run, run_g = (item[1], [item[2]], item[3]) if item[0] == "data" else (None, [], None)
                    if item[0] == "note":
                        ws.send(item[1])
            except (wsclient.WsError, relaywire.WireError):
                return   # (the reader sees the same failure and reconnects)
            finally:
                with self._cv:
                    if self._ws is ws:   # (what a connection that ended still held was written off with it)
                        self._waiting = max(0, self._waiting - taken)
                        for g, n in taken_g.items():
                            left = self._waiting_g.get(g, 0) - n
                            if left > 0:
                                self._waiting_g[g] = left
                            else:
                                self._waiting_g.pop(g, None)
                    self._cv.notify_all()
