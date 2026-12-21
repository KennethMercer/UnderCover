"""Makes a release signing key (Ed25519) for in-place updates (core/update.py checks every release file against the keys
pinned there). Run once for the key and once more for the spare, each in your own terminal; the passphrase is typed
there and never passed as an argument or a variable.

    .venv\\Scripts\\python.exe installer\\release_key.py new <folder outside both repositories>

It writes <folder>\\release-<id>.uckey: the private key, encrypted with a key made from the passphrase (scrypt, then
AES-256-GCM). Keep a copy somewhere else (a USB stick, the password manager). It prints the line to pin in
core/update.py's RELEASE_KEYS. A long random passphrase (from the password manager) is the point: anyone with the file
and the passphrase can sign an update that every UnderCover installs.

    .venv\\Scripts\\python.exe installer\\release_key.py show <key file>      the line to pin, again (asks the passphrase)
"""
import base64
import getpass
import hashlib
import json
import os
import sys
from pathlib import Path

SCRYPT = {"n": 2 ** 17, "r": 8, "p": 1}   # (128 MiB and about a second, each time the key is opened)
REPO_MARKERS = (".git",)


def _kek(passphrase: str, salt: bytes, kdf: dict) -> bytes:
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=kdf["n"], r=kdf["r"], p=kdf["p"],
                          maxmem=256 * 1024 * 1024, dklen=32)


def key_id(public: bytes) -> str:
    return hashlib.sha256(public).hexdigest()[:12]


def seal(private: bytes, passphrase: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, nonce = os.urandom(16), os.urandom(12)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    public = Ed25519PrivateKey.from_private_bytes(private).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    kid = key_id(public)
    box = AESGCM(_kek(passphrase, salt, SCRYPT)).encrypt(nonce, private, kid.encode())
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "id": kid, "public": b(public), "kdf": {"name": "scrypt", **SCRYPT, "salt": b(salt)},
            "aead": {"name": "AES-256-GCM", "nonce": b(nonce), "box": b(box)}}


def open_key(path: Path, passphrase: str):
    """The private key from its file, or SystemExit with a plain line (a wrong passphrase says so)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    k = d["kdf"]
    try:
        raw = AESGCM(_kek(passphrase, base64.b64decode(k["salt"]), k)).decrypt(
            base64.b64decode(d["aead"]["nonce"]), base64.b64decode(d["aead"]["box"]), d["id"].encode())
    except InvalidTag:
        raise SystemExit("That passphrase doesn't open this key.")
    return Ed25519PrivateKey.from_private_bytes(raw), d


def _outside_repos(folder: Path):
    for p in [folder, *folder.parents]:
        if any((p / m).exists() for m in REPO_MARKERS):
            raise SystemExit(f"{folder} is inside a repository ({p}). Keep the key outside both repositories.")


def new(folder: Path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
    folder = folder.resolve()
    _outside_repos(folder)
    pw = getpass.getpass("A long passphrase for the new key: ")
    if len(pw) < 20:
        raise SystemExit("Use a passphrase of 20 characters or more (a random one from the password manager).")
    if getpass.getpass("The same passphrase again: ") != pw:
        raise SystemExit("The two didn't match; nothing was written.")
    priv = Ed25519PrivateKey.generate().private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    d = seal(priv, pw)
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / f"release-{d['id']}.uckey"
    with open(f, "x", encoding="utf-8") as out:   # (never over another key)
        json.dump(d, out, indent=1)
    print(f"Wrote {f}. Keep a copy somewhere else. Make the spare the same way, with its own passphrase, and keep it "
          "offline; pin both.")
    print(f'Pin it in undercover/core/update.py RELEASE_KEYS:  "{d["id"]}": "{d["public"]}",')


def main(argv):
    if len(argv) == 2 and argv[0] == "new":
        return new(Path(argv[1]))
    if len(argv) == 2 and argv[0] == "show":
        _, d = open_key(Path(argv[1]), getpass.getpass("The key's passphrase: "))
        return print(f'"{d["id"]}": "{d["public"]}",')
    raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
