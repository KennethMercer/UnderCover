"""One-shot covers: "cover of Party In The USA by Morgan Freeman" -> finished cover, with the best settings.

Steps (one GPU job, so covers started meanwhile still run between training steps):
  1. song   YouTube search -> best studio/official upload -> downloaded into uploads/ (reused if fetched before)
  2. voice  a voice trained here for that person -> else community models (installed, then online) that PASS a
            measured check against real clips of the person (voicecheck.py; results remembered) -> else train
            one: find clips, prepare (more sources if short of the target), auto-confirm the dominant voice,
            train ("auto" length), add the best save to the voices. The clips fetched for the check are the
            start of the training data, so nothing is wasted.
  3. cover  best settings: high-quality separation, lead/backing split with the same voice on both, de-reverb
            with matching reverb put back, polish on, pitch cleanup on; octave picked from the voice's and the
            song's typical pitch when the voice's range is known (voices trained here)
"""
import json
import re
import time
from pathlib import Path

import numpy as np

from ..core import gpu, jobs, worklist
from ..core.config import path
from ..core.voices import ModelError, label_of
from . import ambiguity
from .fit import pick_fit, pick_octave
from ..doubleagent.service import (demo_for, _prefetch_voice_sources, installed_for, resolve_voice, subject_of, voice_f0,
                                   voice_quality)

PATTERNS = [
    # "cover of X by Y" / "X cover by Y" / "make X sung by Y" (the LAST "by" wins: "X by Miley Cyrus by Y")
    r"^(?:please\s+)?(?:make|do|create|give me|generate)?\s*(?:me\s+)?(?:an?\s+)?(?:ai\s+)?cover\s+of\s+(?P<song>.+)\s+(?P<sep>by|in the voice of|as sung by|sung by|with the voice of|with|using|as)\s+(?P<person>[^,;]+?)$",
    r"^(?P<song>.+?)\s+cover\s+(?:by|in the voice of|with|using|as)\s+(?P<person>[^,;]+?)$",
    r"^(?P<person>.+?)\s+(?:sings|singing|covers|covering|performs|doing)\s+(?P<song>.+)$",
    r"^(?:make|do|have)?\s*(?P<person>.+?)\s+(?:sing|cover)\s+(?P<song>.+)$",
    r"^(?P<song>.+?)\s+(?:sung by|as sung by|in the voice of|but (?:it's|its|it is|sung by))\s+(?P<person>[^,;]+?)$",
    r"^(?P<song>.+)\s+(?P<sep>by)\s+(?P<person>[^,;]+?)$",
]

# The forms that name the song's artist and/or mark the voice with "as" (checked before PATTERNS):
#   "Hello by Adele as Peter Griffin"   "cover of Hello by Adele as Peter Griffin"   "Hello as Peter Griffin"
_COVER_OF = r"(?:(?:please\s+)?(?:(?:make|do|create|give me|generate)\s+)?(?:me\s+)?(?:an?\s+)?(?:ai\s+)?cover\s+of\s+)?"
_NOT_SINGING = r"(?!.*\b(?:sings|singing|covers|covering|performs|doing)\b)"   # "Obama sings Hello as ..." is another form
# "Stand By Me as Peter Griffin": "by Me" is part of the title, not an artist called Me
_PRONOUNS = r"(?:me|you|your|him|her|us|them|my|our|it|this|that|the|a|an)"
_NAME = rf"(?!{_PRONOUNS}\b)"
AS_PATTERNS = [
    rf"^{_COVER_OF}{_NOT_SINGING}(?P<song>.+?)\s+by\s+{_NAME}(?P<artist>.+?)\s+as\s+(?P<person>[^,;]+?)$",
    rf"^{_COVER_OF}{_NOT_SINGING}(?P<song>.+?)\s+as\s+(?P<person>[^,;]+?)$",
]


# Versions people ask for ("an acoustic cover of X", "a metal version of X", "X but bluegrass"). Any style words
# work; this table only adds the other words a matching YouTube title may use instead.
STYLES = {
    "acoustic": ["acoustic", "unplugged", "stripped"], "unplugged": ["unplugged", "acoustic"],
    "stripped": ["stripped", "acoustic"], "piano": ["piano"], "orchestral": ["orchestral", "orchestra", "symphonic"],
    "jazz": ["jazz"], "lofi": ["lofi", "lo-fi", "lo fi"], "lo-fi": ["lofi", "lo-fi", "lo fi"], "rock": ["rock"],
    "metal": ["metal"], "punk": ["punk"], "country": ["country"], "folk": ["folk"], "reggae": ["reggae"],
    "live": ["live"], "a cappella": ["a cappella", "acapella", "acappella"], "acapella": ["a cappella", "acapella"],
    "synthwave": ["synthwave", "80s"], "8-bit": ["8-bit", "8 bit", "chiptune"],
}
# words that describe the request, not a musical style ("an AI cover of", "a new version of")
NOT_STYLE = {"ai", "rvc", "new", "good", "great", "quick", "short", "full", "nice", "cool", "funny", "my", "the", "a", "an",
             "your", "cover", "song", "voice", "proper", "real", "simple", "fake"}
_STYLE_WORDS = r"[a-z0-9][a-z0-9\-']*(?:\s+[a-z0-9][a-z0-9\-']*){0,2}"   # 1-3 words


def style_words(style: str | None) -> list[str] | None:
    """Words a YouTube title for this version should contain (the style itself plus known synonyms)."""
    if not style:
        return None
    return list(dict.fromkeys(STYLES.get(style) or [style, style.replace("-", " "), style.replace(" ", "")]))


def _clean_style(st: str) -> str | None:
    words = [w for w in st.lower().split() if w not in NOT_STYLE]
    return " ".join(words) or None


def parse_request(text: str) -> dict:
    """-> {song, person, style}. style is None for "the record"; else a key of STYLES."""
    t = re.sub(r"\s+", " ", text.strip().strip(".!?")).strip()
    style = None
    m = re.match(rf"^(?:please\s+)?(?:make|do|create|give me|generate)?\s*(?:me\s+)?(?:an?\s+)?(?P<style>{_STYLE_WORDS})\s+(?:cover|version|rendition|remix)\s+of\s+", t, re.I)
    if m and _clean_style(m.group("style")):   # "a metal cover of X ..." -> "cover of X ...", style "metal"
        style = _clean_style(m.group("style"))
        t = "cover of " + t[m.end():]
    else:
        m = re.search(rf"\s+(?:but|in an?|(?-i:as an?)|in)\s+(?P<style>{_STYLE_WORDS})(?:\s+(?:version|style|cover))?$", t, re.I)
        if m and not re.search(r"\b(?:sung|sings|sing|by|voice)\b", m.group("style"), re.I) and _clean_style(m.group("style")):
            style = _clean_style(m.group("style"))   # "X sung by Y but bluegrass"
            t = t[:m.start()]
    song, person, artist, by_only = parse_full(t)
    m = re.search(rf"\s*[\(\[]\s*(?P<style>{_STYLE_WORDS})\s+(?:version|cover)\s*[\)\]]$", song, re.I)
    if m and not style and _clean_style(m.group("style")):   # "Plug In Baby (acoustic version) by ..."
        style = _clean_style(m.group("style"))
        song = song[:m.start()]
    whole = None   # the title with its "by" as typed, for when the "artist" turns out to be part of it (ambiguity.settle)
    if artist and (w := re.search(re.escape(song.strip()) + r"\s+by\s+" + re.escape(artist), text, re.I)):
        whole = re.sub(r"\s+", " ", w.group(0))
    return {"song": song.strip(), "person": person, "style": style, "artist": artist, "by_only": by_only, "whole": whole}


_DUET_JOIN = re.compile(r"\s+(?:and|&|with)\s+", re.I)


def _one_voice(p: str, here=None) -> bool:
    """The whole "A and B" is already one voice here: its name (or a name built from it) or its display name, without
    case and with "&" read as "and" ("Simon and Garfunkel" trained as one act). Only voices the plan can use
    (installed_for: a training cut short isn't one, so it never stops the split and gets trained again)."""
    from ..core.voices import slug
    same = lambda x: re.sub(r"\s+", " ", re.sub(r"\s*&\s*", " and ", x or "")).strip().lower()
    key, want = slug(same(p)), same(p)
    return any(v.name == key or v.name.startswith(key + "-") or same(getattr(v, "display", "")) == want
               for v in (here or installed_for)(p) or [])


def split_duet(person: str, by_only: bool = False, here=None) -> dict | None:
    """"<song> as <one singer> and <another>" (also "with", "&", "a duet of ..."): two singers taking turns, in the order
    written (1.2, duets.py), never one voice trained from clips of two people (user, 2026-11-10: "Pink Pony Club as
    Plankton and Spongebob" on a new install planned one voice called "Plankton and Spongebob"). After "as" (or "sung
    by", "... sings"), "A and B" (or "A & B") is always two singers, here or not; the one exception is a whole name that
    is already one voice here ("Simon and Garfunkel" in the library). A list with commas ("Peter, Paul and Mary") stays
    one act: a duet is two. by_only ("<song> by <name>", no "as": the name may be the song's artist) and "A with B"
    ("as Elvis with reverb") keep the old reading: two singers when one is a voice here, or when neither is but each is
    a full name and the second isn't "the ..." or "his ..." ("Hall and Oates", "Tom Petty and the Heartbreakers").
    -> {person, with, voice (the second's, or None)} or None. here: a name -> the voices that answer to it, best first
    (installed_for; a guest's plan has its own, app/guest_api._here)."""
    from ..core.voices import slug
    p = re.sub(r"^(?:an?\s+)?duet\s+(?:of|by|between|with)?\s*", "", (person or "").strip(), flags=re.I)
    p = re.sub(r"\s+(?:as\s+)?(?:an?\s+)?duet$", "", p, flags=re.I)
    parts = [x.strip(" \"'") for x in _DUET_JOIN.split(p, maxsplit=1)]
    if len(parts) != 2 or not all(parts):
        return None
    if _one_voice(p, here):
        return None   # the whole name is one voice
    a, b = parts
    if slug(a) == slug(b):   # the same name twice is one singer
        return None
    va, vb = (here or installed_for)(a) or [], (here or installed_for)(b) or []
    vb = [v for v in vb if v.name not in {x.name for x in va}]   # (a voice that also answers to the first isn't the second's)
    full = lambda n: len(n.split()) >= 2 and "," not in n   # (a first and last name; a list with commas is a band's)
    loose = by_only or _DUET_JOIN.search(p).group(0).strip().lower() == "with"   # ("as Elvis with reverb": not a singer)
    if not (va or vb):
        if "," in a or "," in b:
            return None
        if loose and not (full(a) and full(b) and not re.match(r"(?:the|his|her|their)\s", b, re.I)):
            return None
    return {"person": a, "with": b, "voice": vb[0].name if vb else None}


def parse(text: str) -> tuple[str, str]:
    """-> (song query, person). Raises ModelError with an example when it can't tell them apart."""
    song, person, _artist, _by_only = parse_full(text)
    return song, person


def _split_artist(song: str) -> tuple[str, str | None]:
    """The artist written into the song's words: "Hello (by Adele)", "Hello by Adele" -> ("Hello", "Adele")."""
    m = re.search(r"\s*[\(\[]\s*by\s+([^\)\]]+)[\)\]]", song, re.I)
    if m:
        return (song[:m.start()] + song[m.end():]).strip(), m.group(1).strip()
    m = re.match(rf"^(.+?)\s+by\s+{_NAME}(.+)$", song, re.I)   # "Stand By Me" keeps its "by"
    return (m.group(1).strip(), m.group(2).strip()) if m else (song.strip(), None)


def parse_full(text: str) -> tuple[str, str, str | None, bool]:
    """-> (song, person, artist, by_only). `artist` is named only by "<song> by <artist> as <person>". `by_only` is
    True for "<song> by <name>" with no "as": the name is read as the voice (as it always was) but it could be the
    song's artist, which the plan step says out loud. Raises ModelError with an example when it can't tell the song
    and the voice apart."""
    t = re.sub(r"\s+", " ", text.strip().strip(".!?")).strip()
    for n, pat in enumerate(AS_PATTERNS + PATTERNS):
        m = re.match(pat, t, re.I)
        if m:
            g = m.groupdict()
            artist = (g.get("artist") or "").strip(" \"'“”‘’") or None
            song = m.group("song").strip(" \"'“”‘’")
            if n < len(AS_PATTERNS):   # "Hello cover as Peter Griffin" is still the song "Hello"
                song = re.sub(r"\s+cover$", "", song, flags=re.I)
            person = re.sub(r"^(?:the voice of|voice of)\s+", "", m.group("person").strip(" \"'“”‘’"), flags=re.I)
            person = re.sub(r"'s voice$|\s+voice$", "", person, flags=re.I)
            person = re.sub(r"^(?:sung by|as sung by|by)\s+", "", person, flags=re.I).strip()
            song = re.sub(r"\s+(?:as\s+sung|sung|as|but|in the voice of)$", "", song, flags=re.I)   # "X as sung by Y"
            if not artist:
                song, artist = _split_artist(song)
            if song and person:
                return song, person, artist, bool(not artist and (g.get("sep") or "").lower() == "by")
    raise ModelError('Say the song and the voice, for example: "Hello by Adele as Peter Griffin" or '
                     '"cover of Party In The USA by Morgan Freeman".')


# ---------------------------------------------------------------- voice resolution


# ---------------------------------------------------------------- measured quality (voicecheck.py)


def song_vocal_f0(vocals: Path, rmvpe) -> float | None:
    return vocal_stats(vocals, rmvpe)[0]


def vocal_stats(vocals: Path, rmvpe) -> tuple[float | None, float]:
    """(median sung pitch Hz, share of the song with a voiced melody). Used to pick the octave, and to notice
    when a "cover" turns out to be instrumental (an acoustic guitar cover with no singing, say)."""
    from ..core.engine.convert import load_16k
    f0 = rmvpe.infer_from_audio(load_16k(vocals), thred=0.03)
    voiced = f0[f0 > 0]
    share = float(len(voiced)) / max(1, len(f0))
    _LAST_F0[str(vocals)] = voiced   # the melody's pitch track, reused to pick the octave
    _LAST_F0[str(vocals) + "#all"] = f0   # frame-aligned, for vocal_cleanliness
    return (round(float(np.median(voiced)), 1) if len(voiced) > 50 else None), round(share, 3)


_LAST_F0: dict = {}


def _drop_song(sid: str):
    """Remove a song this one-shot downloaded only to compare versions."""
    try:
        from .songs import remove_song
        remove_song(sid)
    except Exception:
        pass


def vocal_cleanliness(vocals: Path) -> dict:
    """How clean a separated lead vocal is: `bleed` = level (dB, vs the singing) of the stem where nobody sings
    (guitar or piano leaking through), `hiss` = spectral flatness of the sung parts (doubleagent.service.noisiness)."""
    from ..core.engine.convert import load_16k
    from ..doubleagent.service import noisiness
    x = load_16k(vocals)
    f0 = _LAST_F0.get(str(vocals) + "#all")
    fr = x[: len(x) // 160 * 160].reshape(-1, 160)
    e = 10 * np.log10((fr ** 2).mean(1) + 1e-12)
    m = min(len(e), len(f0)) if f0 is not None else 0
    if m < 100:
        return {"bleed": -99.0, "hiss": noisiness(x, 16000)}
    e, sung = e[:m], f0[:m] > 0
    quiet = e[~sung]
    bleed = float(np.percentile(quiet, 75) - np.median(e[sung])) if len(quiet) > 50 and sung.any() else -99.0
    return {"bleed": round(bleed, 1), "hiss": noisiness(x, 16000)}


def version_penalty(q: dict | None) -> float:
    """Extra cost for a messy separation, on the same scale as pick_fit's cost (share of notes out of range)."""
    if not q:
        return 0.0
    return BLEED_W * max(0.0, q["bleed"] - BLEED_OK) + HISS_W * max(0.0, q["hiss"] - HISS_OK)


BLEED_OK, BLEED_W = -40.0, 0.01   # each dB of bleed above -40 dB costs like 1% of the melody out of range
HISS_OK, HISS_W = 0.22, 1.0       # each 0.01 of flatness above a clean voice's ~0.2 costs like 1%
VERSIONS = 3                      # style versions ("acoustic") compared before picking one


def backing_monophony(backing: Path, rmvpe, seconds: int = 120) -> tuple[float, float]:
    """(share of the backing stem's energy explained by ONE pitch line, share of its loud frames that are pitched).
    RVC follows a single pitch, so stacked harmonies come out garbled when converted. Measured 2026-10-09:
    single lines 77-89% (acoustic cover, "Find Your Love"); stacked harmonies ~45% while 87-97% pitched
    (Bohemian Rhapsody, "when the party's over"); rap ad-libs score low because they're mostly unpitched."""
    from ..core.engine.convert import load_16k
    x = load_16k(backing)[: 16000 * seconds]
    f0 = rmvpe.infer_from_audio(x, thred=0.03)
    n_fft, hop = 2048, 160
    pad = np.pad(x, (n_fft // 2, n_fft // 2))
    frames = min(len(f0), (len(pad) - n_fft) // hop)
    if frames < 50:
        return 1.0, 0.0
    spec = np.abs(np.fft.rfft(pad[np.arange(frames)[:, None] * hop + np.arange(n_fft)[None]] * np.hanning(n_fft), axis=1)) ** 2
    freqs = np.fft.rfftfreq(n_fft, 1 / 16000)
    band = (freqs > 80) & (freqs < 6000)
    e = spec[:, band].sum(1)
    loud = e > np.percentile(e, 90) * 1e-3
    explained = 0.0
    for i in np.flatnonzero(loud & (f0[:frames] > 0)):
        h = f0[i] * np.arange(1, 40)
        near = (np.abs(freqs[None, :] - h[h < 6000][:, None]) < np.maximum(12.0, h[h < 6000][:, None] * 0.012)).any(0)
        explained += spec[i, near & band].sum()
    return float(explained / max(e[loud].sum(), 1e-12)), float(np.mean(f0[:frames][loud] > 0))


def chordal_backing(backing: Path | None, rmvpe) -> bool:
    if not backing:
        return False
    share, pitched = backing_monophony(backing, rmvpe)
    return pitched >= 0.8 and share < 0.5


MIN_SUNG = 0.12   # under ~12% of the song with a voiced melody = basically instrumental


# ---------------------------------------------------------------- training a new voice


# ---------------------------------------------------------------- the job

def run(job, text: str, prefer_train: bool = False, song_url: str | None = None, choice: str | None = None,
        subject: str | None = None, voice_choice: str | None = None):
    from . import songs
    from .pipeline import ENGINE, CoverOptions, history_items
    from ..core.separate import separate
    from ..core.jobs import Control
    t0 = time.perf_counter()
    plan: dict = {"request": text}

    def push(stage, frac, message, **kw):
        if job.cancel:
            raise jobs.Cancelled()
        if stage == "voice" and kw.get("eta") is not None:
            # a training's own time left moves the voice step's end with it: after its last epoch, "Adding the new
            # voice" counts on from there (rc-eta proof: 93 s -> 1656 s, the deadline the training had beaten)
            plan["voice_until"] = time.time() + float(kw["eta"]) + AFTER_TRAINING_S
        if stage in ("song", "cover"):   # the job sheet: these stages are one step each
            job.step("get" if stage == "song" else "make", part=stage)
            kw.setdefault("step_frac", round(frac, 3))
        if stage == "voice" and plan.get("voice_until") and kw.get("total_left") is None and kw.get("eta") is None:
            # the voice step's own estimate (resolve_voice), then the cover: never a training's worst case for a check
            kw["total_left"] = round(max(5.0, plan["voice_until"] - time.time()) + plan.get("cover_s", 60.0), 1)
        job.push(stage=stage, frac=round(frac, 3), message=message, plan=plan,
                 elapsed=round(time.perf_counter() - t0, 1), **kw)

    req = ambiguity.settle(parse_request(text))
    title_q, person, style, artist = req["song"], req["person"], req["style"], req["artist"]
    duet = split_duet(person, req["by_only"])   # "... as A and B": A as usual, B taking turns (duets.py)
    if duet:
        person = duet["person"]
    search_q = f"{title_q} {artist}" if artist else title_q
    # the library's sample song, named (the first run's "Hold On as Agent Smoke"): used from the library, nothing searched
    lib = None if (song_url or choice or style) else sample_song(title_q, artist)
    # An ambiguous bare title ("Hello"): the answer the user gave, else the first choice, said out loud (never silent)
    if not song_url and not artist and not lib:
        pick, went = ambiguity.resolve(title_q, choice)
        if pick and pick["artist"] and pick["title"]:
            title_q, artist = pick["title"], pick["artist"]
            if style or not pick.get("track", True):   # a version of that song, or only its video was found:
                search_q = f"{title_q} {artist}"            # search for it by its artist (the album track wins)
            else:
                song_url = pick["song_url"]
        elif pick:
            song_url = pick["song_url"]
        if went:
            plan["went_with"] = went
            job.title = f"One-shot: {text} · {went}"
    song_q = f"{title_q} by {artist}" if artist else title_q   # what people read; the search uses search_q
    plan.update(song_query=song_q, person=person, style=style, artist=artist)
    if duet:
        plan["duet"] = {"with": duet["with"], "voice": duet["voice"],   # (named from the start: the steps say both)
                        "display": label_of(duet["voice"]) if duet["voice"] else duet["with"]}

    # Network work for the voice starts now, alongside the song's download and separation (review C6): if there's no
    # voice trained here for this person, find their clips and pre-download the first sources (no GPU involved).
    early = None
    demo = demo_for(person)   # "... as Agent Smoke": nobody to look up, no clips to find
    first_new = bool(duet) and not demo and not installed_for(person)   # (a duet of two new voices: the plan's own line)
    trained_ok = [v for v in installed_for(person) if v.extra.get("trained") and voice_quality(v)["ok"]]
    if (not trained_ok or subject) and not demo:
        # what the request names (a person, a singer, a character, a band...), said in the plan line, or the user's
        # correction or answer from it (phase 15): it decides how the voice's clips are found
        try:
            plan["subject"] = subject_of(person, subject)
        except Exception:
            plan["subject"] = None
    if not demo and not [v for v in installed_for(person) if v.extra.get("trained")] and not (voice_choice or "").startswith("use:"):
        import threading
        early = threading.Thread(target=_prefetch_voice_sources, args=(person, plan.get("subject")), daemon=True,
                                 name="voice-prefetch")
        early.start()

    # The voice step's own estimate from the start (rc-fix7: the song step said "about 5 min" before a 2-hour training):
    # the training when the plan trains, else the check; the one estimate the plan, the button and the countdown use
    voice_path = "use"   # the job sheet's steps for the voice: "use" one that's here, "look" for one made, "train" one
    if not demo and not trained_ok and not (voice_choice or "").startswith("use:"):
        voice_path = "look"
        try:
            from ..doubleagent.service import ONLINE_TYPICAL, check_estimate_s, online_for, train_estimate_s
            n = len(installed_for(person))
            switch = prefer_train and not n   # (the switch only passes a download, never a voice that's here: resolve_voice)
            online = [] if switch or voice_choice == "train" else online_for(person)
            trains = switch or voice_choice == "train" or not (n or online)   # (no voice anywhere: it trains)
            voice_path = "train" if trains else "look"
            plan["train_est_s"] = train_estimate_s(person)   # once: the voice step trains by this same number (rc-eta T2)
            job.stage_est["voice"] = plan["train_est_s"] if trains else check_estimate_s(person, n + min(len(online), ONLINE_TYPICAL))
        except Exception:   # noqa: BLE001 - the stage's typical length, as before
            pass
    else:
        job.stage_est["voice"] = 10.0   # a voice that's here (trained here, picked, the demo): chosen in seconds
    first_s = job.stage_est.get("voice")
    second_path = None
    if duet and not duet["voice"]:   # the second singer's own voice work comes after the first's (duetdl)
        second_path = "train" if prefer_train else "look"
        try:
            from ..doubleagent.service import ONLINE_TYPICAL, check_estimate_s, online_for, train_estimate_s
            nb = [] if prefer_train else online_for(duet["with"])
            second_path = "look" if nb else "train"
            plan["duet"]["train_est_s"] = train_estimate_s(duet["with"])
            job.stage_est["voice"] = job.stage_est.get("voice", 10.0) + (
                plan["duet"]["train_est_s"] if not nb else check_estimate_s(duet["with"], min(len(nb), ONLINE_TYPICAL)))
        except Exception:   # noqa: BLE001
            pass

    second_s = (job.stage_est.get("voice") or 0.0) - (first_s or 0.0)
    plan_steps(job, person, (voice_path, first_s), duet, (second_path, second_s))

    # 1. song (a version like "acoustic" means a cover by someone else, so candidates are tried until one
    #    actually has singing in it)
    what = f"{style} version of “{song_q}”" if style else f"“{song_q}”"
    push("song", 0.0, (plan["went_with"] + ". " if plan.get("went_with") else "") +
         (f"Using {what} from your library" if lib else f"Finding the {what} on YouTube" if style else f"Finding {what} on YouTube"))
    if lib:
        import types
        cands = [types.SimpleNamespace(id=lib["id"], title=lib.get("title") or title_q, channel=lib.get("artist") or "",
                                       url="", note="the sample song in your library", meta=lib)]
    else:
        cands = [songs.from_link(song_url)] if song_url else songs.search(search_q, style=style, words=style_words(style))[:VERSIONS + 2]
    # the song and cover steps' own estimates from the start (rc-polish1: a fresh install has no past runs to learn them
    # from, so the song step said no time left through its separation, about 70 s): this song's length, measured speeds
    try:
        from .pipeline import CoverOptions, estimate, estimate_for
        o = CoverOptions(voice="v", quality="high", dereverb=True, karaoke=True, backing_voice="v", polish=True)
        here = Path(path("uploads_dir")) / lib["file"] if lib and lib.get("file") else None
        e = (estimate(here, o) if here and here.exists()
             else estimate_for(getattr(cands[0], "duration", 0) or TYPICAL_SONG_S, o) if cands else None)
        if e:
            job.stage_est["song"] = e["separating"] + (5.0 if here else FETCH_S)
            job.stage_est["cover"] = e["converting"] + e["mixing"]
            job.step_say("get", part="song", est_s=job.stage_est["song"])
            job.step_say("make", part="cover", est_s=job.stage_est["cover"])
    except Exception:   # noqa: BLE001 - the stages' typical lengths, as before
        pass
    # A version ("acoustic") is someone's cover, and they differ a lot: compare up to VERSIONS that have singing
    # and pick the one that suits the voice once it's known (melody range, clean separation). The album track
    # (no style) or a pasted link: the first one with singing.
    compare = bool(style) and not song_url
    per = VERSIONS if compare else 1
    skipped, versions = [], []
    ahead: dict = {}   # comparing versions: the next one downloads while the GPU separates this one

    def fetch_ahead(pk):
        import threading
        box = {}

        def go():
            try:
                box["had"] = songs.known_song(pk.id)
                box["meta"] = songs.download(pk, songs.register_song)
            except Exception as e:   # noqa: BLE001 - re-raised on the main thread
                box["err"] = e
        t = threading.Thread(target=go, daemon=True, name="song-ahead")
        t.start()
        ahead[pk.id] = (t, box)

    for ci, pick in enumerate(cands):
        n = len(versions)
        label = f"version {n + 1} of up to {VERSIONS}: " if compare else ""
        push("song", 0.02 + 0.9 * n / per, f"Getting “{pick.title}” from your library" if getattr(pick, "meta", None)
             else f"Downloading {label}“{pick.title}”")
        try:
            if getattr(pick, "meta", None):   # the library's own copy (the sample song): nothing to download
                had, meta = True, pick.meta
            elif pick.id in ahead:
                t, box = ahead.pop(pick.id)
                t.join()
                if "err" in box:
                    raise box["err"]
                had, meta = box["had"], box["meta"]
            else:
                had = songs.known_song(pick.id)
                meta = songs.download(pick, songs.register_song, progress=lambda f, pick=pick, label=label, n=n: push(
                    "song", 0.02 + 0.9 * (n + 0.4 * f) / per, f"Downloading {label}“{pick.title}”"))
            if compare and ci + 1 < len(cands) and n + 1 < per:
                fetch_ahead(cands[ci + 1])
        except ModelError:
            if pick is cands[-1] and not versions:
                raise
            skipped.append(pick.title)   # unavailable (removed, region-locked): try the next candidate
            continue
        song = Path(path("uploads_dir")) / meta["file"]
        # separate now (cached for the cover): catches a bad download early and gives the melody's pitch
        stems = separate(song, dereverb=True, karaoke=True, separator=gpu.MODELS.separator, quality="high", one_voice_if_no_lead=True,
                         progress=lambda f, name, pick=pick, label=label, n=n: push(
                             "song", 0.02 + 0.9 * (n + 0.4 + 0.6 * f) / per, f"Separating the vocals of {label}“{pick.title}”"))
        song_hz, sung = vocal_stats(stems["vocals"], gpu.MODELS.converter.rmvpe)
        if not stems.get("backing"):   # a duet: the karaoke split found no lead (core.separate.lead_missing)
            from .pipeline import DUET_NOTE
            plan["duet_note"] = DUET_NOTE
            push("song", 0.1, DUET_NOTE)
        if sung < MIN_SUNG:
            skipped.append(pick.title)
            if not had and compare:
                _drop_song(meta["id"])
            push("song", 0.1, f"“{pick.title}” has hardly any singing (instrumental?), trying the next one")
            continue
        versions.append({"pick": pick, "meta": meta, "song": song, "stems": stems, "hz": song_hz, "sung": sung,
                         "new": not had, "clean": vocal_cleanliness(stems["vocals"]) if compare else None})
        if len(versions) >= per:
            break
    if not versions:
        raise ModelError(f"Couldn't find a version of “{song_q}” with singing in it"
                         + (f" (tried {len(cands)})" if len(cands) > 1 else "") + ". Paste a link to one you like.")

    def use(x):
        pk = x["pick"]
        plan["song"] = {"title": pk.title, "channel": pk.channel, "url": pk.url, "note": pk.note, "style": style,
                        "id": x["meta"]["id"], "sung": x["sung"]}
        if skipped:
            plan["song"]["skipped"] = skipped
        return x["meta"], x["song"], x["stems"], x["hz"]
    meta, song, stems, song_hz = use(versions[0])
    try:   # the cover's own time, for the voice step's countdown
        from .pipeline import CoverOptions, estimate
        plan["cover_s"] = estimate(song, CoverOptions(voice="v", quality="high", dereverb=True, karaoke=True,
                                                      backing_voice="v", polish=True))["total"]
    except Exception:   # noqa: BLE001 - a minute, as before
        pass
    job.stage_est["cover"] = plan.get("cover_s", 60.0)
    # a training's own eta (epochs) is followed by adding the voice, checking it and the cover
    job.after_eta_s = plan.get("cover_s", 60.0) + 60.0

    # 2. voice
    if early:
        early.join()   # the project and its first downloads are ready (or failed quietly; resolve_voice redoes them)
    song_title = (plan.get("song") or {}).get("title")
    job.step_done(sub=f"“{song_title}”, voice and backing separated" if song_title else None)
    job.part = f"voice:{person}"
    control = Control()
    job.control = control   # Pause (top of the page) reaches a one-shot's training through this

    def service():
        jobs.serve_between()
    control.service = service
    try:
        v = resolve_voice(job, person, prefer_train, control, push, plan, choice=voice_choice)
        voice_done(job, plan.get("voice") or {}, v, person)
    except jobs.Paused:
        # Resume continues this one-shot, not a new one: the same song, and straight back to its voice's training
        # (the project keeps its clips and its training's resume point) when that had started
        spec = job.resume_spec or {}
        spec["song_url"] = (plan.get("song") or {}).get("url") or spec.get("song_url")
        if (plan.get("voice") or {}).get("how") == "train":
            spec["prefer_train"], spec["voice_choice"] = True, "train"   # (a training past a voice that's here too)
        raise

    if duet and duet["voice"] and duet["voice"] != v.name:   # a duet's step names both singers (Internal Affairs pass 15)
        push("voice", 1.0, both_voices(label_of(v.name), label_of(duet["voice"])))
    # the gate (phase 15): a weak voice is said plainly, here and with the cover, never handed over silently
    q = voice_quality(v)
    pv = plan.get("voice")
    if pv is not None:
        if q["ok"] and pv.get("quality"):   # a quick cover's honest label, or Train a new voice's note (resolve_voice)
            q = pv["quality"]
        pv["quality"] = q
    if not q["ok"] and not q.get("quick"):   # (a quick cover's label was said already)
        push("voice", 1.0, f"Heads-up: {q['summary']}")

    if duet and not duet["voice"]:
        _second_singer(job, duet, prefer_train, control, push, plan, v)

    # 3. settings + cover
    vhz, speech = voice_f0(v)
    from ..core.voices import sound_range
    rng = sound_range((v.extra or {}).get("f0_range"))   # (a pack's numbers, read as data)
    if len(versions) > 1:   # pick the version that suits this voice: fits its range, separates cleanly
        r = rng or sound_range(plan.get("person_range"))
        sp = speech if rng else plan.get("person_speech", True)
        for x in versions:
            f0 = _LAST_F0.get(str(x["stems"]["vocals"]))
            x["fit"] = pick_fit(r, sp, f0) if r and f0 is not None else None
            x["cost"] = (x["fit"]["cost"] if x["fit"] else 0.0) + version_penalty(x["clean"])
        best = min(versions, key=lambda x: x["cost"])
        meta, song, stems, song_hz = use(best)
        # the other versions stay in the library (one click to try them; taste beats the numbers: the user preferred
        # a version ranked second). Unused ones go with the Library's "songs never used" clean-up after 30 days.
        plan["song"]["compared"] = [{"title": x["pick"].title, "url": x["pick"].url, "id": x["meta"]["id"],
                                     "chosen": x is best, "outside": x["fit"]["outside"] if x["fit"] else None,
                                     **x["clean"]} for x in versions]
    song_f0 = _LAST_F0.get(str(stems["vocals"]))
    if not rng and plan.get("person_range"):   # community voice: the real person's range, from their kept clips
        rng, speech = plan["person_range"], plan.get("person_speech", True)
    key = 0
    if rng and song_f0 is not None:   # fit the melody into the range the voice can actually render
        fit = pick_fit(rng, speech, song_f0)
        octave, key = fit["octave"], fit["key"]
        why = (f"{fit['outside']:.0%} of the melody outside the voice's range "
               f"({rng[0]:.0f}-{rng[2]:.0f} Hz{', from speech' if speech else ''})")
        say = fit_words(fit["outside"])
        plan["settings_fit"] = fit
        if fit["outside"] > 0.25:   # a very high or very low voice (a child's, a cartoon's) against a wide melody
            plan["fit_note"] = (f"{fit['outside']:.0%} of the melody is still outside this voice's range after moving it "
                                f"{'up' if fit['octave'] + fit['key'] / 12 > 0 else 'down'}: those notes will strain or thin out.")
            push("cover", 0.0, plan["fit_note"])
    else:
        if not vhz and plan.get("person_hz"):   # community voice: use the real person's measured speaking pitch
            vhz, speech = plan["person_hz"], plan.get("person_speech", True)
        octave = pick_octave(vhz, speech, song_hz)
        why = (f"song melody ~{song_hz:.0f} Hz, voice ~{vhz:.0f} Hz" if vhz and song_hz
               else "voice range unknown, kept the singer's octave")
        say = "set by the voice's pitch" if vhz and song_hz else None
    plan["settings"] = {"octave": octave, "key": key, "song_pitch_hz": song_hz, "voice_pitch_hz": vhz,
                        "why": why, **({"say": say} if say else {})}   # (why: the numbers, for Deep Cover; say: in plain words)
    # Stacked backing harmonies don't survive RVC (it follows one pitch): keep the original singers there, a bit
    # quieter, and convert only the lead (review B5).
    chordal = chordal_backing(stems.get("backing"), gpu.MODELS.converter.rmvpe)
    plan["settings"]["backing"] = "original (stacked harmonies)" if chordal else "converted"
    opts = CoverOptions(voice=v.name, key=key, octave=octave, quality="high", dereverb=True, karaoke=True,
                        backing_voice=None if chordal else v.name, backing_octave=octave,
                        backing_db=-3.0 if chordal else None, polish=True, pitch_cleanup=True)
    if duet:   # the second singer: a voice here, in the order written; the fit for two sets the key and both octaves
        from dataclasses import replace
        from .duets import DUET_DEFAULT
        if duet["voice"] and duet["voice"] != v.name:
            opts = replace(opts, duet_voice=duet["voice"], duet_way=DUET_DEFAULT, fit=True, backing_voice=None,
                           duet_backing="original" if chordal else None)   # (stacked harmony: the original, as for one)
            plan["duet"].update(way=DUET_DEFAULT, display=label_of(duet["voice"]))
            plan["settings"].pop("say", None)   # (the first voice's fit alone, in words: the duet's own why comes with the cover)
            push("cover", 0.0, f"{label_of(v.name)} and {label_of(duet['voice'])} take turns")
        else:
            plan["duet"].setdefault("alone", duet_alone(duet["with"], duet["voice"], label_of(v.name), first_new))   # (or why the second wasn't found: _second_singer)
            push("cover", 0.0, plan["duet"]["alone"])
    # the exact options this cover used, for "Convert to try a variation" (Internal Affairs m1: the page assumed the
    # backing was converted, so a variation of a stacked-harmony song converted the harmonies after all)
    plan["settings"]["options"] = cover_options_of(opts)
    stage_w = {"separating": (0.0, 0.1), "converting": (0.1, 0.85), "mixing": (0.85, 1.0)}
    from .pipeline import Countdown, estimate
    est = estimate(song, opts)
    clock = Countdown(est)   # its own estimate per stage, so the time left doesn't jump (Internal Affairs P3-4)

    def cprog(stage, frac, msg):
        a, b = stage_w.get(stage, (0.95, 1.0))
        left = clock.left(stage, frac)
        push("cover", a + (b - a) * frac, msg or stage.capitalize(), **({"total_left": left[1]} if left else {}))
    push("cover", 0.0, f"Making the cover with {label_of(v.name)}", total_left=est["total"])
    res = ENGINE.make_cover(song, opts, progress=cprog, title=meta["title"])
    item = next((h for h in history_items() if h["id"] == res.id), None)
    if opts.duet_voice and item:   # the cover's own key and octaves (the fit for two), not the first voice's alone
        duet_settings(plan, item.get("options") or {}, res.notes)
    for k in ("voice_until", "cover_s", "train_est_s"):   # the countdown's own numbers, not part of what was planned
        plan.pop(k, None)
    job.finish("done", message="Finished" if q["ok"] else f"Finished, with a weak voice: {q['summary']}", result=item,
               plan=plan, seconds=res.seconds, notes=res.notes, elapsed=round(time.perf_counter() - t0, 1), quality=q)


def plan_steps(job, person: str, first: tuple, duet: dict | None, second: tuple):
    """The one-shot's steps before anything runs (the job sheet, 1.3): the song; each voice's own (choose one that's
    here, look for one made, or find clips, train and check); the cover. Their times are the plan's own estimates, the
    same the countdown uses. first / second: (path, seconds) for the voice part of each singer."""
    from ..core.separate import SEP
    from ..doubleagent.service import train_parts_s

    def voice(who: str, path: str, secs: float | None) -> list:
        part = f"voice:{who}"
        if path == "use":
            return [{"key": "use", "part": part, "label": "Choose the voice", "est_s": secs or 10.0}]
        if path == "look":
            return [{"key": "look", "part": part, "label": "Look for a voice already made", "est_s": secs}]
        try:
            ts = train_parts_s(who)
        except Exception:   # noqa: BLE001 - the steps without their own times
            ts = {}
        if secs and sum(ts.values()):   # split the plan's own number, so the steps add up to what the strip says
            k = secs / sum(ts.values())
            ts = {n: s * k for n, s in ts.items()}
        return [{"key": "clips", "part": part, "label": f"Find clips of {who}", "est_s": ts.get("clips")},
                {"key": "train", "part": part, "label": "Train the voice", "est_s": ts.get("train")},
                {"key": "check", "part": part, "label": "Check it against real clips", "est_s": ts.get("check")}]
    steps = [{"key": "get", "part": "song", "label": "Get the song",
              "est_s": job.stage_est.get("song") or jobs.typical("auto", "song")}]
    steps += voice(person, *first)
    if duet and not duet.get("voice") and second[0]:
        steps += voice(duet["with"], second[0], second[1] or None)
    steps.append({"key": "make", "part": "cover", "label": "Make the cover",
                  "est_s": job.stage_est.get("cover") or jobs.typical("auto", "cover"),
                  "sub": f"{person} and {duet['with']} taking turns" if duet else None})
    job.plan_steps(steps)
    models = {k.removesuffix("_model"): Path(str(v)).stem for k, v in SEP.items() if k.endswith("_model") and v}
    job.facts("song", **models)
    job.facts("voice", converter="RVC v2", features="HuBERT", pitch="RMVPE")


def voice_done(job, pv: dict, v, person: str):
    """The job sheet: a singer's voice is decided. The step running says what came of it; the part's steps still to
    come won't run (a voice found, so nothing is trained)."""
    if job is None or not hasattr(job, "running_step"):
        return
    cur = job.running_step()
    mine = [s for s in list(job.steps) if s["part"] == job.part]
    if (cur is None or cur["part"] != job.part) and not any(s["state"] == "done" for s in mine):
        job.step("use", label="Choose the voice", est_s=10.0)
        cur = job.running_step()
    q = pv.get("quality") or {}
    name = label_of(v.name)
    sub = (q.get("summary") if pv.get("quick") and q.get("summary") else
           f"Trained “{name}” and added it to your voices" if pv.get("how") == "train" else
           f"Downloaded “{name}”, a shared voice that sounds like {person}" if pv.get("how") == "online" else
           f"Using “{name}”")
    if cur is not None and cur["part"] == job.part:
        job.step_done(sub=sub)
    job.steps_skip()


def voice_alone(job, text: str):
    """The job sheet: a duet's second voice couldn't be had, so the first sings alone (said on the step that found it)."""
    if job is None or not hasattr(job, "running_step"):
        return
    cur = job.running_step()
    if cur is not None and cur["part"] == job.part:
        job.step_done(sub=text)
    job.steps_skip()


TYPICAL_SONG_S = 210.0   # a one-shot's song before it's found: three and a half minutes
AFTER_TRAINING_S = 30.0  # a training's last check, adding the voice and its preview line (measured 20-25 s)
FETCH_S = 20.0           # finding and downloading it (measured 10-30 s)


SEARCH_S = 8.0           # the YouTube search that finds a song already in the library (it isn't downloaded again)


def sample_song(song: str, artist: str | None) -> dict | None:
    """The library's sample song (sample: true, seeded on a fresh install) when a request names it: its title's words,
    exactly, and the artist's too if one is given ("Hold On as Agent Smoke", the first run's suggestion). -> its meta
    (id, file, title...), else None. Used before the ambiguity check: the song on the desk isn't a question."""
    want = ambiguity._tokens(ambiguity.norm_title(song))
    by = ambiguity._tokens(ambiguity.norm_artist(artist or ""))
    if not want:
        return None
    for m in path("uploads_dir").glob("*.json"):
        try:
            meta = json.loads(m.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not meta.get("sample") or not meta.get("file") or not (path("uploads_dir") / meta["file"]).exists():
            continue
        if ambiguity._tokens(ambiguity.norm_title(meta.get("title") or "")) == want and \
                by <= ambiguity._tokens(ambiguity.norm_artist(meta.get("artist") or "")):
            return {**meta, "id": meta.get("id") or m.stem}
    return None


def library_song(song: str, artist: str | None) -> Path | None:
    """The library's copy of a requested song (uploads/), when the request clearly names one: every word of the
    title and of the artist in its title. A bare title counts only when it names exactly one song. None: not here."""
    want = ambiguity._tokens(ambiguity.norm_title(song))
    by = ambiguity._tokens(ambiguity.norm_artist(artist or ""))
    if not want:
        return None
    found = []
    for m in path("uploads_dir").glob("*.json"):
        try:
            meta = json.loads(m.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        words = ambiguity._tokens(f"{meta.get('title') or ''} {meta.get('name') or ''}")
        f = path("uploads_dir") / (meta.get("file") or "")
        if meta.get("file") and want <= words and by <= words and f.exists():
            found.append(f)
    return found[0] if len(found) == 1 or (found and by) else None


def cover_eta(voice: str, song: Path | None = None) -> dict:
    """A one-shot with an installed voice, in seconds: {low, high, song_here}. A song not in the library: low = it was
    fetched and separated before, high = a typical song fetched and separated now. A song in the library (song): its
    own length and whatever of it is already separated (Internal Affairs P3-4: "1-18 min" for a cached song that
    took 27 s). From the measured speeds."""
    from .pipeline import CoverOptions, estimate, estimate_for
    o = CoverOptions(voice=voice, quality="high", dereverb=True, karaoke=True, backing_voice=voice, polish=True)
    if song is not None:
        try:
            e = estimate(song, o)
        except Exception:   # noqa: BLE001 - an unreadable file: the general range
            song = None
        else:
            return {"low": round(e["total"] + 5), "high": round((e["total"] + SEARCH_S) * 1.3 + 5), "song_here": True}
    e = estimate_for(TYPICAL_SONG_S, o)
    return {"low": round(e["converting"] + e["mixing"] + 5), "high": round(FETCH_S + e["total"] + 10), "song_here": False}


def cover_options_of(opts: "CoverOptions") -> dict:
    """A cover's options as the Convert form takes them (the voice is the plan's; unset options left out). A duet's
    plan stays with its cover: it's cut for that song's lines, never for the next song the form converts."""
    from dataclasses import asdict
    return {k: v for k, v in asdict(opts).items() if k not in ("voice", "duet_plan") and v is not None}


def _second_singer(job, duet: dict, prefer_train: bool, control, push, plan: dict, first) -> None:
    """A duet's second singer who isn't a voice here (duetdl; the user, 2026-11-10: a duet where neither voice exists):
    found the way the first was, with its own plan (resolve_voice writes the voice, its pitch and range there): a shared
    voice downloaded and checked, or one trained when nothing's found or Train is on. With nothing usable, the first
    sings it alone, said plainly, and the training is offered as the next step (plan["duet"]["next"]). Sets
    duet["voice"] when it's found."""
    from ..doubleagent.service import NothingToUse
    who, pb = duet["with"], {"train_est_s": plan["duet"].get("train_est_s")}
    if job is not None:
        job.part = f"voice:{who}"   # (the job sheet: the second singer's own part)
    try:
        pb["subject"] = subject_of(who, None)
    except Exception:   # noqa: BLE001 - found by name alone, as before
        pb["subject"] = None
    try:
        vb = resolve_voice(job, who, prefer_train, control, push, pb)
    except NothingToUse as e:
        n = (e.next or {}).get("others") or 0
        said = (f"The one shared voice of {who} wasn't close enough" if n == 1 else
                f"None of the {n} shared voices of {who} was close enough" if n else f"No shared voice of {who} was close enough")
        plan["duet"].update(alone=f"{said}, so {label_of(first.name)} sings it alone.", next=e.next)
        voice_alone(job, plan["duet"]["alone"])
        return
    except jobs.Paused:
        spec = job.resume_spec or {}
        spec["song_url"] = (plan.get("song") or {}).get("url") or spec.get("song_url")
        if (pb.get("voice") or {}).get("how") == "train":
            spec["prefer_train"] = True   # (the first is a voice here by now: the switch only reaches the second)
        raise
    except ModelError as e:   # nothing to check with and nothing found: the first alone, the short reason said
        why = getattr(e, "why", None) or str(e).rstrip(".")
        plan["duet"]["alone"] = f"{who} couldn't be made this time: {why}. {label_of(first.name)} sings it alone."
        voice_alone(job, plan["duet"]["alone"])
        return
    pv = pb.get("voice") or {}
    voice_done(job, pv, vb, who)
    plan["duet"].update(how=pv.get("how"), checked=pv.get("checked"), quality=pv.get("quality"))
    if vb.name == first.name:   # (the same voice answers to both: said as before)
        return
    duet["voice"] = vb.name
    plan["duet"].update(voice=vb.name, display=label_of(vb.name))
    push("voice", 1.0, both_voices(label_of(first.name), label_of(vb.name)))


def both_voices(first: str, second: str) -> str:
    """A duet's voice step, once both singers are known: the first one's own line named only it."""
    return f"Using your voices “{first}” and “{second}”"


def fit_words(outside: float) -> str:
    """How much of the melody the fit put inside the voice's range, in plain words: the basic view's half of the settings'
    why (Internal Affairs pass 15: its Hz numbers belong in Deep Cover)."""
    return ("the whole melody in the voice's range" if outside < 0.005 else
            "most of the melody in the voice's range" if outside <= 0.25 else
            "much of the melody past the voice's range")


def duet_settings(plan: dict, used: dict, notes: list) -> None:
    """A duet's settings as the cover made them: the fit for two sets one key and each singer's octave while the cover
    runs (pipeline._fit_duet), so the plan's first numbers (the first voice's own fit) give way to the cover's own
    (Internal Affairs D1: the done line said the first voice's key, -6, for a duet made at -5). used: the history's
    options for the cover, read as data."""
    s = plan.setdefault("settings", {})
    for k in ("key", "octave", "duet_octave"):
        v = used.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            s[k] = int(v)
            if isinstance(s.get("options"), dict):
                s["options"][k] = int(v)
    # why, as the cover said it: the fit for two, or why there was none (neither voice has a measured range)
    said = next((n for n in notes or [] if isinstance(n, str) and n.startswith(("Fit for two:", "Fit to voice:"))), None)
    if said:
        s["why"] = said.split(":", 1)[1].strip().rstrip(".")
    s.pop("say", None)   # (the first voice's fit alone, in words: not the duet's)
    plan.pop("settings_fit", None)   # (the first voice's alone: no octave pick between two of its fits on a duet)


def duet_alone(with_: str, voice: str | None, first: str, first_new: bool = False) -> str:
    """Why a duet asked for is sung by one voice: the second isn't a voice here, or it's the same voice as the first.
    first_new: neither singer is a voice here yet, so the plan says which comes first (one voice per one-shot)."""
    if voice:
        return f"{with_} is the same voice as {first} here, so {first} sings it alone."
    if first_new:
        return (f"Neither {first} nor {with_} is one of your voices yet. {first} comes first and sings it alone; "
                f"then get {with_}'s voice in DoubleAgent and ask again for the duet.")
    return f"{with_} isn't one of your voices yet, so {first} sings it alone. Get their voice in DoubleAgent, then ask again."


VOICE_CHOICE = re.compile(r"check|train|use:[a-z0-9][a-z0-9-]*")


def voice_choices(person: str, voices: list, song: Path | None = None, others: int = 0, failed: str | None = None) -> list[dict]:
    """The plan's voice question ("Ask me each time", the user's decision) when installed voices that weren't trained
    here match: use one now, check them against real clips first, or train a better one first, each with its time.
    failed: why the last check couldn't be done on these clips (service.check_failed): the check isn't offered again
    until clips are added; training says why (rc-polish1).
    -> [{choice, label, voice?, eta_s: {low, high}, detail?}] (the page sends `choice` back as voice_choice)."""
    from ..core.voices import display_name
    from ..doubleagent.service import check_estimate_s, train_estimate_s
    out = [{"choice": f"use:{v.name}", "voice": v.name, "label": f"Use {display_name(v)} now",
            "eta_s": {k: x for k, x in cover_eta(v.name, song).items() if k != "song_here"}} for v in voices]
    cover = out[0]["eta_s"] if out else cover_eta("", song)
    n = len(voices) + others   # the check also downloads and tests the community voices found online
    chk, tr = check_estimate_s(person, n), train_estimate_s(person)
    if not failed:
        out.append({"choice": "check", "label": f"Check {'them' if n > 1 else 'it'} against real clips first",
                    "eta_s": {"low": round(chk + cover["low"]), "high": round(chk + cover["high"])},
                    "detail": f"Uses one if it sounds like {person}; if none does, it trains one (about "
                              f"{round(tr / 60)} min more)."})
    out.append({"choice": "train", "label": f"Train a better {person} voice first",
                "eta_s": {"low": round(tr + cover["low"]), "high": round(tr + cover["high"])},
                **({"detail": f"The last check couldn't be done ({failed}). Adding clips of {person} in DoubleAgent "
                              "lets it check again."} if failed else {})})
    return out


def start_oneshot(body: dict):
    """Queue a one-shot cover (from the page, or Resume after a pause). voice_choice: the answer to the plan's voice
    question (voice_choices)."""
    from .pipeline import cancel_presep
    text = (body.get("text") or "").strip()
    req = ambiguity.settle(parse_request(text))   # friendly error now rather than inside the job
    choice = (body.get("choice") or "").strip() or None
    subject = (body.get("subject") or "").strip() or None   # the user's pick from the plan line (phase 15)
    voice_choice = (body.get("voice_choice") or "").strip() or None
    if voice_choice and not VOICE_CHOICE.fullmatch(voice_choice):
        raise ModelError("Pick one of the voice choices the plan offered.")
    key = ambiguity.song_key(req["song"], req["artist"])
    if req["artist"] is None and choice:
        ambiguity.remember(key, choice, ambiguity.cached_choices(req["song"]))   # until a different song is requested
    elif req["artist"] is None and (known := ambiguity.recall(key)):
        choice = known["chosen"]["song_url"]   # the same song again: the answer given stays in effect
    else:
        ambiguity.requested(key)
    if any(j.kind == "auto" and not j.finished for j in jobs.JOBS.values()):
        raise ModelError("A one-shot cover is already running. Wait for it, or cancel it.")
    cancel_presep()
    job = jobs.Job("auto")
    jobs.JOBS[job.id] = job
    job.resume_spec = {"kind": "oneshot", "text": text, "prefer_train": bool(body.get("prefer_train")),
                       "song_url": body.get("song_url") or None, "choice": choice, "subject": subject,
                       "voice_choice": voice_choice, "label": f"One-shot: {text}"}
    job.push(stage="queued", frac=0, message="Waiting for the GPU", plan={"request": text})
    jobs.GPU_QUEUE.put((job, lambda job: run(job, text, bool(body.get("prefer_train")), body.get("song_url") or None, choice,
                                             subject, voice_choice)))
    return job


# Pause / Resume (core.worklist): a one-shot keeps making its cover while voice work is held, but sets its
# training aside; Resume starts a paused one-shot again
worklist.register_pausable("auto", partly=True)
worklist.register_resume("oneshot", lambda spec: start_oneshot({"text": spec["text"], "prefer_train": spec.get("prefer_train"),
                                                                 "song_url": spec.get("song_url"), "choice": spec.get("choice"),
                                                                 "subject": spec.get("subject"),
                                                                 "voice_choice": spec.get("voice_choice")}))
