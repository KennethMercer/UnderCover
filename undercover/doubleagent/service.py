"""DoubleAgent's public surface: find, check, make and improve the voice of a person.

Other modules (FrontMan's one-shot, SpeakEasy) use voices through this file only:
  installed_for / online_for   voices for a person (installed: trained here first; online community models)
  resolve_voice                a good voice of a person: use one trained here, else community voices that pass a
                               measured check against real clips (voicecheck.py; results remembered), else train one
  train_new_voice              find clips -> prepare -> auto-confirm the main voice -> train -> add to the voices
  project_for / is_musician    the person's training project (singers get their songs, not just interviews)
  voice_f0, undertrained       facts about a voice
  speaking_pitch               how the voice's person sounds when they talk (SpeakEasy pitches its Reader to it)
  cadence_pack / cadence_ref   a voice's cadence (phase 4: the reference clip + numbers SpeakEasy reads by)
  cadence_status               has / can make / queued, for a voice row
  start_cadence, start_new_voice   "Train cadence" / "New voice" as queue items (now or tonight)
"""
import json
import re
from pathlib import Path
import time

from ..core.config import CONFIG, path
from ..core.voices import ModelError, display_name, slug, sound_range
from ..core import fsutil, gpu, jobs
from ..core.jobs import Paused


def find_installed(person: str):
    """Best installed voice for this person (trained here first, then the newest)."""
    c = installed_for(person)
    return c[0] if c else None


def undertrained(v, min_steps: int = 900) -> bool:
    """A voice trained here with less than about a Quick run (e.g. a smoke test) isn't used automatically."""
    ex = v.extra or {}
    if not ex.get("trained"):
        return False
    try:
        from .project import Project
        spe = Project.load(ex["project"]).train.get("steps_per_epoch") or 0
    except Exception:
        return False
    return bool(spe) and int(ex.get("epoch") or 0) * spe < min_steps


def names_person(name: str, key: str) -> bool:
    """Whether a voice's name is this person's: exactly (key: the person's name as a voice's is written, slug()), or one
    built from it (firstname-lastname-uc, ...)."""
    if name == key or name.startswith(key + "-") or name.endswith("-" + key):
        return True
    generic = {"uc", "rvc", "v1", "v2", "model", "voice", "ai", "new", "hq"}
    toks, vt = key.split("-"), [t for t in name.split("-") if t not in generic and not t.isdigit()]
    # all the person's words in the voice name, or a voice named by part of the name incl. the surname
    return bool(vt) and (all(t in vt for t in toks) or (set(vt) <= set(toks) and toks[-1] in vt))


def installed_for(person: str) -> list:
    """Installed voices for this person: exact name, or a name built from it (firstname-lastname-uc, ...).
    Voices trained in UnderCover first, then the newest."""
    from ..core.voices import listed_voices
    key = slug(person)
    if not key:
        return None
    from ..core import ear
    cands = [v for v in listed_voices() if names_person(v.name, key) and not undertrained(v)]
    # trained first; then the one the user's thumbs like (the ear everywhere), the exact name, the newest
    cands.sort(key=lambda v: (bool(v.extra.get("trained")), ear.liking(v.name), v.name == key, v.installed), reverse=True)
    return cands


def find_online(person: str):
    """Best community model whose name clearly names this person (all name words present)."""
    r = online_for(person, 1)
    return r[0] if r else None


ONLINE_MAX = 4   # community voices a one-shot downloads and checks at most (stopping at the first good one): a first
# cover from a download takes minutes, a training hours (the user, 2026-11-10; the maintainers' notes, oneshot-fastest)
ONLINE_TYPICAL = 2   # ...and how many a plan's time counts on (the first is usually good; the countdown follows the work)


def online_for(person: str, n: int = ONLINE_MAX) -> list:
    """Community models online whose name contains every word of the person's name (best ranked first, v1 models after
    every v2 one), skipping ones already installed and ones a check found unusable before (wrong person, broken). A
    weak or rough one checked before comes back: it's still better than hours of training."""
    from . import voicecheck
    from ..core.voices import search, voices_dir
    toks = [w for w in re.findall(r"\w+", person.lower()) if len(w) > 1]
    try:
        results = search(person, limit=15)
    except ModelError:
        return []
    v2, v1 = [], []
    for r in results:
        text = f"{r.name} {r.file} {r.repo}".lower()
        if not all(t in text for t in toks) or (r.version or "v2") not in ("v1", "v2") or (r.size or 0) >= 400e6:
            continue
        if (voices_dir() / slug(r.name)).exists():
            continue
        q = _quality_cache().get(_qkey(person, r.repo + "/" + r.file))
        if q and (q["verdict"] == "broken" or (q.get("v") == CHECK_VERSION and not voicecheck.usable(q))):
            continue
        (v2 if (r.version or "v2") == "v2" else v1).append(r)
    return (v2 + v1)[:n]


# ---------------------------------------------------------------- measured quality (voicecheck.py)

CHECK_VERSION = 3   # 2: 8 phrases, bootstrap lower bound, pitch + content (2026-10-09); 3: singers tested on singing (2026-10-10)


def _quality_file():
    from ..core.config import path
    return path("cache_dir") / "voice_quality.json"


def _quality_cache() -> dict:
    import json
    f = _quality_file()
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except ValueError:
        return {}


def _qkey(person: str, ident: str) -> str:
    return f"{slug(person)}|{ident}"


def clip_set(proj) -> str:
    """The real clips a check judges by: the reference voice and the kept phrases, as a short fingerprint. A verdict is
    reused only on the same clips (rc-fix3, IA pass 11 A3: a verdict made on another artist's songs kept a good voice
    out of every later check)."""
    import hashlib
    ids = sorted(p.id for p in proj.training_phrases())
    ref = (proj.reference or {}).get("clip") or ""
    return hashlib.sha1(("|".join([proj.name, ref] + ids)).encode("utf-8")).hexdigest()[:12]


def _remember(person: str, ident: str, q, clips: str | None = None):
    import json
    c = _quality_cache()
    c[_qkey(person, ident)] = {**q.to_json(), "v": CHECK_VERSION, "checked": time.strftime("%Y-%m-%d %H:%M"),
                               **({"clips": clips} if clips else {})}
    _quality_file().write_text(json.dumps(c, indent=1), encoding="utf-8")


def _remember_broken(person: str, ident: str, name: str, why: str):
    import json
    c = _quality_cache()
    c[_qkey(person, ident)] = {"voice": name, "score": 0.0, "baseline": 0.0, "phrases": 0, "seconds": 0.0,
                               "verdict": "broken", "note": why[:200], "checked": time.strftime("%Y-%m-%d %H:%M")}
    _quality_file().write_text(json.dumps(c, indent=1), encoding="utf-8")


def _failed_file():
    return path("cache_dir") / "voice_check_failed.json"


def _failed_all() -> dict:
    try:
        return json.loads(_failed_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _clips_of(person: str) -> str:
    from .night import _project_named
    proj = _project_named(person)
    return clip_set(proj) if proj is not None else ""


def check_failed(person: str) -> str | None:
    """Why the last check of this person's voices couldn't be done, while it still holds: on the same clips, within 30
    days. The plan then offers what can work instead (training, or adding clips; MASTERPLAN principle 10), not the same
    check again (rc-polish1: the retry offered "Check them against real clips first", which had just failed)."""
    rec = _failed_all().get(slug(person))
    if not rec or time.time() - rec.get("at", 0) > 30 * 86400:
        return None
    try:
        return rec["why"] if rec.get("clips") == _clips_of(person) else None   # clips added since: worth checking again
    except Exception:   # noqa: BLE001 - unreadable project: as if it held
        return rec["why"]


def _remember_failed(person: str, why: str | None, proj=None):
    """A check that couldn't be done (why), on these clips; why=None: one that ran, forgotten."""
    c = _failed_all()
    if why is None and slug(person) not in c:
        return
    if why is None:
        c.pop(slug(person), None)
    else:
        c[slug(person)] = {"why": why, "clips": clip_set(proj) if proj is not None else "", "at": round(time.time())}
    try:
        fsutil.write_text(_failed_file(), json.dumps(c, indent=1))
    except OSError:
        pass


def _ident(v) -> str:
    return f"installed:{v.name}:{v.installed}"


def is_musician(person: str) -> bool:
    """True when YouTube Music has album tracks by this person (so their singing voice is out there to learn
    from, not just interviews). ~3 s; any failure counts as "no"."""
    from ..core.youtube import YouTubeBlocked, _music_tracks
    toks = [w for w in re.findall(r"\w+", person.lower()) if len(w) > 1]
    for _ in range(2):
        try:
            tracks = _music_tracks(person, n=6)
        except YouTubeBlocked:
            raise   # unknown, not "no": deciding now would build the wrong kind of project
        except Exception:
            tracks = []
        from .sources import SPOKEN
        by = [t for t in tracks if all(tok in t.title.split(" - ")[0].lower() for tok in toks)
              and not SPOKEN.search(t.title)]   # speeches and audiobooks are listed as music too
        if len(by) >= 2:
            return True
        if tracks:   # got an answer, it's just not this person's music
            return False
    return False


def project_for(person: str, mode: str | None = None, subject: dict | None = None):
    """The Train-tab project for this person that isn't finished yet (or a new one). Musicians get "both":
    interviews (for the voice check's other speakers) plus isolated vocals from their songs, so the trained
    voice has actually sung. mode: the person's own choice (DoubleAgent's Speaking / Singing) instead of that guess:
    a new project starts in it; an existing one is left for apply_mode (train_new_voice calls it).
    subject: the request's reading (subject_of). A character's voice is in its scenes (rc-fix2): its project speaks,
    never gets songs (YouTube Music has "Plankton" tracks by other artists), and one made before is corrected."""
    from . import project as P
    character = (subject or {}).get("kind") == "character"
    key = slug(person)
    proj = next((P.Project.load(p["name"]) for p in P.list_projects()
                 if slug(p["person"]) == key and not p["train"].get("exported")), None)
    if proj is None:
        return P.Project.create(person, mode or ("speaking" if character else "both" if is_musician(person) else "speaking"))
    if character:
        return fit_character(proj, person)
    if not mode and proj.mode == "speaking" and not proj.train.get("epoch") and is_musician(person):
        proj = _add_songs(proj, person, "both")   # an interviews-only project for a singer (nothing trained yet)
    return proj


SONG_NOTE = "a song, not the character's scenes"


def fit_character(proj, person: str):
    """A project for a character that was made as a singer's (rc-fix2: "plankton" was "both", its first sources
    other artists' album tracks): it speaks now, its songs are unticked (never deleted: the user can tick one back),
    the voices are found again among what's left, and the show's scenes are searched when it has none. The user's
    own sources stay as they are, and a project that has trained is left alone."""
    from . import project as P
    from . import sources as srcmod
    if proj.train.get("epoch"):
        return proj
    with P.lock(proj.name):
        proj = P.Project.load(proj.name)
        changed = proj.mode != "speaking"
        proj.mode = "speaking"
        off = []
        for s in proj.sources:
            if s.selected and not s.user and srcmod.is_song(s):
                s.selected, s.note = False, SONG_NOTE
                off.append(s.id)
        changed = changed or bool(off)
        scenes = [s for s in proj.sources if s.selected and (s.extra or {}).get("kind") == "scene"]
        if not scenes:
            try:
                found = srcmod.search(person, "speaking", force="character")
            except ModelError:
                found = []
            have = {s.id for s in proj.sources}
            new = [s for s in found if s.id not in have]
            proj.sources += new
            changed = changed or bool(new)
        if off and any(p.source in off for p in proj.phrases):
            # the voices were clustered with the songs in: again without them (the reference may have been a singer)
            if not (proj.reference.get("confirmed") and not proj.reference.get("auto")):
                proj.reference = {}
            try:
                P.find_speakers(proj)
            except ModelError:
                proj.speakers, proj.reference = [], {}
        if changed:
            proj.save()
    return P.Project.load(proj.name)


def _add_songs(proj, person: str, mode: str):
    """Add sources of the person singing to a speech project and switch it to `mode` (both / singing)."""
    from . import project as P
    from . import sources as srcmod
    try:
        sung = srcmod.search(person, "singing")
    except ModelError:
        sung = []
    with P.lock(proj.name):
        proj = P.Project.load(proj.name)
        have = {s.id for s in proj.sources}
        proj.sources += [x for x in sung if x.id not in have]
        proj.mode = mode
        proj.save()
    return proj


def apply_mode(proj, person: str, mode: str | None):
    """The person's Speaking / Singing choice (DoubleAgent's line, a queued Train tonight) on a project that hasn't
    trained yet. Nothing searched: the search follows it. Speech so far and they chose singing: their songs are added.
    Chose speaking for a project that has songs: it keeps them (they can be unticked in Deep Cover's steps).
    A project that has trained keeps its mode."""
    from . import project as P
    if not mode or proj.mode == mode or proj.train.get("epoch"):
        return proj
    if not proj.sources:
        with P.lock(proj.name):
            proj = P.Project.load(proj.name)
            proj.mode = mode
            proj.save()
        return proj
    if proj.mode == "speaking":
        return _add_songs(proj, person, mode)
    return proj


def reference_clips(job, person: str, control, push, subject: dict | None = None, left=None):
    """Make sure the person's project has the real voice identified and some phrases by other people (the
    test material): prepares one source at a time, at most three. These are training clips too. For a character
    the reference must be the voice heard in its scenes (phase 15: community voices of a cartoon character were judged against
    a podcast host), so scenes are prepared first and a reference without scene minutes isn't trusted.
    left(seconds): told the clip work still to do as it goes (IA pass 13: the countdown sat at 27 s for 1½ min), from
    the sources still needed at this PC's measured rate, and how far the current one is."""
    from . import project as P
    from . import sources as srcmod
    from .subject import search_kind
    from ..core.speaker import SpeakerEmbedder
    m = _check_speed()
    per = m.get("per_source") or CHECK_PER_SOURCE_S
    proj = project_for(person, subject=subject)
    need = clip_work(proj)[1] or 0
    say = left or (lambda s: None)
    if not proj.sources:
        say((m.get("search") or CHECK_SEARCH_S) + need * per)
        push("voice", 0.02, f"Finding clips of {person} to check voices against")
        t = time.time()
        force, words = search_kind(subject)
        found = srcmod.search(person, proj.mode, force=force, words=words)
        _record_check("search", time.time() - t)
        with P.lock(proj.name):
            proj = P.Project.load(proj.name)
            if not proj.sources:
                proj.sources = found
                proj.save()
        need = clip_work(proj)[1] or need

    from . import voicecheck
    have: dict = {}

    def readers() -> bool:   # (only asked when the clips have no other speakers; made once and kept)
        if "r" not in have:
            have["r"] = bool(voicecheck.reader_phrases())
        return have["r"]

    def ready(pr, k):
        # The voice heard most could be an interviewer when only one source is in. Like the training page,
        # trust it once it's in 2+ sources, and only when there's other speech to test with: the clips' own other
        # speakers, or the Readers (rc-fix7: a person's solo speeches have none)
        ref = pr.reference
        if k and not ref.get("scene_minutes") and not (ref.get("confirmed") and not ref.get("auto")):
            return False   # a character's voice comes from its scenes, unless the user picked the voice themselves
        return (ref.get("clip") and ref.get("sources", 0) >= 2
                and (any(x.reason == "other speaker" for x in pr.phrases) or readers()))
    emb = SpeakerEmbedder()
    for done in range(3):
        proj = P.Project.load(proj.name)
        k = srcmod.kinds(proj)
        if ready(proj, k):
            break
        todo = sorted((s for s in proj.sources if s.selected and s.status not in ("ready", "failed")
                       and (not k or k.get(s.id) == "scene" or s.user)),   # a character: only its scenes (or the user's own)
                      key=lambda s: k.get(s.id) != "scene")[:1]   # scenes first (stable: the search's order otherwise)
        todo = [s.id for s in todo]
        if not todo:
            break
        n = max(need, done + 1)   # (a source that didn't make it ready yet: one more is needed)
        say((n - done) * per)
        push("voice", 0.04, f"Getting real clips of {person} to check voices against")
        t = time.time()

        def prog(f, label, n=n, done=done, **kw):
            say(max(0.0, n - done - f) * per)
            push("voice", 0.04 + 0.1 * f, f"Getting real clips of {person}: {label}")
        try:
            P.prepare_sources(proj.name, todo, gpu.MODELS.separator, emb, cancel=lambda: job.cancel or job.pausing,
                              stop=lambda: job.cancel or getattr(control, "stop", False),
                              progress=prog, between=control.service,
                              friendly=lambda e: jobs.friendly(e, "preparing a source"))
        except P.Cancelled:
            raise Paused() if job.pausing else jobs.Cancelled()
        if all(s.status == "ready" for s in P.Project.load(proj.name).sources if s.id in todo):
            _record_check("per_source", time.time() - t)   # (a source that failed in seconds would make the rate too quick)
    say(0.0)
    proj = P.Project.load(proj.name)
    if proj.speakers and not proj.reference.get("confirmed"):
        with P.lock(proj.name):
            proj = P.Project.load(proj.name)
            P.set_reference(proj, cluster=proj.reference["cluster"], auto=True)
            proj.save()
    return P.Project.load(proj.name)


def subject_of(person: str, pick: str | None = None) -> dict:
    """What a voice request names, read from a quick search (subject.py), with the user's correction or answer.
    Stable per name (P9-6: "plankton" read as a cartoon character in one pass and a real person in the next): the
    first sure reading (or the user's pick) is kept in cache/subjects.json and used again; a downloaded voice named
    "<name> (<show>)" makes it a character from that show."""
    from .subject import apply_pick, classify
    key = slug(person)
    memo = _subjects()
    if pick:
        r = apply_pick(person, {}, pick)
        if r.get("kind") in ("person", "character", "role"):
            memo[key] = r
            _save_subjects(memo)
        return r
    if memo.get(key, {}).get("picked"):
        return memo[key]   # the user's own pick wins over everything
    # a downloaded voice of this name that names its show (in brackets, its folder or where it came from:
    # "plankton-spongebob", ".../Plankton__SpongeBob___RVC_v2") wins over a web guess, a remembered one too (RC pass A:
    # "pink pony club as plankton" read as a character, a person and a singer on three fresh installs)
    show = _show_hint(person)
    if show:
        m = memo.get(key) or {}
        if m.get("kind") == "character" and (m.get("show") or "").lower() == show.lower():
            return m
        r = {"kind": "character", "show": show.lower(), "how": "scenes and voice lines", "evidence": [], "from": "voice",
             "label": f"{person} is a character from {_show_title(show)}: looking for scenes and voice lines from the "
                      "show, not interviews about it.",
             "choices": [{"id": "person", "label": f"{person} is a real person"}]}
        memo[key] = r
        _save_subjects(memo)
        return r
    if key in memo:
        return memo[key]
    r = classify(person)
    if r.get("kind") in ("person", "character", "singer", "group"):
        memo[key] = r
        _save_subjects(memo)
    return r


def _subjects() -> dict:
    try:
        return json.loads((path("cache_dir") / "subjects.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_subjects(memo: dict):
    try:
        fsutil.write_text(path("cache_dir") / "subjects.json", json.dumps(memo, indent=1))
    except OSError:
        pass


# Shows a downloaded voice's folder or source may name ("plankton-spongebob", "Plankton__SpongeBob___RVC_v2"): famous
# animated shows and game series, plus every show a character was read from before (cache/subjects.json). A folder's
# other words alone ("morgan-freeman-narrator") aren't a show.
KNOWN_SHOWS = ("spongebob", "simpsons", "family guy", "south park", "futurama", "rick and morty", "bobs burgers",
               "american dad", "king of the hill", "adventure time", "regular show", "gravity falls", "avatar",
               "pokemon", "sesame street", "muppets", "looney tunes", "scooby doo", "peppa pig", "paw patrol", "bluey",
               "shrek", "toy story", "star wars", "mario", "sonic", "minecraft", "fortnite", "genshin", "overwatch",
               "league of legends", "naruto", "dragon ball", "one piece", "my little pony", "steven universe",
               "invader zim", "hey arnold", "rugrats", "phineas and ferb", "teen titans", "transformers",
               "teenage mutant ninja turtles", "winnie the pooh", "thomas the tank engine", "garfield")


def _show_in(text: str, person: str) -> str | None:
    """The known show a voice's folder name or source names, besides the person's own words."""
    words = re.findall(r"[a-z0-9]+", text.lower().replace("'", ""))
    joined = f" {' '.join(words)} "
    own = set(re.findall(r"[a-z0-9]+", person.lower()))
    seen = {(r.get("show") or "").lower() for r in _subjects().values() if r.get("kind") == "character" and r.get("show")}
    for show in sorted(set(KNOWN_SHOWS) | {s for s in seen if s}, key=len, reverse=True):   # the longest name first
        if f" {show} " in joined and not set(show.split()) <= own:
            return show
    return None


def _show_title(show: str) -> str:
    return {"spongebob": "SpongeBob", "bobs burgers": "Bob's Burgers"}.get(show.lower(), show if any(c.isupper() for c in show)
                                                                            else show.title())


def _show_hint(person: str) -> str | None:
    """The show a downloaded voice of this person names: in brackets in its display name ("Plankton (SpongeBob)"), or
    in its folder name or source link ("plankton-spongebob", ".../Plankton__SpongeBob___RVC_v2"). A voice counts when
    it's matched to the person by its folder name, or its display name, brackets aside, is the person."""
    from ..core.voices import list_voices
    mine = {v.name for v in installed_for(person) or []}
    for v in list_voices():
        shown = display_name(v)
        bare = slug(re.sub(r"\([^)]*\)", " ", shown))
        if not (v.name in mine or bare == slug(person) or bare.startswith(slug(person) + "-")):
            continue
        m = re.search(r"\(([^)]{3,40})\)", shown)
        if m:
            return m.group(1).strip()
        hit = _show_in(f"{v.name} {(v.source or '').split('?')[0]}", person)   # only known shows match: a host isn't one
        if hit:
            return hit
    return None


def _prefetch_voice_sources(person: str, subject: dict | None = None):
    """Create/find the person's project, search their sources and download the first two (network only)."""
    from . import sources as srcmod
    from .subject import search_kind
    try:
        proj = project_for(person, subject=subject)
        if not proj.sources:
            from . import project as P
            force, words = search_kind(subject)
            found = srcmod.search(person, proj.mode, force=force, words=words)
            with P.lock(proj.name):
                cur = P.Project.load(proj.name)
                if not cur.sources:
                    cur.sources = found
                    cur.save()
            proj = P.Project.load(proj.name)
        for s in [s for s in proj.sources if s.selected and s.status not in ("ready", "failed")][:2]:
            srcmod.download(s, proj.dir / "raw")
    except Exception:
        pass   # best effort: the normal path does all of this again if needed


CHECK_SEARCH_S = 15.0       # finding sources of the person when the project has none yet
CHECK_PER_SOURCE_S = 120.0  # one source fetched and prepared for the check (measured 125 s, a politician's speeches, a free GPU)
CHECK_PER_VOICE_S = 40.0    # one voice downloaded and checked against the clips (the same run: 32 s each)


def clip_work(proj) -> tuple[int, int]:
    """What the check's clip step will do for this project (reference_clips): (searches, sources to prepare). It
    prepares one source at a time until the person's voice is heard in two of them, three at most."""
    if proj is None or not proj.sources:
        return 1, 2
    ref = proj.reference or {}
    if ref.get("clip") and ref.get("sources", 0) >= 2:
        return 0, 0
    left = [s for s in proj.sources if s.selected and s.status not in ("ready", "failed")]
    return 0, min(len(left), 3, max(1, 2 - int(ref.get("sources", 0) or 0)))


def check_estimate_s(person: str, voices: int) -> float:
    """Seconds to check this many voices against real clips of the person, from the work it will do (IA pass 13: "a
    few minutes" said, about 10 min taken, 7 of them getting clips): the search when there's nothing yet, the
    sources still to prepare, each candidate downloaded and checked, at the rates measured on this PC; then the chosen
    one's preview line."""
    from .night import _project_named
    from ..core.voicepreview import ESTIMATE_S
    try:
        searches, sources = clip_work(_project_named(person))
    except Exception:   # noqa: BLE001 - an odd project: the fresh case
        searches, sources = 1, 2
    m = _check_speed()   # measured on this PC (P8-4: 213-253 s promised, about 400 s measured)
    return (searches * (m.get("search") or CHECK_SEARCH_S) + sources * (m.get("per_source") or CHECK_PER_SOURCE_S)
            + (m.get("per_voice") or CHECK_PER_VOICE_S) * max(1, voices) + ESTIMATE_S)


def _check_speed() -> dict:
    try:
        return json.loads((path("cache_dir") / "check_speed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _record_check(key: str, seconds: float):
    """A check's measured time, kept as a running average (the next estimate)."""
    d = _check_speed()
    d[key] = round(seconds if d.get(key) is None else 0.6 * d[key] + 0.4 * seconds, 1)
    try:
        fsutil.write_text(path("cache_dir") / "check_speed.json", json.dumps(d))
    except OSError:
        pass


def train_estimate_s(person: str) -> float:
    """Seconds to train a new voice of the person (the queue's own estimate: find, prepare, train)."""
    from .night import estimate
    from ..core.voicepreview import ESTIMATE_S
    return estimate({"kind": "new", "target": person})["total"] * 60.0 + ESTIMATE_S   # (+ the new voice's line)


def train_parts_s(person: str | None = None, plan_min: dict | None = None) -> dict:
    """The same estimate as train_estimate_s by step, in seconds (the job sheet's steps): {clips, train, check}. plan_min:
    a queue item's own estimate ({prepare, train, compare} minutes), else the new-voice estimate for the person."""
    from .night import estimate
    from ..core.voicepreview import ESTIMATE_S
    m = plan_min or estimate({"kind": "new", "target": person})
    return {"clips": (m.get("prepare") or 0) * 60.0, "train": (m.get("train") or 0) * 60.0,
            "check": (m.get("compare") or 0) * 60.0 + ESTIMATE_S}


TRAIN_STEPS = ("clips", "train", "check")


def plan_training_steps(job, person: str, parts: dict | None = None, prepare_only: bool = False):
    """A new voice's steps, said before they run (the job sheet): find clips, train, check. Steps a one-shot planned
    already keep their state; a job without steps (a queue item, Do it all) gets them here."""
    if job is None or not hasattr(job, "plan_steps"):
        return
    try:
        parts = parts or train_parts_s(person, getattr(job, "plan_min", None))
    except Exception:   # noqa: BLE001 - the steps without their times
        parts = {}
    steps = [{"key": "clips", "label": f"Find clips of {person}", "est_s": parts.get("clips")}]
    if not prepare_only:
        steps += [{"key": "train", "label": "Train the voice", "est_s": parts.get("train")},
                  {"key": "check", "label": "Check it against real clips", "est_s": parts.get("check")}]
    job.plan_steps(steps)


def _step(job, key: str, **kw):
    """The job sheet's step running now (a job without steps, a test's stand-in: nothing)."""
    if job is not None and hasattr(job, "step"):
        job.step(key, **kw)


def _facts(job, part: str, **kw):
    if job is not None and hasattr(job, "facts"):
        job.facts(part, **kw)


def train_facts(job, tr, ev: dict):
    """Deep Cover's training facts for the job sheet, as the trainer reports them: sample rate, batch, the planned
    epochs and the cap, seconds an epoch, and the best save so far with its likeness."""
    if job is None or not hasattr(job, "facts"):
        return
    st = tr.proj.train
    best = next((s for s in st.get("saves", []) if s.get("epoch") == st.get("best")), {})
    job.facts("train", sr=st.get("sr"), batch=st.get("batch_size") or CONFIG["training"].get("batch_size"),
              planned=ev.get("planned") or st.get("planned_epochs"), cap=ev.get("epochs"),
              sec_per_epoch=round(float(ev["sec_per_epoch"]), 1) if ev.get("sec_per_epoch") else None,
              best_epoch=st.get("best"),
              best_likeness=round(best["identity"], 2) if isinstance(best.get("identity"), (int, float)) else None)


def demo_for(person: str, cands: list | None = None):
    """The demo voice ("Agent Smoke"), when the request asks for it by its own name; else None. installed_for matches
    name endings, and a real artist called "Smoke" must never get it. Asked for, it's used as it is: there are no clips
    of nobody to check, nobody to look up, and nothing to ask (the plan, the one-shot and resolve_voice all use this)."""
    from ..core.voices import display_name
    if cands is None:
        cands = installed_for(person) or []
    return next((v for v in cands if (v.extra or {}).get("demo") and slug(person) in (v.name, slug(display_name(v)))), None)


class NothingToUse(ModelError):
    """Every voice of the person a one-shot found and checked is the wrong person or broken. `next`: what the page offers
    instead ({train_s, others, target}: Train one now, or tonight); the job carries it (jobs.fail)."""
    def __init__(self, message: str, next_step: dict):
        super().__init__(message)
        self.next = next_step


def resolve_voice(job, person: str, prefer_train: bool, control, push, plan: dict, choice: str | None = None):
    """-> installed Voice to use (training one if nothing measured good enough).
    choice: the user's answer to the plan's voice question ("Ask me each time"): "use:<voice>" uses that installed
    voice now, unchecked; "check" checks the voices against real clips first; "train" trains a better one."""
    from . import voicecheck
    from ..core import voices as V
    from ..core.voices import get_voice
    from ..core.speaker import SpeakerEmbedder
    cands = installed_for(person) or []
    demo = demo_for(person, cands)   # "... as Agent Smoke": used as it is
    cands = [v for v in cands if not (v.extra or {}).get("demo")]
    if demo is not None:
        plan["voice"] = {"name": demo.name, "display": display_name(demo), "how": "installed", "checked": "the demo voice"}
        push("voice", 1.0, f"Using the demo voice “{display_name(demo)}”")
        return demo
    if choice and choice.startswith("use:"):   # the user's pick, used as it is
        v = next((c for c in cands if c.name == choice[4:]), None)
        if v is None:
            raise ModelError(f"That voice isn't in your voices any more. Ask again to pick another.")
        plan["voice"] = {"name": v.name, "display": display_name(v), "how": "installed",
                         "checked": "your pick (not checked against real clips)"}
        push("voice", 1.0, f"Using “{display_name(v)}”, as you picked")
        return v
    if prefer_train and cands and not any(v.extra.get("trained") for v in cands):
        # the Train switch only passes a download, never a voice of theirs that's here (Q, 2026-11-11: the plan doesn't
        # offer it then, and a flag left from another page mustn't start hours of training); the plan's own "train a
        # better one" (choice "train") is how to train past one
        prefer_train = False
    if choice == "train":
        prefer_train = True
    trained = [v for v in cands if v.extra.get("trained")]
    weak_trained = None
    if trained:
        tq = voice_quality(trained[0])
        if prefer_train:
            tq = train_note(trained[0], tq)
        if tq["ok"] or prefer_train:
            plan["voice"] = {"name": trained[0].name, "display": display_name(trained[0]), "how": "installed",
                             "checked": "trained in UnderCover", "quality": tq}
            push("voice", 1.0, f"Using your voice “{display_name(trained[0])}” (trained in UnderCover)")
            return trained[0]
        # a voice trained here that the gate calls weak (phase 15: an old cartoon voice learned a podcast host)
        # doesn't end the search: a community voice that checks better is used instead; it's the fallback
        weak_trained = trained[0]
        push("voice", 0.05, f"Your voice “{display_name(weak_trained)}” is weak ({tq['problems'][0]}); checking others first")
        cands = [v for v in cands if v.name != weak_trained.name]
    community = [] if prefer_train else cands
    # the last check couldn't be done on these clips (rc-polish1): with no voice of theirs here, it isn't tried again
    # unless asked ("check"); the plan offers the training (voice_choice "train": prefer_train above). Never a training
    # nobody asked for (rc-fix2): without either, the job says so and stops
    failed = None if prefer_train or choice == "check" or community else check_failed(person)
    if failed:   # (the same clips again: the check isn't tried again; the best shared voice is used unchecked, said so)
        return no_check(person, failed, [], plan, push, online=online_for(person), job=job, remember=False)
    online = [] if prefer_train else online_for(person)
    have = {slug(v.name) for v in community} | {v.source for v in community if v.source}
    seen, uniq = set(), []
    for r in online:   # P8-4: the same candidate was downloaded twice (installed already, or listed twice)
        key = f"{r.repo}/{r.file}"
        if key in seen or slug(r.name) in have or getattr(r, "url", None) in have:
            continue
        seen.add(key)
        uniq.append(r)
    online = uniq
    checked = []
    if community or online:
        # said as it is, with the check's own time (not a training's worst case: "about 177 min left" looked hung)
        n = len(community)
        plan["voice_until"] = time.time() + check_estimate_s(person, n + len(online))
        from ..core.voicepreview import ESTIMATE_S
        per_voice = _check_speed().get("per_voice") or CHECK_PER_VOICE_S
        voices_left = [n + len(online)]   # (each one done comes off: the countdown moves with the work, IA pass 13)

        def until(clips_left: float, part: float = 0.0):   # the clip work left, every candidate not done yet (part: how
            # far the current one is; its download counts as half of it), then the line
            plan["voice_until"] = time.time() + clips_left + per_voice * max(0.0, voices_left[0] - part) + ESTIMATE_S

        def one_done():
            voices_left[0] = max(0, voices_left[0] - 1)
            until(0.0)
        _step(job, "look", label="Look for a voice already made",
              est_s=plan["voice_until"] - time.time())   # (the job sheet: this step's own estimate, the check's)
        push("voice", 0.02, f"Checking your {n} {person} voice{'s' if n != 1 else ''} against real clips" if n
             else f"Checking community voices of {person} against real clips")
        proj = reference_clips(job, person, control, push, plan.get("subject"), left=until)
        why = clips_missing(proj, plan.get("subject"))
        if why:   # rc-fix2: no clips to judge by is said plainly, never a failed check that goes on to train
            return no_check(person, why, community, plan, push, proj, online=online, job=job)
        t_voices = time.time()
        conv, emb = gpu.MODELS.converter, SpeakerEmbedder()

        clips = clip_set(proj)

        def test(v, ident, staged=False, owner=None):
            cached = _quality_cache().get(_qkey(person, ident))
            # older, weaker checks are redone once, and so is one made on other clips (A3)
            if cached and cached.get("v") == CHECK_VERSION and cached.get("clips") == clips:
                return voicecheck.Quality(**{k: cached.get(k) for k in ("voice", "score", "baseline", "phrases", "seconds",
                                                                        "verdict", "target_hz", "low", "pitch_cents", "content", "test")})
            push("voice", 0.16 + 0.04 * len(checked), f"Checking whether “{display_name(v)}”"
                 + (f" (from {owner})" if owner else "") + f" sounds like {person}",
                 n=len(checked) + 1, n_of=max(len(checked) + 1, len(community) + len(online)), unit="voices",
                 step_frac=round(len(checked) / max(1, len(community) + len(online)), 3), doing=display_name(v))
            if staged:   # a candidate in the staging folder isn't a listed voice: loaded from there for its check
                from ..core.engine.convert import LoadedVoice
                lv = LoadedVoice(v, conv.device, conv.half)
                try:
                    q = voicecheck.check(lv, proj, conv, emb)
                finally:
                    del lv
            else:
                q = voicecheck.check(v.name, proj, conv, emb)
            _remember(person, ident, q, clips)
            return q
        # rc-fix7: a community voice downloaded for this check waits in the staging folder and joins the voices only if
        # it's the one chosen (promote); every other one, and all of them when the check fails or stops, is discarded.
        # (A failed check once left a community voice installed, unchecked, offered next time: the same person twice.)
        V.discard_staged()   # what a check that stopped before (the app closed mid-check) left there
        downloaded, skipped = [], [0]   # (skipped: found unusable on these clips before, still counted as found)

        def drop_downloads(keep=None):
            for name in downloaded:
                if name != keep:
                    V.discard_staged(name)
        try:
            for v in community:
                q = test(v, _ident(v))
                checked.append({"name": v.name, "where": "installed", **q.to_json()})
                one_done()
            for r in online:
                if any(c.get("verdict") == "good" for c in checked):
                    break   # one passes (installed, or the last download): no need to download more
                if job.cancel:
                    raise jobs.Cancelled()
                ident = r.repo + "/" + r.file
                cached = _quality_cache().get(_qkey(person, ident))
                if cached and (cached["verdict"] == "broken" or (cached.get("clips") == clips and not voicecheck.usable(cached))):
                    skipped[0] += 1
                    one_done()
                    continue   # found unusable on these clips already (a broken file stays broken whatever the clips); a
                    # weak or rough one is fetched again, its check reused (test: the same clips), for a cover now
                owner = (r.repo or "").split("/")[0] or None
                until(0.0)
                push("voice", 0.16 + 0.04 * len(checked), f"Downloading a community voice of {person}"
                     + (f" (from {owner})" if owner else "") + " to check it")
                try:
                    v = V.download_staged(r, progress=lambda d, t: (until(0.0, 0.5 * d / t if t else 0.0), push(
                        "voice", 0.16, f"Downloading a community voice of {person}" + (f" (from {owner})" if owner else ""))))
                except ModelError as e:   # broken/unsafe/unloadable file: note it, try the next one
                    checked.append({"name": r.name, "where": "online", "repo": r.repo, "verdict": "broken", "note": str(e)[:160]})
                    _remember_broken(person, ident, r.name, str(e))
                    one_done()
                    continue
                downloaded.append(v.name)   # (before its check: a check that fails or stops discards it)
                # named as it will be listed if it's chosen (rc-polish1: "Plankton Spongebob", its folder, then
                # "Plankton"): a community voice checked for a person is shown as that person (_remember_range)
                v.extra = {**(v.extra or {}), "person": person}
                until(0.0, 0.5)
                q = test(v, ident, staged=True, owner=owner)
                checked.append({"name": v.name, "where": "online", "repo": r.repo, **q.to_json()})
                one_done()
        except BaseException as e:
            if not isinstance(e, ValueError):   # cancelled or failed mid-check: remove the models fetched for it
                drop_downloads()
                raise
            # ValueError: no other-speaker phrases to test with, so we can't judge them and don't trust them
            checked.append({"name": "-", "verdict": "unknown", "note": "couldn't test (clips had only one speaker)"})
        plan["checked"] = checked
        scored = [c["score"] for c in checked if isinstance(c.get("score"), (int, float))]
        _facts(job, "check", checked=len([c for c in checked if c.get("name") != "-"]),
               best=round(max(scored), 2) if scored else None, bar=voicecheck.GOOD)
        if checked and all(c.get("verdict") in ("unknown", "broken") for c in checked) and any(c.get("verdict") == "unknown" for c in checked):
            drop_downloads()
            return no_check(person, f"the clips of {person} had no other voices to test against", community, plan, push, proj,
                            online=online, job=job)
        tested = [c for c in checked if c.get("verdict") not in (None, "broken", "unknown")]
        if tested:
            _record_check("per_voice", (time.time() - t_voices) / len(tested))
            _remember_failed(person, None)   # a check that ran: the next plan may offer it again
        good = sorted([c for c in checked if c.get("verdict") == "good"], key=lambda c: -c["score"])
        from ..core import ear
        good = ear.prefer(good, name=lambda c: c["name"], score=lambda c: c["score"])   # equally good: the liked one
        quick = False
        if not good and not prefer_train:
            # quick first (phase 15): a voice that sounds somewhat like them makes a cover in minutes; training one
            # takes hours. Said plainly, with the way to a closer voice (Train a better one tonight, after the cover).
            # Weak first, then rough (only a little like them: still a first cover in minutes, the user 2026-11-10)
            for tier in ("weak", "rough"):
                good = ear.prefer(sorted([c for c in checked if voicecheck.usable(c) == tier], key=lambda c: -c["score"]),
                                  name=lambda c: c["name"], score=lambda c: c["score"])[:1]
                if good:
                    quick = tier
                    break
        drop_downloads(keep=good[0]["name"] if good else None)
        if good and good[0]["where"] == "online":   # the chosen download joins the voices only now, checked
            good[0]["name"] = V.promote(good[0]["name"]).name
        if good:
            # the person's pitch from their kept clips: singing for singers (no speech headroom then)
            rng = voicecheck.target_range(proj, conv.rmvpe)
            hz = rng[1] if rng else None
            plan["person_hz"], plan["person_speech"] = (hz, proj.from_speech()) if hz else (good[0].get("target_hz"), True)
            v = get_voice(good[0]["name"])
            if rng:
                plan["person_range"] = rng
                _remember_range(v, rng, plan["person_speech"], person)
            elif good[0]["where"] == "online":   # listed as the check named it, with or without a range (1.0.1: the
                _remember_person(v, person)      # check said "Plankton", the list "Plankton Spongebob")
                v = get_voice(v.name)
            if good[0]["where"] == "online":   # its preview line, now it's listed (the losers were discarded unrendered)
                from ..core import voicepreview
                push("voice", 0.98, f"Making “{display_name(get_voice(v.name))}”'s preview line")
                voicepreview.after_add(get_voice(v.name), job)
                v = get_voice(v.name)
            plan["voice"] = {"name": v.name, "display": display_name(v), "how": good[0]["where"] if good[0]["where"] == "online" else "installed",
                             "repo": good[0].get("repo"), "checked": f"sounds like {person}: {good[0]['score']:.2f} (pass {voicecheck.SUNG_GOOD if good[0].get('test') == 'sung' else voicecheck.GOOD}{', tested on singing' if good[0].get('test') == 'sung' else ', tested with Reader voices' if good[0].get('test') == 'readers' else ''})"}
            if quick:
                like, closer = ("somewhat like", "closer") if quick == "weak" else ("only a little like", "much closer")
                plan["voice"].update(quick=True, rough=quick == "rough",
                                     checked=f"sounds {like} {person}: {good[0]['score']:.2f} (a close match is {voicecheck.GOOD})")
                plan["voice"]["quality"] = {
                    "ok": False, "quick": True, "rough": quick == "rough",
                    "summary": f"Quick: using “{display_name(v)}”, a shared voice that sounds {like} {person}. One trained here "
                               f"from their own clips sounds {closer} and takes {jobs.eta_words(plan.get('train_est_s') or train_estimate_s(person))}.",
                    "advice": f"Train a proper voice for {person} tonight",
                    "action": {"kind": "new", "target": person, "now": False}}
                push("voice", 1.0, plan["voice"]["quality"]["summary"])
                return v
            push("voice", 1.0, f"Using “{display_name(v)}”: it sounds like {person} ({good[0]['score']:.2f})")
            return v
        if weak_trained is None:
            # every voice found is the wrong person or broken: the plan promised minutes, so the job doesn't turn into
            # hours by itself (rc-fix2); it ends plainly with the training as the next step (now, or tonight)
            n = len([c for c in checked if c.get("name") != "-"]) + skipped[0]
            tr = plan.get("train_est_s") or train_estimate_s(person)
            said = (f"The one shared voice of {person} didn't sound like them" if n == 1 else
                    f"None of the {n} shared voices of {person} sounded like them")
            raise NothingToUse(f"{said}, so no cover was made yet. Training one here takes {jobs.eta_words(tr)}: now, or "
                               "tonight.", {"train_s": round(tr), "others": n, "target": person})
    if weak_trained is not None:   # nothing better: the weak voice makes a quick cover, said plainly (the gate)
        tq = voice_quality(weak_trained)
        plan["voice"] = {"name": weak_trained.name, "display": display_name(weak_trained), "how": "installed",
                         "checked": "trained in UnderCover", "quality": tq}
        push("voice", 1.0, f"Using your voice “{display_name(weak_trained)}”, though it's weak")
        return weak_trained
    plan["voice"] = {"name": f"{slug(person)}-uc", "display": person, "how": "train"}
    if job is not None and hasattr(job, "running_step"):   # the job sheet: a look that found nothing says so, then training
        cur = job.running_step()
        if cur is not None and cur["id"].rsplit("/", 1)[-1] == "look":
            job.step_done(sub=f"None sounded enough like {person}, so this job trains one.")
        job.steps_skip(but=TRAIN_STEPS)
    # the plan's and the button's own estimate, the one the job took at its start (rc-eta T2: worked out again here, from
    # the project the prefetch had just made, it jumped 53 min)
    tr = plan.get("train_est_s") or train_estimate_s(person)
    plan["voice_until"] = time.time() + tr
    push("voice", 0.2 if checked else 0.0, f"Training a voice for {person} ({jobs.eta_words(tr)})"
         + (f". {plan['subject']['label']}" if (plan.get("subject") or {}).get("label") else ""))
    name = train_new_voice(job, person, control, push, subject=plan.get("subject"))
    v = get_voice(name)
    plan["voice"]["name"] = v.name
    gpu.forget_voice(v.name)
    return v


def clips_missing(proj, subject: dict | None) -> str | None:
    """Why the real clips can't judge a voice, or None when they can: a reference voice heard in 2+ sources with other
    people's speech to test against; for a character, a reference heard in its scenes (not a song, not talk)."""
    from . import sources as srcmod
    ref = proj.reference or {}
    who = proj.person or "them"
    if (subject or {}).get("kind") == "character" or srcmod.kinds(proj):
        if not ref.get("scene_minutes") and not (ref.get("confirmed") and not ref.get("auto")):
            return f"no clean clips of {who} from the show's scenes came through"
    if not ref.get("clip"):
        return f"no clean clips of {who} came through"
    if not any(p.reason == "other speaker" for p in proj.phrases):
        from . import voicecheck
        if not voicecheck.reader_phrases():   # (the Readers stand in for other speakers: rc-fix7)
            return f"the clips of {who} had no other voices to test against"
    return None


def no_check(person: str, why: str, installed: list, plan: dict, push, proj=None, online: list | None = None, job=None,
             remember: bool = True):
    """The check couldn't be done: said plainly. With a voice of theirs installed, it's used as it is (the quick cover
    the user was promised, marked unchecked); with none, the best shared voice found is downloaded and used unchecked,
    said so (MasterPlan, 2026-11-11: a first cover in minutes; it still passes every safety check a download does); with
    nothing found either, the job stops and says what to do. Never a training the user didn't ask for (rc-fix2: a failed
    check trained for "about 104 min" after "about 8-9 min"). Remembered on these clips (check_failed): the next plan
    doesn't try the same check again."""
    from ..core import ear
    if remember:
        _remember_failed(person, why, proj)
    plan["checked"] = [{"name": "-", "verdict": "unknown", "note": f"couldn't check: {why}"}]
    if installed:
        v = ear.prefer(list(installed), name=lambda x: x.name)[0]   # the liked one first, else installed_for's order
        plan["voice"] = {"name": v.name, "display": display_name(v), "how": "installed",
                         "checked": f"not checked: {why}"}
        push("voice", 1.0, f"Couldn't check the voices ({why}), so “{display_name(v)}” is used as it is")
        return v
    v = _use_unchecked(person, why, online or [], plan, push, job)
    if v is not None:
        return v
    e = ModelError(f"Couldn't check any voice of {person}: {why}. Add clips of {person} in DoubleAgent, or turn on "
                   "“Train a new voice instead”.")
    e.why = why   # (the short reason alone: a duet's second singer says it in its own sentence)
    raise e


def _use_unchecked(person: str, why: str, online: list, plan: dict, push, job=None):
    """The best shared voice found, downloaded and used without a likeness check (no clips of the person to check it
    against), said plainly. Safety is unchanged: the same staged download (size, hashes, no pickles, the config's
    bounds), then it joins the voices. A broken file is skipped for the next one. -> the voice, or None (none usable)."""
    from ..core import voices as V
    from ..core import voicepreview
    from ..core.voices import get_voice
    for r in online:
        if job is not None and job.cancel:
            raise jobs.Cancelled()
        owner = (r.repo or "").split("/")[0] or None
        push("voice", 0.5, f"Downloading a shared voice of {person}" + (f" (from {owner})" if owner else ""))
        try:
            staged = V.download_staged(r)
        except ModelError as e:   # broken/unsafe/unloadable: the next one
            _remember_broken(person, r.repo + "/" + r.file, r.name, str(e))
            continue
        try:
            v = V.promote(staged.name)
        except BaseException:
            V.discard_staged(staged.name)
            raise
        _remember_person(v, person)
        v = get_voice(v.name)
        push("voice", 0.98, f"Making “{display_name(v)}”'s preview line")
        voicepreview.after_add(v, job)
        v = get_voice(v.name)
        tr = plan.get("train_est_s") or train_estimate_s(person)
        plan["voice"] = {"name": v.name, "display": display_name(v), "how": "online", "repo": r.repo, "unchecked": True,
                         "quick": True, "checked": f"not checked: {why}"}
        plan["voice"]["quality"] = {
            "ok": False, "quick": True, "unchecked": True,
            "summary": f"Quick: using “{display_name(v)}”, a shared voice of {person} that couldn't be checked against "
                       f"their own clips. One trained here from their own clips takes {jobs.eta_words(tr)}.",
            "advice": f"Train a proper voice for {person} tonight",
            "action": {"kind": "new", "target": person, "now": False}}
        push("voice", 1.0, plan["voice"]["quality"]["summary"])
        return v
    return None


def voice_f0(v) -> tuple[float | None, bool]:
    """(median training pitch Hz, trained from speech) for voices trained here; (None, False) otherwise."""
    ex = v.extra or {}
    if ex.get("f0_median") and (ex.get("f0_range") or not ex.get("project")):
        return float(ex["f0_median"]), bool(ex.get("from_speech"))
    if ex.get("project"):   # trained before f0 was recorded: compute from the project's data once
        import json
        import torch
        from .project import Project
        from .trainer import f0_median, f0_range
        try:
            proj = Project.load(ex["project"])
            data = torch.load(proj.dir / "train" / "data.pt", map_location="cpu", weights_only=True)
            ex["f0_median"], ex["from_speech"] = f0_median(data), proj.from_speech()
            ex["f0_range"] = f0_range(data)
            from ..core import fsutil
            fsutil.write_text(v.dir / "meta.json", json.dumps(v.to_json(), indent=2))
            return ex["f0_median"], ex["from_speech"]
        except Exception:
            pass
    return None, False


SUNG_TO_SPEECH = 0.5   # singers speak about an octave below their singing median: one singer sings at 212 Hz (the
                       # voice's training data) and speaks at 104 Hz (2 min of a TV interview, measured 2026-10-10)


def person_print(v) -> list | None:
    """The person's WeSpeaker voice print (256 numbers) for a voice trained here: its project's confirmed reference
    speaker, the centroid of their phrases (project.find_speakers). None for a downloaded voice or a project without
    one. A voice pack carries it only when its exporter ticks it (it's derived data about a real person)."""
    name = (v.extra or {}).get("project")
    if not name or not (v.extra or {}).get("trained"):
        return None
    from .project import Project
    try:
        proj = Project.load(name)
        emb = proj.load_embeddings()
    except Exception:   # noqa: BLE001 - no project, no print
        return None
    c = emb.get(f"speaker:{(proj.reference or {}).get('cluster')}")
    return [float(x) for x in c] if c is not None and len(c) else None


def speaking_pitch(v) -> dict | None:
    """How this voice's person sounds when they TALK: {"hz": median, "low": p5, "how": where it comes from}, or None
    when nothing is known (a downloaded voice never checked against a person). SpeakEasy pitches its Reader to this."""
    ex = v.extra or {}
    hz, speech = voice_f0(v)
    rng = sound_range(ex.get("f0_range"))   # (a pack's numbers, read as data)
    if hz and rng:
        if speech:
            return {"hz": hz, "low": rng[0], "how": "its training speech"}
        return {"hz": round(hz * SUNG_TO_SPEECH, 1), "low": round(rng[0] * SUNG_TO_SPEECH, 1), "how": "its singing, an octave down"}
    pr = sound_range(ex.get("person_range"))
    if pr:
        if ex.get("person_range_speech"):
            return {"hz": pr[1], "low": pr[0], "how": f"{ex.get('person') or 'the person'}'s real speech"}
        return {"hz": round(pr[1] * SUNG_TO_SPEECH, 1), "low": round(pr[0] * SUNG_TO_SPEECH, 1),
                "how": f"{ex.get('person') or 'the person'}'s singing, an octave down"}
    return None


def print_vote(v) -> int | None:
    """The voice-print sex vote (core.speaker.sex_vote) of the person a voice was trained on, from its project's
    reference voice; kept in meta.json (extra.print_vote) once measured. None for a voice without a project (a
    downloaded one), or when it can't be measured: then SpeakEasy's Reader goes by pitch alone."""
    ex = v.extra or {}
    if "print_vote" in ex:
        return ex["print_vote"]
    if not ex.get("project"):
        return None
    from ..core.speaker import labelled_prints, sex_vote
    from .project import Project
    if not labelled_prints():
        return None   # the prints file is missing: nothing to vote with (not kept, so it's measured once it's back)
    try:
        proj = Project.load(ex["project"])
        vote = sex_vote(proj.load_embeddings().get(f"speaker:{proj.reference.get('cluster')}"))
    except Exception:   # noqa: BLE001 - a project gone or unreadable: the pitch decides
        return None
    import json   # kept, a None too (a project with no reference voice): its embeddings are read once, not on every listing
    from ..core import fsutil
    try:
        v.extra = {**ex, "print_vote": vote}
        fsutil.write_text(v.dir / "meta.json", json.dumps(v.to_json(), indent=2))
    except Exception:   # noqa: BLE001 - measured again next time
        pass
    return vote


def _remember_range(v, rng: list, from_speech: bool, person: str):
    """A community voice that passed the check for a person: keep that person's measured range with the voice, so
    "Fit pitch to the voice" works for it on manual covers too."""
    import json
    from ..core import fsutil
    try:
        v.extra.update(person_range=rng, person_range_speech=bool(from_speech), person=person)
        fsutil.write_text(v.dir / "meta.json", json.dumps(v.to_json(), indent=2))
    except Exception:
        pass


def _remember_person(v, person: str):
    """A downloaded voice chosen by the check for a person: that person kept with it (extra.person), so it's listed as
    the check named it."""
    import json
    from ..core import fsutil
    try:
        v.extra = {**(v.extra or {}), "person": person}
        fsutil.write_text(v.dir / "meta.json", json.dumps(v.to_json(), indent=2))
    except Exception:   # noqa: BLE001 - only its name in the lists
        pass


# ---------------------------------------------------------------- how far to trust a voice (phase 15)

WEAK_LIKENESS = 0.65   # below: it doesn't sound like them yet (an approved speaking voice 0.70; a 3.5-minute cartoon voice 0.50)
WEAK_MINUTES = 5.0     # below: too little clean audio to learn the voice from
SCENE_SHARE = 0.5      # a character's voice: at least half of what it learned from should be the character in scenes


def voice_quality(v) -> dict:
    """How far to trust a voice trained here before a cover is made with it (the one-shot's gate, phase 15: a cover as a
    cartoon character came from a voice trained on a podcast about the character, and nothing said so). Measures only what's on
    disk: the likeness at export, the minutes it learned from, and for a fictional character the share of those
    minutes that came from scenes (not from talk about the character). Voices from elsewhere aren't judged here
    (the one-shot checks them against the person already).
    -> {ok, problems: [plain sentences], summary, advice, action: {kind, target}, scene_share?}"""
    ex = v.extra or {}
    out = {"ok": True, "problems": []}
    if not ex.get("trained"):
        return out
    who = ex.get("person") or display_name(v)
    lk, mins = ex.get("likeness"), ex.get("train_minutes")
    if lk is not None and lk < WEAK_LIKENESS:
        out["problems"].append(f"it doesn't sound much like {who} yet (likeness {lk:.2f})")
    if mins is not None and mins < WEAK_MINUTES:
        out["problems"].append(f"it learned from only {mins:.1f} min of {who}")
    try:
        from . import project as P
        from .sources import kinds
        proj = P.Project.load(ex["project"]) if ex.get("project") else None
    except (ModelError, KeyError):
        proj = None
    k = kinds(proj) if proj else {}
    if k:
        kept = [p for p in proj.training_phrases() if not p.sung]
        total = sum(p.dur for p in kept)
        if total:
            share = sum(p.dur for p in kept if k.get(p.source) == "scene") / total
            out["scene_share"] = round(share, 2)
            if share < SCENE_SHARE:
                talk = sorted({s.title for s in proj.sources if k.get(s.id) == "talk" and any(p.source == s.id for p in kept)})
                out["problems"].append(f"{1 - share:.0%} of what it learned from isn't {who} in scenes but talk about "
                                       f"{who} (podcasts, interviews, cast videos" + (f": “{talk[0][:60]}”" if talk else "") + ")")
    if out["problems"]:
        out.update(ok=False, summary=f"This {who} voice is weak: " + "; ".join(out["problems"]) + ". A cover will sound like that.",
                   advice=f"Find better clips of {who} and train it again", action={"kind": "improve", "target": v.name})
    return out


def check_names(proj, person: str, push):
    """The sanity check of an automatic pick for a character (phase 19): the other characters say its name, it
    rarely does. When the voice picked says the name 2+ times and another voice heard at least half as much in the
    scenes never does, that one is the character: switch, and say so. A user's own pick is never second-guessed.
    Best effort: Whisper failing changes nothing."""
    from . import project as P
    from . import sources as srcmod
    proj = P.Project.load(proj.name)
    ref = proj.reference
    if not ref.get("auto") or not ref.get("scene_minutes") or not srcmod.is_character_project(proj):
        return proj
    if str(ref["cluster"]) in (ref.get("names") or {}) and ref.get("names_for") == ref.get("clip"):
        return proj   # already checked for this pick (a Resume, or the train step after a prepare)
    top = [ref] + [sp for sp in proj.speakers if sp["cluster"] != ref["cluster"]
                   and sp.get("scene_minutes", 0) >= 0.5 * ref["scene_minutes"]][:2]
    if len(top) < 2:
        return proj
    try:
        push("voice", 0.11, f"Checking that the voice picked is {person}: who says “{person}”")
        said = P.names_said(proj, P.name_words(person), top)
    except Exception:
        return proj
    me = said.get(ref["cluster"], {})
    quiet = [sp for sp in top[1:] if said.get(sp["cluster"], {}).get("said", 9) == 0
             and said[sp["cluster"]]["words"] >= 0.5 * me.get("words", 0)]
    with P.lock(proj.name):
        proj = P.Project.load(proj.name)
        proj.reference["names"] = {str(k): v for k, v in said.items()}
        proj.reference["names_for"] = proj.reference.get("clip")
        if me.get("said", 0) >= 2 and quiet:
            alt = quiet[0]
            note = (f"The voice heard most said “{person}” {me['said']} times, so it's most likely someone talking to "
                    f"{person}; using the voice that never says it ({alt['scene_minutes']} min in scenes).")
            P.set_reference(proj, cluster=alt["cluster"], auto=True)
            proj.reference.update(names={str(k): v for k, v in said.items()}, names_for=proj.reference.get("clip"),
                                  names_note=note)
            push("voice", 0.11, note)
        proj.save()
    return P.Project.load(proj.name)


def train_note(v, q: dict) -> dict:
    """Train a new voice ticked while a voice trained here exists: it's used, not trained over (that's Improve's job,
    which keeps the project's clips and choices). Said plainly in the plan instead of silently ignoring the box."""
    who = (v.extra or {}).get("person") or display_name(v)
    return {**q, "kept": f"You already have “{display_name(v)}”, trained here, so the one-shot uses it rather than "
                         f"training over it. To train it again on better clips, use Improve.",
            "advice": q.get("advice") or f"Find better clips of {who} and train it again",
            "action": q.get("action") or {"kind": "improve", "target": v.name}}


# ---------------------------------------------------------------- training a new voice

NOT_USABLE = ("may be", "a reaction", "edited", "no vocals", "probably", "talk about")   # source notes that mean someone else
# ("may be in Spanish (a dub...)" starts with "may be" too)


class PrepTime:
    """Do it all's preparation, said over the whole job (rc-fix3, IA pass 11 B2: "(1/2)" and "(2/2)" again every round
    for 19 min read like a loop, and the time left climbed from 3598 to 4354 s at "about 70 min").
    - The count runs over the job: "Preparing clips, source 7 of 12", where 12 is every ticked source not prepared
      yet plus the ones done (it grows when more are ticked, never resets).
    - The time left comes from the work: seconds per source so far, times the sources still needed to reach the
      target minutes at the clean minutes per source so far, then the rest of the plan (training, compare). The job
      says it through its usual rule (jobs.Job._said): it counts down and rises at most slowly.
    - Without a plan (a one-shot's own estimate covers it) there's no estimate here: the job extrapolates as before."""

    def __init__(self, plan_min: dict | None, target_min: float):
        self.plan = plan_min or {}
        self.target = float(target_min)
        self.done, self.secs, self.kept, self.total, self._frac = 0, 0.0, 0.0, 0, 0.02

    def line(self, index: int, label: str) -> str:
        return f"Preparing clips, source {self.done + index} of {max(self.total, self.done + index)}: {label}"

    def frac(self, f: float) -> float:
        self._frac = max(self._frac, f)   # never backwards, even when more sources are added
        return self._frac

    def finished(self, n: int, secs: float):
        self.done += n
        self.secs += secs

    def left(self, batch_left: float = 0.0) -> float | None:
        if not self.plan.get("total"):
            return None
        per = self.secs / self.done if self.done else self.plan.get("prepare", 0) * 60.0 / max(1, self.total)
        if self.done and self.kept > 0:
            need = max(0.0, self.target - self.kept) / (self.kept / self.done)
        else:
            need = max(0, self.total - self.done)
        return per * max(batch_left, need) + max(0.0, self.plan["total"] - self.plan.get("prepare", 0)) * 60.0


def train_new_voice(job, person: str, control, push, project: str | None = None,
                    target_minutes: float | None = None, prepare_only: bool = False, speaking: bool = False,
                    subject: dict | None = None, mode: str | None = None) -> str:
    """Find clips -> prepare (topping up sources until the target) -> auto-confirm -> train -> add. Returns voice name.
    project: continue that Train-tab project (its ticked sources, choices and reference are kept).
    prepare_only: stop once the clips are ready and return the PROJECT name (a cadence for a downloaded voice);
    speaking: a new project gathers speech even for a singer (a cadence is about how they talk);
    mode: speaking / singing / both as the person chose it (a queued "Train tonight"); a project that has searched
    already keeps its own."""
    from . import api as train_api
    from . import project as P
    from . import sources as srcmod
    from ..core.speaker import SpeakerEmbedder
    from .trainer import FRESH_KEYS, Trainer, epoch_line, export_voice
    TC = {**CONFIG["training"], **({"target_minutes": target_minutes} if target_minutes else {})}
    key = slug(person)
    if project:
        proj = P.Project.load(project)
    elif speaking:
        from .night import _project_named
        proj = _project_named(person) or P.Project.create(person, "speaking")
    else:
        proj = project_for(person, mode, subject)
    if job is not None:
        job.project = proj.name   # (said in the job list: a night item or a one-shot names the project it trains)
    with train_api._STARTING:   # (the check and the entry as one step, as the training form's)
        busy = next((n for n, a in train_api.ACTIVE.items() if a["job"] is not job and not a["job"].finished
                     and (n == proj.name or a["kind"] in ("train", "auto"))), None)
        if busy:
            raise ModelError(f"'{busy}' is being prepared or trained right now. One voice trains at a time; "
                             "try again when it's done (or pause it).")
        train_api.ACTIVE[proj.name] = {"job": job, "control": control, "kind": "auto"}
    try:
        proj = apply_mode(proj, person, mode)   # once the project is ours (a reused one too: the queue's)
        plan_training_steps(job, person, prepare_only=prepare_only)   # (the job sheet: find clips, train, check)
        _step(job, "clips")
        if not proj.sources:
            push("voice", 0.01, f"Searching YouTube for {person}")
            from .subject import search_kind
            force, words = search_kind(subject)   # the one-shot plan's reading of the request, or the user's correction
            proj.sources = srcmod.search(person, proj.mode, force=force, words=words)
            proj.save()
        emb = SpeakerEmbedder()
        # Singers: the voice will sing, so gather singing first; interviews only top up when songs run out.
        singer = proj.mode != "speaking"
        sung_first = (lambda s: not srcmod.is_sung(s)) if singer else (lambda s: False)
        searched_more = False
        searched_again = False
        # a character's scenes yield little clean voice (one cartoon character: about 0.3 min per upload, music, SFX and the
        # other characters), so it gets as many rounds as a singer
        rounds = 12 if singer or srcmod.is_character_project(proj) else 8

        def enough(pr):
            return (pr.sung_seconds() if singer and not songs_exhausted(pr) else pr.kept_seconds()) / 60 >= TC["target_minutes"]

        def songs_exhausted(pr):
            return not [s for s in pr.sources if srcmod.is_sung(s) and s.status == "found"
                        and not s.note.startswith(NOT_USABLE)]
        # rc-fix3 (IA pass 11 B2): one count over the whole job and a time left from the work itself (PrepTime)
        prep = PrepTime(getattr(job, "plan_min", None), TC["target_minutes"])
        t_prep, kept_before = time.time(), proj.kept_seconds() / 60   # (this training's shape, for the next estimate)

        def said(frac, msg, batch_left=0.0, n=None, doing=None, src_frac=None):
            left = prep.left(batch_left)
            # the job sheet's step: sources done of all, clean minutes kept of the target (as of the round's start), the
            # source it's on; its bar moves with the sources within a batch, the minutes kept between rounds
            kept_f = min(1.0, prep.kept / prep.target) if prep.target else None
            f = max(x for x in (kept_f, src_frac, 0.0) if x is not None)
            step = {"n": n, "n_of": max(prep.total, n or 0) or None, "unit": "sources" if n else None, "doing": doing,
                    "kept_min": round(prep.kept, 1), "target_min": round(prep.target, 1),
                    "step_frac": round(f, 3) if kept_f is not None or src_frac is not None else None}
            push("voice", prep.frac(frac), msg, **({"left_est": round(left, 1)} if left is not None else {}),
                 **{k: v for k, v in step.items() if v is not None})
        for rnd in range(rounds):
            proj = P.Project.load(proj.name)
            if proj.reference.get("clip") and enough(proj):
                break   # enough clean voice already (e.g. from the quality check's clips)
            prep.kept = (proj.sung_seconds() if singer and not songs_exhausted(proj) else proj.kept_seconds()) / 60
            # a few sources at a time, re-checking the total in between, instead of everything that's ticked
            # a channel whose videos turned out unavailable here (whatever yt-dlp's reason: why_unavailable) goes
            # last, so the next tries are other uploads of the same scenes
            locked = {s.channel for s in proj.sources if s.status == "failed" and srcmod.why_unavailable(s.error or "")}
            # the best first (smallfix7): the user's own picks, then by the clean voice each should give (a speech over
            # a rally, recent over decades old), not the order they were found in
            character = srcmod.is_character_project(proj)
            todo = [s.id for s in sorted(proj.sources, key=lambda s: (sung_first(s), s.channel in locked, not s.user,
                                                                      -srcmod.expected_clean(s, person, proj.mode, character)))
                    if s.selected and s.status not in ("ready", "failed")]
            if singer and not songs_exhausted(proj):
                todo = [i for i in todo if srcmod.is_sung(proj.source(i))]
            prep.total = prep.done + len(todo)   # every ticked source not prepared yet, and the ones done
            todo = todo[:3 if singer else 2]
            if todo:
                def prog(f, label, n=len(todo), **kw):
                    sf = min(1.0, (prep.done + f * n) / max(1, prep.total))
                    said(0.02 + 0.08 * sf, prep.line(kw.get("index") or 1, label), batch_left=n * (1 - f),
                         n=prep.done + (kw.get("index") or 1), doing=label, src_frac=sf)
                t_batch = time.time()
                try:
                    P.prepare_sources(proj.name, todo, gpu.MODELS.separator, emb, progress=prog, between=control.service,
                                      cancel=lambda: job.cancel or job.pausing,
                                      stop=lambda: job.cancel or getattr(control, "stop", False),
                                      friendly=lambda e: jobs.friendly(e, "preparing a source"))
                except P.Cancelled:
                    raise Paused() if job.pausing else jobs.Cancelled()
                prep.finished(len(todo), time.time() - t_batch)
                _facts(job, "clips", sources_done=prep.done, sec_per_source=round(prep.secs / prep.done, 1) if prep.done else None)
            with P.lock(proj.name):
                proj = P.Project.load(proj.name)
                if proj.speakers and not proj.reference.get("confirmed"):
                    P.set_reference(proj, cluster=proj.reference["cluster"], auto=True)   # the dominant voice
                    proj.save()
                # a source being theirs is checked, not assumed (smallfix7): a prepared one whose clips aren't clearly
                # the person (talk about them, another voice) is left out by the same gate Improve uses. A real person
                # who speaks only: a character's scenes and a singer's songs hold other voices by nature.
                gate = None
                if proj.reference.get("confirmed") and proj.mode == "speaking" and not srcmod.is_character_project(proj):
                    from . import frozen
                    gate = frozen.gate_project(proj, proj.load_embeddings(), None, None, by="DoubleAgent")
                    if gate["left_out"]:
                        proj.save()
            if gate and gate["left_out"]:
                _facts(job, "clips", left_out=len(gate["left_out"]))
                push("voice", 0.1, f"Left out {len(gate['left_out'])} source{'s' if len(gate['left_out']) != 1 else ''} "
                     f"that didn't sound clearly like {person} ({gate['left_out'][0]['title'][:40]}: {gate['left_out'][0]['why']})")
            if proj.reference.get("also"):   # a recast or another era: said, not decided silently
                push("voice", 0.1, proj.reference["also"]["note"])
            mins = proj.kept_seconds() / 60
            if enough(proj):
                break
            character = srcmod.is_character_project(proj)
            more = sorted([s for s in proj.sources if not s.selected
                           and not srcmod.left_out_for_a_reason(s)   # (talk about them, a younger voice...: rc-polish1)
                           and s.status == "found" and s.duration >= (90 if singer and srcmod.is_sung(s) else 120)],
                          key=lambda s: (sung_first(s), -srcmod.expected_clean(s, person, proj.mode, character)))
            if singer and not searched_more and not [s for s in more if srcmod.is_sung(s)]:
                # out of songs: look for more of them before settling for interviews
                searched_more = True
                try:
                    extra = srcmod.search(person, "singing")
                except ModelError:
                    extra = []
                with P.lock(proj.name):
                    proj = P.Project.load(proj.name)
                    have = {s.id for s in proj.sources}
                    new = [s for s in extra if s.id not in have and s.selected and srcmod.is_sung(s)]
                    proj.sources += new
                    proj.save()
                more = new + more
            blocked, tried = srcmod.blocked_share(proj.sources)
            if not more and not searched_again and not [s for s in proj.sources if s.selected and s.status not in ("ready", "failed")]:
                # everything found is used and it's still short (most of it couldn't be had here, or it yielded
                # little clean voice): other uploads, other words, other sites, once
                searched_again = True
                character = srcmod.is_character_project(proj)
                have = {s.id for s in proj.sources}
                try:
                    extra = srcmod.search_more(person, have, character)
                except ModelError:
                    extra = []
                try:   # not one site: what other sites yt-dlp searches have of them too
                    extra += srcmod.search_other_sites(person, character, have | {s.id for s in extra})
                except Exception:
                    pass
                if extra:
                    with P.lock(proj.name):
                        proj = P.Project.load(proj.name)
                        proj.sources += [s for s in extra if s.id not in {x.id for x in proj.sources}]
                        proj.save()
                    push("voice", 0.1, (f"{srcmod.unavailable_note(person, proj.sources)}; trying other uploads and other sites"
                                        if tried >= 3 and blocked >= tried / 2 else
                                        f"{mins:.1f} min of clean voice from everything found so far; looking for more of {person}"))
                    continue
            if not more and not [s for s in proj.sources if s.selected and s.status not in ("ready", "failed")]:
                break   # nothing ticked left to try, and nothing more to tick
            with P.lock(proj.name):
                proj = P.Project.load(proj.name)
                for s in proj.sources:
                    if s.id in {m.id for m in more[:3 if singer else 2]}:
                        s.selected = True
                proj.save()
            prep.kept = (proj.sung_seconds() if singer and not songs_exhausted(proj) else proj.kept_seconds()) / 60
            said(0.0, f"{proj.sung_seconds() / 60:.1f} min of {person} singing so far; adding more songs"
                 if singer else f"{mins:.1f} min of clean voice so far; adding more sources")
        proj = check_names(proj, person, push)
        mins = proj.kept_seconds() / 60
        prep_min = (time.time() - t_prep) / 60
        used = [s for s in proj.sources if s.status == "ready"]
        _facts(job, "clips", kept_min=round(mins, 1), target_min=round(float(TC["target_minutes"]), 1), sources_used=len(used))
        if mins < 3:
            blocked, tried = srcmod.blocked_share(proj.sources)
            if tried >= 3 and blocked >= tried / 2:
                raise ModelError(f"{srcmod.unavailable_note(person, proj.sources)}, so only {mins:.1f} minutes of {person} "
                                 f"came through (3+ needed). Other uploads and other sites were tried too. If you have clips "
                                 f"of {person}, add them in DoubleAgent (links or recordings), then try again.")
            raise ModelError(f"Only {mins:.1f} minutes of {person}'s voice could be found online (3+ needed). "
                             "Open DoubleAgent to add links or recordings, then try again.")
        if job is not None and hasattr(job, "step_done"):
            job.step_done(sub=f"{mins:.1f} min of {person}'s clean voice from {len(used)} source{'s' if len(used) != 1 else ''}")
        if prepare_only:
            return proj.name
        _step(job, "train")
        push("voice", 0.12, f"Training a voice from {mins:.1f} min of {person}")
        st = proj.train
        if st.get("state") != "paused":
            for k in FRESH_KEYS:   # (an Improve's refine plan left behind never leaks in; exported stays)
                st.pop(k, None)
            (proj.dir / "train" / "resume.pt").unlink(missing_ok=True)
        st.update(sr=st.get("sr") or TC["sample_rate"], length="auto", voice_name=st.get("voice_name") or f"{key}-uc")
        proj.save_train()
        conv = gpu.MODELS.converter
        tr = Trainer(proj, conv.hubert, conv.rmvpe, device=str(conv.device), half=conv.half, converter=conv)

        def tprog(**ev):
            if job.cancel:
                control.stop = True
            if ev.get("stage") == "training" and ev.get("epochs"):
                train_facts(job, tr, ev)
                end = ev.get("end") or ev.get("planned") or ev["epochs"]
                push("voice", 0.12 + 0.85 * ev.get("fraction", 0), epoch_line(ev), eta=ev.get("eta"), epoch=ev.get("epoch"),
                     epochs=ev["epochs"], planned=ev.get("planned"), new_work=bool(ev.get("extended")),
                     n=ev.get("epoch"), n_of=end, unit="epochs", step_frac=ev.get("fraction"))
            elif ev.get("stage") == "preparing":
                push("voice", 0.12, f"Training: {ev.get('note', 'getting ready')}")
        st = tr.run(control, progress=tprog)
        if job.cancel:
            raise jobs.Cancelled()
        if st.get("state") == "paused":
            raise Paused()
        try:   # what this training turned out to be: the next new voice's estimate (rc-eta T1)
            from .night import record_shape
            gained = mins - kept_before
            from .night import person_kind
            record_shape(person_kind(proj), kept_over_target=mins / TC["target_minutes"] if kept_before < TC["target_minutes"] else None,
                         kept_per_prep_min=gained / prep_min if gained > 1 and prep_min > 0.5 else None,
                         past_plan=(st.get("epoch") or 0) / st["planned_epochs"] if st.get("planned_epochs") and st.get("state") == "trained" else None)
        except Exception:   # noqa: BLE001 - only a measurement
            pass
        # "Checking it" (DoubleAgent's fourth stage): the saves were measured against real clips while it trained
        # (likeness, melody, words); the last one (an early stop's, between the regular saves) is measured now
        _step(job, "check")
        push("voice", 0.975, "Checking it against real clips")
        tr.check_last(st)
        best = next((s for s in st.get("saves", []) if s["epoch"] == st.get("best")), {})
        if best.get("identity") is not None:
            push("voice", 0.977, f"Checking it against real clips: epoch {best['epoch']} sounds most like {person}")
        push("voice", 0.98, "Adding the new voice")
        v = export_voice(P.Project.load(proj.name), overwrite=True)
        if best.get("identity") is not None:
            _facts(job, "train", best_epoch=best["epoch"], best_likeness=round(best["identity"], 2))
        if job is not None and hasattr(job, "step_done"):
            job.step_done(sub=f"Added to your voices as “{display_name(v)}”")
        return v.name
    finally:
        train_api.ACTIVE.pop(proj.name, None)


def run_project(job, name: str, control, push) -> str:
    """A project queued from DoubleAgent's Deep path (the user's "queue a voice with specific videos selected"): its own
    steps with its own choices, overnight. The sources ticked there (no new search, no source changes), its mode,
    length, sample rate and voice name (another person's voice name is refused: train_api.check_voice_name). Prepare
    what isn't prepared, confirm the main voice only if nobody did, train (a paused training continues), add the
    voice. -> the voice name."""
    from . import api as train_api
    from . import project as P
    from ..core.speaker import SpeakerEmbedder
    from .trainer import FRESH_KEYS, LENGTHS, Trainer, epoch_line, export_voice
    proj = P.Project.load(name)
    with train_api._STARTING:   # (the check and the entry as one step, as the training form's)
        busy = next((n for n, a in train_api.ACTIVE.items() if a["job"] is not job and not a["job"].finished
                     and (n == proj.name or a["kind"] in ("train", "auto"))), None)
        if busy:
            raise ModelError(f"'{busy}' is being prepared or trained right now. One voice trains at a time.")
        vname = slug(proj.train.get("voice_name") or f"{proj.name}-uc")
        train_api.check_voice_name(proj, vname)   # before any work: never another person's voice
        train_api.ACTIVE[proj.name] = {"job": job, "control": control, "kind": "auto"}
    try:
        plan_training_steps(job, proj.person or proj.name)   # (the job sheet: its clips, the training, the check)
        _step(job, "clips")
        todo = [s.id for s in proj.sources if s.selected and s.status not in ("ready", "failed")]
        if todo:
            def prog(f, label, **kw):
                push("voice", 0.02 + 0.1 * f, f"Preparing clips, source {kw['index']} of {kw['count']}: {label}" if kw.get("count")
                     else f"Preparing clips: {label}", step_frac=round(f, 3), doing=label,
                     **({"n": kw["index"], "n_of": kw["count"], "unit": "sources"} if kw.get("count") else {}))
            try:
                P.prepare_sources(proj.name, todo, gpu.MODELS.separator, SpeakerEmbedder(), progress=prog,
                                  between=control.service, cancel=lambda: job.cancel or job.pausing,
                                  stop=lambda: job.cancel or getattr(control, "stop", False),
                                  friendly=lambda e: jobs.friendly(e, "preparing a source"))
            except P.Cancelled:
                raise Paused() if job.pausing else jobs.Cancelled()
        with P.lock(proj.name):
            proj = P.Project.load(proj.name)
            if proj.speakers and not proj.reference.get("confirmed"):
                P.set_reference(proj, cluster=proj.reference["cluster"], auto=True)   # nobody picked: the dominant voice
                proj.save()
        mins = proj.kept_seconds() / 60
        if mins < 3:
            raise ModelError(f"Only {mins:.1f} minutes of {proj.person or proj.name}'s voice are ready from the sources "
                             "ticked (3+ needed). Tick more sources in DoubleAgent, then queue it again.")
        st = proj.train
        if st.get("state") != "paused":
            for k in FRESH_KEYS:   # (an Improve's refine plan left behind never leaks in; exported stays)
                st.pop(k, None)
            (proj.dir / "train" / "resume.pt").unlink(missing_ok=True)
        st.update(sr=st.get("sr") or CONFIG["training"]["sample_rate"],
                  length=st.get("length") if st.get("length") in LENGTHS else "auto", voice_name=vname)
        proj.save_train()
        if hasattr(job, "step_done"):
            job.step_done(sub=f"{mins:.1f} min of clean voice ready")
        _step(job, "train")
        push("voice", 0.12, f"Training a voice from {mins:.1f} min of {proj.person or proj.name}")
        conv = gpu.MODELS.converter
        tr = Trainer(proj, conv.hubert, conv.rmvpe, device=str(conv.device), half=conv.half, converter=conv)

        def tprog(**ev):
            if job.cancel:
                control.stop = True
            if ev.get("stage") == "training" and ev.get("epochs"):
                train_facts(job, tr, ev)
                end = ev.get("end") or ev.get("planned") or ev["epochs"]
                push("voice", 0.12 + 0.85 * ev.get("fraction", 0), epoch_line(ev), eta=ev.get("eta"), epoch=ev.get("epoch"),
                     epochs=ev["epochs"], planned=ev.get("planned"), new_work=bool(ev.get("extended")),
                     n=ev.get("epoch"), n_of=end, unit="epochs", step_frac=ev.get("fraction"))
        st = tr.run(control, progress=tprog)
        if job.cancel:
            raise jobs.Cancelled()
        if st.get("state") == "paused":
            raise Paused()
        _step(job, "check")
        push("voice", 0.975, "Checking it against real clips")
        tr.check_last(st)
        push("voice", 0.98, "Adding the new voice")
        return export_voice(P.Project.load(proj.name), name=vname, overwrite=True).name
    finally:
        train_api.ACTIVE.pop(proj.name, None)


def noisiness(x, sr: int) -> float:
    """How hissy a recording is (spectral flatness of its voiced parts; ~0.2 for a clean voice)."""
    from .project import noisiness as n
    return n(x, sr)


# ---------------------------------------------------------------- cadence (phase 4), for SpeakEasy

def cadence_pack(v) -> dict | None:
    """The voice's cadence (extra.tts + its reference clip), or None: SpeakEasy reads with it when present."""
    from .cadence import pack_of
    return pack_of(v)


def speech_target(v, pack: dict | None) -> float | None:
    """The pitch SpeakEasy moves a cadence reading onto: the pack's reference clip's (speak_hz), else speaking_pitch."""
    from .cadence import speech_target as target
    return target(v, pack)


def held_pitch(v, target_hz: float | None, st: float) -> float:
    """A [higher] / [lower] direction's semitones on that pitch, kept inside the voice's range."""
    from .cadence import held_pitch as held
    return held(v, target_hz, st)


def reading_nudge(pack: dict) -> float:
    """The pack's pitch nudge as a reading applies it (a nudge aimed from the old target is dropped; see cadence)."""
    from .cadence import reading_nudge as nudge
    return nudge(pack)


def remember_speak_hz(v, rmvpe) -> float | None:
    """Measure and keep the live pack's speak_hz once (a pack made before it was measured)."""
    from .cadence import remember_speak_hz as remember
    return remember(v.name, rmvpe)


def pace_needs_calibration(v) -> bool:
    """The voice's cadence hasn't had its pace matched to the person's for the engine that reads it now (phase 23)."""
    from .cadence import pace_needs_calibration as needs
    return needs((v.extra or {}).get("tts"))


def calibrate_pace(v, check=None):
    from .cadence import calibrate_voice_pace
    return calibrate_voice_pace(v.name, check)


def cadence_ref(v) -> Path:
    return v.dir / "tts" / ((v.extra or {}).get("tts") or {}).get("ref", "ref.wav")


def cadence_status(v) -> dict:
    """For a voice row: has a cadence? can one be made (and how)? queued or running in the queue?"""
    from ..core import worklist
    from .cadence import can_train, pending_of
    pack = cadence_pack(v)
    can, why = can_train(v)
    q = next((i for i in worklist._state()["queue"] if i["kind"] in ("cadence", "newcad") and i["state"] in ("queued", "paused", "running")
              and (i["target"] == v.name or f"{slug(i['target'])}-uc" == v.name)), None)
    out = {"has": bool(pack), "can": can, "why": why, "queue": q and q["state"]}
    if pack:
        out.update(engine=pack.get("engine"), made=pack.get("made"), data_minutes=pack.get("data_minutes"),
                   scores=pack.get("scores"), gap_s=pack.get("gap_s"), tempo=pack.get("tempo"),
                   pending=pending_of(v) is not None)   # a new one waits for the user's ear (phase 9, "Keep this one")
    return out


def start_cadence(voice: str, now: bool = True) -> dict:
    """"Train cadence" (or "Find clips + cadence"): a queue item, run now (when the GPU is free) or tonight."""
    from ..core import worklist
    return worklist.add("cadence", voice, now=now)


def start_new_voice(person: str, cadence: bool = True, now: bool = True) -> dict:
    """"New voice" from SpeakEasy: DoubleAgent's full pipeline (voice, then its cadence); the voice shows up in
    FrontMan too."""
    from ..core import worklist
    return worklist.add("newcad" if cadence else "new", person, now=now)
