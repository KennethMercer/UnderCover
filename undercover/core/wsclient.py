"""A small WebSocket client (RFC 6455) on the standard library, for UnderCover Remote's one outbound connection to the
relay. Client side only, binary and text messages, no extensions.

What it refuses, on purpose:
  - anything but wss:// (ws:// only to a loopback address, for the tests' stand-in relay);
  - a certificate or host name the system's trust store doesn't accept (ssl.create_default_context());
  - a handshake answer over MAX_HANDSHAKE bytes, or one that isn't a correct 101 for the key we sent;
  - a message over the caller's max_message (the declared length is checked before a byte of it is kept);
  - masked frames from the server, reserved bits, unknown opcodes, broken fragmenting, oversized control frames.
Every refusal is a WsError, and the connection is closed.

Threads: any thread may send(); one thread at a time calls recv(). After the handshake the socket never blocks: a
send writes what the socket takes at once and leaves the rest in an outbox, which the thread in recv() (or flush())
pushes out as the socket allows. So a reader is never kept from reading by a send that can't finish yet, a recv()
timeout changes nothing for senders, and only one thread at a time touches the socket (and its TLS state).
"""
from __future__ import annotations

import base64
import collections
import hashlib
import ipaddress
import os
import select
import socket
import ssl
import struct
import threading
import time
from urllib.parse import urlsplit

from . import tls

MAX_HANDSHAKE = 8192
MAX_MESSAGE = (1 << 20) + 64   # a relay message (1 MiB) and its few bytes of framing
IO_TIMEOUT = 60.0     # queued bytes that make no progress for this long end the connection
MAX_QUEUED = 4 << 20  # bytes waiting to go out before send() makes its caller wait
CONTROL_ROOM = 1024   # past that, this much more for our own pings and close; one that doesn't fit isn't sent
MAX_FRAGMENTS = 4096  # frames in one message
_PIECE = 16384        # one write to the socket (a TLS record's worth)
_TICK = 0.05          # how often a waiting recv() looks at the outbox
_WOULD_BLOCK = (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError)
_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

CONT, TEXT, BINARY, CLOSE, PING, PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class WsError(Exception):
    """The other end broke the protocol, the connection failed, or it's closed."""


class WsClosed(WsError):
    """The other end closed the connection (code, reason)."""

    def __init__(self, code: int = 1005, reason: str = ""):
        super().__init__(f"closed ({code}) {reason}".strip())
        self.code, self.reason = code, reason


class Parser:
    """Bytes in, whole messages out: feed(data) -> [(opcode, payload)]. Data messages come out assembled (TEXT or
    BINARY); control frames (CLOSE, PING, PONG) come out one by one, as they arrive. from_client=True parses what a
    client sends (masked), for the tests' stand-in server."""

    def __init__(self, max_message: int = MAX_MESSAGE, from_client: bool = False):
        self.max, self.from_client = max_message, from_client
        self._buf = bytearray()
        self._data = bytearray()   # the message being assembled
        self._kind: int | None = None
        self._frames = 0

    def buffered(self) -> int:
        return len(self._buf) + len(self._data)

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self._buf += data
        out = []
        while True:
            frame = self._frame()
            if frame is None:
                return out
            fin, op, payload = frame
            if op >= 0x8:
                out.append((op, payload))
                continue
            if op == CONT:
                if self._kind is None:
                    raise WsError("a continuation with nothing to continue")
            else:
                if self._kind is not None:
                    raise WsError("a new message inside an unfinished one")
                self._kind = op
            self._frames += 1
            if self._frames > MAX_FRAGMENTS:   # (frames that carry nothing, without end)
                raise WsError("a message in too many fragments")
            if len(self._data) + len(payload) > self.max:
                raise WsError("message too large")
            self._data += payload
            if fin:
                out.append((self._kind, bytes(self._data)))
                self._data, self._kind, self._frames = bytearray(), None, 0

    def _frame(self) -> tuple[bool, int, bytes] | None:
        b = self._buf
        if len(b) < 2:
            return None
        fin, op = bool(b[0] & 0x80), b[0] & 0x0F
        if b[0] & 0x70:
            raise WsError("reserved bits set (no extension was agreed)")
        if op not in (CONT, TEXT, BINARY, CLOSE, PING, PONG):
            raise WsError("unknown opcode")
        masked, n = bool(b[1] & 0x80), b[1] & 0x7F
        if masked != self.from_client:
            raise WsError("a masked frame from the server" if masked else "an unmasked frame from a client")
        head = 2
        if n == 126:
            if len(b) < 4:
                return None
            n = struct.unpack_from(">H", b, 2)[0]
            head = 4
        elif n == 127:
            if len(b) < 10:
                return None
            n = struct.unpack_from(">Q", b, 2)[0]
            head = 10
            if n >> 63:
                raise WsError("a length with the top bit set")
        if op >= 0x8:
            if n > 125 or not fin:
                raise WsError("a control frame that is too long or fragmented")
        elif len(self._data) + n > self.max:   # refused on the declared length, before any of it is buffered
            raise WsError("message too large")
        if masked:
            head += 4
        if len(b) < head + n:
            return None
        payload = bytes(b[head:head + n])
        if masked:
            key = bytes(b[head - 4:head])
            payload = bytes(c ^ key[i & 3] for i, c in enumerate(payload))
        del b[:head + n]
        return fin, op, payload


def frame(op: int, payload: bytes = b"", mask: bool = True) -> bytes:
    """One whole frame (FIN set). Clients mask; mask=False is the tests' stand-in server."""
    n = len(payload)
    head = bytes([0x80 | op])
    m = 0x80 if mask else 0
    if n < 126:
        head += bytes([m | n])
    elif n < 1 << 16:
        head += bytes([m | 126]) + struct.pack(">H", n)
    else:
        head += bytes([m | 127]) + struct.pack(">Q", n)
    if not mask:
        return head + payload
    key = os.urandom(4)
    # XOR in one step: the payload against the key repeated to its length
    stream = (key * (n // 4 + 1))[:n]
    masked = (int.from_bytes(payload, "big") ^ int.from_bytes(stream, "big")).to_bytes(n, "big") if n else b""
    return head + key + masked


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.encode("ascii") + _GUID).digest()).decode("ascii")


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise WsError("the handshake took too long")
    return left


def _read_handshake(sock, deadline: float | None = None) -> tuple[bytes, bytes]:
    """The answer's head (up to the blank line) and whatever followed it; refused over MAX_HANDSHAKE, and when the
    deadline passes however the bytes are spaced."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        if len(buf) > MAX_HANDSHAKE:
            raise WsError("the handshake answer is too long")
        if deadline is not None:
            sock.settimeout(_left(deadline))
        chunk = sock.recv(2048)
        if not chunk:
            raise WsError("the connection closed during the handshake")
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    if len(head) > MAX_HANDSHAKE:
        raise WsError("the handshake answer is too long")
    return head, rest


def check_handshake(head: bytes, key: str, protocols: list[str]) -> str | None:
    """The 101 answer to our upgrade: status, the three headers, the accept value for our key, and a subprotocol only
    if it is one we offered (and one is required when we offered any). Returns the subprotocol."""
    try:
        lines = head.decode("iso-8859-1").split("\r\n")
        status = lines[0].split(" ", 2)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            k, sep, v = line.partition(":")
            if not sep:
                raise ValueError(line)
            headers[k.strip().lower()] = v.strip()
    except (ValueError, IndexError) as e:
        raise WsError("a malformed handshake answer") from e
    if len(status) < 2 or not status[0].startswith("HTTP/1.1") or status[1] != "101":
        raise WsError(f"the server didn't upgrade ({' '.join(status[:2])[:40]})")
    if headers.get("upgrade", "").lower() != "websocket" or "upgrade" not in [t.strip() for t in headers.get("connection", "").lower().split(",")]:
        raise WsError("not a WebSocket upgrade")
    if headers.get("sec-websocket-accept") != accept_key(key):
        raise WsError("the accept value doesn't match our key")
    if headers.get("sec-websocket-extensions"):
        raise WsError("an extension we didn't ask for")
    proto = headers.get("sec-websocket-protocol")
    if proto is not None and proto not in protocols:
        raise WsError("a subprotocol we didn't offer")
    if protocols and proto is None:
        raise WsError("the server chose no subprotocol")
    return proto


class WebSocket:
    def __init__(self, sock, max_message: int, leftover: bytes = b"", protocol: str | None = None):
        self._sock, self.protocol = sock, protocol
        self._parser = Parser(max_message)
        self._ready: list[tuple[int, bytes]] = []
        self._io = threading.Lock()   # the socket and the outbox; never held across a wait
        self._out: collections.deque[bytes] = collections.deque()   # pieces still to write, in order
        self._queued = 0
        self._moved = time.monotonic()   # when bytes last went out, or the outbox was last empty
        self._pong: bytes | None = None  # the one pong owed: the answer to the latest ping, sent between whole frames
        self.heard = time.monotonic()    # when anything last arrived (a pong counts): a caller's dead-connection check
        self.closed = False
        sock.settimeout(0)
        if leftover:
            self._ready = self._take(leftover)

    def _take(self, data: bytes) -> list[tuple[int, bytes]]:
        try:
            return self._parser.feed(data)
        except WsError:
            self._drop()
            raise

    def _drop(self):
        self.closed = True
        try:
            self._sock.close()
        except OSError:
            pass

    def _flush(self):
        """Write what the socket takes now (the lock is held). A piece that wasn't taken is offered again unchanged.
        The pong owed goes out when the outbox is empty, so it never lands inside another frame."""
        while self._out or self._pong is not None:
            if not self._out:
                self._out.append(self._pong)
                self._queued += len(self._pong)
                self._pong = None
            piece = self._out[0]
            try:
                n = self._sock.send(piece)
            except _WOULD_BLOCK:
                break
            self._moved = time.monotonic()
            self._queued -= n
            if n >= len(piece):
                self._out.popleft()
            else:
                self._out[0] = piece[n:]
        if not self._out:
            self._moved = time.monotonic()
        elif time.monotonic() - self._moved > IO_TIMEOUT:
            raise OSError("the other end stopped taking data")

    def _send(self, op: int, payload: bytes):
        data = frame(op, payload)
        deadline = time.monotonic() + IO_TIMEOUT
        while True:
            if self.closed:
                raise WsError("the connection is closed")
            try:
                with self._io:
                    if self._queued <= MAX_QUEUED + (CONTROL_ROOM if op >= 0x8 else 0):
                        self._out.extend(data[i:i + _PIECE] for i in range(0, len(data), _PIECE))
                        self._queued += len(data)
                        self._flush()
                        return
                    self._flush()
                    if op >= 0x8:   # (a control frame never waits: with the outbox this full it isn't sent, and the
                        return      # stall guard above ends the connection if nothing moves)
            except (OSError, ValueError) as e:   # (ValueError: the socket was closed under us)
                self._drop()
                raise WsError(f"send failed: {e}") from e
            if time.monotonic() > deadline:
                self._drop()
                raise WsError("send failed: the other end stopped taking data")
            time.sleep(0.005)   # the outbox is full: the caller waits while it drains

    def send(self, data: bytes | str):
        """One message: bytes go as binary, str as text. Returns once it is written or queued in order; what's queued
        goes out from recv() or flush()."""
        if isinstance(data, str):
            self._send(TEXT, data.encode("utf-8"))
        else:
            self._send(BINARY, bytes(data))

    def ping(self, payload: bytes = b""):
        self._send(PING, payload[:125])

    def flush(self, timeout: float = IO_TIMEOUT) -> bool:
        """Push out everything queued. True when nothing is left; False when `timeout` passed first."""
        deadline = time.monotonic() + timeout
        while True:
            if self.closed:
                raise WsError("the connection is closed")
            try:
                with self._io:
                    self._flush()
                    if not self._out:
                        return True
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                select.select([], [self._sock], [], min(left, _TICK))
            except (OSError, ValueError) as e:
                self._drop()
                raise WsError(f"send failed: {e}") from e

    def recv(self, timeout: float | None = None) -> bytes | str:
        """The next data message (bytes for binary, str for text). Pings are answered and pongs skipped. Raises
        WsClosed when the other end closes, TimeoutError when no whole message came within `timeout` seconds (what
        did arrive is kept for the next call), WsError otherwise."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            while self._ready:
                op, payload = self._ready.pop(0)
                if op == BINARY:
                    return payload
                if op == TEXT:
                    try:
                        return payload.decode("utf-8")
                    except UnicodeDecodeError as e:
                        self._drop()
                        raise WsError("text that isn't UTF-8") from e
                if op == PING:   # only the latest ping is owed an answer: a flood of them queues one frame
                    try:
                        with self._io:
                            self._pong = frame(PONG, payload)
                            self._flush()
                    except (OSError, ValueError) as e:
                        self._drop()
                        raise WsError(f"send failed: {e}") from e
                elif op == CLOSE:
                    code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1005
                    reason = payload[2:].decode("utf-8", "replace")
                    try:
                        self._send(CLOSE, payload[:2])
                        self.flush(1.0)
                    except WsError:
                        pass
                    self._drop()
                    raise WsClosed(code, reason)
            if self.closed:
                raise WsError("the connection is closed")
            data = self._read(deadline)
            if data is None:
                raise TimeoutError("nothing arrived in time")
            if not data:
                self._drop()
                raise WsError("the connection closed without a close frame")
            self._ready = self._take(data)

    def _read(self, deadline: float | None) -> bytes | None:
        """Bytes from the socket (b"" at its end), or None when the deadline passes first. Each turn pushes the outbox
        along, tries a read, then waits outside the lock for the socket (or a moment, for what other threads queue)."""
        while True:
            try:
                with self._io:
                    self._flush()
                    waiting = bool(self._out)
                    try:
                        data = self._sock.recv(65536)
                        if data:
                            self.heard = time.monotonic()
                        return data
                    except _WOULD_BLOCK:
                        pass
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    return None
                select.select([self._sock], [self._sock] if waiting else [], [], _TICK if left is None else min(left, _TICK))
            except (OSError, ValueError) as e:
                self._drop()
                raise WsError(f"receive failed: {e}") from e

    def close(self, code: int = 1000, reason: str = ""):
        if self.closed:
            return
        try:
            self._send(CLOSE, struct.pack(">H", code) + reason.encode("utf-8")[:123])
            self.flush(1.0)
        except WsError:
            pass
        self._drop()


def connect(url: str, protocols: list[str] | None = None, headers: dict[str, str] | None = None,
            timeout: float = 20.0, max_message: int = MAX_MESSAGE, context: ssl.SSLContext | None = None) -> WebSocket:
    """Open a WebSocket. wss:// with the system's trust store and the host name checked; ws:// only to loopback."""
    u = urlsplit(url)
    host = u.hostname or ""
    if u.scheme == "wss":
        port = u.port or 443
    elif u.scheme == "ws" and _loopback(host):
        port = u.port or 80
    else:
        raise WsError("only wss:// (or ws:// to this machine)")
    if not host or u.username or u.password:
        raise WsError("a URL without a plain host")
    protocols = list(protocols or [])
    for name, value in list((headers or {}).items()) + [("Sec-WebSocket-Protocol", p) for p in protocols]:
        if any(c in name + value for c in "\r\n\x00"):
            raise WsError("a header with a line break")
    deadline = time.monotonic() + timeout   # one deadline for the whole opening: connecting, TLS, the upgrade's answer
    try:
        raw = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        raise WsError(f"couldn't connect: {e}") from e
    sock = raw
    try:
        if u.scheme == "wss":
            ctx = context or tls.context()   # the system's roots plus certifi's, verified, as every fetch of the app's
            raw.settimeout(_left(deadline))   # (the TLS handshake as a whole has what is left)
            sock = ctx.wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        default_port = 443 if u.scheme == "wss" else 80
        lines = [f"GET {path} HTTP/1.1", f"Host: {host}" + ("" if port == default_port else f":{port}"),
                 "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        if protocols:
            lines.append("Sec-WebSocket-Protocol: " + ", ".join(protocols))
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        sock.settimeout(_left(deadline))
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1"))
        head, rest = _read_handshake(sock, deadline)
        proto = check_handshake(head, key, protocols)
        return WebSocket(sock, max_message, rest, proto)
    except (OSError, ssl.SSLError) as e:
        sock.close()
        raise WsError(f"the handshake failed: {e}") from e
    except WsError:
        sock.close()
        raise
