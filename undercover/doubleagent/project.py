"""A voice-training project: sources -> clean phrases -> reference voice -> kept samples.

Layout (<cache_dir>/training/<name>/):
  project.json      sources, phrases (with scores, reasons, operator choices), reference, training state
  embeddings.npz    speaker embeddings per phrase (+ per-window minimum for mixed-speaker detection)
  raw/<src>.wav     downloaded or added audio (44.1 kHz mono)
  clips/<id>.flac   one phrase of separated, de-reverbed voice (44.1 kHz mono, 16-bit; lossless FLAC since phase 24,
                    0.44 of the WAV's size; a project's older <id>.wav clips are read as they are)
"""
import hashlib
import json
import uuid
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import numpy as np

from ..core.config import CONFIG, path
from ..core.files import MAX_AUDIO_S
from ..core.voices import ModelError, slug
from ..core.timing import timed
from .sources import Source

TCFG = CONFIG["training"]
CLIP_SR = 44100


def _replace(tmp: Path, dest: Path, tries: int = 50):
    """Atomic replace that survives Windows' sharing violation: os.replace fails while another thread
    (e.g. the web page polling the project) has the destination open, so retry for up to ~2.5 s."""
    for i in range(tries):
        try:
            tmp.replace(dest)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.05)


def projects_dir() -> Path:
    d = path("cache_dir") / "training"
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class Phrase:
    id: str
    source: str              # Source.id
    start: float             # seconds into the source audio
    dur: float
    score: float = 0.0       # similarity to the reference voice (cosine)
    mix: float = 1.0         # lowest similarity of any 3 s window (a second voice drags this down)
    music_db: float = -99.0  # leftover music/noise relative to the voice, dB
    clipped: bool = False
    reason: str = ""         # why it's left out automatically ("" = kept)
    choice: bool | None = None   # operator override: True keep, False remove, None automatic
    sung: bool = False       # matched the person's singing voice better than their speaking voice
    noise: float = -1.0      # spectral flatness of the loud frames (hiss, artifacts); -1 = not measured yet
    floor: float = 1.0       # dB of the quiet gaps against the loud frames (hiss fills them); 1.0 = not measured yet
    frozen: bool = False     # held out for the voice's frozen test (a singer's own sung phrases, 1.1): never trains

    @property
    def kept(self) -> bool:
        return self.choice if self.choice is not None else not self.reason


@dataclass
class Project:
    name: str
    person: str = ""
    mode: str = "speaking"
    created: str = ""
    sources: list = field(default_factory=list)     # [Source]
    phrases: list = field(default_factory=list)     # [Phrase]
    reference: dict = field(default_factory=dict)   # {cluster, clip, share, sources, confirmed}
    speakers: list = field(default_factory=list)    # [{cluster, clip, share, sources, minutes}]
    train: dict = field(default_factory=dict)       # trainer state (see trainer.py)

    # ------------------------------------------------------------ storage
    @property
    def dir(self) -> Path:
        return projects_dir() / self.name

    def save(self):
        d = asdict(self)
        d["sources"] = [s.to_json() if isinstance(s, Source) else s for s in self.sources]
        d["phrases"] = [asdict(p) if isinstance(p, Phrase) else p for p in self.phrases]
        from ..core import fsutil
        fsutil.write_text(self.dir / "project.json", json.dumps(d, indent=1))   # unique temp + fsync + retrying swap

    def save_train(self):
        """Write back only the training state, onto the latest saved project (under the lock), so edits made
        on the page meanwhile (samples, sources, reference) aren't overwritten by a long-running job."""
        with lock(self.name):
            cur = Project.load(self.name)
            cur.train = self.train
            cur.save()

    @classmethod
    def load(cls, name: str) -> "Project":
        f = projects_dir() / slug(name) / "project.json"
        if not f.exists():
            raise ModelError(f"No training project called '{name}'.")
        d = json.loads(f.read_text(encoding="utf-8"))
        d["sources"] = [Source(**s) for s in d.get("sources", [])]
        known = {f.name for f in fields(Phrase)}   # (a key from another version never stops the project loading)
        d["phrases"] = [Phrase(**{k: v for k, v in p.items() if k in known}) for p in d.get("phrases", [])]
        return cls(**d)

    @classmethod
    def create(cls, person: str, mode: str = "speaking", name: str | None = None) -> "Project":
        name = slug(name or person)
        if not name:
            raise ModelError("Type the name of the person whose voice you want.")
        base, n = name, 2
        while (projects_dir() / name).exists():
            name, n = f"{base}-{n}", n + 1
        p = cls(name=name, person=person.strip(), mode=mode, created=time.strftime("%Y-%m-%d %H:%M"))
        for sub in ("raw", "clips"):
            (p.dir / sub).mkdir(parents=True, exist_ok=True)
        p.save()
        return p

    def delete(self):
        """For good, at the PC. Asked from afar the project's folder goes to the trash (core/trash.py)."""
        from ..core import trash
        if trash.marked() is not None:
            trash.take("project", f"the training project {self.name}", [self.dir], {"name": self.name})
            return
        self._rm()

    def _rm(self):
        """For good (the PC's)."""
        from ..core import trash
        trash.never_afar("Deleting a training project")
        shutil.rmtree(self.dir, ignore_errors=True)

    def source(self, sid: str) -> Source:
        for s in self.sources:
            if s.id == sid:
                return s
        raise ModelError("That source isn't in this project.")

    def phrase(self, pid: str) -> Phrase:
        for p in self.phrases:
            if p.id == pid:
                return p
        raise ModelError("That sample isn't in this project.")

    def clip_path(self, pid: str) -> Path:
        """The phrase's clip: <id>.flac (new clips, and old ones made smaller), else an older <id>.wav."""
        d = self.dir / "clips"
        flac = d / f"{pid}.flac"
        if flac.exists():
            return flac
        wav = d / f"{pid}.wav"
        return wav if wav.exists() else flac

    # ------------------------------------------------------------ embeddings
    def _emb_file(self) -> Path:
        return self.dir / "embeddings.npz"

    def load_embeddings(self) -> dict:
        f = self._emb_file()
        if not f.exists():
            return {}
        with np.load(f) as z:
            return {k: z[k] for k in z.files}

    def save_embeddings(self, emb: dict):
        tmp = self.dir / "embeddings.tmp.npz"
        np.savez(tmp, **emb)
        _replace(tmp, self._emb_file())

    # ------------------------------------------------------------ summary
    def training_phrases(self) -> list:
        """The phrases a training uses: kept, from a ticked source (a phrase the user ticked by hand counts even in an
        unticked one). Unticking a source after its clips were cut takes them out (smallfix7: they used to train).
        A phrase frozen into the voice's test (frozen.freeze, a singer's own sung phrases) never trains: a candidate
        judged on it must not have learned it."""
        off = {s.id for s in self.sources if not s.selected}
        return [p for p in self.phrases if p.kept and not p.frozen and (p.choice is True or p.source not in off)]

    def kept_seconds(self) -> float:
        return sum(p.dur for p in self.training_phrases())

    def sung_seconds(self) -> float:
        return sum(p.dur for p in self.training_phrases() if p.sung)

    def from_speech(self) -> bool:
        """Mostly speech in the training data (the octave choice gives speech-trained voices extra headroom)."""
        return self.sung_seconds() < 0.5 * self.kept_seconds()

    def summary(self) -> dict:
        reasons: dict = {}
        for p in self.phrases:
            if not p.kept and p.choice is None:
                reasons[p.reason] = reasons.get(p.reason, 0) + 1
        return {"name": self.name, "person": self.person, "mode": self.mode, "created": self.created,
                "sources": len(self.sources), "ready_sources": sum(s.status == "ready" for s in self.sources),
                "phrases": len(self.phrases), "kept": len(self.training_phrases()),
                "kept_minutes": round(self.kept_seconds() / 60, 2), "sung_minutes": round(self.sung_seconds() / 60, 2),
                "target_minutes": TCFG["target_minutes"],
                "left_out": reasons, "reference": self.reference,
                "train": {k: v for k, v in self.train.items() if k not in ("history",)}}


def _trash_check(record: dict, parts: list) -> dict:
    name = record.get("name")
    if not isinstance(name, str) or not name or len(name) > 120:
        raise ValueError("it has no project name")
    if len(parts) != 1 or parts[0]["key"] != "cache_dir" or not parts[0]["dir"] or parts[0]["rel"] != f"training/{slug(name)}":
        raise ValueError("its files aren't a training project's")
    return {"name": name}


def _register_trash():
    from ..core import trash
    trash.KINDS["project"] = {"check": _trash_check, "free": lambda record: None, "back": lambda record, places: None}


_register_trash()


def list_projects() -> list[dict]:
    out = []
    for f in sorted(projects_dir().glob("*/project.json"), key=lambda f: -f.stat().st_mtime):
        try:
            out.append(Project.load(f.parent.name).summary())
        except Exception:
            continue
    return out


# ================================================================ phrase splitting and checks

def _frames_db(x: np.ndarray, sr: int, hop_s=0.01, win_s=0.03) -> np.ndarray:
    hop, win = int(sr * hop_s), int(sr * win_s)
    if len(x) < win:
        return np.full(1, -120.0)
    c = np.concatenate([[0.0], np.cumsum(x.astype(np.float64) ** 2)])
    starts = np.arange(0, len(x) - win + 1, hop)
    rms = np.sqrt((c[starts + win] - c[starts]) / win)
    return 20 * np.log10(rms + 1e-9)


def split_phrases(voice: np.ndarray, sr: int, max_len: float) -> list[tuple[int, int]]:
    """Split a separated voice track at pauses. Returns (start, end) sample ranges."""
    db = _frames_db(voice, sr)
    active = db[db > -70]
    if len(active) < 50:
        return []
    loud = np.percentile(active, 95)
    thr = max(-50.0, loud - 32.0)
    on = db > thr
    hop = int(sr * 0.01)
    min_gap = 30           # frames (300 ms) of quiet ends a phrase
    pad = 10               # keep 100 ms of air around each phrase
    spans, i, n = [], 0, len(on)
    while i < n:
        if not on[i]:
            i += 1
            continue
        j, quiet = i, 0
        while j < n and quiet < min_gap:
            quiet = 0 if on[j] else quiet + 1
            j += 1
        end = j - quiet
        spans.append((max(0, i - pad), min(n, end + pad)))
        i = j

    def cut(a, b):  # recursively split over-long spans at their quietest frame (middle 60%)
        if (b - a) * 0.01 <= max_len:
            return [(a, b)]
        lo, hi = a + int((b - a) * 0.2), a + int((b - a) * 0.8)
        m = lo + int(np.argmin(db[lo:hi]))
        return cut(a, m) + cut(m, b)

    out = []  # short spans are kept too; scoring marks them "too short" so the operator can still see them
    for a, b in spans:
        for x, y in cut(a, b):
            if (y - x) * 0.01 >= 0.3:
                out.append((x * hop, min(len(voice), y * hop + int(sr * 0.03))))
    return out


def _resample16(x: np.ndarray, sr: int) -> np.ndarray:
    from scipy.signal import resample_poly
    if sr == 16000:
        return x.astype(np.float32)
    g = np.gcd(16000, sr)
    return resample_poly(x, 16000 // g, sr // g).astype(np.float32)


# ================================================================ processing a source

def process_source(proj: Project, src: Source, separator, embedder, progress=None, cancel=None, stop=None) -> int:
    """Download (if needed) -> separate voice from music/noise -> de-reverb -> split into phrases -> checks
    and speaker embeddings. Returns the number of phrases added. progress(fraction, label)."""
    import soundfile as sf
    from ..core.separate import separate
    from . import sources as srcmod
    report = progress or (lambda f, label: None)
    raw = proj.dir / "raw" / f"{src.id}.wav"
    if not raw.exists():
        src.status = "downloading"
        report(0.0, "downloading")
        srcmod.download(src, proj.dir / "raw", progress=lambda f: report(0.25 * f, "downloading"))
    if cancel and cancel():
        return 0
    src.status = "separating"
    report(0.25, "removing music and noise")
    # sung sources: lead only (harmonies are another pitch line; unison double-tracking stays with the lead)
    from .sources import is_sung
    from ..core.separate import Stopped
    seen = [0.0]

    def sep_progress(f, name):   # one bar for all its passes: never back down (P8-3)
        seen[0] = max(seen[0], f)
        report(0.25 + 0.5 * seen[0], "removing music and noise")
    try:   # Stop and Pause both end the separation within one chunk (P8-5: a Pause waited for the whole source)
        stems = separate(raw, dereverb=TCFG["dereverb"], karaoke=(proj.mode == "singing" or is_sung(src)),
                         separator=separator, quality=TCFG["separation_quality"],
                         stop=lambda: bool((stop and stop()) or (cancel and cancel())), progress=sep_progress)
    except Stopped:
        return 0
    if cancel and cancel():
        return 0
    report(0.75, "splitting into phrases")
    with timed("train.phrases", source=src.id):
        voice, sr = sf.read(str(stems["vocals"]), dtype="float32", always_2d=True)
        voice = voice.mean(1)
        rest = None
        if stems.get("instrumental"):
            rest, _ = sf.read(str(stems["instrumental"]), dtype="float32", always_2d=True)
            rest = rest.mean(1)
        orig, osr = sf.read(str(raw), dtype="float32", always_2d=True)
        orig = orig.mean(1)
        if sr != CLIP_SR:
            from scipy.signal import resample_poly
            g = np.gcd(CLIP_SR, sr)
            voice = resample_poly(voice, CLIP_SR // g, sr // g).astype(np.float32)
            if rest is not None:
                rest = resample_poly(rest, CLIP_SR // g, sr // g).astype(np.float32)
            sr = CLIP_SR
        spans = split_phrases(voice, sr, TCFG["max_phrase"])
        proj.phrases = [p for p in proj.phrases if p.source != src.id]
        emb = {k: v for k, v in proj.load_embeddings().items() if not k.startswith(src.id + "_")}
        added = 0
        for n, (a, b) in enumerate(spans):
            if cancel and cancel():
                return added
            seg = voice[a:b]
            dur = len(seg) / sr
            pid = f"{src.id}_{n:04d}"
            # "not checked yet" until score() compares it with the reference voice: an interrupted run must never
            # leave unchecked phrases (an interviewer, say) counted as kept
            ph = Phrase(id=pid, source=src.id, start=round(a / sr, 3), dur=round(dur, 2), reason="not checked yet")
            v_db = 20 * np.log10(np.sqrt(np.mean(seg ** 2)) + 1e-9)
            if rest is not None:
                r = rest[a:b]
                ph.music_db = round(float(20 * np.log10(np.sqrt(np.mean(r ** 2)) + 1e-9) - v_db), 1)
            ph.noise = noisiness(seg, sr)
            ph.floor = noise_floor(seg, sr)
            oa, ob = int(a / sr * osr), int(b / sr * osr)
            o = orig[oa:ob]
            ph.clipped = bool(len(o) and np.mean(np.abs(o) >= 0.999) > 0.001)
            if dur >= TCFG["min_phrase"]:
                s16 = _resample16(seg, sr)
                emb[pid] = embedder.embed(s16)
                win = embedder.embed_windows(s16) if dur > 4.5 else emb[pid][None]
                emb[pid + ":w"] = win
            peak = float(np.abs(seg).max())
            out = seg / peak * 0.9 if peak > 0.9 else seg
            sf.write(str(proj.clip_path(pid)), out, sr, subtype="PCM_16")
            proj.phrases.append(ph)
            added += 1
            if n % 20 == 0:
                report(0.75 + 0.25 * n / max(1, len(spans)), "matching voices")
        proj.save_embeddings(emb)
    # The phrases are cut, so this source's separated stems (a few hundred MB) and the download itself are no longer
    # needed (re-downloading takes seconds if the source is ever re-processed).
    from ..core.separate import file_hash
    shutil.rmtree(path("cache_dir") / "stems" / file_hash(raw), ignore_errors=True)
    if src.url:   # the operator's own recordings have no other copy: keep those
        raw.unlink(missing_ok=True)
    src.status = "ready"
    src.extra["phrases"] = added
    src.extra["voice_minutes"] = round(sum(b - a for a, b in spans) / sr / 60, 1)
    return added


class Cancelled(Exception):
    pass


def prepare_sources(name: str, ids: list[str], separator, embedder, progress=None, cancel=None,
                    friendly=str, between=None, stop=None) -> list[str]:
    """Process several sources of project `name`, downloading ahead (network) while the GPU separates the
    current one. Each finished source is merged into the saved project right away (the web page may be
    editing the same project). Re-scores at the end. Returns titles that failed."""
    from concurrent.futures import ThreadPoolExecutor
    from . import sources as srcmod
    report = progress or (lambda f, label, **kw: None)
    cancel = cancel or (lambda: False)
    with lock(name):
        proj = Project.load(name)
    todo = [proj.source(i) for i in ids]
    failed = []
    pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="dl")
    fut = {}
    for src in todo:
        if not (proj.dir / "raw" / f"{src.id}.wav").exists() and src.url:
            fut[src.id] = pool.submit(srcmod.download, src, proj.dir / "raw")
    try:
        for k, src0 in enumerate(todo):
            if between:
                between()   # e.g. run covers queued meanwhile; never from progress (that fires mid-separation)
            if cancel():
                raise Cancelled()
            with lock(name):
                pr = Project.load(name)
            src = pr.source(src0.id)

            def step(f, label, k=k, src=src):
                report((k + f) / len(todo), label, source=src.id, title=src.title, index=k + 1, count=len(todo))
            try:
                if src.id in fut:
                    step(0.0, "downloading")
                    fut[src.id].result()   # raises the download's ModelError
                process_source(pr, src, separator, embedder, progress=step, cancel=cancel, stop=stop)
                src.error = ""
            except srcmod.YouTubeBlocked:
                raise   # stop here: the rest would fail the same way; nothing is marked failed, so it's retried later
            except ModelError as e:
                src.status, src.error = "failed", str(e)
                failed.append(src.title)
            except Exception as e:
                src.status, src.error = "failed", friendly(e)
                failed.append(src.title)
            if cancel():
                src.status = "found"
            with lock(name):
                cur = Project.load(name)
                cur.phrases = [x for x in cur.phrases if x.source != src.id] + [x for x in pr.phrases if x.source == src.id]
                cur.sources = [src if s.id == src.id else s for s in cur.sources]
                cur.save()
            if cancel():
                raise Cancelled()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    report(1.0, "finding the voice")
    with lock(name):
        pr = Project.load(name)
        if pr.phrases:
            find_speakers(pr)
            score(pr)
        pr.save()
    return failed


def add_file(proj: Project, file: Path, title: str | None = None) -> Source:
    """Register an operator's own recording as a source (processed like a download)."""
    h = hashlib.sha256(Path(file).read_bytes()).hexdigest()[:10]
    sid = f"file_{h}"
    if any(s.id == sid for s in proj.sources):
        raise ModelError("That recording is already in this project.")
    dest = proj.dir / "raw" / f"{sid}.wav"
    import subprocess
    from ..core import manifest, platform
    r = subprocess.run([manifest.ffmpeg(), "-v", "error", "-y", "-i", str(file), "-t", str(MAX_AUDIO_S), "-ac", "1", "-ar", str(CLIP_SR), str(dest)],
                       capture_output=True, **platform.TEXT, creationflags=platform.NO_WINDOW)
    if r.returncode or not dest.exists():
        raise ModelError(f"Couldn't read '{title or Path(file).name}' as audio.")
    import soundfile as sf
    src = Source(id=sid, url="", title=title or Path(file).name, duration=sf.info(str(dest)).duration,
                 user=True, note="yours", selected=True)
    proj.sources.append(src)
    return src


# ================================================================ reference voice and scoring

def _music_limits(proj: Project) -> dict:
    """Leftover-music limit per source (dB vs the voice). Speech: -12 (music under talking = messy separation).
    Songs always have music under the singing; their separated vocals stay clean up to about +6 dB (a singer's
    album tracks: hiss the same at -2 and +6 dB; median phrase +3 dB, so -12 threw out 630 of 754 phrases)."""
    from .sources import is_sung
    singer = proj.mode != "speaking"
    return {s.id: (TCFG.get("music_db_sung", 6.0) if singer and is_sung(s) else TCFG["music_db"]) for s in proj.sources}


def name_words(person: str) -> list[str]:
    """The words others call a character by: "Peter Griffin" -> peter, griffin; "Mr. Krabs" -> krabs."""
    import re
    return [w for w in re.findall(r"[a-z0-9]+", person.lower()) if len(w) >= 3 and w not in ("the", "mr", "mrs", "miss", "dr")]


def names_said(proj: Project, words: list[str], clusters: list[dict], per: int = 24) -> dict:
    """Whisper on each voice's closest phrases: {cluster: {phrases, words, said}}, where `said` counts the target's
    name. Phase 19: a character rarely calls out its own name; the others call it all the time (in one cartoon
    rebuild the character's voice said its own name 0 times in 40 phrases, two other characters 3 and 2)."""
    import re
    from ..core.cadence import transcribe
    emb = proj.load_embeddings()
    files, owner = [], []
    for sp in clusters:
        c = emb.get(f"speaker:{sp['cluster']}")
        if c is None:
            continue
        near = sorted(((float(emb[p.id] @ c), p) for p in proj.phrases
                       if p.id in emb and p.dur >= 1.5 and proj.clip_path(p.id).exists()), key=lambda x: -x[0])
        for s, p in near[:per]:
            if s >= 0.6:
                files.append(proj.clip_path(p.id))
                owner.append(sp["cluster"])
    texts = transcribe(files) if files else []
    rx = re.compile(r"\b(" + "|".join(map(re.escape, words)) + r")s?\b", re.I) if words else None   # (Peter's, not Peterson)
    out = {}
    for k, t in zip(owner, texts):
        o = out.setdefault(k, {"phrases": 0, "words": 0, "said": 0})
        o["phrases"] += 1
        o["words"] += len(t.split())
        o["said"] += len(rx.findall(t)) if rx else 0
    return out


def find_speakers(proj: Project):
    """Cluster all phrase embeddings into speakers; the reference is the voice heard most, weighted toward
    voices present in several sources. For a fictional character (phase 15) it's the voice heard most in the scenes:
    a podcast about a cartoon character is mostly its host, and the cast interviews are the actors' own voices. Fills
    proj.speakers and (unless confirmed) proj.reference."""
    from sklearn.cluster import AgglomerativeClustering
    from .sources import kinds
    scene = {sid for sid, k in kinds(proj).items() if k == "scene"}
    emb = proj.load_embeddings()
    # Cluster numbers are re-assigned on every run, so a confirmed reference is followed by its voice (centroid),
    # not its number: adding sources once switched a singer's project to a namesake's speech.
    # An automatic pick is re-made (a politician: after the first round only a debate was in, his opponent was the
    # main voice there, and following that pick trained the politician's voice on the opponent).
    old_ref = (emb.get(f"speaker:{proj.reference.get('cluster')}")
               if proj.reference.get("confirmed") and not proj.reference.get("auto") else None)
    lim = _music_limits(proj)
    off = {s.id for s in proj.sources if not s.selected}   # an unticked source's voices aren't candidates (rc-fix2)
    usable = [p for p in proj.phrases if p.id in emb and p.dur >= 1.5 and p.music_db < lim.get(p.source, TCFG["music_db"])
              and not p.clipped and (p.source not in off or p.choice is True)]
    if len(usable) < 3:
        raise ModelError("Not enough clean speech was found to identify the voice. Add more sources or recordings.")
    usable.sort(key=lambda p: -p.dur)
    usable = usable[:1500]
    X = np.stack([emb[p.id] for p in usable])
    labels = AgglomerativeClustering(n_clusters=None, metric="cosine", linkage="average",
                                     distance_threshold=1 - TCFG["cluster_threshold"]).fit_predict(X)
    total = sum(p.dur for p in usable)
    n_sources = max(1, len({p.source for p in usable}))
    scene = scene & {p.source for p in usable}   # the scenes that gave usable speech (none: the voice heard most)
    clusters = []
    for k in set(labels):
        members = [p for p, l in zip(usable, labels) if l == k]
        secs = sum(p.dur for p in members)
        c = X[labels == k].mean(0)
        c /= np.linalg.norm(c) + 1e-9
        srcs = len({p.source for p in members})
        best = max((p for p in members if 3.0 <= p.dur <= 12.0), key=lambda p: float(emb[p.id] @ c), default=None) \
            or max(members, key=lambda p: float(emb[p.id] @ c))
        ssecs = sum(p.dur for p in members if p.source in scene)
        weight = (ssecs * (1 + len({p.source for p in members if p.source in scene}) / len(scene)) if scene
                  else secs * (1 + srcs / n_sources))
        clusters.append({"cluster": int(k), "clip": best.id, "share": round(secs / total, 3), "sources": srcs,
                         "minutes": round(secs / 60, 1), "weight": weight, "centroid": c,
                         **({"scene_minutes": round(ssecs / 60, 1)} if scene else {})})
    clusters.sort(key=lambda c: -c["weight"])
    clusters = [c for c in clusters if c["share"] >= 0.02 or c.get("scene_minutes", 0) >= 0.3][:5] or clusters[:1]
    also = None
    if scene and len(clusters) > 1 and clusters[0].get("scene_minutes"):
        # A character with two voices in the scenes, each in its own uploads (a recast, another era, a dub that got
        # through): the co-stars share their scenes' uploads, a second actor doesn't. Use the one heard most, and say so.
        a, b = clusters[0], clusters[1]
        src_a = {p.source for p, l in zip(usable, labels) if l == a["cluster"] and p.source in scene}
        src_b = {p.source for p, l in zip(usable, labels) if l == b["cluster"] and p.source in scene}
        if b.get("scene_minutes", 0) >= 0.5 * a["scene_minutes"] and len(src_b) >= 2 and len(src_a & src_b) <= 0.3 * len(src_b):
            also = {"cluster": b["cluster"], "scene_minutes": b["scene_minutes"],
                    "note": f"Two different voices play {proj.person} in these clips, each in its own uploads (a recast or "
                            f"another era): using the one heard most ({a['scene_minutes']} min against {b['scene_minutes']}). "
                            f"Pick the other in DoubleAgent if that's the one you mean."}
    for c in clusters:
        emb[f"speaker:{c['cluster']}"] = c.pop("centroid")
        c.pop("weight")
    for k in [k for k in emb if k.startswith("speaker:") and k != "speaker:sung" and int(k.split(":")[1]) not in {c["cluster"] for c in clusters}]:
        del emb[k]
    proj.speakers = clusters
    if old_ref is not None and proj.reference.get("cluster") != -1:
        o = old_ref / (np.linalg.norm(old_ref) + 1e-9)
        near = max(clusters, key=lambda c: float(emb[f"speaker:{c['cluster']}"] @ o))
        if float(emb[f"speaker:{near['cluster']}"] @ o) >= 0.8:   # the same voice, renumbered
            proj.reference = {**near, "confirmed": True}
        else:                                                      # it no longer forms a group: keep it as is
            emb["speaker:-1"] = o
            proj.reference = {**proj.reference, "cluster": -1, "confirmed": True}
    elif old_ref is not None:   # a single clip picked as the reference (cluster -1): keep it
        emb["speaker:-1"] = old_ref
    elif (not proj.reference.get("confirmed") or proj.reference.get("auto")
          or proj.reference.get("cluster") not in {c["cluster"] for c in clusters}):
        proj.reference = {**clusters[0], "confirmed": False, **({"also": also} if also else {})}
    proj.save_embeddings(emb)


def set_reference(proj: Project, cluster: int | None = None, clip: str | None = None, auto: bool = False):
    """Operator picks a speaker (cluster) or a specific phrase as the voice to train. auto=True: the app picked the
    dominant voice itself; that pick is re-made when more sources arrive (it isn't followed like an operator's)."""
    emb = proj.load_embeddings()
    if clip:
        if clip not in emb:
            raise ModelError("That sample is too short to use as the reference.")
        emb["speaker:-1"] = emb[clip]
        proj.reference = {"cluster": -1, "clip": clip, "share": 0, "sources": 1, "minutes": 0, "confirmed": True}
        proj.save_embeddings(emb)
    else:
        sp = next((s for s in proj.speakers if s["cluster"] == cluster), None)
        if sp is None:
            raise ModelError("That voice isn't in the list any more. Refresh and pick again.")
        proj.reference = {**sp, "confirmed": True, "auto": auto}
    score(proj)


def noisiness(x: np.ndarray, sr: int) -> float:
    """Median spectral flatness of a phrase's loud frames: ~0.14-0.19 for a clean voice, 0.35+ for hissy or
    processed audio (badly separated fan acapellas). A voice trained on that sings with the hiss (measured on
    a singer: one fan upload's 0.38 made the trained voice twice as hissy as the source song)."""
    x = _resample16(x, sr)   # measured at 16 kHz (the threshold was calibrated there)
    fr = x[: len(x) // 512 * 512].reshape(-1, 512)
    if not len(fr):
        return 0.0
    e = (fr ** 2).mean(1)
    loud = e > e.max() * 0.01   # within 20 dB of the loudest frame: mostly vowels
    s = np.abs(np.fft.rfft(fr[loud] * np.hanning(512), axis=1)) + 1e-9
    return round(float(np.median(np.exp(np.log(s).mean(1)) / s.mean(1))), 3)


def noise_floor(x: np.ndarray, sr: int) -> float:
    """dB of a phrase's quietest 10% of 32 ms frames against its loudest 10%. Hiss fills the gaps between words; a
    raspy voice doesn't (phase 19: a raspy cartoon voice's "hissy" phrases -45 dB, like its clean ones; white noise at 20 dB SNR
    -29 dB)."""
    x = _resample16(x, sr)
    fr = x[: len(x) // 512 * 512].reshape(-1, 512)
    if not len(fr):
        return 0.0
    e = np.sort((fr ** 2).mean(1)) + 1e-12
    n = max(1, len(e) // 10)
    return round(float(10 * np.log10(e[:n].mean() / e[-n:].mean())), 1)


# The hiss rule per voice (phase 19). A raspy or cartoon voice is "flat" itself: one cartoon voice's own phrases have a median
# noise of 0.29, so the fixed 0.30 left out 45% of it (10 min). A voice's own level is the median noise of its phrases
# whose quiet gaps are clean; its limit is that + HISS_MARGIN, between noise_max and HISS_CAP. Over noise_max a phrase
# still needs clean gaps. Measured on the maintainers' projects with white noise added to their cleaner phrases: at 25 dB SNR
# or worse no more gets through than before; two speaking voices (own levels 0.20, 0.15) keep 0.30 exactly.
HISS_FLOOR_DB = -38.0
HISS_MARGIN, HISS_CAP = 0.08, 0.40


def hiss_limit(proj: Project, music_limits: dict) -> float:
    base = TCFG.get("noise_max", 0.30)
    own = [p.noise for p in proj.phrases if not p.sung and p.noise >= 0 and p.floor <= HISS_FLOOR_DB
           and p.dur >= TCFG["min_phrase"] and p.score >= TCFG["match_threshold"]
           and p.music_db <= music_limits.get(p.source, TCFG["music_db"])]
    if len(own) < 20:
        return base
    return round(min(HISS_CAP, max(base, float(np.median(own)) + HISS_MARGIN)), 3)


# Music under speech (phase 19): the -12 dB rule assumed loud music meant a messy separation. On one cartoon character's scenes
# the separated phrases with music at -12..0 dB under them came out as clean as those under -12 (quiet gaps ~-53 dB,
# the same flatness), yet the rule left out 39 of its 63 minutes. Speech with music up to MUSIC_CLEAN_DB is kept
# when its clip shows it: clean gaps and under the voice's hiss limit. Singing keeps its own limit.
# OFF by default until the ear rules: the one end-to-end test (that character, 25 min with it) voice-checked slightly below
# the installed voice (-0.027 per clip). [training] music_db_clean = -3 turns it on.
MUSIC_CLEAN_DB = -12.0


def _music_survived(p: Phrase, hiss: float) -> bool:
    return (not p.sung and p.music_db <= TCFG.get("music_db_clean", MUSIC_CLEAN_DB) and p.floor <= HISS_FLOOR_DB
            and 0 <= p.noise <= hiss)


def _measure_noise(proj: Project):
    """Backfill the noise measures for phrases cut before they existed (reads each clip once)."""
    import soundfile as sf
    for p in proj.phrases:
        if (p.noise < 0 or p.floor > 0) and proj.clip_path(p.id).exists():
            try:
                x, sr = sf.read(str(proj.clip_path(p.id)), dtype="float32")
                x = x if x.ndim == 1 else x.mean(1)
                p.noise, p.floor = noisiness(x, sr), noise_floor(x, sr)
            except (OSError, RuntimeError):
                p.noise, p.floor = 0.0, 0.0


def score(proj: Project):
    """Score every phrase against the reference voice and set the automatic keep/leave-out reason."""
    _measure_noise(proj)
    emb = proj.load_embeddings()
    key = f"speaker:{proj.reference.get('cluster')}"
    if key not in emb:
        return
    ref = emb[key]
    # one refinement pass: re-centre on the phrases that clearly match (more robust than one cluster mean)
    close = [emb[p.id] for p in proj.phrases if p.id in emb and float(emb[p.id] @ ref) >= TCFG["match_threshold"] + 0.1]
    if len(close) >= 5:
        r2 = np.mean(close, 0)
        ref = r2 / (np.linalg.norm(r2) + 1e-9)
    # singing only matters for singers: a speaking project ignores song-like titles ("Obama Acapella" remixes)
    singer = proj.mode != "speaking"
    sref = _sung_reference(proj, emb, ref) if singer else None
    lim = _music_limits(proj)
    from .sources import is_sung
    sung_src = {s.id for s in proj.sources if is_sung(s)} if singer else set()
    if sref is not None or "speaker:sung" in emb:   # kept for the voice check (tests singers on singing)
        if sref is None:
            emb.pop("speaker:sung")
        else:
            emb["speaker:sung"] = sref
        proj.save_embeddings(emb)
    for p in proj.phrases:
        if p.id not in emb:
            p.score, p.mix, p.sung = 0.0, 0.0, False
        else:
            e = emb[p.id]
            better_sung = sref is not None and float(e @ sref) > float(e @ ref)
            # from a song (album track, acapella) it's singing even when the main reference fits it better
            # (a songs-only project: the main reference already is the singing voice)
            p.sung = better_sung or p.source in sung_src
            r = sref if better_sung else ref
            p.score = round(float(e @ r), 3)
            w = emb.get(p.id + ":w")
            p.mix = round(float((w @ r).min()), 3) if w is not None else p.score
    hiss = hiss_limit(proj, lim)
    proj.reference["hiss_limit"] = hiss
    base = TCFG.get("noise_max", 0.30)
    for p in proj.phrases:
        if p.dur < TCFG["min_phrase"]:
            p.reason = "too short"
        elif p.clipped:
            p.reason = "clipped"
        elif p.music_db > lim.get(p.source, TCFG["music_db"]) and not _music_survived(p, hiss):
            p.reason = "music or noise"
        elif p.noise > base and (p.sung or p.noise > hiss or p.floor > HISS_FLOOR_DB):
            p.reason = "hiss or artifacts"   # (singing keeps the fixed limit: badly separated acapellas)
        elif p.score < TCFG["match_threshold"]:
            p.reason = "other speaker"
        elif p.mix < TCFG["mix_threshold"]:
            p.reason = "two people at once"
        else:
            p.reason = ""
    _mark_duplicates(proj, emb)
    if sref is not None:
        _speech_as_backup(proj)


def _sung_reference(proj: Project, emb: dict, speech_ref: np.ndarray) -> np.ndarray | None:
    """The person's singing voice. Speaker embeddings of singing sit far from the same person's speech (one
    singer: his acapellas scored 0.22-0.32 against his interview voice, so every sung phrase was thrown out as
    "other speaker"), so singing needs its own reference: the main voice across the sung sources, accepted only if
    it's recognisably the same person as the speaking reference (his: 0.40; other people: about 0.1)."""
    from sklearn.cluster import AgglomerativeClustering
    from .sources import is_sung
    sung_src = {s.id for s in proj.sources if is_sung(s)}
    lim = _music_limits(proj)
    usable = [p for p in proj.phrases if p.source in sung_src and p.id in emb and p.dur >= 1.5
              and p.music_db < lim.get(p.source, TCFG["music_db"]) and not p.clipped]
    if len(usable) < 8 or len({p.source for p in usable}) < 2:
        return None
    X = np.stack([emb[p.id] for p in usable])
    labels = AgglomerativeClustering(n_clusters=None, metric="cosine", linkage="average",
                                     distance_threshold=1 - TCFG["cluster_threshold"]).fit_predict(X)
    best, best_w = None, 0.0
    for k in set(labels):
        members = [p for p, l in zip(usable, labels) if l == k]
        srcs = len({p.source for p in members})
        w = sum(p.dur for p in members) * srcs
        if srcs >= 2 and w > best_w:   # in 2+ sources: the artist, not a one-off guest or cover singer
            c = X[labels == k].mean(0)
            best, best_w = c / (np.linalg.norm(c) + 1e-9), w
    if best is None or float(best @ speech_ref) < SUNG_LINK:
        return None
    close = [emb[p.id] for p in usable if float(emb[p.id] @ best) >= TCFG["match_threshold"] + 0.1]
    if len(close) >= 5:   # same refinement as the speaking reference
        r2 = np.mean(close, 0)
        best = r2 / (np.linalg.norm(r2) + 1e-9)
    return best


SUNG_LINK = 0.25   # sung reference vs speaking reference: same person (measured 0.40) vs someone else (~0.1)


def _speech_as_backup(proj: Project):
    """Voices are used on song vocals, so for singers the singing is what counts: speech only tops the kept audio up
    to the target when there isn't enough singing (best-matching speech first). Operator choices still win."""
    sung = sum(p.dur for p in proj.phrases if not p.reason and p.sung)
    if sung < 60:
        return   # hardly any clean singing: speech is all there is
    room = max(0.0, TCFG["target_minutes"] * 60 - sung)
    for p in sorted([p for p in proj.phrases if not p.reason and not p.sung], key=lambda p: -p.score):
        if room >= p.dur:
            room -= p.dur
        else:
            p.reason = "speech (enough singing)"


def _mark_duplicates(proj: Project, emb: dict, sim: float = 0.95, dur_tol: float = 0.05):
    """The same moment often appears in several videos (compilations re-use interviews): 30 of 151 kept phrases
    of one singer were copies. Keep the best-scoring copy; mark the rest "duplicate" so training doesn't over-weight
    them and a copy can't end up in the held-out set."""
    kept = sorted([p for p in proj.phrases if not p.reason and p.id in emb], key=lambda p: -p.score)
    if len(kept) < 2:
        return
    X = np.stack([emb[p.id] for p in kept])
    X = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-9)
    durs = np.array([p.dur for p in kept])
    taken = np.zeros(len(kept), bool)
    for i in range(len(kept)):
        if taken[i]:
            continue
        cos = X[i + 1:] @ X[i]
        close = (cos > sim) & (np.abs(durs[i + 1:] - durs[i]) <= dur_tol * durs[i])
        for j in np.flatnonzero(close) + i + 1:
            if not taken[j]:
                taken[j] = True
                kept[j].reason = "duplicate"


# Projects are edited from the web UI while a GPU job may be filling them; one lock per project.
_locks: dict = {}


def lock(name: str) -> threading.Lock:
    return _locks.setdefault(name, threading.Lock())
