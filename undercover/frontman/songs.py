"""Find a song on YouTube and fetch its audio for a cover (yt-dlp).

Music videos often differ from the record (intros, skits, sound effects, extended endings), so the album track
is preferred: YouTube Music's song search comes first (exact album audio, with artist and album metadata; ~4 s),
then plain YouTube as a fallback, where music videos and anything noticeably longer than the album track are
ranked down and labelled. Live versions, covers, karaoke, remixes and sped-up edits are pushed down unless asked
for. Audio is saved as FLAC (a lossless copy of what YouTube serves).

Also the songs in uploads/ (dropped files and YouTube fetches alike): register_song, song_meta.
"""
import contextlib
import hashlib
import json
import math
import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

import soundfile as sf

from ..core import fsutil, jobs, manifest, platform, trash
from ..core.config import path
from ..core.files import AUDIO_EXT, MAX_AUDIO_S
from ..core.fsutil import retry
from ..core.voices import ModelError
from ..core.youtube import SongResult, _music_tracks, _short, _ydl

MAX_SONG_S = 20 * 60   # a single song: a longer link is refused before the download, and after the decode
STOP = {"the", "in", "of", "by", "an", "and", "to", "on", "for", "my", "me", "you", "it", "is", "at", "with", "from"}
BAD = [(re.compile(p, re.I), w) for p, w in [
    (r"\blive\b|\bconcert\b|\btour\b|\bperforms?\b|\bperformance\b", 2.0),
    (r"\bcover\b|\bkaraoke\b|\binstrumental\b|\bacapella\b|\ba cappella\b", 3.0),
    (r"\bremix\b|\bsped up\b|\bslowed\b|\bnightcore\b|\b8d\b|\breverb\b|\bbass boosted\b|\bmashup\b", 3.0),
    (r"\breaction\b|\breacts?\b|\btutorial\b|\blesson\b|\bpiano\b|\bguitar\b|\bdrum\b", 3.0),
    (r"\bai\b|\brvc\b", 3.0),
    (r"\blyrics?\b|\blyric video\b", 0.5),
    (r"\bmusic video\b|\bofficial video\b|\bvideo\b|\bvisualizer\b|\bmv\b", 2.5),   # intros, skits, extra audio
]]
GOOD = [(re.compile(p, re.I), w) for p, w in [
    (r"official audio|\(audio\)|\[audio\]", 2.0),
    (r"\bofficial\b", 0.5),
]]


def _display_title(title: str, channel: str) -> str:
    t = re.sub(r"\s*[\(\[](official|audio|lyrics?|lyric video|music video|visualizer|hd|hq|4k|remaster(ed)?[^)\]]*)[^)\]]*[\)\]]", "",
               title, flags=re.I).strip(" -|")
    if channel.endswith(" - Topic") and " - " not in t:
        t = f"{channel[:-8]} - {t}"   # YouTube Music uploads: title is just the song, channel is "Artist - Topic"
    return t or title


def _score(r: SongResult, q_tokens: list[str]) -> float:
    t = f"{r.title} {r.raw_title} {r.channel}".lower()
    s = 2.0 * sum(tok in t for tok in q_tokens) / max(1, len(q_tokens))
    if r.kind == "track":
        s += 3.0   # the record itself
    # Query words that aren't in the song title are usually the artist: reward a matching artist/channel.
    # (Only those words: a channel called "Toxic Arts" says nothing about a search for "Toxic".)
    title_tokens = set(re.findall(r"\w+", r.raw_title.lower()))
    artist_words = set(q_tokens) - title_tokens
    who = set(re.findall(r"\w+", f"{r.title.split(' - ')[0] if ' - ' in r.title else ''} {r.channel}".lower().replace("vevo", " ")))
    if artist_words and artist_words & who:
        s += 1.5
    # Popularity separates the original from covers and re-recordings with the same title.
    if r.views:
        s += max(-1.5, min(3.0, 0.8 * (math.log10(r.views + 10) - 6)))
    for rx, w in GOOD:
        if rx.search(r.raw_title):
            s += w
    for rx, w in BAD:
        if rx.search(f"{r.raw_title} {r.album}") and not rx.search(" ".join(q_tokens)):   # unless asked for
            s -= w
    m = r.duration / 60
    s += 1.0 if 1.5 <= m <= 8 else (-3.0 if m > 15 or m < 1 else -0.5)
    return s


def search(query: str, limit: int = 8, style: str | None = None, words: list[str] | None = None) -> list[SongResult]:
    """Best matches for a song; the first one is what a one-shot cover uses. With a style ("acoustic"), the
    search asks for that version and only titles mentioning one of `words` rank well (the original studio
    recording drops to the bottom)."""
    if style:
        words = [w.lower() for w in (words or [style])]
        res = search(f"{query} {style} cover", limit=limit * 2)
        # it must be the same song: "Muse - Propaganda (Acoustic)" matched "acoustic" and the artist and got picked
        # for "acoustic Plug In Baby". Most of the request's meaningful words must be in the title.
        key = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1 and w not in STOP]
        for r in res:
            t = f"{r.raw_title} {r.title} {r.album}".lower()
            r.score = round(r.score + (5.0 if any(w in t for w in words) else -6.0), 2)
            have = sum(w in f"{t} {r.channel.lower()}" for w in key)
            if key and have < max(1, round(len(key) * 2 / 3)):
                r.score -= 8.0
                r.note = (r.note + " · " if r.note else "") + "probably another song"
            if re.search(r"\binstrumental\b|\bkaraoke\b|\btutorial\b|\blesson\b|\btabs?\b|\bchords\b|\bbacking track\b", t):
                r.score -= 4.0   # we need someone singing
                r.note = (r.note + " · " if r.note else "") + "probably no singing"
        return sorted(res, key=lambda r: -r.score)[:limit]
    from concurrent.futures import ThreadPoolExecutor
    query = query.strip()
    if not query:
        raise ModelError("Type a song name (and the artist, if you know it).")
    q_tokens = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1]

    def videos():
        res = []
        with _ydl(extract_flat="in_playlist", skip_download=True) as ydl:
            try:
                info = ydl.extract_info(f"ytsearch8:{query}", download=False)
            except Exception:
                return res
            for e in info.get("entries") or []:
                if e.get("id") and e.get("duration"):
                    ch = e.get("channel") or e.get("uploader") or ""
                    res.append(SongResult(id=e["id"], url=f"https://www.youtube.com/watch?v={e['id']}",
                                          raw_title=e.get("title") or e["id"], title=_display_title(e.get("title") or e["id"], ch),
                                          channel=ch, duration=float(e["duration"]),
                                          views=int(e.get("view_count") or 0)))
        return res
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_tracks, f_videos = pool.submit(_music_tracks, query), pool.submit(videos)
        tracks, vids = f_tracks.result(), f_videos.result()
    album_len = next((t.duration for t in tracks), None)
    found: dict[str, SongResult] = {}
    for r in tracks + vids:
        if r.id in found:
            continue
        r.score = round(r.score + _score(r, q_tokens), 2)
        if r.kind == "video":
            if re.search(r"official audio|\(audio\)|\[audio\]", r.raw_title, re.I):
                r.note = "official audio"
            elif re.search(r"\bvideo\b|\bmv\b|visualizer", r.raw_title, re.I):
                r.note = "music video: may have extra intro or sounds"
            elif re.search(r"\blive\b", r.raw_title, re.I):
                r.note = "live"
            if album_len and r.duration > album_len + 8:
                r.score -= 2.0
                r.note = f"{round(r.duration - album_len)} s longer than the album track" + (f" · {r.note}" if r.note else "")
        found[r.id] = r
    if not found:
        raise ModelError(f"Couldn't find '{query}' on YouTube. Try adding the artist's name, or paste a link.")
    return sorted(found.values(), key=lambda r: -r.score)[:limit]


def from_link(url: str) -> SongResult:
    if not re.match(r"https?://", url.strip()):
        raise ModelError("That doesn't look like a link. Paste a full address starting with https://")
    from ..core import safeurl
    safeurl.preflight(url.strip())   # (1.1 hardening: only the internet; yt-dlp starts from a checked address)
    with _ydl(skip_download=True, noplaylist=True) as ydl:
        try:
            e = ydl.extract_info(url.strip(), download=False)
        except safeurl.LinkRefused:
            raise
        except Exception as ex:
            raise ModelError(f"Couldn't read that link ({_short(ex)}).")
    if e.get("entries"):
        e = e["entries"][0]
    ch = e.get("channel") or e.get("uploader") or ""
    return SongResult(id=re.sub(r"[^\w-]", "_", e.get("id") or "link")[:40], url=e.get("webpage_url") or url,
                      raw_title=e.get("title") or "song", title=_display_title(e.get("title") or "song", ch),
                      channel=ch, duration=float(e.get("duration") or 0))


def video(video_id) -> SongResult:
    """A YouTube video by its id, as YouTube describes it now (its title, channel and length), for a request whose
    own words about it aren't taken (a guest's). Its address is made here. A video with no length yet (one that is
    live) has length 0."""
    if not (isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id)):
        raise ModelError("That isn't a YouTube video. Search again.")
    url = f"https://www.youtube.com/watch?v={video_id}"
    with _ydl(skip_download=True, noplaylist=True) as ydl:
        try:
            e = ydl.extract_info(url, download=False)
        except Exception as ex:
            from ..core.youtube import check_blocked
            check_blocked(ex)   # (YouTube's bot check is said as itself)
            raise ModelError(f"Couldn't read that video ({_short(ex)}).")
    e = e if isinstance(e, dict) else {}
    ch = e.get("channel") or e.get("uploader") or ""
    live = bool(e.get("is_live")) or e.get("live_status") in ("is_live", "is_upcoming", "post_live")
    try:
        seconds = 0.0 if live else float(e.get("duration") or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    return SongResult(id=video_id, url=url, raw_title=str(e.get("title") or "song"), title=_display_title(str(e.get("title") or "song"), str(ch)),
                      channel=str(ch), duration=seconds)


def _known() -> dict:
    f = path("cache_dir") / "youtube_songs.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except ValueError:
        return {}


def known_song(video_id: str) -> str | None:
    """Song id (uploads/) of a video fetched before, if its file is still there."""
    sid = _known().get(video_id)
    return sid if sid and (path("uploads_dir") / f"{sid}.json").exists() else None


def download(r: SongResult, register, progress=None, upto: float | None = None, known: bool = True) -> dict:
    """Fetch the audio and hand it to `register(tmp_path, name, None, extra)` (server.register_song).
    Returns the song metadata. Videos fetched before are reused. upto: a shorter bound than a song's own (a guest's
    song), in seconds. known False (a guest's fetch): which videos are here is neither asked nor added to, so a
    fetch tells its asker nothing of what anyone else fetched, and leaves no mark on anyone else's song."""
    upto = MAX_SONG_S if upto is None else min(upto, MAX_SONG_S)   # (the song rule is read now: never bound at import)
    under = "20 minutes" if upto == MAX_SONG_S else f"{round(upto / 60)} minutes"   # (the song rule's own words, or the shorter bound's)
    sid = known_song(r.id) if known else None
    if sid:
        return hold(sid, r.title)   # (the owner's own, fetched before)
    if r.duration and r.duration > upto:
        raise ModelError(f"'{r.title}' is {round(r.duration / 60)} minutes long. Pick a single song (under {under}).")
    work = path("cache_dir") / f"yt_{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True)
    try:
        # the decode is bounded by time too (a link with no length can be small to download and huge as audio): a
        # second past the song rule, so audio that reaches it is known to run longer
        opts = {"format": "bestaudio/best", "outtmpl": str(work / "song.%(ext)s"), "noplaylist": True,
                "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "flac"}],
                "postprocessor_args": {"extractaudio": ["-t", str(upto + 1)]}}
        if progress:
            def hook(d):
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                if d.get("status") == "downloading" and total:
                    progress(min(1.0, d.get("downloaded_bytes", 0) / total))
            opts["progress_hooks"] = [hook]
        with _ydl(**opts) as ydl:
            from ..core.youtube import _cancelled_in, check_blocked, download_retrying
            try:
                download_retrying(ydl, r.url)
            except Exception as e:
                if _cancelled_in(e) is not None:
                    raise
                check_blocked(e)
                raise ModelError(f"Couldn't download '{r.title}' ({_short(e)}). UnderCover updates its YouTube "
                                 "downloader by itself when YouTube changes; try again in a while.")
        got = next(iter(work.glob("song.flac")), None)
        if not got:
            raise ModelError(f"Downloaded '{r.title}' but couldn't convert it to audio.")
        # decoded once more by ffmpeg itself, to the bound: a file that came as FLAC skips yt-dlp's conversion (and its
        # -t), and its own header may say less than it holds; the length is judged from what ffmpeg wrote
        f = work / "bounded.flac"
        _bounded(got, f, upto + 1)
        if sf.info(str(f)).duration > upto + 0.5:   # it ran to the bound: longer than a song, whatever it said
            raise ModelError(f"'{r.title}' runs longer than {under}. Pick a single song (under {under}).")
        name = re.sub(r'[<>:"/\\|?*]+', "_", r.title).strip() + ".flac"
        meta = register(f, name, None, {"title": r.title, "source_url": r.url, "youtube_id": r.id})
        if known:
            k = _known()
            k[r.id] = meta["id"]
            (path("cache_dir") / "youtube_songs.json").write_text(json.dumps(k, indent=1), encoding="utf-8")
        return meta
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _bounded(src: Path, dst: Path, seconds: float) -> None:
    """src decoded by ffmpeg into a FLAC of at most `seconds` (its header then says what's really in it)."""
    r = subprocess.run([manifest.ffmpeg(), "-v", "error", "-y", "-i", str(src), "-t", str(seconds), "-vn", "-c:a", "flac", str(dst)],
                       capture_output=True, **platform.TEXT, creationflags=platform.NO_WINDOW)
    if r.returncode or not dst.exists():
        raise ModelError("Downloaded the song but couldn't read it as audio.")


# ---------------------------------------------------------------- songs in uploads/

def _ffprobe(p: Path) -> dict:
    out = subprocess.run([manifest.ffmpeg("ffprobe"), "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "format=duration:stream=sample_rate,channels", "-of", "json", str(p)],
                         capture_output=True, **platform.TEXT, creationflags=platform.NO_WINDOW)
    if out.returncode != 0:
        raise ValueError("not audio")
    d = json.loads(out.stdout)
    st = (d.get("streams") or [{}])[0]
    if not st:
        raise ValueError("no audio stream")
    return {"duration": float(d["format"]["duration"]), "sample_rate": int(st.get("sample_rate", 0)),
            "channels": int(st.get("channels", 0))}


# A stranger's song (a guest's) is read once, here, and never again: ffmpeg writes it out as a FLAC of this PC's own
# making, and that is the song. ffmpeg chooses its reader by what a file holds, and some readers are lists that open
# other files by path, so the one read names the readers it may use: plain audio containers, none that opens anything.
STRANGER_FORMATS = "mp3,aac,wav,flac,ogg,mov,aiff,matroska,asf"
STRANGER_SOUND = "aformat=sample_fmts=s16|s32:sample_rates=8000|11025|12000|16000|22050|24000|32000|44100|48000:channel_layouts=mono|stereo"
REMAKE_S = 120.0   # the longest the one read may take


def remade(src: Path, dst: Path, seconds: float, own: str | None = None) -> float:
    """src, a stranger's file, written again as dst, a FLAC of this PC's making: read only by a reader on the list,
    from the file itself, its first sound, at most `seconds` of it, in mono or stereo at an ordinary rate, with none
    of its tags. -> how long dst is. ValueError when it isn't such a file, nothing in it decodes, or it took too long.
    own: sixteen hex written into dst as its one tag, so the file is like nobody else's writing of the same sound (a
    song is named by its content: with it, the song is its asker's alone)."""
    if own is not None and not re.fullmatch(r"[0-9a-f]{16}", own):
        raise ValueError("own")
    try:
        r = subprocess.run([manifest.ffmpeg(), "-v", "error", "-nostdin", "-y", "-format_whitelist", STRANGER_FORMATS, "-protocol_whitelist", "file",
                            "-i", str(src), "-t", str(seconds), "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
                            *(("-metadata", f"comment={own}") if own else ()), "-af", STRANGER_SOUND, "-c:a", "flac", "-f", "flac", str(dst)],
                           capture_output=True, timeout=REMAKE_S, creationflags=platform.NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise ValueError("it took too long to read")
    if r.returncode or not Path(dst).is_file():
        raise ValueError("not a song a stranger may bring")
    try:
        got = float(sf.info(str(dst)).duration)
    except Exception:   # noqa: BLE001 - (whatever soundfile says of it: it isn't a song)
        got = 0.0
    if not 0 < got <= seconds + 1:   # (nothing, or a length past what was asked for: a header with no sound behind it)
        raise ValueError("nothing in it decodes")
    return got


def _peaks(p: Path, bins: int = 1200) -> tuple[list[float], float]:
    """Waveform overview (peak level per bin) and how long the audio really is (the seconds ffmpeg decoded, a second
    past MAX_AUDIO_S at most; a file's own header can say less than it holds), decoded via ffmpeg (any format)."""
    import numpy as np
    raw = subprocess.run([manifest.ffmpeg(), "-v", "error", "-i", str(p), "-t", str(MAX_AUDIO_S + 1), "-ac", "1", "-ar", "4000", "-f", "f32le", "-"],
                         capture_output=True, creationflags=platform.NO_WINDOW).stdout
    a = np.abs(np.frombuffer(raw, dtype=np.float32))
    if not len(a):
        return [], 0.0
    seconds = len(a) / 4000
    a = a[: len(a) // bins * bins].reshape(bins, -1).max(axis=1) if len(a) >= bins else a
    top = float(a.max()) or 1.0
    return [round(float(x) / top, 3) for x in a], seconds


OWNER = "pc"   # among a song's holders: the owner (and the PC's own work)
_HOLD = threading.Lock()
_BRINGING: dict = {}   # song id -> [its lock, how many hold it or wait for it]


@contextlib.contextmanager
def _bringing(song_id: str):
    """One at a time per song: whether it is here, its file and its description are read and written as one step, so
    two people who bring the same song at the same moment both come to hold the one song."""
    with _HOLD:
        slot = _BRINGING.setdefault(song_id, [threading.Lock(), 0])
        slot[1] += 1
    try:
        with slot[0]:
            yield
    finally:
        with _HOLD:
            slot[1] -= 1
            if not slot[1]:
                _BRINGING.pop(song_id, None)


def holders(meta: dict) -> set:
    """Who holds a song: guests' marks and OWNER. A song is named by its content; a guest's kept file carries a tag of
    their own (remade), so what a guest brings or fetches is theirs alone, and a song comes to have more than one
    holder only when the owner brings in a guest's kept file. No list: the owner's alone, as every song was before guests. In a list only OWNER and a
    mark count; a list with neither is nobody's (never read as the owner's alone, and never as a guest's)."""
    got = meta.get("holders")
    if not isinstance(got, list) or not got:
        return {OWNER}
    return {h for h in got if h == OWNER or jobs.is_mark(h)}


def _held_by(meta: dict) -> set:
    """Who holds a song that is here, when someone comes to hold it too: a list with nothing in it that counts was
    the owner's before it is anyone else's, as every other damaged description is."""
    return holders(meta) or {OWNER}


def _plain(name) -> str:
    """A name someone gave a song, as it is kept: what prints, on one line, 200 characters."""
    return "".join(c for c in str(name or "") if c.isprintable())[:200].strip()


def _names(meta: dict) -> dict:
    got = meta.get("names")
    return {k: _plain(v) for k, v in got.items() if jobs.is_mark(k) and isinstance(v, str)} if isinstance(got, dict) else {}


def _own_file(song_id: str, name) -> bool:
    """Whether this is the name of a song's own file in uploads/: its id and one ending, never its description."""
    return isinstance(name, str) and name != f"{song_id}.json" and re.fullmatch(rf"{song_id}(\.[a-z0-9]{{1,8}})?", name) is not None


def _described(up: Path, song_id: str) -> dict | None:
    """The description of a song that is here: readable, with the song's own file beside it. Else None."""
    try:
        old = json.loads((up / f"{song_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    f = old.get("file") if isinstance(old, dict) else None
    return old if _own_file(song_id, f) and (up / f).is_file() else None


def files_for(mark) -> list:
    """The audio of the songs the guest with this mark holds (core/guest.py's index is made from these)."""
    up = path("uploads_dir")
    return [up / meta["file"] for meta in held(mark)]


# a guest's form of a song: what it is and how it sounds. Never who else holds it or what they call it
SONG_KEYS = ("id", "name", "title", "file", "url", "duration", "sample_rate", "channels", "lufs", "peaks", "source_url", "youtube_id")


def for_guest(meta: dict, mark) -> dict:
    """A song's description as a guest who holds it is given it: a list of its keys, under their own name for it
    (the name they brought it by). The name on the description itself is theirs only while nobody else holds the
    song; held with others and with no name of their own on record (a description damaged or changed by hand), it
    is plainly "Song", never someone else's name for it. Every answer that carries a song to a guest goes through
    here: the lists, a song by its id, and the answer to an upload or a fetch."""
    out = {k: meta[k] for k in SONG_KEYS if k in meta}
    alone = holders(meta) == {mark}
    mine = _names(meta).get(mark) if jobs.is_mark(mark) else None
    if mine:
        out["name"], out["title"] = mine, Path(mine).stem if Path(mine).suffix.lower() in AUDIO_EXT else mine
    elif not alone:
        out["name"] = out["title"] = "Song"
    if not alone:   # where it was fetched from is whoever fetched it's: theirs only while nobody else holds the song
        out.pop("source_url", None)
        out.pop("youtube_id", None)
    return out


def held(mark) -> list:
    """The songs the guest with this mark holds, each as it is described on disk (for_guest makes the guest's form)."""
    from ..core import guest
    up, out = path("uploads_dir"), []
    for f in up.glob("*.json") if up.is_dir() else ():
        if re.fullmatch(r"[0-9a-f]{16}", f.stem):
            meta = _described(up, f.stem)
            if meta is not None and guest.holds(meta, mark):
                out.append(meta)
    return out


def _held_one(mark, song_id) -> dict:
    from ..core import guest
    meta = _described(path("uploads_dir"), song_id) if isinstance(song_id, str) and re.fullmatch(r"[0-9a-f]{16}", song_id) else None
    if meta is None or not guest.holds(meta, mark):
        raise LookupError("That song isn't loaded anymore. Drop it in again.")
    return meta


def song_for(mark, song_id) -> dict:
    """A song by its id for a guest, in a guest's form (for_guest), to send: found only if they hold it. The owner's
    alone, another guest's and one that never was answer alike."""
    return for_guest(_held_one(mark, song_id), mark)


def song_to_use(mark, song_id) -> dict:
    """The same song to work with, never to send: its description as on disk (its file, its length), under the
    guest's own name and title for it and without the holders and the others' names. A job, a cover's title and its
    file names are made from this, so a guest's cover of a song held with others is never called by someone else's
    name for the song."""
    meta = _held_one(mark, song_id)
    mine = for_guest(meta, mark)
    return {**{k: v for k, v in meta.items() if k not in ("holders", "names")}, "name": mine["name"], "title": mine["title"]}


def hold(song_id: str, name: str | None = None) -> dict:
    """A song that is here, asked for again without its file (a video fetched before) -> its description. A guest
    who asks comes to hold it, with their name for it; nothing else about it changes."""
    up, who = path("uploads_dir"), jobs.mark()
    with _bringing(song_id):
        meta = json.loads((up / f"{song_id}.json").read_text(encoding="utf-8"))
        if who and isinstance(meta, dict) and who not in holders(meta):
            meta = {**meta, "names": {**_names(meta), who: _plain(name or meta.get("title"))}, "holders": sorted(_held_by(meta) | {who})}
            fsutil.write_text(up / f"{song_id}.json", json.dumps(meta))
    return meta


def register_song(tmp: Path, name: str, sha256_hex: str | None = None, extra: dict | None = None) -> dict:
    """Move an audio file into uploads/ (named by content hash, like the stem cache) and write its metadata.
    Shared by dropped files and songs fetched from YouTube. Raises ValueError if it isn't readable audio.
    One song per content, whatever ending its bringer gave the file: a song that is here keeps its file, and the one
    brought is dropped. Whoever brings it holds it (holders()). A guest who brings a song that is here is added to its
    holders and changes nothing else about it: their own name for it is kept beside the first one."""
    from ..core.files import file_url
    from .remix import lufs
    up = path("uploads_dir")
    if sha256_hex is None:
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        sha256_hex = h.hexdigest()
    song_id = sha256_hex[:16]
    suffix = Path(name).suffix.lower() or Path(tmp).suffix.lower()
    name = _plain(name) or f"song{suffix}"
    who = jobs.mark() or OWNER
    with _bringing(song_id):
        old = _described(up, song_id)
        if old is not None and who != OWNER:
            Path(tmp).unlink(missing_ok=True)
            meta = {**old, "names": {**_names(old), who: name}, "holders": sorted(_held_by(old) | {who})}
            fsutil.write_text(up / f"{song_id}.json", json.dumps(meta))
            return meta
        # its file: the one its description names, else one that is here with nothing readable beside it, else the
        # one brought. Anything of the song that was here before (a file, a description in any state) was the owner's
        # before it was anyone's: only a song nothing was known of is its bringer's alone
        before = (up / f"{song_id}.json").exists()
        there = [old["file"]] if old else sorted(f.name for f in up.glob(f"{song_id}*") if f.is_file() and _own_file(song_id, f.name))
        new = not there   # (one already there was taken before: never removed here)
        dest = up / (there[0] if there else f"{song_id}{suffix}")
        if new:
            Path(tmp).replace(dest)
        else:
            Path(tmp).unlink(missing_ok=True)
        try:
            info = _ffprobe(dest)
        except (ValueError, KeyError, json.JSONDecodeError):
            if new:
                dest.unlink(missing_ok=True)
            raise ValueError(f"'{name}' couldn't be read as audio. Try converting it to mp3, wav or flac.")
        peaks, seconds = _peaks(dest)   # its length as decoded, not as its header says
        if not seconds:   # nothing decoded (ffprobe read a header, ffmpeg found no audio): no length to judge it by
            if new:
                dest.unlink(missing_ok=True)
            raise ValueError(f"'{name}' couldn't be read as audio. Try converting it to mp3, wav or flac.")
        if seconds > MAX_AUDIO_S:
            if new:
                dest.unlink(missing_ok=True)
            raise ValueError(f"'{name}' runs longer than {MAX_AUDIO_S // 3600} hours. Drop a single song instead.")
        info["duration"] = round(seconds, 3)
        meta = {"id": song_id, "name": name, "title": Path(name).stem, "file": dest.name, **info,
                "lufs": round(lufs(dest), 1), "peaks": peaks, "url": file_url(dest), **(extra or {})}
        held = (_held_by(old) if old else {OWNER} if there or before else set()) | {who}
        names = _names(old) if old else {}
        if old and OWNER not in holders(old):   # (the first name was a guest's: it stays theirs beside the owner's)
            names = {**{h: _plain(old.get("name")) for h in holders(old)}, **names}
        if names:
            meta["names"] = names
        if held != {OWNER}:
            meta["holders"] = sorted(held)
        else:
            meta.pop("holders", None)
        fsutil.write_text(up / f"{song_id}.json", json.dumps(meta))
    return meta


def song_meta(song_id: str) -> dict:
    meta = path("uploads_dir") / f"{song_id}.json"
    if not re.fullmatch(r"[0-9a-f]{16}", song_id) or not meta.exists():
        raise LookupError("That song isn't loaded anymore. Drop it in again.")
    return json.loads(meta.read_text(encoding="utf-8"))


def _links() -> tuple[Path, dict]:
    yt = path("cache_dir") / "youtube_songs.json"
    try:
        d = json.loads(yt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return yt, d if isinstance(d, dict) else {}


def _bin_song(sid: str, stems_only: bool):
    """A song deleted from afar: the song file and its description are moved to the trash, with the YouTube links
    that led to it. Its stems and its key are working files, re-made when needed, so they are removed."""
    if not re.fullmatch(r"[0-9a-f]{16}", sid or ""):
        raise LookupError("That song isn't there any more.")
    stems, key = path("cache_dir") / "stems" / sid, path("cache_dir") / "keys" / f"{sid}.json"
    yt, links = _links()
    if not stems_only:
        files = sorted(f for f in path("uploads_dir").glob(f"{sid}.*") if f.is_file())
        if not files:
            raise LookupError("That song isn't there any more.")
        try:
            meta = json.loads((path("uploads_dir") / f"{sid}.json").read_text(encoding="utf-8"))
            title = meta.get("title") or meta.get("name")
        except (OSError, ValueError, AttributeError):
            title = None
        trash.take("song", title if isinstance(title, str) and title else "a song", files,
                   {"id": sid, "links": [k for k, v in links.items() if v == sid][:64]})
    trash.allow(stems, key)
    if stems.exists():
        retry(lambda: shutil.rmtree(stems))
    if stems_only:
        return
    key.unlink(missing_ok=True)
    if sid in links.values():
        yt.write_text(json.dumps({k: v for k, v in links.items() if v != sid}, indent=1), encoding="utf-8")


def _trash_check(record: dict, parts: list) -> dict:
    sid, links = record.get("id"), record.get("links")
    if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-f]{16}", sid):
        raise ValueError("it has no song id")
    if any(p["key"] != "uploads_dir" or p["dir"] or "/" in p["rel"] or not p["rel"].startswith(sid + ".") for p in parts):
        raise ValueError("its files aren't a song's")
    links = links if isinstance(links, list) else []
    return {"id": sid, "links": [k for k in links if isinstance(k, str) and 0 < len(k) <= 600][:64]}


def _trash_back(record: dict, places: list):
    yt, links = _links()
    new = {k: record["id"] for k in record["links"] if k not in links}   # (a link that leads to another song now stays its)
    if new:
        yt.parent.mkdir(parents=True, exist_ok=True)
        yt.write_text(json.dumps({**links, **new}, indent=1), encoding="utf-8")


trash.KINDS["song"] = {"check": _trash_check, "free": lambda record: None, "back": _trash_back}


def remove_song(sid: str, stems_only: bool = False):
    """Delete a song's stems (and unless stems_only, the song file, its key and its YouTube link). Asked from afar
    the song goes to the trash (core/trash.py); at the PC it is for good."""
    return _bin_song(sid, stems_only) if trash.marked() is not None else _rm_song(sid, stems_only)


def _rm_song(sid: str, stems_only: bool = False):
    """For good (the PC's)."""
    trash.never_afar("Deleting a song or its stems")
    retry(lambda: shutil.rmtree(path("cache_dir") / "stems" / sid) if (path("cache_dir") / "stems" / sid).exists() else None)
    if stems_only:
        return
    for f in path("uploads_dir").glob(f"{sid}.*"):
        retry(lambda f=f: f.unlink(missing_ok=True))
    (path("cache_dir") / "keys" / f"{sid}.json").unlink(missing_ok=True)
    yt = path("cache_dir") / "youtube_songs.json"
    if yt.exists():
        try:
            d = {k: v for k, v in json.loads(yt.read_text(encoding="utf-8")).items() if v != sid}
            yt.write_text(json.dumps(d, indent=1), encoding="utf-8")
        except ValueError:
            pass
