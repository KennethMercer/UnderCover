"""Releases the page (undercover/web/) for UnderCover Remote's sealed frame: remote/web/v/<hash>/ and remote/web/versions.json.

A remote visitor sees the normal page inside an iframe sandboxed without allow-same-origin, built as a srcdoc. That frame has
an opaque origin: it loads scripts, styles and images only as ordinary no-cors loads from one version folder on the site, it
can't make CORS loads (so fonts are inlined), and its CSP has no 'unsafe-inline' for scripts. This script makes that folder
(the maintainers' notes, Remote design, "The page's files, released for the frame"):

- copies what the page names: index.html's stylesheets and scripts, what the scripts fetch or name (app.css, whatsnew.json,
  icon-192.png) and the built-in themes' theme.css (themes.js sets the theme link to /static/themes/<id>/theme.css);
- rewrites every absolute /static/ path to one relative to the folder (the shell gives the frame <base href="/v/<hash>/">);
- moves index.html's one inline <script> (the theme, before first paint) to theme-boot.js, in the same place;
- inlines every @font-face font as a data:font/woff2 URL, and copies the fonts' OFL texts beside them;
- stores index.html as page.txt: text the shell reads, never served as a document;
- names the folder by its content (sha256 over the sorted paths and bytes, the first 16 hex characters);
- records it in versions.json ({"min": ..., "versions": {app version: hash}}), keeps the last 3 folders and deletes older
  ones, only inside remote/web/v/.

Left out, on purpose:
- fonts/*.woff2 as files: inlined (a font load is CORS-mode, which an opaque frame can't satisfy);
- pair.html and move.html: the pages served at /pair and /move to a phone or the PC, never shown in the frame;
- sw.js: an opaque frame has no service worker (phonealerts.js asks for one only when the client is a phone);
- manifest.webmanifest, icon-512.png, icon.ico, and index.html's manifest and apple-touch-icon links: home-screen metadata,
  meaningless in a frame (the manifest's load would be refused by default-src 'none'); the two links are dropped from page.txt;
- themes/*/theme.json: the server reads them for /api/themes; the page never does.

Text files are released with LF line endings (what git stores and what the site serves), so a checkout on any machine names
the same folder. Running it twice on the same tree makes the same hash and changes nothing.

    .venv\\Scripts\\python.exe installer\\build_remote_page.py                 (min stays as it is)
    .venv\\Scripts\\python.exe installer\\build_remote_page.py --min 1.2.1     (a security fix in the page: older folders are refused)
"""
import argparse
import base64
import hashlib
import json
import posixpath
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "undercover" / "web"
SITE = ROOT / "remote" / "web"
OUT = SITE / "v"
VERSIONS = SITE / "versions.json"
KEEP = 3                                    # folders kept: the newest three, by the order they were added
TEXT = {".html", ".js", ".css", ".json", ".txt"}
DROP_LINKS = re.compile(r'[ \t]*<link rel="(?:manifest|apple-touch-icon)"[^>]*>\n')
BOOT = "theme-boot.js"
BOOT_HEAD = "// index.html's theme script, moved to a file for Remote's frame (its CSP runs no inline script): it still runs before first paint\n"


def fail(msg: str):
    sys.exit(f"build_remote_page: {msg}")


def version_tuple(v: str) -> tuple:
    if not re.fullmatch(r"\d+\.\d+\.\d+", v or ""):
        fail(f"not a version: {v!r}")
    return tuple(int(x) for x in v.split("."))


def read_web(rel: str) -> bytes:
    """A file of undercover/web by its released path; never outside it."""
    if rel.startswith("/") or ".." in rel.split("/") or "\\" in rel:
        fail(f"a path that leaves undercover/web: {rel}")
    p = WEB.joinpath(*rel.split("/"))
    if not p.resolve().is_relative_to(WEB.resolve()) or not p.is_file():
        fail(f"the page names {rel}, which isn't a file in undercover/web")
    data = p.read_bytes()
    return data.replace(b"\r\n", b"\n") if p.suffix in TEXT else data


def folder_hash(files: dict) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        data = files[rel]
        h.update(rel.encode("utf-8") + b"\0" + str(len(data)).encode() + b"\0" + data)
    return h.hexdigest()[:16]


def build() -> dict:
    """The released folder, in memory: {relative path: bytes}."""
    files, queue = {}, []
    html = read_web("index.html").decode("utf-8")
    html = DROP_LINKS.sub("", html)
    inline = [m for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html, re.S) if not re.search(r"\bsrc\s*=", m.group(1))]
    if len(inline) != 1:
        fail(f"index.html has {len(inline)} inline scripts; this script moves exactly one (the theme's) to {BOOT}: give any other its own file")
    m = inline[0]
    files[BOOT] = (BOOT_HEAD + m.group(2).strip("\n") + "\n").encode("utf-8")
    html = html[:m.start()] + f'<script src="{BOOT}"></script>' + html[m.end():]
    queue += re.findall(r'\b(?:href|src)="/static/([^"]+)"', html)
    html = re.sub(r'\b(href|src)="/static/', r'\1="', html)
    queue += [f"themes/{d.name}/theme.css" for d in sorted(WEB.joinpath("themes").iterdir()) if (d / "theme.css").is_file()]
    faces, seen = set(), set()
    while queue:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        data = read_web(rel)
        if rel.endswith(".js"):
            js = data.decode("utf-8")
            queue += [r for _, r in re.findall(r"""(["'`])/static/([^"'`]+)\1""", js)]
            data = re.sub(r"""(["'`])/static/""", r"\1", js).encode("utf-8")
        elif rel.endswith(".css"):
            css, here = data.decode("utf-8"), posixpath.dirname(rel)

            def font(mm):
                name = mm.group(2)
                if "/" in name or not name.endswith(".woff2"):
                    fail(f"{rel}: a font that isn't fonts/<name>.woff2: {name}")
                faces.add(name.split(".")[0].split("-")[0])
                return 'url("data:font/woff2;base64,' + base64.b64encode(read_web("fonts/" + name)).decode("ascii") + '")'
            css = re.sub(r"""url\(\s*(["']?)/static/fonts/([^"')]+)\1\s*\)""", font, css)

            def other(mm):
                queue.append(mm.group(2))
                return f'url("{posixpath.relpath(mm.group(2), here or ".")}")'
            css = re.sub(r"""url\(\s*(["']?)/static/([^"')]+)\1\s*\)""", other, css)
            data = css.encode("utf-8")
        files[rel] = data
    for face in sorted(faces):   # the OFL travels with the fonts it covers
        files[f"fonts/OFL-{face}.txt"] = read_web(f"fonts/OFL-{face}.txt")
    files["page.txt"] = html.encode("utf-8")
    return files


def problems(files: dict) -> list:
    """What would break in the frame, or leave a path to the PC's /static/."""
    out = []
    for rel, data in files.items():
        if rel.endswith(".woff2"):
            out.append(f"{rel}: a font left as a file (the frame loads fonts only as data: URLs)")
        if posixpath.splitext(rel)[1] not in TEXT:
            continue
        txt = data.decode("utf-8")
        if "/static/" in txt:
            out.append(f"{rel}: still names /static/")
        if re.search(r"javascript:", txt, re.I):
            out.append(f"{rel}: a javascript: URL")
        if rel.endswith(".js") and re.search(r"""<[a-zA-Z][^<>]*\son[a-z]+\s*=\s*["'\\]""", txt):
            out.append(f"{rel}: builds HTML with an on* handler (the frame's CSP refuses inline handlers)")
        if rel.endswith(".css"):
            here = posixpath.dirname(rel)
            for u in re.findall(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", txt):
                if not u.startswith("data:") and posixpath.normpath(posixpath.join(here, u)) not in files:
                    out.append(f"{rel}: url({u}) is neither data: nor a released file")
    page = files["page.txt"].decode("utf-8")
    if re.search(r"<script(?![^>]*\bsrc\s*=)[^>]*>", page):
        out.append("page.txt: an inline <script>")
    if re.search(r"<[a-zA-Z][^<>]*\son[a-z]+\s*=", page):
        out.append("page.txt: an on* event handler attribute")
    for u in re.findall(r'<(?:script|link|img)\b[^>]*\b(?:src|href)="([^"]*)"', page):
        if u and not re.match(r"(#|data:|/|[a-z][a-z0-9+.-]*:)", u, re.I) and u not in files:
            out.append(f"page.txt: {u} isn't in the folder")
    return out


def same_on_disk(folder: Path, files: dict) -> bool:
    if not folder.is_dir():
        return False
    there = {p.relative_to(folder).as_posix(): p for p in folder.rglob("*") if p.is_file()}
    if set(there) != set(files):
        return False
    for rel, p in there.items():
        data = p.read_bytes()
        if posixpath.splitext(rel)[1] in TEXT:
            data = data.replace(b"\r\n", b"\n")   # (a Windows checkout's CRLF is the same release)
        if data != files[rel]:
            return False
    return True


def remove_folder(name: str):
    """Deletes remote/web/v/<name>/ and nothing else: refused for any name or path that isn't a version folder there."""
    base = OUT.resolve()
    if base != SITE.resolve() / "v":
        fail(f"remote/web/v resolves to {base}: refusing to delete anything")
    if not re.fullmatch(r"[0-9a-f]{16}", name):
        fail(f"refusing to delete v/{name}: not a version folder's name")
    p = OUT / name
    if p.is_symlink() or p.is_junction() or p.resolve().parent != base:
        fail(f"refusing to delete {p}: it resolves outside remote/web/v")
    for q in p.rglob("*"):
        if q.is_symlink() or q.is_junction() or not q.resolve().is_relative_to(base):
            fail(f"refusing to delete {p}: {q} leads outside remote/web/v")
    shutil.rmtree(p)


def main():
    ap = argparse.ArgumentParser(description="Release undercover/web/ for UnderCover Remote's frame (remote/web/v/<hash>/).")
    ap.add_argument("--min", help="raise the oldest page version the shell accepts (a security fix in the page)")
    args = ap.parse_args()
    version = (ROOT / "undercover" / "VERSION").read_text(encoding="utf-8").strip()
    version_tuple(version)

    files = build()
    bad = problems(files)
    if bad:
        fail("the page wouldn't work in the frame:\n  " + "\n  ".join(bad))
    h = folder_hash(files)
    size = sum(len(d) for d in files.values())
    folder = OUT / h
    if same_on_disk(folder, files):
        wrote = "unchanged"
    else:
        if folder.exists():
            remove_folder(h)   # a folder by this name with other bytes in it: hand-edited; the name says what it must hold
        tmp = OUT / f".tmp-{h}"
        if tmp.exists():
            shutil.rmtree(tmp) if tmp.resolve().parent == OUT.resolve() else fail(f"refusing {tmp}")
        for rel, data in files.items():
            p = tmp.joinpath(*rel.split("/"))
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        tmp.rename(folder)
        wrote = "written"

    old = json.loads(VERSIONS.read_text(encoding="utf-8")) if VERSIONS.is_file() else None
    vers = dict((old or {}).get("versions") or {})
    low = (old or {}).get("min") or version
    if args.min:
        if version_tuple(args.min) < version_tuple(low):
            fail(f"--min {args.min} is below the current min {low}: min only rises")
        low = args.min
    if version_tuple(low) > version_tuple(version):
        fail(f"min {low} is above this version {version}: every PC would be refused")
    if vers.get(version) != h:
        vers.pop(version, None)
        vers[version] = h                    # the newest goes last
    kept = []
    for v in reversed(list(vers)):           # the last KEEP distinct folders, by the order they were added
        if vers[v] not in kept:
            if len(kept) == KEEP:
                break
            kept.append(vers[v])
    vers = {v: f for v, f in vers.items() if f in kept}
    new = {"min": low, "versions": vers}
    text = json.dumps(new, indent=2) + "\n"
    if not VERSIONS.is_file() or VERSIONS.read_bytes().replace(b"\r\n", b"\n") != text.encode("utf-8"):
        VERSIONS.write_bytes(text.encode("utf-8"))
        wrote_v = "updated"
    else:
        wrote_v = "unchanged"
    gone = []
    for p in sorted(OUT.iterdir()):
        if p.is_dir() and re.fullmatch(r"[0-9a-f]{16}", p.name) and p.name not in kept:
            remove_folder(p.name)
            gone.append(p.name)

    print(f"UnderCover {version}: remote/web/v/{h}/ ({wrote}): {len(files)} files, {size / 1e6:.2f} MB")
    print(f"versions.json ({wrote_v}): min {low}; " + ", ".join(f"{v} -> {f}" for v, f in vers.items()))
    if gone:
        print("deleted older folders: " + ", ".join(gone))


if __name__ == "__main__":
    main()
