"""Stage 1: vocal/instrumental separation with audio-separator (Roformer models on the GPU).

Results are cached in cache/stems/<file sha256>/<model>/ so re-runs skip separation.

    python -m undercover.core.separate song.mp3 [--dereverb] [--karaoke]
"""
import argparse
import hashlib
import json
import logging
import os
import shutil
import sys
from pathlib import Path

from .config import CONFIG, path
from . import timing
from .timing import timed

SEP = CONFIG["separation"]
_progress = None  # current per-step callback(fraction), set by StemSeparator.run
_stop = None      # Stop (not Pause): checked before every chunk, set by separate(stop=...); raises Stopped


class Stopped(Exception):
    """Separation was stopped part-way (Stop: within one chunk, about a second of GPU work). Nothing is cached."""

# The separation models audio-separator fetches itself (it writes straight to the final name, so a cut-off download
# leaves a broken file that looks present). Pinned for the Doctor (phase 10): the SHA-256 of the copies this app was
# built and tested with, and the places audio-separator 0.47 takes them from (the first that serves those bytes wins).
_UVR = "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models"
_AS = "https://github.com/nomadkaraoke/python-audio-separator/releases/download/model-configs"
SEPARATOR_SHA256 = {
    "separator/mel_band_roformer_kim_ft_unwa.ckpt": "e6bd8d333880191254a6ef6be3cb0ffa4dda9d3282e36b0cce2e88a660e00d39",
    "separator/config_mel_band_roformer_kim_ft_unwa.yaml": "c910a0b1493fd3f9cee7a576a7498e44e660510dcaaf5d0d50d5363dde1d0010",
    "separator/dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt": "9262877b87e9ebb0fb808a456b0a411fa677f5df31c8383c1254af531c078970",
    "separator/dereverb_mel_band_roformer_anvuew.yaml": "1599d9ea717ea2b5b3bc55d936f752b8d0f67baaa3de95acd6d03259a2f37784",
    "separator/mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt": "1de20d459332fe8869aeb01327a31df0032262706e1365114e852dc271779813",
    "separator/mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956_config.yaml": "b35077d94861f068097cce1a5e54633c055e7dcc2613eade4e4dc7c7c9c3f48b",
}


SEPARATOR_SIZE = {   # bytes: a cut-off download is found from its size alone
    "separator/mel_band_roformer_kim_ft_unwa.ckpt": 913100690,
    "separator/dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt": 913107578,
    "separator/mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt": 913096801,
}


# each model's files (the checkpoint and its config) and what a person calls it, for "Downloading the backing-vocal
# model: 412 of 913 MB, once" (rc-fix4: a first cover silently fetched 913 MB while it said "Separating vocals")
MODEL_FILES = {
    "mel_band_roformer_kim_ft_unwa.ckpt": "config_mel_band_roformer_kim_ft_unwa.yaml",
    "dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt": "dereverb_mel_band_roformer_anvuew.yaml",
    "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt": "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956_config.yaml",
}
MODEL_SAY = {
    "mel_band_roformer_kim_ft_unwa.ckpt": "the vocal separation model",
    "dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt": "the de-reverb model",
    "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt": "the backing-vocal model",
}


def model_missing(model: str) -> dict:
    """{path under models_dir: expected bytes (0 for a small config)} of this model's files not fully there."""
    from . import setup_models
    want = {f"separator/{model}": SEPARATOR_SIZE.get(f"separator/{model}", 0)}
    if MODEL_FILES.get(model):
        want[f"separator/{MODEL_FILES[model]}"] = 0
    return setup_models.missing(want)


def fetch_model(model: str, say=None) -> bool:
    """Download a separation model's missing files from their pinned sources, checked against their SHA-256, before
    audio-separator loads it (it would fetch them itself, silently, mid-step, behind a console progress bar).
    say(done_bytes, total_bytes) while it downloads. -> True when something was downloaded. A model UnderCover
    doesn't pin is left to audio-separator."""
    from . import setup_models
    todo = model_missing(model)
    if not todo or any(f not in setup_models.PINNED for f in todo):
        return False
    total = sum(n for n in todo.values()) or 1
    before = 0
    for local, n in todo.items():
        def cb(_f, d, t, before=before):
            if say:
                say(before + d, max(total, before + t))
        setup_models.refetch(local, progress=cb)
        before += n or 0
    return True


def _say_download(model: str):
    """The running job hears about a model download: a plain message, how far it is, and the time it adds (measured
    from the bytes so far), said once a second. Nothing when no job runs (the first start counts the bytes itself)."""
    import time as _t
    from . import jobs
    job = jobs.CURRENT[0]
    if job is None:
        return None
    what = MODEL_SAY.get(model, "a separation model")
    st = {"t0": _t.time(), "last": 0.0, "left0": None, "stage0": None, "anchor": None}
    for ev in reversed(job.events[-40:]):   # what the job had said was left before this download (all, and the step)
        if st["left0"] is None and ev.get("total_left") is not None:
            st["left0"] = float(ev["total_left"])
        if st["stage0"] is None and ev.get("stage_left") is not None:
            st["stage0"] = float(ev["stage_left"])
    stage = (job._stage or (None,))[0]
    frac = next((ev.get("frac") for ev in reversed(job.events[-40:]) if ev.get("stage") == stage and ev.get("frac") is not None), 0.0)

    def say(done: int, total: int):
        # Cancel (a cover, a one-shot) and Stop (a separation's): within a megabyte, the .part kept for the next try
        if getattr(job, "cancel", False):
            raise InterruptedError("cancel")
        if _stop is not None and _stop():
            raise InterruptedError("stop")
        now = _t.time()
        if now - st["last"] < 1 and done < total:
            return
        st["last"] = now
        if st["anchor"] is None and now - st["t0"] >= SPEED_FROM_S:
            st["anchor"] = (now, done)   # the speed is measured from here: past the connection's slow start
        t_a, d_a = st["anchor"] or (now, done)
        rate = (done - d_a) / (now - t_a) if now - st["t0"] >= SAY_AFTER_S and now - t_a > 0.5 and done > d_a else None
        if rate is None and done < total:   # said once the speed is known: never a time made up
            return
        left = (total - done) / rate if rate else 0.0
        ev = {"stage": stage, "frac": frac, "message": f"Downloading {what}: {done / 1e6:.0f} of {total / 1e6:.0f} MB, once",
              "download": {"done": done, "total": total}}
        ev["stage_left"] = round(left + (st["stage0"] or 0.0), 1)
        if st["left0"] is not None:   # the job's whole time left, with the download in it; a job that hadn't said one
            ev["left_est"] = round(left + st["left0"], 1)   # still hasn't (the download alone would end at "almost done")
            ev["new_work"] = True   # a download found mid-step: the time left may rise for it
        job.push(**ev)
    return say


# A download's time is said from 5 s in, from its speed since the 2 s mark: a connection starts slowly (the real first
# cover's first estimates were 1045 s and 374 s for downloads of 100 s and 130 s). On those two real downloads, replayed:
# mean error 3.4 s and 11.5 s (worst 13 s and 101 s), against 4.5 s and 12.7 s (worst 16 s and 161 s) from the start,
# and 5.0 s and 27 s (worst 37 s and 188 s) from the last 5 s alone.
SAY_AFTER_S = 5.0
SPEED_FROM_S = 2.0


def place_model_list() -> bool:
    """audio-separator reads its list of models from models/separator/download_checks.json, and fetches it from GitHub
    (unpinned, changing) when it isn't there: UnderCover ships the copy it was tested with and puts it in place
    (setup's model step, and before any separation model loads). -> True when it was placed."""
    src = Path(__file__).resolve().parents[1] / "assets" / "separator" / "download_checks.json"
    dest = path("models_dir") / "separator" / "download_checks.json"
    if dest.is_file() or not src.is_file():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    return True


class _QuietBar:
    """audio-separator's own download bar (tqdm), silenced: UnderCover fetches the models itself and says so on the
    page; a model it doesn't pin still downloads, without a console bar in the log."""
    def __init__(self, *a, **k):
        pass

    def update(self, n=1):
        pass

    def close(self):
        pass


def _sources(name: str) -> list:
    return [f"{_UVR}/{name}", f"{_UVR}/mdx_model_data/mdx_c_configs/{name}", f"{_AS}/{name}"]


def _register_pins():
    from . import setup_models
    setup_models.register_pinned({k: _sources(k.split("/", 1)[1]) for k in SEPARATOR_SHA256}, SEPARATOR_SHA256,
                                 "separation", sizes=SEPARATOR_SIZE)


_register_pins()


def _quiet_tqdm(iterable, *args, **kwargs):
    """Stand-in for tqdm inside audio-separator: no console bar, reports chunk progress instead. Each chunk's GPU work
    is waited for before the next is queued: otherwise the loop queues every chunk in a second or two, the GPU works
    through the queue afterwards, and neither Stop (queued kernels can't be called back) nor the progress is true
    (a Stop measured 11.6 s late on a 4-minute file, 2026-10-14)."""
    from . import lowprofile
    n = len(iterable) if hasattr(iterable, "__len__") else 0
    sync = _sync()
    pacer = lowprofile.Pacer()   # (Low profile: a pause after each chunk, in proportion to its work)
    for i, item in enumerate(iterable, 1):
        if _stop is not None and _stop():
            raise Stopped()
        yield item
        sync()
        pacer.tick()
        if _progress and n:
            _progress(i / n)


def _sync():
    """Wait for the GPU's queued work (no-op on the CPU)."""
    try:
        import torch
        if torch.cuda.is_available():
            return torch.cuda.synchronize
    except ImportError:
        pass
    return lambda: None
QUALITY = {"fast": 2, "high": 4, "max": 8}  # preset -> Roformer overlap


_HASHES: dict = {}   # (path, size, mtime) -> hash: a song is read once per version of the file


def file_hash(p: Path) -> str:
    st = Path(p).stat()
    key = (str(Path(p).resolve()), st.st_size, st.st_mtime_ns)
    if key in _HASHES:
        return _HASHES[key]
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    if len(_HASHES) > 512:
        _HASHES.clear()
    _HASHES[key] = h.hexdigest()[:16]
    return _HASHES[key]


def stem_files(d: Path) -> list:
    """A stem folder's audio files: FLAC (current) or WAV (older caches)."""
    return [p for p in d.glob("*") if p.suffix.lower() in (".flac", ".wav") and ".part" not in p.name]


ORIGIN = "origin.json"   # a stem set's record, beside its files (core/origin.py): a set has no other record


def _stems_root() -> Path:
    return path("cache_dir") / "stems"


def _set_of(d: Path) -> str:
    """A stem set's id here: its folder under cache/stems, with forward slashes ("<song>/<model>/karaoke_<model>")."""
    try:
        return Path(d).resolve().relative_to(_stems_root().resolve()).as_posix()
    except (OSError, ValueError):
        return Path(d).name


def write_origin(d: Path, audio: Path, model: str, overlap: int, files) -> dict | None:
    """The record of a stem set just made (core/origin.py): made now, on this PC, for whoever the work is for; from the
    song (its folder) and the audio it was run on (a stem of another set for a karaoke or de-reverb pass, whose record's
    id it names); the model with its pinned SHA-256; each file's SHA-256. Never fails a separation."""
    from . import fsutil, origin
    try:
        item = _set_of(d)
        inp = None
        try:
            if (Path(audio).parent / ORIGIN).is_file():
                inp = origin.id_of(json.loads((Path(audio).parent / ORIGIN).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            inp = None
        o = origin.now("stems", item=item, source={"song": item.split("/")[0], "input": file_hash(audio), "input_origin": inp},
                       engine={"separator": "audio-separator", "model": model,
                               "model_sha256": SEPARATOR_SHA256.get(f"separator/{model}"), "overlap": int(overlap)},
                       files=[origin.file_fact(f, Path(f).stem) for f in sorted(files, key=lambda p: Path(p).name)])
        fsutil.write_text(Path(d) / ORIGIN, json.dumps(o, indent=1))
        return o
    except Exception as e:   # noqa: BLE001 - a set without one gets one, recorded later, at a start
        print(f"origin (stems): not recorded now: {type(e).__name__}: {e}", flush=True)
        return None


def backfill_origin() -> int:
    """Once per stem set: a set made before records were kept gets an origin.json, recorded later: its song (the folder
    it is in) and its folder's name, nothing else (who it was made for and with what aren't in any record). A set is a
    folder holding two or more stems (one alone is a cut-off pass's leftover); links and junctions aren't followed;
    a folder with an origin.json, readable or not, is left as it is. -> how many sets were given one."""
    from . import fsutil, origin
    root = _stems_root()
    n = 0

    def walk(d: str):
        nonlocal n
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            return
        for e in entries:
            try:
                if not e.is_dir(follow_symlinks=False) or e.is_junction():
                    continue
            except OSError:
                continue
            here = Path(e.path)
            if len(stem_files(here)) >= 2 and not (here / ORIGIN).exists():
                item = _set_of(here)
                o = origin.later("stems", by={"who": "unknown"}, item=item, made=None,
                                 source={"song": item.split("/")[0]}, engine={"folder": here.name})
                try:
                    if not (here / ORIGIN).exists():
                        fsutil.write_text(here / ORIGIN, json.dumps(o, indent=1))
                        n += 1
                except OSError:
                    pass
            walk(e.path)
    if root.is_dir():
        walk(str(root))
    if n:
        print(f"origin (stems): recorded later for {n} stem sets", flush=True)
    return n


def to_flac(wav: Path) -> Path:
    """Re-encode a 24-bit stem as FLAC: the same samples, about half the size (stems were 3.5 GB of 12).
    Float stems (not what audio-separator writes here) are left as they are, since FLAC has no float format."""
    import soundfile as sf
    try:
        info = sf.info(str(wav))
        if info.subtype not in ("PCM_24", "PCM_16"):
            return wav
        x, sr = sf.read(str(wav), dtype="int32")
        flac = wav.with_suffix(".flac")
        tmp = wav.with_suffix(".part.flac")
        sf.write(str(tmp), x, sr, subtype=info.subtype, format="FLAC")
        tmp.replace(flac)
        wav.unlink()
        return flac
    except Exception:   # noqa: BLE001 - a WAV works too
        return wav


def audio_seconds(p: Path) -> float:
    import soundfile as sf
    try:
        return sf.info(str(p)).duration
    except Exception:  # mp3 etc. that soundfile can't read: ask librosa (ffmpeg/audioread)
        import librosa
        return librosa.get_duration(path=str(p))


class StemSeparator:
    """Keeps one audio-separator instance per model loaded, so repeat runs skip model load."""

    def __init__(self):
        self._loaded: dict[str, object] = {}
        self.work_dir = path("cache_dir") / "_work"
        self.model_dir = path("models_dir") / "separator"

    def _get(self, model: str):
        if model not in self._loaded:
            place_model_list()   # never fetched from GitHub
            try:   # the model's files first, from its pinned sources, with the progress said (rc-fix4)
                fetch_model(model, _say_download(model))
            except InterruptedError as e:   # Cancel or Stop during the download: that, never a second download
                from .jobs import Cancelled
                raise Cancelled() if str(e) == "cancel" else Stopped()
            except Exception as e:   # noqa: BLE001 - audio-separator still tries its own download
                print(f"Couldn't download {MODEL_SAY.get(model, model)} ahead ({type(e).__name__}: {e}); "
                      "the separator will try its own source.", flush=True)
            import importlib
            importlib.import_module("audio_separator.separator.separator").tqdm = _QuietBar
            from audio_separator.separator import Separator
            from audio_separator.separator.architectures import mdxc_separator
            mdxc_separator.tqdm = _quiet_tqdm
            with timed("separate.load_model", model=model):
                s = Separator(
                    log_level=logging.ERROR,
                    model_file_dir=str(self.model_dir),
                    output_dir=str(self.work_dir),
                    output_format="WAV",
                    use_autocast=SEP["use_autocast"] and CONFIG["gpu"]["fp16"],
                    use_native_fp16=SEP["use_native_fp16"] and CONFIG["gpu"]["fp16"],
                    mdxc_params={
                        "segment_size": SEP["segment_size"],
                        "override_model_segment_size": False,
                        "batch_size": SEP["batch_size"],
                        "overlap": QUALITY[SEP["quality"]],
                        "pitch_shift": 0,
                    },
                )
                s.load_model(model_filename=model)
            self._loaded[model] = s
        return self._loaded[model]

    def run(self, audio: Path, model: str, cache_dir: Path, overlap: int, progress=None) -> dict[str, Path]:
        """Separate `audio` with `model`; returns {stem name (lowercase): wav path}. Cached."""
        cached = {p.stem: p for p in stem_files(cache_dir)} if cache_dir.exists() else {}
        if len(cached) == 1:   # every model writes 2 stems: one alone is a leftover from an interrupted run
            for p in cached.values():
                p.unlink(missing_ok=True)
            cached = {}
        if cached:
            if timing.VERBOSE:
                print(f"[cache] {model} -> {cache_dir}")
            return cached

        sep = self._get(model)
        if _stop is not None and _stop():   # Stop pressed while the model loaded: don't start this pass
            raise Stopped()
        sep.model_instance.overlap = overlap  # read per call, so no reload needed
        shutil.rmtree(self.work_dir, ignore_errors=True)
        self.work_dir.mkdir(parents=True)
        dur = audio_seconds(audio)
        global _progress
        _progress = progress
        try:
            with timed("separate.run", model=model, overlap=overlap, audio_seconds=round(dur, 1)):
                outputs = sep.separate(str(audio))
        finally:
            _progress = None

        cache_dir.mkdir(parents=True, exist_ok=True)
        named = []
        for out in outputs:
            out = Path(out)
            if not out.is_absolute():  # returns bare filenames despite its docstring
                out = self.work_dir / out
            # audio-separator names files "<input>_(<Stem>)_<model>.wav"
            stem = out.stem.split("_(")[-1].split(")")[0].lower() if "_(" in out.stem else out.stem.lower()
            named.append((stem, out))
        if len({stem for stem, _ in named}) < len(named):   # two outputs naming one stem: one at a time, the last kept
            stems = {}
            for stem, out in named:
                dest = cache_dir / f"{stem}.wav"
                shutil.move(str(out), dest)
                stems[stem] = to_flac(dest)
            write_origin(cache_dir, audio, model, overlap, stems.values())
            return stems
        for stem, out in named:
            shutil.move(str(out), cache_dir / f"{stem}.wav")
        # the pass's stems encoded side by side (perf2: libFLAC lets go of the GIL; a 4-minute pair 1.8 -> 0.9 s), all
        # done before the pass returns, as before
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=max(1, min(4, len(named)))) as pool:
            done = list(pool.map(to_flac, [cache_dir / f"{stem}.wav" for stem, _ in named]))
        write_origin(cache_dir, audio, model, overlap, done)   # where the set came from (core/origin.py)
        return {stem: f for (stem, _), f in zip(named, done)}


LEAD_MISSING_DB = 25.0   # a karaoke lead this far under its backing (RMS) is no lead: two singers in harmony


def lead_missing(lead: Path, backing: Path) -> bool:
    """The karaoke split found no lead: its lead stem is (nearly) silent while the backing sings. Two voices in
    harmony all the way (a duet) look like backing vocals to it (phase 22: The Sound of Silence's lead stem was
    digital silence, -164 dB, against -24 dB of backing)."""
    return _rms_db(lead) < _rms_db(backing) - LEAD_MISSING_DB


def _rms_db(p: Path) -> float:
    """A stem's RMS in dB over its first files.MAX_AUDIO_S, read in blocks (never the whole of a long upload in memory)."""
    import numpy as np
    import soundfile as sf
    from . import files
    total, n = 0.0, 0
    sr = sf.info(str(p)).samplerate
    for blk in sf.blocks(str(p), blocksize=1 << 16, dtype="float32", always_2d=True, frames=int(files.MAX_AUDIO_S * sr)):
        total += float(np.square(blk, dtype=np.float64).sum())
        n += blk.size
    return 20 * np.log10(np.sqrt(total / max(n, 1)) + 1e-9)


def separate(audio: Path, dereverb: bool | None = None, karaoke: bool | None = None,
             separator: StemSeparator | None = None, quality: str | None = None,
             progress=None, one_voice_if_no_lead: bool = False, stop=None) -> dict[str, Path]:
    """Full separation stage. Returns paths for 'vocals' (the vocal to convert),
    'instrumental', and optionally 'backing' (backing vocals, to mix back in).
    stop: a Stop check (never Pause): true -> Stopped is raised within one chunk (the user: "the stop has to be a
    stop"; an 83-minute rally video took minutes to notice a Stop checked only between files)."""
    global _stop
    _stop = stop
    try:
        return _separate(audio, dereverb, karaoke, separator, quality, progress, one_voice_if_no_lead)
    finally:
        _stop = None


def _separate(audio, dereverb, karaoke, separator, quality, progress, one_voice_if_no_lead) -> dict[str, Path]:
    """separate() without the stop wiring.
    one_voice_if_no_lead (covers): when the karaoke split finds no lead (a duet, lead_missing), the whole vocal is the
    lead and there's no backing. Training leaves it off: a duet's blended voices aren't one person's clips."""
    audio = Path(audio).resolve()
    if not audio.exists():
        raise FileNotFoundError(f"Song not found: {audio}")
    dereverb = SEP["dereverb"] if dereverb is None else dereverb
    karaoke = SEP["karaoke"] if karaoke is None else karaoke
    separator = separator or StemSeparator()
    quality = quality or SEP["quality"]
    if quality not in QUALITY:
        raise ValueError(f"Unknown separation quality '{quality}' (use fast, high or max)")
    ov = QUALITY[quality]
    sfx = "" if quality == "high" else f"_{quality}"  # "high" keeps the original cache layout

    root = path("cache_dir") / "stems" / file_hash(audio)
    # progress weights per pass (the karaoke/dereverb passes run on the vocal stem only)
    steps = ["main"] + (["karaoke"] if karaoke else []) + (["dereverb"] if dereverb else [])
    weights = {"main": 1.0, "karaoke": 0.5, "dereverb": 0.5}
    total_w = sum(weights[x] for x in steps)

    def step_cb(name):
        before = sum(weights[x] for x in steps[:steps.index(name)])
        return (lambda f: progress((before + f * weights[name]) / total_w, name)) if progress else None
    with timed("separate.total", file=audio.name, dereverb=dereverb, karaoke=karaoke, quality=quality):
        main = separator.run(audio, SEP["vocal_model"], root / (Path(SEP["vocal_model"]).stem + sfx), ov,
                              step_cb("main"))
        # vocal-only models name the remainder "other" (or similar) instead of "instrumental"
        inst = main.get("instrumental") or next(v for k, v in main.items() if k != "vocals")
        result = {"vocals": main["vocals"], "instrumental": inst}

        if karaoke:  # lead vs backing vocals, run on the vocal stem
            k = separator.run(result["vocals"], SEP["karaoke_model"],
                              root / (Path(SEP["vocal_model"]).stem + sfx) / ("karaoke_" + Path(SEP["karaoke_model"]).stem), ov,
                              step_cb("karaoke"))
            if not (one_voice_if_no_lead and lead_missing(k["vocals"], k["instrumental"])):
                result["vocals"], result["backing"] = k["vocals"], k["instrumental"]
            # else: no lead to be found (a duet): the whole vocal is converted as one voice, with no backing stem

        if dereverb:  # dry lead vocal converts more cleanly
            parent = result["vocals"].parent
            d = separator.run(result["vocals"], SEP["dereverb_model"],
                              parent / ("dereverb_" + Path(SEP["dereverb_model"]).stem), ov,
                              step_cb("dereverb"))
            # anvuew's model outputs "noreverb" and "reverb" stems
            result["vocals"] = d.get("noreverb") or next(v for k, v in d.items() if k != "reverb")
            if d.get("reverb"):
                result["reverb"] = d["reverb"]  # what was removed; used to put a matching amount back
    return result


def main():
    ap = argparse.ArgumentParser(description="Separate a song into vocals and instrumental.")
    ap.add_argument("song", type=Path)
    ap.add_argument("--dereverb", action="store_true", default=None)
    ap.add_argument("--karaoke", action="store_true", default=None, help="split lead from backing vocals")
    ap.add_argument("--quality", choices=list(QUALITY), help="fast | high | max")
    a = ap.parse_args()
    try:
        stems = separate(a.song, a.dereverb, a.karaoke, quality=a.quality)
    except FileNotFoundError as e:
        sys.exit(str(e))
    for k, v in stems.items():
        print(f"{k:13s} {v}")


if __name__ == "__main__":
    main()
