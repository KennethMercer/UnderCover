"""Writes a release's installer into the public page (remote/web/index.html): the version, the file name, its size and its
SHA-256, and the download button's link to that file on the GitHub release. The page never asks GitHub at load (CI 43, CI-97:
the hash is a second source beside the release page, and no visitor is seen by GitHub); this step is how it learns a release.

Run after build.ps1 and before the release is published (tests/smoke.py checks the page names the version in undercover/VERSION):

    .venv\\Scripts\\python.exe installer\\bake_landing.py                 (installer\\dist\\UnderCover-Setup-<VERSION>.exe)
    .venv\\Scripts\\python.exe installer\\bake_landing.py <the exe>

The exe must be the one uploaded to the release: its name and bytes are what the page promises."""
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "remote" / "web" / "index.html"
REPO = "KennethMercer/UnderCover"


def size_words(n: int) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{max(1, round(n / 1e6))} MB"


def bake(exe: Path) -> dict:
    version = (ROOT / "undercover" / "VERSION").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        sys.exit(f"undercover/VERSION isn't a version: {version!r}")
    name = f"UnderCover-Setup-{version}.exe"
    if exe.name != name:
        sys.exit(f"{exe.name} isn't {name}: build the installer for {version} first")
    if not exe.is_file():
        sys.exit(f"no {exe}")
    data = exe.read_bytes()
    sha = hashlib.sha256(data).hexdigest().upper()   # (as Get-FileHash prints it)
    url = f"https://github.com/{REPO}/releases/download/v{version}/{name}"
    said = f"{name}, {size_words(len(data))}. Requires Windows&nbsp;10&nbsp;or&nbsp;11."
    page = PAGE.read_text(encoding="utf-8")
    nl = "\r\n" if "\r\n" in page else "\n"
    page = page.replace(nl, "\n")
    for pattern, new in (
        (r'<a class="btn primary" id="dl" href="[^"]*">[^<]*</a>', f'<a class="btn primary" id="dl" href="{url}">Download UnderCover {version}</a>'),
        (r'<p class="meta" id="dl-say">[^<]*</p>', f'<p class="meta" id="dl-say">{said}</p>'),
        (r'<code id="exe-name">[^<]*</code>', f'<code id="exe-name">{name}</code>'),
        (r'<code id="hash-cmd">[^<]*</code>', f'<code id="hash-cmd">Get-FileHash .\\{name}</code>'),
        (r'<p class="hash" id="hash">[^<]*</p>', f'<p class="hash" id="hash">{sha}</p>'),
    ):
        page, n = re.subn(pattern, lambda m: new, page)
        if n != 1:
            sys.exit(f"remote/web/index.html: expected one {pattern!r}, found {n}")
    PAGE.write_text(page.replace("\n", nl), encoding="utf-8", newline="")
    return {"version": version, "name": name, "bytes": len(data), "sha256": sha, "url": url}


if __name__ == "__main__":
    exe = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "installer" / "dist" / f"UnderCover-Setup-{(ROOT / 'undercover' / 'VERSION').read_text(encoding='utf-8').strip()}.exe"
    r = bake(exe)
    print(f"remote/web/index.html now offers {r['name']} ({r['bytes']:,} bytes), SHA-256 {r['sha256']}")
    print(f"  {r['url']}")
