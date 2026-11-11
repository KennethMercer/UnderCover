"""Does a voice model actually sound like the person? Measured, not guessed from its name or metadata.

Test: take phrases spoken by OTHER people in clips of the target (interviewers, hosts), convert them with
the model, and compare speaker fingerprints (WeSpeaker) of the result with the target's real voice. A good
model turns an interviewer into the target; a poor or mislabelled one doesn't. Each phrase is shifted by whole
octaves toward the target's pitch first, since fingerprints are partly pitch-sensitive. The other speakers'
own similarity to the target (before conversion) is the baseline.

The other voices must always be there (rc-fix7: a person whose best clips are solo speeches had none, and the check
failed with "no other voices to test against"). The clips' own other speakers come first, when there are enough; else
the Readers (the bundled Kokoro voices, 4 men and 4 women) read 8 fixed sentences, made once and kept. Measured
2026-10-21 on three people and five voices: the Readers' phrases gave the same verdict as real interviewers' on all 15
pairs, scores within 0.06 (own voices 0.80 / 0.65 / 0.67 / 0.69 good, every other one bad).
"""
import hashlib
import math
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass

import numpy as np


@dataclass
class Quality:
    voice: str
    score: float        # mean cosine similarity of converted phrases to the target (0..1)
    baseline: float     # the same phrases before conversion
    phrases: int
    seconds: float
    verdict: str        # good | weak | bad
    target_hz: float | None = None   # the real person's median speaking pitch (picks the cover's octave)
    low: float | None = None         # bootstrap 90% lower bound of `score` (few phrases = wide range)
    pitch_cents: float | None = None # median pitch error of the conversion vs the intended melody
    content: float | None = None     # mean HuBERT cosine, input vs output (how much of the words survive)
    test: str = "speech"             # speech | sung (singers: other singers converted, vs their singing voice) |
                                     # readers (the Readers' phrases converted, vs their speech)

    def to_json(self):
        return asdict(self)


GOOD, WEAK = 0.45, 0.30   # same scale as the training match threshold (same speaker ~> 0.5)
LOW_OK = 0.40             # ...and the bootstrap lower bound must clear this (a lucky mean of 3 phrases isn't a pass)
MAX_CENTS = 50.0          # a voice that can't hold pitch (cracks, wrong notes) fails regardless of likeness
# Singers are tested on singing: other singers' vocals (songs in the library) converted, compared with the person's
# SUNG voice. Measured 2026-10-10 on one singer, 12 phrases from 6 songs: his voices 0.59-0.64, another singer's
# model 0.39, speech-trained voices 0.10-0.21, unconverted singers 0.36. Singing shares a lot
# (the baseline is high), so a pass also needs a clear margin over it.
SUNG_GOOD, SUNG_LOW_OK, SUNG_WEAK, SUNG_MARGIN = 0.50, 0.45, 0.40, 0.15
# Under WEAK: "rough", a voice that's only a little like them, still used for a first cover rather than hours of training
# (the user, 2026-11-10: "only train a new voice on the one shot if there really are no remotely qualified models"). On
# speech every wrong-person check here sits at about 0 (-0.06..0.00), the weakest quick cover heard was 0.32: the floor is
# half-way, and the voice must have moved the phrases toward the person (over the unconverted baseline). On singing the
# score can't tell another singer (0.39) from the person's own speech voice (0.10-0.21), so only silence and a voice that
# can't hold the melody are refused there; the search's name match is the evidence (the maintainers' notes,
# oneshot-fastest). Margins only tighten once rough covers have been heard.
ROUGH, ROUGH_MARGIN, SUNG_ROUGH, ROUGH_CENTS = 0.15, 0.10, 0.10, 100.0


def usable(q) -> str | None:
    """A check's result (a Quality or its JSON) as the one-shot uses it: "good", "weak", "rough", or None (wrong person,
    broken, silent, or can't hold the melody: never used)."""
    g = q if isinstance(q, dict) else q.to_json()
    verdict, score = g.get("verdict"), g.get("score")
    if verdict == "good":
        return verdict
    cents = g.get("pitch_cents")
    if verdict not in ("weak", "bad") or not isinstance(score, (int, float)) or (cents is not None and cents > ROUGH_CENTS):
        return None   # (a voice that can't hold the melody isn't used, whatever its likeness)
    if verdict == "weak":
        return verdict
    if g.get("test") == "sung":
        return "rough" if score >= SUNG_ROUGH else None
    return "rough" if score >= ROUGH and score - (g.get("baseline") or 0.0) >= ROUGH_MARGIN else None


def sung_tests(person: str, max_phrases: int = 8, max_seconds: float = 45.0) -> list:
    """Other singers' phrases (3-7 s, 16 kHz) from the separated songs in the library, never the person's own
    songs; two per song, spread over up to 6 songs, same picks every time (comparable across training saves)."""
    import json
    import re
    import soundfile as sf
    from ..core.config import path
    from .project import _resample16
    words = [w for w in re.findall(r"\w+", person.lower()) if len(w) > 2]
    picked, total = [], 0.0
    for d in sorted((path("cache_dir") / "stems").iterdir()) if (path("cache_dir") / "stems").exists() else []:
        meta = path("uploads_dir") / f"{d.name}.json"
        try:
            title = json.loads(meta.read_text(encoding="utf-8")).get("title", "") if meta.exists() else ""
        except (OSError, ValueError):
            title = ""
        if words and any(w in title.lower() for w in words):
            continue   # their own song: not a test of turning someone else into them
        vocals = sorted([p for p in d.rglob("vocals.*") if p.suffix.lower() in (".flac", ".wav")],
                        key=lambda p: (-len(p.parts), str(p)))   # deepest = lead only (FLAC since 2026-10-10)
        if not vocals:
            continue
        try:
            x, sr = sf.read(str(vocals[0]), dtype="float32")
        except (OSError, RuntimeError):
            continue
        for seg in _sung_segments(_resample16(x if x.ndim == 1 else x.mean(1), sr)):
            picked.append(seg)
            total += len(seg) / 16000
        if len(picked) >= max_phrases or total >= max_seconds:
            break
    return picked[:max_phrases]


def _sung_segments(x16: np.ndarray, n: int = 2, lo: float = 3.0, hi: float = 7.0) -> list:
    """n continuous sung stretches (lo-hi s), from the long ones but not the very longest (often a held outro)."""
    hop = 800   # 50 ms
    rms = np.sqrt(np.convolve(x16 ** 2, np.ones(hop) / hop, "same")[::hop] + 1e-12)
    on = rms > rms.max() * 10 ** (-30 / 20)
    out, i = [], 0
    while i < len(on):
        if not on[i]:
            i += 1
            continue
        j = i
        while j < len(on) and (on[j] or on[j:j + 6].any()):   # bridge gaps under 0.3 s
            j += 1
        if (j - i) * hop / 16000 >= lo:
            out.append(x16[i * hop: i * hop + int(min((j - i) * hop / 16000, hi) * 16000)])
        i = j
    out.sort(key=len, reverse=True)
    return out[len(out) // 4: len(out) // 4 + n] if len(out) > n else out


# The Readers' test: 8 Readers (American and British, men and women), one fixed conversational sentence each, so every
# check made with them is made on the same phrases. A new set (other voices or lines) needs a new READERS_TEST.
READERS_TEST = 1
READER_LINES = [
    ("am_michael", "Well, I think that's the question a lot of people have been asking for a while now."),
    ("am_fenrir", "So tell me, what was it like the first time you walked out onto that stage?"),
    ("bm_george", "We talked about this last week, and honestly, I still don't know what to make of it."),
    ("bm_fable", "It's been a long road, but here we are, and I want to thank everyone who came tonight."),
    ("af_heart", "Let me ask you something before we move on to the next part of the show."),
    ("af_bella", "That's a fair point, and I'd love to hear more about how you got there."),
    ("bf_emma", "People forget how much work goes into something like this behind the scenes."),
    ("af_nicole", "Now, before we get into all that, let's take a quick look back at where it started."),
]
MIN_OTHERS = 4   # fewer of the clips' own other speakers than this: the Readers' phrases instead


def reader_phrases() -> list:
    """The Readers' 8 phrases (16 kHz), read once by the bundled Kokoro and kept in cache_dir/voicecheck; [] when the
    Readers can't run (their model missing: the check then says it has nothing to test with)."""
    from ..core.config import path
    from .project import _resample16
    f = path("cache_dir") / "voicecheck" / f"readers-{READERS_TEST}.npz"
    try:
        with np.load(f) as z:
            out = [z[f"p{i}"] for i in range(len(READER_LINES))]
        if all(len(x) > 16000 for x in out):
            return out
    except (OSError, ValueError, KeyError):
        pass
    try:
        from ..core import readers
        if not readers.ready():
            return []
        out = [_resample16(readers.synth(line, reader), readers.SR) for reader, line in READER_LINES]
    except Exception:   # noqa: BLE001 - no Readers here: no test, said by the caller
        return []
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp.npz")
        np.savez(tmp, **{f"p{i}": x for i, x in enumerate(out)})
        tmp.replace(f)
    except OSError:
        pass   # made again next time
    return out


def test_phrases(proj, max_phrases: int = 8, max_seconds: float = 45.0):
    """(test phrases, target reference vector, kind) from a prepared project. Singers (a sung reference exists):
    other singers' singing vs their sung voice; everyone else: other speakers in their clips vs their speech, or the
    Readers' phrases when the clips have fewer than MIN_OTHERS (kind "readers": the same thresholds as speech)."""
    import soundfile as sf
    from .project import _resample16
    emb = proj.load_embeddings()
    if "speaker:sung" in emb:
        tests = sung_tests(proj.person or proj.name, max_phrases, max_seconds)
        if len(tests) >= 4:
            ref = emb["speaker:sung"]
            return tests, ref / (np.linalg.norm(ref) + 1e-9), "sung"
    ref = emb.get(f"speaker:{proj.reference.get('cluster')}")
    if ref is None:
        return [], None, "speech"
    others = sorted([p for p in proj.phrases if p.reason == "other speaker" and 2.0 <= p.dur <= 8.0 and p.score < 0.2],
                    key=lambda p: -p.dur)
    ref = ref / (np.linalg.norm(ref) + 1e-9)
    if len(others) < MIN_OTHERS and (readers := reader_phrases()):   # (too few to pick from: none read for nothing)
        return readers, ref, "readers"
    picked, total = [], 0.0
    used_sources: dict = {}
    for p in others:   # spread over sources and speakers
        if used_sources.get(p.source, 0) >= 3:
            continue
        x, sr = sf.read(str(proj.clip_path(p.id)), dtype="float32")
        picked.append(_resample16(x if x.ndim == 1 else x.mean(1), sr))
        used_sources[p.source] = used_sources.get(p.source, 0) + 1
        total += p.dur
        if len(picked) >= max_phrases or total >= max_seconds:
            break
    if len(picked) < MIN_OTHERS:   # (spread over sources, 3 each at most: still too few)
        readers = reader_phrases()
        if readers:
            return readers, ref, "readers"
    return picked, ref, "speech"


# The input side of a check, kept (perf2): every check converts the same test phrases (a training's saves, a one-shot's
# candidates), and what doesn't depend on the voice was worked out again each time: the person's pitch from up to 16
# clips, and per phrase its pitch track, its speaker fingerprint and its HuBERT features. Kept by what they're made
# from: the phrase's samples (a hash), a clip's file (path, inode, mtime, size), the models (the converter's own
# objects, and its precision). Values are handed out as copies; at most INPUT_KEEP values (a one-shot's 8 phrases take
# 24), on the CPU: the features as HuBERT gave them (fp16 on the GPU), under 1 MB a phrase.
INPUT_KEEP = 32
_INPUT: OrderedDict = OrderedDict()
_RANGE: OrderedDict = OrderedDict()
_INPUT_LOCK = threading.Lock()


def _kept(memo: OrderedDict, key, make):
    with _INPUT_LOCK:
        if key in memo:
            memo.move_to_end(key)
            return memo[key]
    value = make()   # (outside the lock: two threads may both make it, and get the same)
    with _INPUT_LOCK:
        memo[key] = value
        while len(memo) > INPUT_KEEP:
            memo.popitem(last=False)
    return value


def _model_token(model) -> str:
    """A model object's own name for the memo keys: an object's id() can be reused once a converter is freed and made
    again (Low profile does that), a token set on the object can't."""
    tok = getattr(model, "_uc_memo_token", None)
    if tok is None:
        import uuid
        tok = uuid.uuid4().hex
        try:
            model._uc_memo_token = tok
        except AttributeError:   # (an object that takes no attributes: kept by nothing, worked out each time)
            return uuid.uuid4().hex
    return tok


def _digest(x: np.ndarray) -> bytes:
    x = np.ascontiguousarray(x, dtype=np.float32)
    return hashlib.blake2b(x.tobytes(), digest_size=16).digest() + len(x).to_bytes(8, "little")


def _phrase_f0(rmvpe, x: np.ndarray) -> np.ndarray:
    f = _kept(_INPUT, ("f0", _model_token(rmvpe), _digest(x)), lambda: rmvpe.infer_from_audio(x, thred=0.03))
    return np.array(f)


def _phrase_embed(embedder, x: np.ndarray) -> np.ndarray:
    # (every SpeakerEmbedder loads the same model file: kept by that file, so a one-shot's checks share their prints)
    key = ("emb", type(embedder).__name__, getattr(embedder, "model_key", None) or id(embedder), _digest(x))
    return np.array(_kept(_INPUT, key, lambda: embedder.embed(x)))


def _phrase_hubert(converter, x: np.ndarray):
    import torch
    dt = torch.float16 if converter.half else torch.float32

    def make():
        with torch.no_grad():
            return converter.hubert.extract(torch.from_numpy(x).to(converter.device, dt)[None], "v2")[0].cpu()
    a = _kept(_INPUT, ("hubert", _model_token(converter.hubert), str(converter.device), dt, _digest(x)), make)
    return a.to(converter.device, copy=True).float()   # (a copy, also on the CPU; fp16 -> fp32 is exact: the same numbers)


def target_pitch(proj, rmvpe, n: int = 8) -> float | None:
    r = target_range(proj, rmvpe, n)
    return r[1] if r else None


def target_range(proj, rmvpe, n: int = 16) -> list | None:
    """[p5, median, p95] pitch (Hz) of the person's best kept phrases (their singing, for singers). Kept by the clips'
    files (a clip re-cut or added changes the key) and the pitch model."""
    import os
    import soundfile as sf
    from .project import _resample16
    kept = sorted([p for p in proj.training_phrases() if p.dur >= 2], key=lambda p: -p.score)[:n]
    paths = [proj.clip_path(p.id) for p in kept]
    try:
        stamps = tuple((str(f), st.st_ino, st.st_mtime_ns, st.st_size) for f in paths for st in (os.stat(f),))
    except OSError:
        stamps = None   # (a clip gone: read as before, and nothing kept)

    def make():
        f0s = []
        for f in paths:
            x, sr = sf.read(str(f), dtype="float32")
            f = rmvpe.infer_from_audio(_resample16(x if x.ndim == 1 else x.mean(1), sr), thred=0.03)
            f0s.append(f[f > 0])
        f = np.concatenate(f0s) if f0s else np.zeros(0)
        return [round(float(np.percentile(f, q)), 1) for q in (5, 50, 95)] if len(f) > 50 else None
    if stamps is None:
        return make()
    r = _kept(_RANGE, (_model_token(rmvpe), stamps), make)
    return list(r) if r else None


def check(voice: str, proj, converter, embedder, tests: tuple | None = None) -> Quality:
    """tests: a fixed (phrases, ref, kind) from test_phrases, so a training run compares its saves on the same test."""
    from ..core.engine.convert import Settings
    from .project import _resample16
    phrases, ref, kind = tests or test_phrases(proj)
    if not phrases or ref is None:
        raise ValueError("no test phrases (the clips had only one speaker, and the Readers couldn't read)")
    import torch
    tgt_hz = target_pitch(proj, converter.rmvpe)
    sims, base, cents, content, secs = [], [], [], [], 0.0
    for x in phrases:
        f0_in = _phrase_f0(converter.rmvpe, x)
        f = f0_in[f0_in > 0]
        shift = 12 * round(math.log2(tgt_hz / float(np.median(f)))) if tgt_hz and len(f) > 20 else 0
        shift = float(np.clip(shift, -24, 24))
        out, sr = converter.convert(x, voice, Settings(pitch=shift))
        if not np.isfinite(out).all() or np.abs(out).max() < 1e-3:
            sims.append(0.0)
            continue
        o16 = _resample16(out, sr)
        sims.append(float(embedder.embed(o16) @ ref))
        base.append(float(_phrase_embed(embedder, x) @ ref))
        secs += len(x) / 16000
        # pitch: did it sing the intended melody? (frames voiced in both)
        f0_out = converter.rmvpe.infer_from_audio(o16, thred=0.03)
        n = min(len(f0_in), len(f0_out))
        both = (f0_in[:n] > 0) & (f0_out[:n] > 0)
        if both.sum() > 20:
            want = f0_in[:n][both] * 2 ** (shift / 12)
            cents.append(float(np.median(np.abs(1200 * np.log2(f0_out[:n][both] / want)))))
        # content: are the words still there? (HuBERT features of input vs output, frame by frame)
        dt = torch.float16 if converter.half else torch.float32
        a = _phrase_hubert(converter, x)
        with torch.no_grad():
            b = converter.hubert.extract(torch.from_numpy(o16).to(converter.device, dt)[None], "v2")[0].float()
        m = min(len(a), len(b))
        content.append(float(torch.nn.functional.cosine_similarity(a[:m], b[:m], dim=1).mean()))
    score = float(np.mean(sims))
    rng = np.random.default_rng(0)
    boots = [float(np.mean(rng.choice(sims, len(sims)))) for _ in range(1000)] if len(sims) > 1 else [score]
    low = float(np.percentile(boots, 5))
    pc = float(np.median(cents)) if cents else None
    if kind == "sung":
        margin = score - (float(np.mean(base)) if base else 0.0)
        verdict = ("good" if score >= SUNG_GOOD and low >= SUNG_LOW_OK and margin >= SUNG_MARGIN
                   else "weak" if score >= SUNG_WEAK else "bad")
    else:
        verdict = ("good" if score >= GOOD and low >= LOW_OK else "weak" if score >= WEAK else "bad")
    if verdict == "good" and pc is not None and pc > MAX_CENTS:
        verdict = "weak"   # sounds like them but can't hold the melody
    return Quality(getattr(voice, "name", voice), round(score, 3), round(float(np.mean(base)) if base else 0.0, 3), len(phrases), round(secs, 1), verdict,
                   round(tgt_hz, 1) if tgt_hz else None, round(low, 3), round(pc, 1) if pc is not None else None,
                   round(float(np.mean(content)), 3) if content else None, kind)
