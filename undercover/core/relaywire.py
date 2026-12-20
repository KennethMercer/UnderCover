"""How UnderCover Remote's sealed bytes travel through the relay (the PC's end; remote/web/wire.js is the browser's).

A relay message is one binary WebSocket message of at most MAX_RELAY bytes. Its body is a batch of sealed Noise
messages, each with a 2-byte big-endian length in front: a Noise message is at most 65,535 bytes, and the relay is
asked to carry a few large messages rather than thousands of small ones. On the PC's socket every relay message
starts with the session number (4 bytes, big-endian), which is all the relay reads; a browser's socket is one session,
so its messages carry the batch alone and the relay adds or removes the number.

Text WebSocket messages are the relay's own small JSON notes ({"t": "open", "s": 7} and so on); they never carry
content.
"""
from __future__ import annotations

import struct

MAX_RELAY = 1 << 20          # one relay message
MAX_NOISE = 65535            # one Noise message (the spec's limit)
SESSION = 4                  # the session number in front of the PC's messages
MAX_BATCH = MAX_RELAY - SESSION


class WireError(Exception):
    """A relay message that isn't a well-formed batch."""


def pack(messages: list[bytes]) -> bytes:
    """One batch from sealed Noise messages. Raises WireError if it wouldn't fit one relay message."""
    out = bytearray()
    for m in messages:
        if not 0 < len(m) <= MAX_NOISE:
            raise WireError("a Noise message of the wrong size")
        out += struct.pack(">H", len(m)) + m
    if not out or len(out) > MAX_BATCH:
        raise WireError("a batch of the wrong size")
    return bytes(out)


def unpack(batch: bytes) -> list[bytes]:
    """The sealed Noise messages in a batch, in order. Every byte must belong to a message."""
    if not batch or len(batch) > MAX_BATCH:
        raise WireError("a batch of the wrong size")
    out, i, n = [], 0, len(batch)
    while i < n:
        if n - i < 2:
            raise WireError("a cut-off length")
        size = struct.unpack_from(">H", batch, i)[0]
        i += 2
        if size == 0 or n - i < size:
            raise WireError("a cut-off message")
        out.append(bytes(batch[i:i + size]))
        i += size
    return out


def with_session(session: int, batch: bytes) -> bytes:
    """The PC's side: a batch for one session."""
    if not 0 < session < 1 << 32:
        raise WireError("a session number out of range")
    return struct.pack(">I", session) + batch


def split_session(message: bytes) -> tuple[int, bytes]:
    """The PC's side: which session a relay message belongs to, and its batch."""
    if len(message) <= SESSION or len(message) > MAX_RELAY:
        raise WireError("a relay message of the wrong size")
    session = struct.unpack_from(">I", message)[0]
    if session == 0:
        raise WireError("a session number out of range")
    return session, bytes(message[SESSION:])


def batches(messages: list[bytes]) -> list[bytes]:
    """Sealed messages grouped into as few batches as fit, in order."""
    out, cur, size = [], [], 0
    for m in messages:
        need = 2 + len(m)
        if cur and size + need > MAX_BATCH:
            out.append(pack(cur))
            cur, size = [], 0
        cur.append(m)
        size += need
    if cur:
        out.append(pack(cur))
    return out
