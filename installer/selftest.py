"""Post-install check: is PyTorch the build we meant, can it use the GPU, and is everything else there?

    python selftest.py --backend rocm|cuda128|cuda126|cpu [--report logs/selftest.json]

Prints a plain summary and exits non-zero only for problems that stop UnderCover working.
Doesn't touch config.toml or download models. Works from the dev venv too (for testing).
"""
import argparse
import importlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

# Packages the app imports directly (module name -> what it's for).
MODULES = {
    "torch": "PyTorch", "torchaudio": "audio I/O", "audio_separator": "vocal separation",
    "onnxruntime": "speaker matching", "librosa": "audio analysis", "soundfile": "audio files",
    "scipy": "signal processing", "sklearn": "voice clustering", "yt_dlp": "YouTube downloads",
    "requests": "model downloads",
}
TOOLS = {"ffmpeg": "audio conversion and mixing", "deno": "YouTube (yt-dlp's JavaScript runtime)"}


def private_python(base_prefix: str, app: Path, version: str) -> list[str]:
    """Problems with where the venv's Python lives, for an installed copy (one with tools\\python): it must be the
    installer's own full-version folder (tools\\python\\cpython-<version>-...), never the minor-version link uv makes
    beside it (cpython-3.12-...) and never a Python from elsewhere."""
    own = app / "tools" / "python"
    if not own.is_dir():
        return []   # the dev venv (or a copy without the installer's Python): nothing to check
    base = Path(base_prefix).resolve(strict=False)
    try:
        rel = base.relative_to(own.resolve(strict=False))
    except ValueError:
        return [f"the Python environment is built on {base}, not on UnderCover's own Python in {own}"]
    if not rel.parts or not rel.parts[0].lower().startswith(f"cpython-{version}-"):
        return [f"the Python environment is built on {rel.parts[0] if rel.parts else own}, not on the full {version} install"]
    return []


def card_hidden(env) -> str | None:
    """The setting that hides every graphics card (a CPU-only choice: hip_visible_devices = "-1" in config.toml, which
    the app's config exports, or the variable set by hand), or None. With the card hidden on purpose, PyTorch not seeing
    it is the user's choice, not a driver problem: without this, every update over such an install failed its selftest
    and rolled back (the maintainers' notes, P2, 2026-12-23)."""
    for var in ("HIP_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES"):
        if (env.get(var) or "").strip() == "-1":
            return var
    return None


def check_dtype(torch, dev, dtype) -> bool:
    """True if a small matmul in this dtype runs and gives finite numbers on this device."""
    try:
        a = torch.randn(256, 256, device=dev, dtype=dtype)
        r = (a @ a).float()
        return bool(torch.isfinite(r).all())
    except Exception:
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", required=True, choices=["rocm", "cuda128", "cuda126", "cpu"])
    ap.add_argument("--report")
    args = ap.parse_args()

    rep = {"backend": args.backend, "python": sys.version.split()[0], "problems": [], "warnings": []}
    print(f"Python {rep['python']}")
    rep["warnings"] += private_python(sys.base_prefix, Path(__file__).resolve().parent.parent, rep["python"])

    missing = []
    for mod, why in MODULES.items():
        try:
            importlib.import_module(mod)
        except Exception as e:  # report every missing piece at once
            missing.append(f"{mod} ({why}): {type(e).__name__}: {e}")
    if missing:
        rep["problems"] += [f"can't import {m}" for m in missing]

    # The app's own config must load (setup.ps1 edits it; a stray BOM or bad edit breaks every start).
    app = Path(__file__).resolve().parent.parent
    if (app / "undercover" / "core" / "config.py").exists():
        sys.path.insert(0, str(app))
        try:
            from undercover.core.config import CONFIG
            rep["config_backend"] = CONFIG["gpu"].get("backend")
            want = "cuda" if args.backend.startswith("cuda") else args.backend
            if rep["config_backend"] != want:
                rep["problems"].append(f"config.toml says backend = {rep['config_backend']!r}, expected {want!r}")
        except Exception as e:
            rep["problems"].append(f"config.toml doesn't load: {type(e).__name__}: {e}")

    for exe, why in TOOLS.items():
        if not shutil.which(exe):
            rep["problems"].append(f"{exe} not found ({why})")

    try:
        import torch
    except Exception:
        return finish(rep, args.report)

    rep["torch"] = torch.__version__
    print(f"PyTorch {torch.__version__}")
    want = {"rocm": "+rocm", "cuda128": "+cu128", "cuda126": "+cu126", "cpu": "+cpu"}[args.backend]
    if want not in torch.__version__:
        rep["problems"].append(f"PyTorch is {torch.__version__}, expected a {want[1:]} build. Something replaced it.")

    hidden = card_hidden(os.environ) if args.backend != "cpu" else None
    if args.backend == "cpu" or (hidden and not torch.cuda.is_available()):
        dev = torch.device("cpu")
        rep["device"] = "cpu"
        if hidden:
            rep["cpu_only"] = hidden
            print(f"The graphics card is hidden by a setting ({hidden} = -1): checking on the CPU.")
            rep["warnings"].append(f"the graphics card is hidden by your settings ({hidden} = -1), so UnderCover runs on "
                                   "the CPU; take hip_visible_devices out of config.toml to use the card")
    elif not torch.cuda.is_available():
        rep["problems"].append("PyTorch can't see the GPU. Updating the graphics driver usually fixes this.")
        return finish(rep, args.report)
    else:
        # Biggest GPU, so an integrated one never wins.
        idx = max(range(torch.cuda.device_count()), key=lambda i: torch.cuda.get_device_properties(i).total_memory)
        p = torch.cuda.get_device_properties(idx)
        dev = torch.device("cuda", idx)
        rep.update(device=p.name, vram_gb=round(p.total_memory / 2**30, 1))
        if args.backend.startswith("cuda"):
            rep["compute_capability"] = f"{p.major}.{p.minor}"
        print(f"GPU {p.name}, {rep['vram_gb']} GB")
        if rep["vram_gb"] < 6:
            rep["warnings"].append("under 6 GB of graphics memory: covers should work, training probably won't")
        elif rep["vram_gb"] < 10:
            rep["warnings"].append("under 10 GB of graphics memory: training may need smaller settings")

    rep["fp16"] = check_dtype(torch, dev, torch.float16) if dev.type == "cuda" else False
    rep["bf16"] = check_dtype(torch, dev, torch.bfloat16)
    if dev.type == "cuda":
        rep["bf16_native"] = bool(getattr(torch.cuda, "is_bf16_supported", lambda: False)())
        if not rep["bf16_native"]:
            rep["warnings"].append("no fast bf16 on this GPU: training needs the fp16/fp32 fallback")

    # Rough speed figure (also proves real GPU work, not just device enumeration). Gentle: small matrices, each one
    # waited for before the next, so no GPU dispatch runs anywhere near Windows' 2-second driver timeout (TDR) on any
    # card, and a slow card stops early. A device that's lost or stops answering is said as a problem, never a crash.
    n, dt = 1024, torch.float16 if rep["fp16"] else torch.float32
    sync = torch.cuda.synchronize if dev.type == "cuda" else (lambda: None)
    try:
        a = torch.randn(n, n, device=dev, dtype=dt)
        for _ in range(2):
            a @ a
            sync()
        steps = []
        for _ in range(20):
            t = time.perf_counter()
            a @ a
            sync()
            steps.append(time.perf_counter() - t)
            if steps[-1] > 0.2:   # a slow card: measured enough, no longer steps
                break
        rep["tflops"] = round(len(steps) * 2 * n**3 / sum(steps) / 1e12, 2)
        rep["longest_step_ms"] = round(max(steps) * 1000, 1)
    except RuntimeError as e:
        rep["problems"].append(f"The graphics card stopped answering during the self-test ({str(e).splitlines()[0][:160]}). "
                               "Restart the PC, update the graphics driver, then run Repair UnderCover.")
        return finish(rep, args.report)
    print(f"Matmul {str(dt).split('.')[-1]}: {rep['tflops']} TFLOPS (longest step {rep['longest_step_ms']} ms)")

    return finish(rep, args.report)


def finish(rep: dict, report: str | None) -> int:
    for w in rep["warnings"]:
        print(f"Note: {w}")
    for p in rep["problems"]:
        print(f"PROBLEM: {p}")
    print("Self-test passed." if not rep["problems"] else "Self-test FAILED.")
    if report:
        Path(report).parent.mkdir(parents=True, exist_ok=True)
        Path(report).write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return 1 if rep["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
