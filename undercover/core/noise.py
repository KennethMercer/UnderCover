"""Noise_IK_25519_AESGCM_SHA256, written from the Noise Protocol Framework spec (revision 34), for UnderCover Remote's
tunnel (the PC's end; remote/web/noise.js is the browser's, and the two are checked against each other and against
the published cacophony vectors).

IK: the initiator (the browser) already knows the responder's (the PC's) static key.
    <- s
    ...
    -> e, es, s, ss
    <- e, ee, se
After the second message both sides call split(): the initiator sends with the first CipherState, the responder with
the second. Every message is at most MAX_MSG bytes (the spec's 65535). Nothing here touches a socket or a file.
"""
from __future__ import annotations

import hashlib
import hmac
import threading

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NAME = b"Noise_IK_25519_AESGCM_SHA256"
DHLEN = 32
HASHLEN = 32
TAG = 16
MAX_MSG = 65535
MAX_NONCE = 2**64 - 1   # reserved by the spec: never used as a nonce


class NoiseError(Exception):
    """A handshake or transport message that doesn't decrypt, is the wrong size, or comes after the session ended."""


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def hkdf(ck: bytes, ikm: bytes, n: int) -> tuple[bytes, ...]:
    """The spec's HKDF: HMAC-SHA256 with the chaining key as salt; two or three outputs."""
    temp = _hmac(ck, ikm)
    out, prev = [], b""
    for i in range(1, n + 1):
        prev = _hmac(temp, prev + bytes([i]))
        out.append(prev)
    return tuple(out)


def _nonce(n: int) -> bytes:
    return b"\x00" * 4 + n.to_bytes(8, "big")


class CipherState:
    def __init__(self, k: bytes | None = None):
        self.k, self.n = k, 0

    def has_key(self) -> bool:
        return self.k is not None

    def encrypt(self, ad: bytes, plaintext: bytes) -> bytes:
        if self.k is None:
            return plaintext
        if self.n >= MAX_NONCE:
            raise NoiseError("nonce exhausted")
        c = AESGCM(self.k).encrypt(_nonce(self.n), plaintext, ad)
        self.n += 1
        return c

    def decrypt(self, ad: bytes, ciphertext: bytes) -> bytes:
        if self.k is None:
            return ciphertext
        if self.n >= MAX_NONCE:
            raise NoiseError("nonce exhausted")
        try:
            p = AESGCM(self.k).decrypt(_nonce(self.n), ciphertext, ad)
        except Exception as e:   # InvalidTag, or a too-short message
            raise NoiseError("a message that doesn't decrypt") from e
        self.n += 1   # only after success, as the spec says
        return p


class _Symmetric:
    def __init__(self):
        self.h = NAME + b"\x00" * (HASHLEN - len(NAME))
        self.ck = self.h
        self.cs = CipherState()

    def mix_key(self, ikm: bytes):
        self.ck, k = hkdf(self.ck, ikm, 2)
        self.cs = CipherState(k)

    def mix_hash(self, data: bytes):
        self.h = hashlib.sha256(self.h + data).digest()

    def encrypt_and_hash(self, p: bytes) -> bytes:
        c = self.cs.encrypt(self.h, p)
        self.mix_hash(c)
        return c

    def decrypt_and_hash(self, c: bytes) -> bytes:
        p = self.cs.decrypt(self.h, c)
        self.mix_hash(c)
        return p

    def split(self) -> tuple[CipherState, CipherState]:
        k1, k2 = hkdf(self.ck, b"", 2)
        return CipherState(k1), CipherState(k2)


def _pub(k: X25519PrivateKey) -> bytes:
    return k.public_key().public_bytes_raw()


def _dh(priv: X25519PrivateKey, pub: bytes) -> bytes:
    try:
        return priv.exchange(X25519PublicKey.from_public_bytes(pub))
    except Exception as e:   # a low-order point (an all-zero secret) or a malformed key
        raise NoiseError("a bad public key") from e


def private_key(raw: bytes | None = None) -> X25519PrivateKey:
    """A static or ephemeral key: a new one, or one from its 32 raw bytes (remote.json; the tests' fixed keys)."""
    return X25519PrivateKey.from_private_bytes(raw) if raw is not None else X25519PrivateKey.generate()


def public_bytes(k: X25519PrivateKey) -> bytes:
    return _pub(k)


def private_bytes(k: X25519PrivateKey) -> bytes:
    """The 32 raw bytes of a private key, for remote.json and nowhere else."""
    return k.private_bytes_raw()


class Handshake:
    """One IK handshake. initiator=True is the browser's side (it knows rs); False is the PC's.

    Initiator: m1 = write_message(payload); read_message(m2) -> payload; then split().
    Responder: read_message(m1) -> payload (remote_static now set); m2 = write_message(payload); then split().
    """

    def __init__(self, initiator: bool, s: X25519PrivateKey, prologue: bytes, rs: bytes | None = None,
                 e: X25519PrivateKey | None = None):
        if initiator and (rs is None or len(rs) != DHLEN):
            raise ValueError("the initiator needs the responder's static key")
        self.initiator, self.s, self.rs, self._e = initiator, s, rs, e
        self.re: bytes | None = None
        self.e: X25519PrivateKey | None = None
        self.sym = _Symmetric()
        self.sym.mix_hash(prologue)
        self.sym.mix_hash(rs if initiator else _pub(s))   # the pre-message: <- s
        self.step = 0   # 0: first message next; 1: second; 2: done

    @property
    def remote_static(self) -> bytes | None:
        return self.rs

    @property
    def handshake_hash(self) -> bytes:
        return self.sym.h

    def _new_e(self) -> X25519PrivateKey:
        e = self._e if self._e is not None else X25519PrivateKey.generate()
        self._e = None
        return e

    def write_message(self, payload: bytes = b"") -> bytes:
        sym = self.sym
        if self.initiator and self.step == 0:   # -> e, es, s, ss
            self.e = self._new_e()
            out = _pub(self.e)
            sym.mix_hash(out)
            sym.mix_key(_dh(self.e, self.rs))
            out += sym.encrypt_and_hash(_pub(self.s))
            sym.mix_key(_dh(self.s, self.rs))
        elif not self.initiator and self.step == 1:   # <- e, ee, se
            self.e = self._new_e()
            out = _pub(self.e)
            sym.mix_hash(out)
            sym.mix_key(_dh(self.e, self.re))
            sym.mix_key(_dh(self.e, self.rs))
        else:
            raise NoiseError("not this side's turn to write")
        out += sym.encrypt_and_hash(payload)
        if len(out) > MAX_MSG:
            raise NoiseError("message too large")
        self.step += 1
        return out

    def read_message(self, msg: bytes) -> bytes:
        sym = self.sym
        if len(msg) > MAX_MSG:
            raise NoiseError("message too large")
        if not self.initiator and self.step == 0:   # -> e, es, s, ss
            if len(msg) < DHLEN + DHLEN + TAG + TAG:
                raise NoiseError("a short first message")
            self.re = msg[:DHLEN]
            sym.mix_hash(self.re)
            sym.mix_key(_dh(self.s, self.re))
            self.rs = sym.decrypt_and_hash(msg[DHLEN:DHLEN * 2 + TAG])
            sym.mix_key(_dh(self.s, self.rs))
            rest = msg[DHLEN * 2 + TAG:]
        elif self.initiator and self.step == 1:   # <- e, ee, se
            if len(msg) < DHLEN + TAG:
                raise NoiseError("a short second message")
            self.re = msg[:DHLEN]
            sym.mix_hash(self.re)
            sym.mix_key(_dh(self.e, self.re))
            sym.mix_key(_dh(self.s, self.re))
            rest = msg[DHLEN:]
        else:
            raise NoiseError("not this side's turn to read")
        payload = sym.decrypt_and_hash(rest)
        self.step += 1
        return payload

    def split(self) -> tuple[CipherState, CipherState]:
        """(send, receive) for this side, once both messages have passed."""
        if self.step != 2:
            raise NoiseError("the handshake isn't finished")
        c1, c2 = self.sym.split()
        self.e = None
        return (c1, c2) if self.initiator else (c2, c1)


class Transport:
    """The session after the handshake: AES-256-GCM, a counter per direction, empty associated data. Any failure ends it
    (a dropped, replayed or reordered message can't be read, and the caller closes the session).

    Threads may share one Transport: each direction takes its counter under a lock, so no two messages are ever sealed
    under one nonce. The order messages go on the wire is still the caller's to keep (seal and send as one step)."""

    def __init__(self, send: CipherState, recv: CipherState):
        self._send, self._recv, self.dead = send, recv, False
        self._out, self._in = threading.Lock(), threading.Lock()

    def seal(self, plaintext: bytes) -> bytes:
        if self.dead:
            raise NoiseError("the session has ended")
        if len(plaintext) > MAX_MSG - TAG:
            raise NoiseError("message too large")
        with self._out:
            return self._send.encrypt(b"", plaintext)

    def open(self, ciphertext: bytes) -> bytes:
        with self._in:
            if self.dead:
                raise NoiseError("the session has ended")
            try:
                if len(ciphertext) > MAX_MSG or len(ciphertext) < TAG:
                    raise NoiseError("a message of the wrong size")
                return self._recv.decrypt(b"", ciphertext)
            except NoiseError:
                self.dead = True
                raise


def prologue(pcid: str) -> bytes:
    """The version and the PC, bound into every handshake (the maintainers' notes, Remote)."""
    return b"undercover-remote/1" + pcid.encode("ascii")
