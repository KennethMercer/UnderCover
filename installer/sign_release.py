"""Signs a release for in-place updates: writes release.json and release.json.sig beside the installer, for the GitHub
release's assets and the copy on goundercover.app (remote/web/). Run after build.ps1 and before bake_landing.py, in
your own terminal (the passphrase is typed there):

    .venv\\Scripts\\python.exe installer\\sign_release.py <key file> [the exe]      (default: installer\\dist\\UnderCover-Setup-<VERSION>.exe)

It shows what it signs (version, size, SHA-256) and asks for a yes. It refuses an exe whose version isn't undercover/VERSION,
and a version not newer than the last one this key signed. Before writing, it checks the two files with the app's own
verify against the keys pinned in core/update.py, so a key that isn't pinned (or a mistake here) writes nothing. What is signed: b"undercover-release/1\\n" + release.json's exact
bytes (core/update.py CONTEXT); the app checks that before it reads the file.
"""
import base64
import datetime
import getpass
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from release_key import open_key  # noqa: E402

CONTEXT = b"undercover-release/1\n"   # (core/update.py's; smoke checks the two agree)
REPO = "https://github.com/KennethMercer/UnderCover"
MIN_FROM = "1.3.0"   # the oldest version that updates itself to this one (the first with the updater)


def vkey(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def release_file(exe: Path, version: str, today: str | None = None) -> bytes:
    h = hashlib.sha256()
    with open(exe, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    d = {"v": 1, "app": "UnderCover", "version": version, "date": today or datetime.date.today().isoformat(),
         "exe": exe.name, "size": exe.stat().st_size, "sha256": h.hexdigest(),
         "url": f"{REPO}/releases/download/v{version}/{exe.name}", "notes": f"{REPO}/releases/tag/v{version}",
         "min_from": MIN_FROM}
    return (json.dumps(d, indent=1) + "\n").encode("utf-8")


def sign(private_key, data: bytes) -> bytes:
    return base64.b64encode(private_key.sign(CONTEXT + data)) + b"\n"


def check_pinned(data: bytes, sig: bytes, version: str, keys: dict | None = None):
    """The app's own check of what was just signed, against the keys it pins (core/update.py RELEASE_KEYS): what a
    copy of UnderCover would believe. Refuses before anything is written."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from undercover.core import update
    try:
        d = update.verify(data, sig, update.RELEASE_KEYS if keys is None else keys)
    except update.UpdateError as e:
        raise SystemExit(f"Not written: the app wouldn't take it ({e}). Is this key pinned in core/update.py?")
    if d["version"] != version:
        raise SystemExit("Not written: the signed file names another version.")


def main(argv):
    if not argv or len(argv) > 2:
        raise SystemExit(__doc__)
    key = Path(argv[0])
    version = (ROOT / "undercover" / "VERSION").read_text(encoding="utf-8").strip()
    exe = Path(argv[1]) if len(argv) > 1 else HERE / "dist" / f"UnderCover-Setup-{version}.exe"
    m = re.fullmatch(r"UnderCover-Setup-(\d+\.\d+\.\d+)\.exe", exe.name)
    if not m or m.group(1) != version:
        raise SystemExit(f"{exe.name} isn't UnderCover-Setup-{version}.exe (undercover/VERSION says {version}).")
    last = key.with_suffix(".last")
    if last.is_file() and vkey(version) <= vkey(last.read_text(encoding="utf-8").strip()):
        raise SystemExit(f"This key last signed {last.read_text(encoding='utf-8').strip()}; {version} isn't newer.")
    data = release_file(exe, version)
    d = json.loads(data)
    print(f"Version {version}\nFile    {exe.name}\nSize    {d['size']:,} bytes\nSHA-256 {d['sha256']}")
    if input("Sign this release? Type yes: ").strip().lower() != "yes":
        raise SystemExit("Not signed.")
    priv, info = open_key(key, getpass.getpass("The key's passphrase: "))
    sig = sign(priv, data)
    check_pinned(data, sig, version)
    out = exe.parent / "release.json"
    out.write_bytes(data)
    (exe.parent / "release.json.sig").write_bytes(sig)
    last.write_text(version, encoding="utf-8")
    print(f"Wrote {out} and {out.name}.sig (key {info['id']}). Upload both to the release, and copy them to remote/web/.")


if __name__ == "__main__":
    main(sys.argv[1:])
