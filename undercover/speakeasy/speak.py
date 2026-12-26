"""SpeakEasy: text -> Kokoro reads it (tts.py) -> one of our voices turns the Reader into the person (the shared RVC
converter, core.gpu.MODELS). Long text goes sentence by sentence: each one is written as soon as it's made, so the
page starts playing after the first while the rest are made (Kokoro reads the next sentence on the CPU while the
GPU converts this one).

Results live in output/speech/: <name>.wav (+ .mp3) and <id>.json describing it (text, voice, Reader, speed, ...).
SafeHouse lists, renames and deletes them through this file. A speech job is short GPU work like a cover: never paused.
"""
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

import numpy as np
import soundfile as sf

from ..core import fsutil, guest, jobs, manifest, origin, platform, trash, tray
from ..core.config import CONFIG, path
from ..core.files import file_url
from ..core.jobs import Cancelled
from ..core.cadence import engine_info, pack_engine, pack_ready
from ..core.voices import ModelError, get_voice
from ..doubleagent import service
from . import tags, tts

MAX_CHARS = 50_000   # about 2 hours of speech
SEED = 1234          # a reading's first seed (sentence k: SEED + k): the same text reads the same; "read it again" draws another
SPEEDS = (0.7, 1.4)
# Pace is made, not stretched (phase 4c): time-stretching the finished audio sounded slurred ("drunk"). A cadence voice
# reads slower or faster through the engine's own settings plus the person's own pauses scaled; Kokoro reads at that
# speed itself. Measured 2026-10-11 on a 5-sentence passage (tools/research/pace4c.py): slower -15% / -11% (two
# speaking voices), faster +23% / +7%, nothing stretched. The user picks by ear (samples in the maintainers' notes, phase4c).
PACES = {
    "slower": {"label": "Slower", "cfg_weight": 0.15, "exaggeration": 0.4, "gap": 1.35, "kokoro": 0.85},
    "natural": {"label": "Natural", "cfg_weight": None, "exaggeration": None, "gap": 1.0, "kokoro": 1.0},
    "faster": {"label": "Faster", "cfg_weight": 0.6, "exaggeration": 0.6, "gap": 0.75, "kokoro": 1.15},
}


def pace_of(pace: str | None, speed: float | None = None) -> str:
    """The pace asked for; pages from before phase 4c send a speed instead."""
    if pace in PACES:
        return pace
    s = float(speed or 1.0)
    return "slower" if s < 0.95 else "faster" if s > 1.05 else "natural"


@jobs.register_user_error
class SpeakError(Exception):
    """Something the user can fix (no text, unknown voice, ...): shown as-is."""


def speech_dir() -> Path:
    d = path("output_dir") / "speech"
    d.mkdir(parents=True, exist_ok=True)
    return d


def parts_dir(job_id: str) -> Path:
    """Sentences as they're made (cache/previews/, so old ones are cleaned up after a day like previews)."""
    return path("cache_dir") / "previews" / f"speech_{job_id}"


# ---------------------------------------------------------------- plan: which Reader, which pitch

def plan(voice: str, reader: str = "auto", speed: float = 1.0, nudge: float = 0.0, cadence=None, pace: str | None = None,
         v=None) -> dict:
    """How a voice will read: with the person's cadence when the voice has one (and cadence isn't False), else the
    Reader (auto-picked from the voice's speaking pitch unless chosen) and the pitch shift that puts the Reader's
    speech at the person's speaking pitch (+ nudge semitones). v: the voice itself (a staged import isn't listed yet)."""
    v = v or get_voice(voice)
    sp = service.speaking_pitch(v)
    pack = service.cadence_pack(v)
    pace = pace_of(pace, speed)
    pc = PACES[pace]
    if pack and cadence is not False and pack_ready(pack.get("engine", "chatterbox"), pack.get("engine_pin")):
        eng = pack_engine(pack)   # a Chatterbox-family pack reads with the default of them, or the engine its voice is pinned to
        info = engine_info(eng)
        # pitched where the person talks in the pack's own reference clip, not the training data's median (rallies, shouting)
        return {"voice": v.name, "mode": "cadence", "engine": eng, "engine_name": info["name"],
                "ref_rate": pack.get("pace_ref_rate") if info.get("pace_by_ref") else None,   # its pace, calibrated (phase 23)
                "rtf": info["rtf"], "person": (v.extra or {}).get("person") or pack.get("project"),
                "reader": None, "auto": True, "reader_label": None, "reader_hz": None,
                "target_hz": service.speech_target(v, pack), "target_low": sp and sp["low"],
                "pitch_from": "their cadence's reference clip" if pack.get("speak_hz") else sp and sp["how"],
                "pitch": float(nudge or 0), "nudge": float(nudge or 0), "speed": 1.0, "pace": pace,
                "pack_nudge": service.reading_nudge(pack),   # the pack's own pitch fix (phase 12), under the user's
                "cfg_weight": pc["cfg_weight"] or pack.get("cfg_weight"), "exaggeration": pc["exaggeration"] or pack.get("exaggeration"),
                "tempo": float(pack.get("tempo") or 1.0), "gap_s": round(float(pack.get("gap_s") or 0.4) * pc["gap"], 3),
                "para_gap_s": round(float(pack.get("para_gap_s") or 0.8) * pc["gap"], 3), "has_cadence": True}
    auto = reader in (None, "", "auto")
    if not auto and reader not in tts.READERS:
        raise SpeakError(f"Unknown Reader '{reader}'.")
    r = tts.pick_reader(sp and sp["hz"], sp and sp["low"], vote=service.print_vote(v), accent=(v.extra or {}).get("accent")) \
        if auto else reader
    pitch = (tts.pitch_for(r, sp["hz"]) if sp else 0.0) + float(nudge or 0)
    return {"voice": v.name, "mode": "reader", "reader": r, "auto": auto, "reader_label": tts.READERS[r][0],
            "reader_hz": tts.READERS[r][1][1], "target_hz": sp and sp["hz"], "target_low": sp and sp["low"],
            "pitch_from": sp and sp["how"], "pitch": float(np.clip(pitch, -24, 24)), "nudge": float(nudge or 0),
            "speed": float(np.clip(pc["kokoro"] if pace != "natural" or speed in (None, 1, 1.0) else speed, *SPEEDS)),
            "pace": pace, "gap_scale": pc["gap"], "rtf": 3.0, "has_cadence": bool(pack)}


def voices() -> list[dict]:
    """Every voice with what SpeakEasy needs to list it (group, likeness, kind, auto Reader, cadence status)."""
    from ..core.voices import listed_voices, voice_info
    out = []
    for v in listed_voices():
        ex = v.extra or {}
        try:
            p = plan(v.name, v=v)   # (the voice in hand: by name, each one re-listed every voice)
        except Exception:
            continue
        out.append({"name": v.name, **voice_info(v), "likeness": ex.get("likeness"),
                    "person": ex.get("person"), "kind": ("speech" if ex.get("from_speech") else "singing") if ex.get("trained")
                    else ("singing" if ex.get("person_range") and not ex.get("person_range_speech") else None),
                    "undertrained": service.undertrained(v), "cadence": service.cadence_status(v),
                    "reader": p["reader"], "reader_label": p["reader_label"], "pitch": p["pitch"],
                    "target_hz": p["target_hz"], "target_low": p["target_low"], "pitch_from": p["pitch_from"]})
    out.sort(key=lambda x: (not x["trained"], x["name"]))
    return out


def readers() -> list[dict]:
    return [{"id": k, "label": lab, "hz": f0[1], "grade": g, "auto": k in tts.AUTO} for k, (lab, f0, g) in tts.READERS.items()]


# ---------------------------------------------------------------- making speech

def _level(y: np.ndarray, rms_db: float = -20.0, peak: float = 0.89) -> np.ndarray:
    """The same loudness for every sentence, peaks under -1 dBFS (core.cadence.render.level: DoubleAgent's A/B
    readings are levelled the same way, so they sound as they would here)."""
    from ..core.cadence import render
    return render.level(y, rms_db, peak)


def _loaded(conv, v):
    """The converter's copy of a listed voice; a staged one (an import before it's listed) is loaded from its folder."""
    from ..core.engine.convert import LoadedVoice
    from ..core.voices import voices_dir
    if Path(v.dir).parent == voices_dir():
        return conv.voice(v.name)
    return LoadedVoice(v, conv.device, conv.half)


def _read_ahead(sents: list, synth, q: "queue.Queue", stop: threading.Event):
    """The Reader's thread: each sentence read (synth(text) -> audio) into q, as (audio, seconds), or the error that
    ended it. It never waits on a full queue past `stop`: after a Stop or an error the job thread has left, nothing
    reads q, and a plain put would hold this thread for good (one more per Stop)."""
    def put(item) -> bool:
        while not stop.is_set():
            try:
                q.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False
    try:
        for s in sents:
            if stop.is_set():
                return
            t = time.perf_counter()
            a = synth(s["text"])
            if not put((a, time.perf_counter() - t)):
                return
    except BaseException as e:   # handed to the job thread
        put(e)


def render_line(job, v) -> tuple[np.ndarray, int]:
    """The voice's preview line (core.voicepreview), read exactly as SpeakEasy reads anything with this voice, and not
    saved as a speech. Registered with core.voicepreview by the app."""
    from ..core import voicepreview
    r = make_speech(job, voicepreview.line_for(v), v.name, save=False, v=v)
    return r["y"], r["sr"]


def make_speech(job, text: str, voice: str, reader: str = "auto", speed: float = 1.0, nudge: float = 0.0,
                cadence=None, pace: str | None = None, save: bool = True, v=None, seed: int = SEED) -> dict:
    """The speech job: sentences out as they're made (events with a URL each), then the finished WAV + MP3.
    save=False (a voice's preview line): nothing is saved or listed and nothing downloads; -> {y, sr}. v: the voice
    itself, when it isn't listed yet."""
    from scipy.signal import resample_poly
    from ..core import gpu
    from ..core.engine.convert import Settings
    text = (text or "").strip()
    if not text:
        raise SpeakError("Type or paste something to say first.")
    if len(text) > MAX_CHARS:
        raise SpeakError(f"That's {len(text):,} characters; SpeakEasy reads up to {MAX_CHARS:,} at a time (about two hours). "
                         "Split it into parts.")
    p = plan(voice, reader, speed, nudge, cadence, pace, v=v)
    # the text's directions ([pause], [louder], ... and a cadence engine's own tags the ear passed) become fields
    known = tags.engine_tags(p.get("engine")) if p["mode"] == "cadence" else frozenset()
    sents, unknown, held = tags.directions(raw := tts.sentences(text), known)
    p = {**p, "known_tags": sorted(known), "unknown_tags": unknown, "held_tags": held, "seed": int(seed),
         "not_english": tags.not_english(raw)}
    if not sents:
        raise SpeakError("SpeakEasy reads English only, and nothing in that text is." if p["not_english"]
                         else "There's nothing to read in that text.")
    if p["mode"] == "cadence":
        return _make_cadence(job, text, sents, p, save)
    t0 = time.perf_counter()
    job.push(stage="reading", frac=0.0, message="Getting ready", plan=p, sentences=[s["text"] for s in sents], start_after=1,
             total_left=eta_seconds(text, p))   # from the engine's measured speed
    if not tts.ready() and not save:
        raise SpeakError("The speech model isn't here (setup installs it): Repair in SafeHouse puts it back.")
    if not tts.ready():
        job.push(stage="reading", frac=0.0, message="Downloading the speech model (about 340 MB, once)")
        tts.kokoro(lambda f, d, t: job.push(stage="reading", frac=0.0, message=f"Downloading the speech model: {d / 1e6:.0f} of {t / 1e6:.0f} MB")
                   if t else None)
    conv = gpu.MODELS.converter
    lv = _loaded(conv, v) if v is not None else conv.voice(p["voice"])
    sr = lv.tgt_sr
    settings = Settings(pitch=p["pitch"])
    vv = v or get_voice(p["voice"]) if p.get("target_hz") and any(s.get("pitch_st") for s in sents) else None
    pdir = parts_dir(job.id)
    pdir.mkdir(parents=True, exist_ok=True)

    # Kokoro (CPU) reads ahead in its own thread while the GPU converts
    q: "queue.Queue" = queue.Queue(maxsize=3)
    stop = threading.Event()
    threading.Thread(target=_read_ahead, args=(sents, lambda text: tts.synth(text, p["reader"], p["speed"]), q, stop),
                     daemon=True, name="kokoro").start()

    pieces, made, t_tts, t_rvc = [], 0.0, 0.0, 0.0
    try:
        for i, s in enumerate(sents):
            while True:
                if job.cancel:
                    raise Cancelled()
                try:
                    item = q.get(timeout=0.5)
                    break
                except queue.Empty:
                    continue
            if isinstance(item, BaseException):
                raise item
            a, dt = item
            t_tts += dt
            t = time.perf_counter()
            if len(a) < tts.SR // 20:   # nothing readable in it (just symbols)
                y = np.zeros(0, np.float32)
            else:
                a16 = resample_poly(a, 2, 3).astype(np.float32)   # 24 kHz -> 16 kHz
                st = s.get("pitch_st") and (service.held_pitch(vv, p["target_hz"], s["pitch_st"]) if vv else s["pitch_st"])
                y, _ = conv.convert(a16, lv, Settings(pitch=p["pitch"] + st) if st else settings)   # [higher]: in the voice's range
                y = _level(np.nan_to_num(y), -20.0 + (s.get("gain_db") or 0.0))   # ([louder]: still under -1 dBFS)
            t_rvc += time.perf_counter() - t
            gap = np.zeros(int(sr * (s["hold"] if s.get("hold") is not None else s["pause"] * p.get("gap_scale", 1.0))), np.float32)
            y = np.concatenate([np.zeros(int(sr * (s.get("lead") or 0.0)), np.float32), y, gap])   # (lead: a [pause] first)
            f = pdir / f"s{i:04d}.wav"
            sf.write(str(f), y, sr, subtype="PCM_16")
            pieces.append(y)
            made += len(y) / sr
            el = time.perf_counter() - t0
            left = el / (i + 1) * (len(sents) - i - 1)
            job.push(stage="speaking", frac=round((i + 1) / len(sents), 3), index=i, of=len(sents), url=file_url(f),
                     seconds=round(len(y) / sr, 2), made=round(made, 1), left=round(left, 1), total_left=round(left, 1),
                     message=f"Sentence {i + 1} of {len(sents)} ready")
    except BaseException:
        stop.set()
        shutil.rmtree(pdir, ignore_errors=True)
        raise
    if not save:
        shutil.rmtree(pdir, ignore_errors=True)
        return {"y": np.concatenate(pieces) if pieces else np.zeros(sr, np.float32), "sr": sr}
    job.push(stage="saving", frac=1.0, message="Saving")
    item = _save(np.concatenate(pieces) if pieces else np.zeros(sr, np.float32), sr, text, p,
                 {"total": round(time.perf_counter() - t0, 2), "reader": round(t_tts, 2), "voice": round(t_rvc, 2)}, job.id)
    return item


START_AFTER = 3   # cadence engines read slower than realtime: playback starts once this many sentences are ready


def cadence_pieces(sents: list) -> list:
    """The pieces the cadence engine reads, one request each: a sentence's comma clauses when [speakeasy] clause_split is
    on, a very short sentence joined to its neighbour."""
    from ..core.cadence import render
    if (CONFIG.get("speakeasy") or {}).get("clause_split"):
        sents = render.split_clauses(sents)
    return render.join_short(sents)


class PieceClock:
    """The time left while a speech is read, piece by piece (rc-fix10, the friend's PC: "about 10 min" on a paste the
    engine read in a few; a run-on here said 1222 s after two pieces against 130 s planned). The old way divided the
    time so far by the pieces made, the engine's start and the pace calibration included, and multiplied by the
    pieces left. Now: the planned seconds a word (this PC's measured speed) until pieces are measured; from the second
    piece on (the first carries the start) the measured speed blends in over five pieces, as a training's epochs do
    (rc-eta). The job says it by its usual rule: it counts down, and rises only slowly."""

    def __init__(self, words: list, per_word: float, overhead: float):
        self.words, self.per_word, self.overhead = [max(1, w) for w in words], per_word, overhead
        self.last = None   # when the last piece was made
        self.rates: list = []   # each measured piece's seconds a word, all its costs in (the engine reads one ahead,
        self.n = 0              # so a piece's own costs overlap the next one's reading: measured, not added up)

    def done(self, i: int, now: float) -> float:
        """Piece i is made: -> seconds left for the pieces after it."""
        if self.last is not None:   # (piece i's own time, from the one before it)
            self.rates.append(max(0.0, now - self.last) / self.words[i])
            self.n += 1
        self.last = now
        w = min(1.0, self.n / 5)
        rest = self.words[i + 1:]
        planned = sum(rest) * self.per_word + len(rest) * self.overhead
        return w * sum(rest) * self.measured(1) + (1 - w) * planned if self.rates else planned

    def measured(self, least: int = 3) -> float | None:
        """The median measured seconds a word (one slow piece, a long listen-back, doesn't make the rest slow)."""
        if len(self.rates) < least:
            return None
        xs = sorted(self.rates)
        return xs[len(xs) // 2]


SPEED_FILE = "speak_speed.json"   # cache/: the cadence engines' measured seconds a word, by engine (and listen-back)
PIECE_S = 0.5          # a piece's own cost besides its words, before this PC has measured a speech (listen-back's ear,
                       # the RVC finish: mostly while the engine reads the next piece; quiet GPU, 2026-10-24)
CALIBRATE_S = 10.0     # a pack's pace calibration, once per pack and engine (the cold start and it: about 27 s, Agent Smoke)


def _speed_key(p: dict) -> str:
    from ..core import lowprofile
    from . import listenback
    return lowprofile.speed_key(f"{p.get('engine')}{'+lb' if listenback.settings().get('listen_back') else ''}")


def per_word(p: dict) -> tuple[float, float]:
    """(seconds a word, seconds a piece) for this engine: this PC's measured speed (the median of the last speeches,
    a piece's own costs in it), else the engine's own: about 3 words a second of speech at its realtime factor,
    listen-back's re-reads on top, and PIECE_S a piece."""
    from . import listenback
    try:
        xs = sorted(json.loads((path("cache_dir") / SPEED_FILE).read_text(encoding="utf-8")).get(_speed_key(p), []))
    except (OSError, ValueError):
        xs = []
    if xs:
        return xs[len(xs) // 2], 0.0
    base = (1 / 3.0) / max(float(p.get("rtf") or 1.0), 0.05)
    return base * (LISTEN_BACK if listenback.settings().get("listen_back") else 1.0), PIECE_S


def _record_speed(p: dict, sec_per_word: float):
    d = {}
    try:
        d = json.loads((path("cache_dir") / SPEED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    k = _speed_key(p)
    d[k] = (d.get(k, []) + [round(sec_per_word, 4)])[-12:]
    try:
        fsutil.write_text(path("cache_dir") / SPEED_FILE, json.dumps(d))
    except OSError:
        pass


WARMING = {"job": None}   # the warm-up job queued or running (one at a time)


def warm_engines() -> set:
    """The engines the voices' speech packs read with, here (the ones a first speech would load)."""
    from ..core.cadence import pack_ready, reading_engine
    from ..core.voices import listed_voices
    out = set()
    for v in listed_voices():
        pack = service.cadence_pack(v)
        if pack and pack_ready(pack.get("engine", "chatterbox"), pack.get("engine_pin")):
            out.add(reading_engine(pack.get("engine"), pack.get("engine_pin")))
    return out


def warm_up(job):
    """The speech engine ready before anyone asks (1.0.1: the first speech of a session took about a minute longer
    than it said): each engine the speech packs read with loaded in the worker, and every pack's one-off pace
    calibration done. Gives way to any other GPU work at once (the worker's load is ended, a calibration stops
    between its readings), except that a speech waiting for the engine lets its load finish (it needs that engine:
    ending the load would only start it again cold); the worker stops by itself when idle (cadence idle_minutes),
    and the next opening of SpeakEasy warms it again."""
    from ..core import jobs as J
    from ..core.cadence import client
    from ..core.voices import listed_voices

    def busy():
        return job.cancel or not J.GPU_QUEUE.empty()

    def busy_but_speech():
        return job.cancel or any(getattr(j, "kind", None) != "speech" for j, _ in list(J.GPU_QUEUE.queue))

    def check():
        if busy():
            raise Cancelled()
    for eng in sorted(warm_engines()):
        check()
        job.push(stage="warming", frac=0.2, message="Getting the speech engine ready")
        client.WORKER.call("load", engine=eng, timeout=900, cancel=busy_but_speech)
    for v in listed_voices():
        check()
        if service.cadence_pack(v) and service.pace_needs_calibration(v):
            job.push(stage="warming", frac=0.6, message="Getting the speech engine ready: matching a voice's pace, once")
            service.calibrate_pace(v, check)


def queue_warm_up() -> bool:
    """A warm-up GPU job, when there's anything to warm and none is queued or running. -> True when queued."""
    import os
    from ..core import jobs as J
    from ..core.cadence import client
    if os.environ.get("UNDERCOVER_NO_BACKFILL"):   # (smoke's sandbox, the page's call too: the queue as its checks left it)
        return False
    w = WARMING["job"]
    if (w is not None and not w.finished) or client.WORKER.running() or not warm_engines():
        return False
    job = J.Job("speakwarm", title="Getting the speech engine ready")
    J.JOBS[job.id] = job
    WARMING["job"] = job

    def run(j):
        try:
            warm_up(j)
            j.finish("done", message="The speech engine is ready")
        except (Cancelled, client.WorkerError):   # (other GPU work came first, or the engine wouldn't load: the
            j.finish("done", message="Getting the speech engine ready gave way to other work")   # first speech loads it)
        finally:   # (background work: it leaves the job feed two minutes after, as the preview backfill's jobs do)
            threading.Timer(120, lambda: J.JOBS.pop(j.id, None)).start()
    J.GPU_QUEUE.put((job, run))
    return True


def start_warm_up():
    """At the server's start: the warm-up once the server is idle (the preview backfill's rules: nothing queued or
    running, nothing held, no Storage move, no full-screen game)."""
    import os
    from ..core import voicepreview
    if os.environ.get("UNDERCOVER_NO_BACKFILL"):   # (smoke's sandbox: its checks expect the queue as they left it)
        return

    def loop():
        for _ in range(60):   # (an hour of looking, once a minute)
            time.sleep(60)
            try:
                if voicepreview.idle():
                    queue_warm_up()
                    return
            except Exception:   # noqa: BLE001 - never stops the server
                return
    threading.Thread(target=loop, daemon=True, name="speakwarm").start()


def _make_cadence(job, text: str, sents: list, p: dict, save: bool = True) -> dict:
    """The person's cadence: the engine reads each sentence (worker process, one sentence ahead), the voice's RVC
    model makes it their exact timbre, and their own gap between sentences follows."""
    from ..core import gpu
    from ..core.cadence import WorkerError, render
    t0 = time.perf_counter()
    from . import listenback
    lb = listenback.settings()
    sents = cadence_pieces(sents)   # (comma clauses when asked; a sentence of a word or two read with its neighbour)
    v = get_voice(p["voice"])
    if service.pace_needs_calibration(v):   # once per pack and engine: its natural pace is matched to the person's own
        job.push(stage="reading", frac=0.0, message="Matching their pace (once, about a minute)")

        def _stop():
            if job.cancel:
                raise Cancelled()
        service.calibrate_pace(v, _stop)
        v = get_voice(p["voice"])
    if "speak_hz" not in service.cadence_pack(v):   # a pack made before its clip's pitch was measured: once, kept
        try:
            service.remember_speak_hz(v, gpu.MODELS.converter.rmvpe)
            v = get_voice(p["voice"])
            p = {**p, "target_hz": service.speech_target(v, service.cadence_pack(v)),
                 "pack_nudge": service.reading_nudge(service.cadence_pack(v))}
        except Exception:   # noqa: BLE001 - it reads at the voice's own pitch as before, and tries again next time
            v = get_voice(p["voice"])
    pack = {**service.cadence_pack(v), "cfg_weight": p["cfg_weight"], "exaggeration": p["exaggeration"]}   # the pace
    ref = render.paced_ref(service.cadence_ref(v), pack.get("pace_ref_rate") if engine_info(p["engine"]).get("pace_by_ref") else None)
    job.push(stage="reading", frac=0.0, message="Getting ready", plan=p, sentences=[s["text"] for s in sents],
             start_after=min(START_AFTER, len(sents)), total_left=eta_seconds(text, p))
    conv = gpu.MODELS.converter
    lv = conv.voice(p["voice"])
    sr = lv.tgt_sr
    pdir = parts_dir(job.id)
    pdir.mkdir(parents=True, exist_ok=True)
    tempo = float(p["tempo"] or 1.0)   # no stretching: pace comes from generation (PACES)
    ahead = 2   # requests in the worker at once: it reads the next sentence while this one is converted

    def progress(msg, done=0, total=0):
        job.push(stage="reading", frac=0.0, message=msg)
    clock = PieceClock([len(s["text"].split()) for s in sents], *per_word(p))
    reqs: list = []
    pieces, made, t_tts, t_rvc, t_lb = [], 0.0, 0.0, 0.0, 0.0
    pitch_hist: list = []   # each sentence's offset from the person's pitch (an engine that reads off it, Turbo)
    from ..core import lowprofile
    pacer = lowprofile.Pacer()   # (Low profile: a pause after each sentence, in proportion to its work)
    try:
        for i, s in enumerate(sents):
            while len(reqs) < min(len(sents), i + ahead):
                k = len(reqs)
                reqs.append(render.request(sents[k]["text"], pack, ref, seed=p["seed"] + k, progress=progress if k == 0 else None))
            fut, wav = reqs[i]
            t = time.perf_counter()
            try:
                render.client.wait(fut, cancel=lambda: job.cancel)
            except WorkerError as e:
                if job.cancel:   # (ended by its own Stop: said as a Stop)
                    raise Cancelled()
                raise SpeakError(str(e))
            t_tts += time.perf_counter() - t
            if lb["listen_back"]:   # hear the reading back and mend what the ear would catch (listenback.py)
                entry = {"job": job.id, "voice": p["voice"], "sentence": i, "text": s["text"]}
                try:
                    wav = listenback.review(s["text"], wav, pack, ref, p["seed"] + i, tts.pick_reader(p["target_hz"]), entry,
                                            known=frozenset(p["known_tags"]), cancel=lambda: job.cancel)
                except Cancelled:
                    raise
                except Exception as e:   # noqa: BLE001 - the reading as it came is still good to use
                    entry["error"] = f"{type(e).__name__}: {e}"
                listenback.write_log(entry)
                t_lb += entry.get("seconds", 0.0)
            if job.cancel:
                raise Cancelled()
            t = time.perf_counter()
            lift = service.held_pitch(v, p["target_hz"], s["pitch_st"]) if s.get("pitch_st") else 0.0   # [higher] / [lower]
            y, _ = render.finish(wav, lv, conv, p["target_hz"], tempo=tempo, nudge=p["nudge"] + p.get("pack_nudge", 0.0) + lift,
                                 engine=p.get("engine"), history=pitch_hist)
            y = _level(y, -20.0 + (s.get("gain_db") or 0.0))   # ([louder] / [softer]: still under -1 dBFS)
            t_rvc += time.perf_counter() - t
            pacer.tick()
            pause = 0.0 if s["pause"] == 0 else (p["para_gap_s"] if s["pause"] >= 0.5 else p["gap_s"])
            if s.get("hold") is not None:   # a written [pause]: exactly that
                pause = s["hold"]
            y = np.concatenate([np.zeros(int(sr * (s.get("lead") or 0.0)), np.float32), y,   # (lead: a [pause] first)
                                np.zeros(int(sr * pause), np.float32)])
            f = pdir / f"s{i:04d}.wav"
            sf.write(str(f), y, sr, subtype="PCM_16")
            pieces.append(y)
            made += len(y) / sr
            left = clock.done(i, time.perf_counter())
            # the time it says rises only slowly; but once two pieces are measured, a time left found a quarter or more
            # short is said at once (rc-fix10: held at "5 s" for five minutes while listen-back re-read every piece)
            shown = job._left[0] if job._left else None
            honest = clock.n >= 2 and shown is not None and left > max(shown * 1.25, shown + 10)
            job.push(stage="speaking", frac=round((i + 1) / len(sents), 3), index=i, of=len(sents), url=file_url(f),
                     seconds=round(len(y) / sr, 2), made=round(made, 1), left=round(left, 1), left_est=round(left, 1),
                     new_work=honest, message=f"Sentence {i + 1} of {len(sents)} ready")
        if clock.measured():   # this PC's speed, for the next speech's first estimate
            _record_speed(p, clock.measured())
    except BaseException:
        if job.cancel:   # Stop: the sentence the worker reads ahead is ended too, not left to finish (rc-fix10)
            render.client.WORKER.abort("speech stopped")
        for fut, wav in reqs:   # what the worker still makes is thrown away when it arrives
            fut.add_done_callback(lambda _f, wav=wav: Path(wav).unlink(missing_ok=True))
        shutil.rmtree(pdir, ignore_errors=True)
        raise
    if not save:
        shutil.rmtree(pdir, ignore_errors=True)
        return {"y": np.concatenate(pieces) if pieces else np.zeros(sr, np.float32), "sr": sr}
    job.push(stage="saving", frac=1.0, message="Saving")
    return _save(np.concatenate(pieces) if pieces else np.zeros(sr, np.float32), sr, text, p,
                 {"total": round(time.perf_counter() - t0, 2), "reader": round(t_tts, 2), "voice": round(t_rvc, 2), "listen": round(t_lb, 2)}, job.id)


def _title(text: str, n: int = 6) -> str:
    words = re.findall(r"[\w'’-]+", text)
    return " ".join(words[:n]) + ("…" if len(words) > n else "") if words else "Speech"


def _safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip().strip(".")[:120]


def _save(y: np.ndarray, sr: int, text: str, p: dict, seconds: dict, job_id: str) -> dict:
    d = speech_dir()
    sid = uuid.uuid4().hex[:10]
    title = _title(text)
    from ..core.voices import label_of
    stem = _safe(f"{title.rstrip('…')} ({label_of(p['voice'])})") or sid   # the id stays in the record
    base = stem
    for k in range(2, 1000):
        if not any((d / f"{stem}{ext}").exists() for ext in (".flac", ".wav", ".mp3")):
            break
        stem = f"{base} {k}"
    wav = d / f"{stem}.flac"   # lossless (phase 24: about half a WAV); older speech keeps its .wav
    sf.write(str(wav), y, sr, subtype="PCM_16")
    mp3 = _mp3(wav)
    meta = {"id": sid, "title": title, "file": wav.name, "mp3": mp3.name if mp3 else None, "text": text,
            "voice": p["voice"], "reader": p["reader"], "reader_auto": p["auto"], "speed": p["speed"], "pitch": p["pitch"],
            "mode": p.get("mode", "reader"), "engine": p.get("engine"), "pace": p.get("pace"),
            "created": time.strftime("%Y-%m-%d %H:%M:%S"), "duration": round(len(y) / sr, 2), "sr": sr, "seconds": seconds,
            "job": job_id, "finished": round(time.time(), 3), "seed": p.get("seed", SEED),
            "directions_unknown": p.get("unknown_tags") or [],
            "directions_held": p.get("held_tags") or [], "not_english": int(p.get("not_english") or 0)}
    by = jobs.mark()   # whose it is: a guest's mark, written with the record
    if by:
        meta["by"] = by
    try:   # where it came from (core/origin.py); never fails the speech (one without gets one, recorded later, at a start)
        meta["origin"] = origin.now("speech", item=sid, source=_speech_source(meta), engine=_speech_engine(meta),
                                    files=[origin.file_fact(wav, "speech")])
    except Exception as e:   # noqa: BLE001
        tray.log(f"origin (speech): not recorded now: {type(e).__name__}: {e}")
    with LOCK:
        _claim(sid, meta)   # (its names were free: a description that still names one lost that file)
        fsutil.write_text(d / f"{sid}.json", json.dumps(meta, indent=1))
        try:
            roll_off(sid)   # the recent tray: the latest 15 stay (core/tray.py); never lets a failure here fail the speech
        except Exception as e:   # noqa: BLE001
            tray.log(f"roll-off (speech): failed, nothing removed: {type(e).__name__}: {e}")
    return _item(meta)


def _speech_source(m: dict) -> dict:
    """What a speech was made from, for its record: the voice (and its record's id), the Reader, the text's SHA-256
    (the text itself stays in the speech's own description)."""
    import hashlib
    vo = None
    try:
        vo = origin.id_of((get_voice(m.get("voice")).extra or {}).get("origin")) if m.get("voice") else None
    except Exception:   # noqa: BLE001 - a voice gone: no id
        vo = None
    text = m.get("text") if isinstance(m.get("text"), str) else ""
    return {"voice": m.get("voice"), "voice_origin": vo, "reader": m.get("reader"),
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None}


def _speech_engine(m: dict) -> dict:
    return {"mode": m.get("mode"), "engine": m.get("engine"), "reader": m.get("reader")}


def backfill_origin() -> int:
    """Once per speech: one saved before records were kept gets one, recorded later, from its description alone
    (core/origin.later): whose it is by its mark, its voice and Reader, when it finished. Only `origin` is added (the
    rewrite is checked to equal the old description plus the one key, and the file is read again just before it is
    written, so one that changed meanwhile waits for the next start); a description whose record doesn't read is left as
    it is. -> how many were given one."""
    from ..core import remote
    try:
        known = remote.guests()
    except Exception:   # noqa: BLE001 - a guest is then said by their mark only
        known = {}
    n = 0
    for f in sorted(speech_dir().glob("*.json")):
        if not re.fullmatch(r"[0-9a-f]{10}\.json", f.name):
            continue
        with LOCK:
            try:
                text = f.read_text(encoding="utf-8")
                m = json.loads(text)
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict) or m.get("id") != f.stem or "origin" in m:
                continue
            new = {**m, "origin": origin.later("speech", by=origin.by_mark(m, known), item=m["id"],
                                               source=_speech_source(m), engine=_speech_engine(m),
                                               made=origin.utc_of_epoch(m.get("finished")) or origin.utc_of_local(m.get("created")))}
            out = json.dumps(new, indent=1)
            back = json.loads(out)
            back.pop("origin")
            if back != m:   # never write anything but the one new key
                continue
            try:
                if f.read_text(encoding="utf-8") != text:
                    continue
                fsutil.write_text(f, out)
            except OSError:
                continue
            n += 1
    if n:
        tray.log(f"origin (speech): recorded later for {n} speech")
    return n


def _mp3(wav: Path) -> Path | None:
    try:
        exe = manifest.ffmpeg()
    except ModelError:   # (the mp3 is a convenience beside the wav: without ffmpeg there's none, and nothing fails)
        return None
    out = wav.with_suffix(".mp3")
    r = subprocess.run([exe, "-hide_banner", "-nostdin", "-y", "-i", str(wav), "-c:a", "libmp3lame", "-b:a", "192k", str(out)],
                       capture_output=True, **platform.TEXT, creationflags=platform.NO_WINDOW)
    return out if r.returncode == 0 and out.exists() else None


# ---------------------------------------------------------------- the saved results (SpeakEasy's Recent, SafeHouse)

LOCK = threading.RLock()   # every change to a speech's JSON file and the roll-off
COLD_ENGINE_S = 18.0   # the cadence engine (Chatterbox) loading in its worker, when it isn't running
COLD_EAR_S = 12.0      # listen-back's Whisper loading, when it isn't loaded
VOICE_S = 3.0          # the voice conversion's start (its models are usually loaded with the server)
LISTEN_BACK = 1.25     # measured: re-reads cost 1.25x as-now on a quiet GPU (listen-back handoff)


def start_cost(p: dict) -> tuple[float, str]:
    """(seconds, what) the first speech of a session spends before its first sentence, and nothing once the speech
    engine is warm (warm_up: 1.0.1, the first speech took about a minute longer than it said): the engine loading, the
    voice's one-off pace calibration, listen-back's ear loading. -> (0.0, "") when there's none."""
    if p.get("mode") != "cadence":
        return 0.0, ""
    from ..core.cadence import client
    from . import listenback
    t, what = 0.0, []
    w = WARMING["job"]
    if not client.WORKER.running() or (w is not None and not w.finished):   # (cold, or the warm-up still loading it)
        t += COLD_ENGINE_S
        what.append("the speech engine starts")
    try:
        if service.pace_needs_calibration(get_voice(p["voice"])):
            t += CALIBRATE_S
            what.append("it matches the voice's pace, once")
    except Exception:   # noqa: BLE001 - only the estimate
        pass
    if listenback.settings().get("listen_back") and listenback._ASR.get("model") is None:
        t += COLD_EAR_S
        what.append("listen-back's ear loads")
    return t, " and ".join(what)


def eta_seconds(text: str, p: dict) -> float:
    """How long making this speech takes (Internal Affairs m10: one sentence promised 0:05 was made in 39 s: the
    audio's length had been given as the time, and listen-back and the models' start weren't counted)."""
    from ..core.cadence import client
    if p.get("mode") == "cadence":   # (rc-fix10) the pieces it will read, by their words, at this PC's speed
        from . import listenback
        pieces = cadence_pieces(tts.sentences(text))
        pw, ps = per_word(p)
        t = sum(len(s["text"].split()) for s in pieces) * pw + len(pieces) * ps + VOICE_S
        return round(t + start_cost(p)[0], 1)
    audio = tts.seconds_estimate(text, p.get("speed") or 1.0)
    return round(audio / max(float(p.get("rtf") or 1.0), 0.05) + VOICE_S, 1)


def _item(m: dict) -> dict:
    d = speech_dir()
    wav, mp3 = d / m["file"], d / m["mp3"] if m.get("mp3") else None
    size = sum(f.stat().st_size for f in (wav, mp3) if f and f.exists())
    return {**{k: m.get(k) for k in ("id", "title", "text", "voice", "reader", "reader_auto", "speed", "pitch", "created",
                                      "duration", "seconds", "file", "mp3", "mode", "engine", "pace", "kept_at")},
            "directions_unknown": m.get("directions_unknown") or [], "directions_held": m.get("directions_held") or [],
            "not_english": int(m.get("not_english") or 0),
            "kept": bool(m.get("kept")), "url": file_url(wav), "mp3_url": file_url(mp3) if mp3 and mp3.exists() else None, "size": size,
            "format": wav.suffix[1:].upper() + (" + MP3" if mp3 and mp3.exists() else "")}


def _meta(sid: str) -> tuple[Path, dict]:
    """A speech found by its id: its description's file and what it says. One whose audio is another speech's now
    (`lost`, or the earlier of two that name one file) is not there any more."""
    if not re.fullmatch(r"[0-9a-f]{10}", sid or ""):
        raise LookupError("That speech isn't there any more.")
    f = speech_dir() / f"{sid}.json"
    try:
        m = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise LookupError("That speech isn't there any more.")
    if isinstance(m, dict) and (m.get("lost") or (isinstance(m.get("file"), str) and m["file"] and (speech_dir() / m["file"]).is_file()
                                                  and sid not in {x["id"] for x in _finished()})):
        raise LookupError("That speech isn't there any more.")
    return f, m


def _claim(sid: str, meta: dict):
    """The file names in `meta` have just been given to the speech sid (a new speech's free name, a rename to a free
    name, a speech back from the trash). Another description that names its audio had lost it, or the name wasn't
    free: its claim ends here, for good (`lost`). One that names only its mp3 loses just that name."""
    audio, mp3 = (os.path.normcase(n) if isinstance(n, str) and n else None for n in (meta.get("file"), meta.get("mp3")))
    mine = {n for n in (audio, mp3) if n}
    for f in speech_dir().glob("*.json"):
        if f.stem == sid:
            continue
        try:
            m = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(m, dict) or m.get("lost"):
            continue
        theirs = {k: os.path.normcase(m[k]) for k in ("file", "mp3") if isinstance(m.get(k), str) and m[k]}
        if theirs.get("file") in mine:
            m["lost"] = True
        elif theirs.get("mp3") in mine:
            m["mp3"] = None
        else:
            continue
        fsutil.write_text(f, json.dumps(m, indent=1))


def _finished() -> list[dict]:
    """The stored descriptions of every finished speech (its file is there), oldest first. One file, one speech: a
    description whose own audio went and whose file name a later speech has since been given is not a finished
    speech any more (the audio there is the later one's)."""
    out = []
    for f in speech_dir().glob("*.json"):
        try:
            m = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(m, dict) and re.fullmatch(r"[0-9a-f]{10}", m.get("id") or "") and (speech_dir() / m.get("file", "")).exists():
            out.append((m.get("created") or "", m.get("finished") or 0.0, m))
    out.sort(key=lambda x: x[:2])   # when it finished; `finished` breaks ties inside one second
    metas = [m for _, _, m in out]
    metas = [m for m in metas if not m.get("lost")]   # (noted when its file's name was given to another: _claim)
    last = {os.path.normcase(str(m.get("file"))): n for n, m in enumerate(metas)}
    return [m for n, m in enumerate(metas) if last[os.path.normcase(str(m.get("file")))] == n]


def files_for(mark) -> list:
    """The files of the speech made for the guest with this mark (core/guest.py's index is made from these)."""
    d, last = speech_dir(), {}   # (a file is the last speech's that names it, as its audio or as its mp3)
    for m in _finished():
        for n in (m.get("file"), m.get("mp3")):
            if isinstance(n, str) and n and Path(n).name == n:
                last[os.path.normcase(n)] = (m, d / n)
    return [f for m, f in last.values() if guest.may(m, mark)]


def dirs_for(mark) -> list:
    """The sentences kept for the page's player, of the speech made for the guest with this mark."""
    return [parts_dir(m["job"]) for m in _finished() if guest.may(m, mark) and re.fullmatch(r"\w+", m.get("job") or "")]


def list_speech(everything: bool = True) -> list[dict]:
    """Saved speech, newest first, each with `kept`, `kept_at` and `recent` (in the recent tray: the latest 15).
    everything=False: just the tray (SpeakEasy's Recent)."""
    metas = _finished()
    recent = {m["id"] for m in tray.in_trays(metas)}
    out = [{**_item(m), "recent": m["id"] in recent} for m in reversed(metas)]
    return out if everything else [x for x in out if x["recent"]]


def list_said(everything: bool = True) -> list[dict]:
    """The same for the owner's page, each with whose it is (core/guest.said)."""
    from ..core import remote
    metas = _finished()
    known, by = remote.guests(), {m["id"]: tray.whose(m) for m in metas}
    made = {m["id"]: m.get("origin") for m in metas}   # (where each came from: core/origin.said, the owner's lists only)
    return [{**x, **guest.said([by.get(x["id"], tray.NOBODY)], known), "made": origin.said(made.get(x["id"]), known)}
            for x in list_speech(everything)]


def list_speech_for(mark, everything: bool = True) -> list[dict]:
    """The same for a guest (sharing): their own speech only, `recent` their own tray. Nothing for anything but a mark."""
    mine = {m["id"] for m in guest.visible(_finished(), mark)}
    return [x for x in list_speech(everything) if x["id"] in mine]


def speech_for(mark, sid) -> dict:
    """A speech by its id for a guest: found only among the finished speech that is theirs. The owner's, another
    guest's and one that never was answer alike. For rename and keep: its id is acted on only after this."""
    for m in guest.visible(_finished(), mark):
        if m["id"] == sid:
            return _item(m)
    raise LookupError("That speech isn't there any more.")


def set_kept(sid: str, kept: bool) -> dict:
    """Send to SafeHouse (keep) or take back (unkeep): flags the speech; files don't move."""
    with LOCK:
        f, m = _meta(sid)
        if kept:
            m["kept"], m["kept_at"] = True, time.strftime("%Y-%m-%d %H:%M:%S")
        else:
            m.pop("kept", None)
            m.pop("kept_at", None)
        fsutil.write_text(f, json.dumps(m, indent=1))
        recent = {x["id"] for x in tray.in_trays(_finished())}
        return {**_item(m), "recent": m["id"] in recent}


def set_title(sid: str, name: str) -> dict:
    """The name a speech is listed under, and nothing else: its files keep the names they have (a guest's rename:
    no file moves and no file's name is chosen on their word)."""
    with LOCK:
        f, m = _meta(sid)
        name = _safe(name or "")
        if not name:
            raise SpeakError("Type a name.")
        m["title"] = name
        fsutil.write_text(f, json.dumps(m, indent=1))
        recent = {x["id"] for x in tray.in_trays(_finished())}
        return {**_item(m), "recent": m["id"] in recent}


def roll_off(new_id: str) -> str | None:
    """After the speech `new_id` was saved: the one leaver of its maker's tray, if any, goes when it isn't kept (a kept
    one just stays in SafeHouse). Returns the id of what went. See core/tray.py for why at most one, never a kept one,
    and a tray per person: a guest's leaver goes to the trash."""
    from ..core import remote, storage
    with LOCK:
        items = _finished()
        new = next((m for m in items if m.get("id") == new_id), None)
        why = tray.refusal(new, jobs.mark(), remote.current_marks)
        if why:
            tray.log(f"roll-off (speech): nothing removed after {str(new_id)[:40]!r}: {why}")
            return None
        mine = tray.whose(new)
        lv = tray.leaver(tray.of(items, mine))
        if lv is None:
            return None
        assert lv["id"] != new_id and not lv.get("kept"), "roll-off picked the new or a kept speech"
        if tray.whose(lv) != mine:
            tray.log(f"roll-off (speech): nothing removed after {new_id}: {lv.get('id')} is in another tray")
            return None
        who = jobs.running_afar() or (trash.marked() if mine is not None else None)
        if mine is not None and who is None:   # (a guest's leaver never goes for good, so with no one to name it stays)
            tray.log(f"roll-off (speech): nothing removed after {new_id}: a guest's speech leaves only for the trash")
            return None
        if mine is not None:
            _bin_speech(lv["id"], who)
            tray.log(f"roll-off (speech): {lv['id']} went to the trash (a guest's tray holds that guest's latest {tray.TRAY_SIZE})")
            return lv["id"]
        if who is not None:   # made room for by work asked from afar: to the trash, never for good (core/trash.py)
            _bin_speech(lv["id"], who)
            tray.log(f"roll-off (speech): {lv['id']} \"{lv.get('title')}\" went to the trash (the speech that took its "
                     f"place was asked from afar); the tray holds the latest {tray.TRAY_SIZE}")
            return lv["id"]
        d = speech_dir()
        files = [d / n for n in (lv.get("file"), lv.get("mp3"), f"{lv['id']}.json") if n]   # its JSON goes last
        dirs = [parts_dir(lv["job"])] if re.fullmatch(r"\w+", lv.get("job") or "") else []
        storage.remove_files(files, [d, path("cache_dir") / "previews"], dirs)   # refuses all, removing nothing, on any doubt
        tray.log(f"roll-off (speech): removed {lv['id']} \"{lv.get('title')}\" ({lv.get('file')}); "
                 f"the tray holds the latest {tray.TRAY_SIZE}")
        return lv["id"]


def get_speech(sid: str) -> dict:
    return _item(_meta(sid)[1])


def delete_speech(sid: str):
    """Asked from afar it goes to the trash (core/trash.py); at the PC it is for good."""
    return _bin_speech(sid) if trash.marked() is not None else _rm_speech(sid)


def _rm_speech(sid: str):
    """For good (the PC's)."""
    trash.never_afar("Deleting a speech")
    with LOCK:
        f, m = _meta(sid)
        for name in (m.get("file"), m.get("mp3")):
            if name:
                fsutil.retry(lambda name=name: (speech_dir() / name).unlink(missing_ok=True))
        f.unlink(missing_ok=True)
        if re.fullmatch(r"\w+", m.get("job") or ""):
            shutil.rmtree(parts_dir(m["job"]), ignore_errors=True)   # its sentences, kept for the page's player


def _bin_speech(sid: str, who: dict | None = None):
    """A speech deleted from afar: its audio and its description are moved to the trash. Its sentences in the working
    folder are re-made when needed, so they are removed. who: for the tray's roll-off under a job asked from afar."""
    with LOCK:
        f, m = _meta(sid)
        names = [n for n in (m.get("file"), m.get("mp3")) if isinstance(n, str) and n and Path(n).name == n]
        trash.take("speech", m.get("title") or "a speech", [speech_dir() / n for n in names] + [f],
                   {"id": sid, **({"by": m["by"]} if "by" in m else {})}, who=who)
        if re.fullmatch(r"\w+", m.get("job") or ""):
            d = parts_dir(m["job"])
            trash.allow(d)
            shutil.rmtree(d, ignore_errors=True)


def _trash_check(record: dict, parts: list) -> dict:
    sid = record.get("id")
    if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-f]{10}", sid):
        raise ValueError("it has no speech id")
    if (any(p["key"] != "output_dir" or p["dir"] or not re.fullmatch(r"speech/[^/]+", p["rel"]) for p in parts)
            or f"speech/{sid}.json" not in [p["rel"] for p in parts]):
        raise ValueError("its files aren't a speech's")
    by = record.get("by")   # (whose it was, for the room a guest's things take: its description is in the trash with it)
    return {"id": sid, **({"by": by} if jobs.is_mark(by) else {})}


def _trash_back(record: dict, places: list):
    """Its files are back at their names: nothing else names them now."""
    with LOCK:
        try:
            m = json.loads((speech_dir() / f"{record['id']}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(m, dict):
            _claim(record["id"], m)


trash.KINDS["speech"] = {"check": _trash_check, "free": lambda record: None, "back": _trash_back, "lock": LOCK}


def rename_speech(sid: str, name: str) -> dict:
    with LOCK:
        f, m = _meta(sid)
        name = _safe(name or "")
        if not name:
            raise SpeakError("Type a name.")
        d = speech_dir()
        moves = [(k, d / m[k], d / (name + Path(m[k]).suffix)) for k in ("file", "mp3") if m.get(k)]
        for _, old, new in moves:
            if new.exists() and new != old:
                raise SpeakError(f"There's already a file called \"{new.name}\".")
        done, held = [], None
        try:
            for k, old, new in moves:
                if old.exists():
                    held = old
                    fsutil.retry(lambda old=old, new=new: old.rename(new))
                    done.append((k, old, new))
        except OSError as e:   # (one file held open, a download of it: the speech and its files stay together, as they were)
            stuck = False
            for k, old, new in reversed(done):
                try:
                    fsutil.retry(lambda old=old, new=new: new.rename(old))
                except OSError:   # can't go back either: the record follows the file, so the speech still lists
                    m[k], stuck = new.name, True
            if stuck:
                _claim(sid, m)
                fsutil.write_text(f, json.dumps(m, indent=1))
            if isinstance(e, PermissionError):
                raise SpeakError(f"\"{held.name}\" is open somewhere (a download or a player?), so the speech "
                                 "keeps its name. Try again in a moment.")
            raise SpeakError(f"\"{held.name}\" couldn't be renamed ({e.strerror or type(e).__name__}), so the speech "
                             "keeps its name.")
        m["file"] = name + Path(m["file"]).suffix
        if m.get("mp3"):
            m["mp3"] = name + ".mp3"
        m["title"] = name
        _claim(sid, m)   # (the names were free: a description that still names one lost that file)
        fsutil.write_text(f, json.dumps(m, indent=1))
        return _item(m)


def storage() -> int:
    return sum(f.stat().st_size for f in speech_dir().iterdir() if f.is_file())
