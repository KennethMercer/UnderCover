# UnderCover architecture

This document describes how UnderCover is built, as of 1.3: the names, the modules, the code layout, the data on
disk, the engines and why they were chosen, the page, and how the app looks after itself. It is the contract a change
is measured against. What the project is for and how decisions are made is in [MASTERPLAN.md](MASTERPLAN.md); how to
install is in [README.md](../README.md) and [installer/GUIDE.md](../installer/GUIDE.md); how to contribute is in
[CONTRIBUTING.md](../CONTRIBUTING.md); the theme file format is in [THEMES.md](THEMES.md).

Comments in the code that cite `docs/research/...`, `docs/handoffs/...` or `PLAN.md` refer to the maintainers' working
notes, which are not part of this repository. Their conclusions are summarised here, in "Why these engines".

Contents

1. [Names](#names)
2. [Modules](#modules)
3. [Code layout](#code-layout)
4. [Settings and folders](#settings-and-folders)
5. [Data contracts](#data-contracts)
6. [Why these engines](#why-these-engines)
7. [UI](#ui)
8. [Open-source goal](#open-source-goal)
9. [Resilience and self-healing](#resilience-and-self-healing)
10. [Tests, scripts and the installer](#tests-scripts-and-the-installer)

## Names

| | Name | What it is |
|---|---|---|
| Suite | UnderCover | the whole app: the Python package `undercover`, the launcher, the installer |
| Covers | FrontMan | a song sung in another voice, built by hand or in one shot from a line of text |
| Voices | DoubleAgent | finds clean clips of a person, trains and improves their voice, runs the overnight queue |
| Speech | SpeakEasy | text to speech in a chosen voice, in that person's own cadence once the voice has one |
| Files | SafeHouse | the library and everything about files, in rooms: Library, Running, Storage, Add-ons, System, Settings |
| Deep Cover | | the expert view: numbers, settings, logs and engine detail, hidden by default |

The copy keeps a light spy-noir tone where it already has one (rooms, Deep Cover, Agent Smoke the demo voice). New copy
is plain first.

## Modules

| Module | Makes | Uses |
|---|---|---|
| FrontMan | covers | voices, through DoubleAgent's service |
| DoubleAgent | RVC voices, cadence packs, the overnight queue's work | clips from YouTube, other sites yt-dlp reaches, or uploads |
| SpeakEasy | speech | voices and cadence packs, through DoubleAgent's service |
| SafeHouse | | everything: lists, renames, exports, deletes, moves, backs up |

FrontMan's one-shot asks DoubleAgent for "a good voice of X" (`doubleagent.service.resolve_voice`): a voice trained
here, else the closest community voice that a measured check against real clips of the person finds usable (up to 4,
v1 models after v2 ones, stopping at the first good one), else a new training. A first cover comes from a download in
minutes rather than a training in hours: the plan says the path and both paths' times before anything starts, and a
training starts only when nothing was found or the user asked (Train). When every voice found is the wrong person or
broken, the job ends plainly with the training as the next step (`next`), never hours started unasked.
Pause / Resume and the overnight queue are suite-level (`core/worklist.py`). Every voice gets a preview line, "Go
undercover as <name>.", rendered by SpeakEasy as the last step of whatever made or changed it (`core/voicepreview.py`).

## Code layout

```
undercover/
  VERSION                  the one place the version lives (core/about.py and the installer read it)
  config.default.toml      the shipped defaults; config.toml next to the package holds only what differs
  server.py, cli.py, relaunch.py, tray.py, addons.py, doctor.py, ytdlp.py, models.py
                           thin entry points: python -m undercover.<name>
  core/                    shared code; imports no module
    config, fsutil (crash-safe writes), timing, relocate, storage (the folder groups, moves, the allow-list),
    setup_models (PINNED: every model file, its sources and SHA-256), separate, speaker (WeSpeaker prints), readers
    (the Kokoro model), voices (install, search, staging, set aside, display names), voicepreview, engine/ (convert.py
    + the vendored rvc/), gpu (the shared separator and converter), jobs (Job, the GPU worker, SSE events, ETA),
    worklist (Pause / Resume, the overnight queue, registries), cadence/ (engines, client, worker, render), addons,
    youtube, ytdlp (self-healing), doctor, manifest, about, diagnostics, phone, qr, tailnet (the phone's link), themes,
    ear (thumbs), tray (the recent tray), trayicon (the system tray), gamepause, vault, platform (OS-specific calls),
    quiet (two known library warnings kept out of the logs), tls (the one TLS context of the app's fetches), noise +
    relaywire + wsclient (Remote's tunnel, the PC's end), remote (who may come in through Remote: `remote.json`),
    remotelink (the PC's connection to its relay and the sessions inside it): see Remote below
  doubleagent/             project, sources, subject, trainer, voicecheck, clipsound, cadence, night (queue items),
                           improved (a retrained voice waiting beside the current one), frozen (the Improve test),
                           service (the public surface), api
  frontman/                songs, pipeline (separate -> convert -> remix), remix, fit, leadgate, oneshot, ambiguity,
                           duets (who sings which part), edits (the edit list), history, cli, api
  speakeasy/               tts (the Readers), speak (the speech job, saved speech), listenback, tags (directions in
                           the text), api
  safehouse/               library, smaller (shrink an index, FLAC a project), api
  app/                     server.py (the HTTP shell, shared routes, the request gate), doctor_api, ear_api, firstrun,
                           firstrun_api, gamepause_api, lowprofile_api, phone_api, remote_api, themes_api, vault_api
  web/                     index.html (one page, one view per module), shell.js/.css, app.js/.css, look.css, jobs.js,
                           one script per module and room, pair.html, move.html, manifest.webmanifest, fonts/ (OFL,
                           bundled), themes/ (the five shipped)
  assets/                  sample/ (the CC0 sample song "Hold On"), demo-voice/agent-smoke/ (its model files are built
                           by scripts/make_demo_voice.py and pinned by manifest.json), reader-prints.json, separator/
installer/                 UnderCover.iss, build.ps1, setup.ps1, python.ps1, detect_gpu.ps1, space.ps1, installed.ps1
                           (what an update already has), keptcheck.ps1 (checks kept files), selftest.py,
                           downloads.py + downloads.tsv, pin_hashes.py, constraints.txt, requirements/, sizes.json,
                           addons.isi + sizes.isi (generated by build.ps1), bake_landing.py (writes a release into remote/web),
                           build_remote_page.py (the page released for Remote's sealed frame)
remote/                    UnderCover Remote, the parts that don't run on the PC (see Remote below)
  web/                     the site at goundercover.app, the public page and the shell in one: index.html (the
                           release's installer, size and SHA-256, baked in by installer/bake_landing.py), site.css,
                           site.js, its own fonts, _headers (a strict CSP), _redirects; the shell's modules: remote.js
                           (the screens), auth.js (Discord sign-in), store.js (keys and PCs in IndexedDB), door.js (the
                           relay's tickets), session.js (the session protocol), host.js (the sealed frame), shim.js (inside
                           it); the tunnel: noise.js, wire.js; v/<hash>/ (the app's page, released for the frame by
                           installer/build_remote_page.py) and versions.json
  worker/                  the relay, a Cloudflare Worker: worker.js (the entry), door.js, relay.js, ledger.js,
                           auth.js, config.js, wrangler.jsonc
  tests/                   tests.js and shell-tests.js (run by index.html in a browser, or node.mjs under Node),
                           shim.html + shim-test.js (the shim in headless Chrome); tests/remote_e2e.py drives the shell
tests/                     smoke.py, fake_tailscale.py, installer_e2e.ps1, noise_vectors.json (a published test
                           vector), noise_cross.json (ours: both ends must produce these bytes)
```

The cadence engines and Whisper run in a worker process (`python -m undercover.core.cadence.worker`): one JSON object
per line over pipes, audio through files. The server starts it on first use and stops it after `[cadence] idle_minutes`,
on `gpu.free()` and at exit. A warm-up loads it ahead of the first speech: a `speakwarm` GPU job
(`speakeasy.speak.queue_warm_up`) that loads each engine the speech packs read with and runs every pack's one-off pace
calibration, queued once the server is idle after its start (the preview backfill's rules) and again by
`POST /api/speak/warm` when the page opens SpeakEasy. It gives way at once to any other GPU work. SpeakEasy's estimate
(`speak.start_cost`) adds the start-up only when the worker is cold, and `/api/speak/estimate` returns it as `first_s`
and `first_why` so the page says it. The import stand-ins AMD's Windows build of torch needs live in the worker only.

### Adding to the suite

- Modules plug into core through registries, not imports: `core.worklist.register_kind` (a queue item kind: run and
  estimate), `register_resume`, `register_pausable`, `register_control_lookup`, and `core.jobs.register_user_error`.
  `app/server.py` imports every module at startup so these run; a new module has to be imported there too.
- Shared GPU models live in `core.gpu.MODELS`. After installing or replacing a voice, call `gpu.forget_voice(name)`.
- Cross-module needs go through `doubleagent.service`. Whatever starts a module's work lives in that module
  (`start_oneshot` is in `frontman/oneshot.py`, because core cannot import FrontMan).
- Keep the thin entry points when code moves: a running server's Restart looks for modules at their old paths.
- A module's page is a tab (`#tab-<module>`, `data-tab`) and a view in `index.html`, an entry in `MODULES` in `shell.js`,
  and a script that listens for the `uc:module` event. Its long-job kinds go in `OWNER` in `work.js`.
- A page never opens a job's event stream itself. `watchJob(id, fn)` in `jobs.js` hands every event in order, from the
  stream or, while it is quiet, from `/api/jobs` summaries (`ev.synthetic`). Smoke fails if any other script contains
  `new EventSource`.
- Every OS-specific call goes through `core/platform.py`. Elsewhere it does the portable thing or raises `NotOnThisOS`
  with a plain sentence, and `supports(feature)` lets a page hide what cannot work here. A program's file name comes
  from `platform.exe_name(name)`, a hidden child process from `platform.NO_WINDOW`, a program's text output through
  `platform.TEXT` (UTF-8, a bad byte replaced, never a decode error; Windows' own console tools such as netsh are
  read in the console's code page, `platform.CONSOLE`), a process that outlives the server through
  `platform.start_detached` (its own session off Windows), and "how do I install it" from
  `platform.install_hint(tool)` (winget, brew or apt). Smoke fails if another module makes such a call, tests
  `os.name`/`sys.platform` itself or names a program with `.exe`.
- ffmpeg and ffprobe are found one way, `core/manifest.ffmpeg(name)`: the installer's copy in `tools/ffmpeg/bin`,
  else the one on PATH, else a `ModelError` that says how to install it on this OS. No module calls `"ffmpeg"` bare.
- Expert-only elements carry `data-deep`; `[data-pc]` marks controls a paired phone does not get.

### Dependency rules

Checked on the import graph by `tests/smoke.py`:

1. `core` imports nothing from the modules, `safehouse` or `app`.
2. `doubleagent` imports `core` only.
3. `frontman` and `speakeasy` import `core` and only `doubleagent.service` from DoubleAgent, never each other.
4. `safehouse` may import any module (it manages their files); only `app` imports `safehouse`.
5. `app` may import everything; nothing imports `app` except the `undercover/server.py` entry point.

One exception by name, not by import: `core/gpu.py` reads `sys.modules` for `undercover.speakeasy.listenback` to drop
listen-back's loaded ear before a training (nothing is imported; a listen-back that was never loaded is left alone).

### Stable things

- The data locations and `[paths]` keys (next section). Always reach a folder through `config.path(key)`.
- The route prefixes the page uses (`/api/covers`, `/api/auto`, `/api/train/*`, `/api/work/*`, `/api/speak/*`,
  `/api/library/*`, `/api/jobs`, `/api/voices`, `/api/status`, and the rest the route files list).
- The entry points: `scripts/UnderCover.bat` and the installer's launcher run `python -m undercover.server`;
  `scripts/cover.bat` runs `-m undercover.cli`; the tray is `pythonw -m undercover.tray`.
- Moving the app folder is allowed: `core/relocate.py` fixes stored absolute paths at the next start, but does nothing
  when the recorded folder still exists and holds an UnderCover checkout (a second checkout is not a move).

## Settings and folders

Settings are two files. `undercover/config.default.toml` ships with the code and is never edited on a PC. `config.toml`
in the app folder holds only what differs: what setup wrote and what the person changed. The app writes settings there
and nowhere else (`config.set_values`). `UNDERCOVER_CONFIG=<file>` points a server at another settings file; every
sandbox and test server uses that.

Files live in three groups, each one folder holding sub-folders, so every default is the app folder itself
(`core/storage.py`, SafeHouse's Storage room, the installer's folder page):

| Group | `[paths]` keys | Holds |
|---|---|---|
| your library | `uploads_dir`, `output_dir`, `voices_dir` (default `<models_dir>/voices`), `themes_dir` (default `<library>/themes`) | songs, covers and speech, voices with their cadence packs, themes |
| working files | `cache_dir` | stems, training projects, previews, caches, the staged yt-dlp pairs |
| model files | `models_dir` | everything UnderCover downloads: RVC base models, HuBERT, RMVPE, the separators, WeSpeaker, Kokoro, Chatterbox, Whisper |

Voices belong to the library, not the model files: they are the person's own work and nothing can download them again.
A move is a job: copy, check every file arrived, switch `[paths]`, rewrite stored paths, then remove the old copy. Code
that deletes or moves files takes an allow-list (`storage.ALLOWED_ROOTS`, `UNDERCOVER_TEST_ROOTS`) and refuses the
app's real folders in test mode. Writes go through `core/fsutil.py`, so a power cut leaves the old file or the new one.

## Data contracts

### Voice

`<voices_dir>/<name>/`: `model.pth`, optional `model.index` (a compact fp16 form; `core/engine/rvc/index.py` reads
faiss indexes without faiss), `meta.json`, and `preview.mp3` + `preview.json` (the "Go undercover as" clip; not part of
the model). Files are found next to `meta.json`; stored absolute paths are a hint. The folder name is the id and never
changes. The voice list lists each folder once and keeps each `meta.json`'s text by its stat (inode, mtime, size; every
writer replaces the file whole), so a change made anywhere shows on the next list; `preview.json`'s record is kept the
same way, and whether a speech pack's engine can read here for 2 s. Downloaded `.pth` files are loaded with `torch.load(weights_only=True)`, and a voice's `config` is held to
RVC's own shapes before its network is built (`core.voices.check_config`, at install for a community `.pth` and a
voice pack alike, and at load): the 18 values, the sizes capped, the upsampling equal to the sample rate's 10 ms hop
(32, 40 or 48 kHz), and the config agreeing with its own weights; anything else is refused with the reason.

`meta.extra` keys in use: `trained`, `project`, `epoch`, `train_minutes`, `likeness` (the voice check's score at export),
`f0_median`, `f0_range` [p5, p50, p95], `from_speech`, `person` (stored at export from the project), `person_range`,
`person_range_speech` (community voices checked against a person), `accent` when known, `demo` (Agent Smoke),
`improved_pending` / `pending_for` (an Improve candidate waiting), `tts` (the cadence pack, below).

`meta.display` is what the pages show (set in SafeHouse, `POST /api/library/voices/<id>/display`, at most 80
characters); missing means the default (`core.voices.default_display`). Every voice API returns `display`, `trained`,
`demo`, `likeness_word`, `ear` {up, down}, `waiting_beside` and `preview` through `core.voices.voice_info(v)`.
Server-written strings use `core.voices.label_of(id)`; ids stay in every data field.

Two hidden folders sit one level under the voices, so no list sees them. `voices/.staging/<name>` holds a community
voice downloaded for a one-shot's check; it joins the voices only when the check passes, and a failed or stopped check
discards it (deletes inside the staging folder only). `voices/.aside/<name>-<stamp>` holds a voice UnderCover moved out
of the way instead of deleting (a replaced voice, a candidate not kept), its `meta.json` renamed `meta.json.aside`;
SafeHouse's Storage room lists them with why and when, and deletes one only when asked twice.

### Voice pack (`.ucvoice`)

A voice as one file (1.1, `core/voicepack.py`), made and opened in SafeHouse (Library, a voice's detail: Export as a
voice pack; the Library's Import a voice pack, or a dropped `.ucvoice`). A zip of exactly these members:

- `manifest.json`: canonical JSON (sorted keys, no insignificant whitespace, UTF-8), written first;
- `weights.safetensors`: the generator's tensors, never a pickle; the `.pth`'s other entries (config, sr, f0, version,
  info) as JSON in its metadata under `rvc`;
- `index.ucindex` (optional): the compact fp16 index (`UCIDX16`), raw numbers.

The manifest: `format` "ucvoice", `format_version` 1, `min_app` "1.1.0", `app`, `created`, `replaces` (null),
`pack_id` (SHA-256 of the canonical manifest without `pack_id` and `signatures`), `publisher` {key, name, feed} and
`signatures` [] (empty until 2.0 signs), `lineage` {parent, root, generation} (null, null, 0 for a first export),
`voice` {name, display, person}, `subject` {kind: self | public_figure | private_person | fictional | synthetic, name,
consent: self | written | none | unknown, basis (1-500 characters, the exporter's own words), contact}, `provenance`
{origin: trained here | downloaded, source, installed, demo_of}, `licence` {id, url, text}, `engine` {family "rvc",
version, sr, f0, f0_range}, `test` {print (the person's WeSpeaker print, 256 numbers, only when the exporter ticks it),
publisher_scores (advisory)}, `preview` {line}, `cadence` {included: false, why}, `files` [{name, bytes, sha256}].
A cadence pack doesn't travel (it holds real clips of the person).
Import: every member must be listed with its size and SHA-256 and match; a member that can carry code (.pth, .pt,
.ckpt, .pkl, .pickle, .bin, .npy, .npz, .joblib) or isn't one of the three refuses the pack, as do a changed manifest
(its pack_id), a newer `format_version`, a subject that's missing or malformed, and a private person's voice without
their agreement (consent none or unknown; a private person also needs a contact). The weights are read with
safetensors and the voice's `model.pth` is written here from them, then checked as a community download's
(`voices.inspect_pth`, weights_only); the import goes through `.staging` (`voicepreview.import_voice`) and takes its
own name or the first free `<name>-2`, never over a voice. The imported voice's meta keeps the pack in `extra.pack`
{pack_id, created, lineage, subject, licence, publisher, origin, source}. The voice print reaches core through
`voicepack.PRINT` (DoubleAgent's `service.person_print`, set by the app): its project's confirmed reference speaker.

### Cadence pack

A voice "has cadence" when `<voice>/tts/ref.wav` exists and `extra.tts` describes it: `engine`, `ref`, `ref_text`,
`clip`, `project`, `cfg_weight`, `exaggeration`, `tempo` (1.0; time-stretching was heard as slurred), `gap_s` /
`para_gap_s` (the person's own gaps), `data_minutes`, `scores` (likeness, wer, cadence_gap, rate, score, sound,
score_voice, the pace and pitch readings, heard), `pitch_nudge` (semitones), `speak_hz` / `speak_hz_from` (the median
pitch of the reference clip, measured with RMVPE when the pack is made, or once on its first reading for an older pack,
which is then marked `speak_hz_later`; null when it can't be measured), `person` (their measured cadence), `before`,
`made`, `v`, `verdicts`, optional `engine_pin`. `tts/cadence.json` keeps every candidate tried. An older pack's numeric
`pitch_nudge` was measured against the old target (`f0_median`), so once it aims at `speak_hz` the nudge is dropped,
unless the user chose that pack by ear (`cadence.reading_nudge`).

A voice's cadence never changes without the person's ear once it has one. A better pack found later waits in
`tts/pending/`; both packs read the same line (`sample.wav` + `sample.json` beside each) and the person keeps one.
Keeping the pending one moves the live pack to `tts/previous/`; keeping the current one moves the pending pack to
`tts/older/<stamp>-turned-down/`. Packs are moved with `core.storage.move_within`, never deleted by this code. Routes:
`GET /api/train/voices/<v>/cadence`, `POST .../cadence/ab`, `GET .../cadence/sample/current|pending`,
`POST .../cadence/verdict {keep, why}`. Packs are engine-agnostic within the Chatterbox family (`engines.FAMILY`), and
`engine_pin` keeps a voice on one engine by ear, never switched within a speech.

### Training project

`<cache_dir>/training/<name>/`: `project.json` (sources, phrases with reason, score, sung, noise, floor; a source's
`kind` "scene" / "talk" and `site`; the reference speaker and its `hiss_limit`; train state), `embeddings.npz`,
`raw/<src>.wav`, `clips/<id>.flac` (one phrase of separated, de-reverbed voice), `transcripts.json` ({"model", "clips":
{id: text}}), `cadence/` (stretches of the person's real talk and `person.json`: pace, pitch and gaps, also per source),
`train/` (`data.pt`, `resume.pt` while unfinished, `e<N>.pth` saves, previews, `history.jsonl`). The clips are
speaker-verified speech or singing of one person and are also the material for cadence. An Improve adds
`<voices_dir>/<name>/test/`, the voice's frozen test (below).

### Speech

`output/speech/`: `<name>.wav` (+ `.mp3`) and `<id>.json` (id: 10 hex characters; title, text, voice, reader,
reader_auto, speed, pitch, created, duration, sr, seconds, job, mode "cadence" or "reader", engine, pace, finished, kept,
kept_at). While a job runs, each sentence is written to `cache/previews/speech_<job>/s0000.wav ...` so the page plays
the first while the rest are made.

### Cover history

`output/history.jsonl`, one JSON object per finished cover (`frontman/history.py`): `id` (permanent, 10 hex
characters; every cover route uses it), `output`, `song`, `voice`, `title` (+ `title_set` after a rename), `stems`,
`converted_vocal`, `converted_backing`, `notes`, `seconds`, `options`, `created`, `kept`, `kept_at`. `history.record`
is the one place a finished cover is added. A duet's `options` carry `duet_voice`, `duet_way`, `duet_octave`,
`duet_backing` and `duet_plan` (`[[start_s, end_s, "A" | "B"], ...]` from 0 to the song's end), so Make again sings it
the same way. The file is parsed once per change (kept by its size and mtime under the history lock, dropped by every
write, so another process's write is seen too); readers get deep copies of the rows, and the per-cover "is its file there"
check still runs on every read. A hash-named song's title (its sidecar JSON) is remembered by the sidecar's mtime.

### Origin (where a thing came from)

Every voice, cover, stem set and speech records where it came from (`core/origin.py`): who made it, on
which PC, from what, with which engine and version, and when. It is kept with the thing it describes: a voice's
`meta.json` `extra.origin`, a cover's history line `origin`, a speech's `<id>.json` `origin`, and a stem set's
`origin.json` beside its files (`cache/stems/<song>/<folder>/`). The record:
`{v: 1, kind, item, by: {who: owner | guest | unknown, mark, name, sub}, pc: {name, key} | null, from, engine: {app, ...},
made, recorded: made | later, parents, files: [{role, bytes, sha256}], id}`. `item` is the thing's own id here (a
cover's or speech's id, a stem set's folder; empty for a voice, whose folder can be renamed). `pc.key` is this PC's
public key from Remote, or null before the first Link. `from` and `engine` are the kind's own: a trained voice names
its project, person and source links (a file the user added is said as "file", never by its path) and its weights'
SHA-256; a downloaded voice its link; a cover its song (and the song's link), voice, the ids of the stem sets it used,
and its file's SHA-256; an edited cover names the cover it came from in `parents`; a speech its voice, Reader and the
text's SHA-256; a stem set its song, the audio it was run on (and that set's id for a karaoke or de-reverb pass), the
model and the model's pinned SHA-256.

The `id` is the SHA-256 of the record's canonical bytes (sorted keys, no whitespace, UTF-8, as a voice pack's
manifest) without `id` and `sig`, so the same facts give the same id on any PC and a signature added later changes
none. Nothing signs, shares or sends a record yet: `sig` is left for sharing between invited friends (2.0), which also
fills `parents` for forks. A record is read back as data (`origin.read`): a wrong shape, more than 16 KB, or an id that
doesn't match the contents reads as no record. Things from before records were kept get one once, at startup in the
background (`_record_origins`): `recorded: "later"`, filled only from the thing's own record (its mark, time, song,
voice), with `pc`, `files` and the app version left null. Covers and speech are filled under their store's lock; voices
and stem sets once no work runs. Only the one key is written, each rewrite is checked to equal the old record plus that
key, a voice's `meta.json` is copied first (`meta.json.before-origin`) and the history file too
(`history.before-origin.jsonl`); a thing with a record, readable or not, is never written over. SafeHouse shows one
line ("Made by you on <PC>, with UnderCover <version>.") and Deep Cover the record's id and engine; only the owner's lists
carry it.

### Recent tray

Each module (covers, speech) has a recent tray: its latest 15 finished tracks, newest first, kept or not. "Send to
SafeHouse" keeps a track for good. When a track finishes successfully and the tray would hold 16, the one that falls out
leaves: kept, nothing happens; unkept, its files and history line are deleted through `core.storage.remove_files` and
logged in `logs/server.log`. At most one track leaves per finish, never a kept one, only after a successful record, and
a failing roll-off removes nothing and never fails the cover or speech. `/api/history` and `/api/speak/recent` return
the tray only; the library lists everything. Each property is proved in `tests/smoke.py`.

A tray per person (sharing): a cover's line and a speech's description carry the mark of the
guest they were made for (`by`, written once with the thing by `core.jobs.mark()`; the owner's have none), and a
person's tray is the things with that mark. `core/tray.py` reads a mark one way (`whose`: no mark is the owner's,
sixteen hex is that person's, anything else is nobody's and is in no tray), so a guest's sixteenth pushes out that
guest's oldest and nobody else's. A guest's leaver goes to the trash, where it keeps its mark, never for good. Before
anything moves, under the list's lock, `tray.refusal` asks that the new thing's mark is the one the work is being done
for and is the owner's or a current person's (`core.remote.current_marks`); a refusal removes nothing and logs ids
only. A removed guest's things keep their mark and are never rolled off again.

Whose a thing is, in the owner's lists (`core.guest.said`): the covers, speech and songs of the Library, both recent
trays and `/api/jobs` carry `who` (`[{id, label, here}]`, one line per guest, none for the owner's own) and `mine`. The
label is the owner's name for that guest (`core.remote.guests()`); a removed guest's is kept with their retired mark
(`names` in `remote.json`), and `here` is false. A label is null for a guest removed before names were kept, and for a
mark that can't be read (its id is `unknown`). The page says it as a fact, "Guest: Robin", and the Library filters by
person. The two keys are added only where the owner's routes answer; a guest's answers are lists of keys without them.

What a guest may reach (`core/guest.py`; nothing asks yet, the gate does in its own part): a cover, a speech or a
job whose mark is theirs to the letter (`may`, `visible`), a song they hold (`holds`), and nothing else, the owner's
and another guest's alike. A guest never names a path: `/files/` resolves the path it would open and asks whether
that real path is in the index of the guest's own files (`app/guest_api.files`, made when asked from
`history.files_for`, `speak.files_for` and `songs.files_for`; a path counts only inside UnderCover's folders and
outside every trash, both by real path, by `core.trash.real_place`, so a folder set under a junction, a link or a
short name counts as where it really is). So a dressed-up name or a link opens a file of theirs or nothing.
One path, one thing, in every list, decided when the path is given: a new cover or speech takes a free name, a
rename moves to a free name, a thing comes back from the trash to its own. Under the store's lock, any other line or
description that still names that path had lost its file, and its claim ends there (`lost`, set by `_claim` in
`frontman/history.py` and `speakeasy/speak.py`). A lost one is not finished (`history.finished`, `speak._finished`):
it is in no list, no tray and no index, and found by its id it isn't there any more (`history._standing`,
`speak._meta`). Two from before that note that name one file: the later has it. A cover's line is marked only when
its own stored path is the one given. A line stored somewhere else, which finds a file in the output folder by name
alone (its folder is away, or the app's folder moved before paths were rewritten), is never marked: while it is read
it gives way to the line stored at that path, and it is listed again when its own file is back.

What a guest is given is built for a guest, from a list of the keys it has, never the owner's answer with keys taken
out (`app/guest_api.py`; nothing asks yet): the status (`STATUS_KEYS`: one word for the models, whether work is paused,
how many jobs are ahead as a number, their own running job), their jobs and a job's live events (`JOB_KEYS`,
`EVENT_KEYS`: no log, engine settings, graphics numbers or result), the covers page's starting values as shipped.
What a guest's job waits for is one of a few words with our own sentence (`WAITS`), never the id or the name of the
job in front. Their lists are their own things, each row a list of its own keys too (`RECENT_KEYS`, `COVER_KEYS`,
`SPEECH_KEYS`, `SONG_ROW_KEYS`): `recent_covers`, `recent_speech`, the Library's covers, speech and songs and its
header of counts. A song goes to a guest through `songs.for_guest` (`SONG_KEYS`): under the name they brought it by,
with no other holder and no other name, and with where it was fetched from only while nobody else holds it. To work
with a song (a job's title, a cover's title and file names) the gate takes `songs.song_to_use`: the description under
the guest's own name. By id a thing is found only among a guest's own (`guest_api.job`, `pipeline.cover_for`,
`speak.speech_for`, `songs.song_for`); the owner's, another guest's and one that never was answer alike. What
`job`, `cover_for` and `song_to_use` return is for acting on and is never sent.

A guest's page shows their work as it is made from the job's own stream, so `guest_api.told` adds to those events what is
theirs: a speech's sentences, where each one's audio is once it is made (the address made here from the sentence's number,
never the engine's; the file is in the guest's index while the job is known, `guest_api.sentences`), and at the end the
cover or the speech as their own list gives it, looked up as theirs by its id. A new field a page reads from a live event
has to be added there too, or a guest's page waits for it for ever; `u_guest_live` runs a real reading through the page.

A guest's way to an UnderCover of their own is the page's alone (`web/guest.js`, no route of its own): a line at the foot
of every page (whose PC they're on, and a link to the site's install section), and one nudge in the card of a finished
cover or speech once the Library's header counts three of theirs. The nudge hides while work of theirs runs or waits,
while a real error is up and while the first notice is unread, and its two answers end it for good in that browser. A
guest's page is Remote's sealed frame, whose saved settings the shell keeps for each PC, so "for good" is for each PC they
visit; and a link out of the frame goes through the shell, which asks before it opens.

The sentence a guest's job carries is decided the same way (`guest_api._said`). Ended: ours for how it ended (`ENDS`),
and the end wins over a wait it ended in; of the engine's own sentences only those in `SAID` go out, word for word,
since a job that ends itself calls its sentence plain even when it names a folder, a drive or the graphics card.
Waiting: ours (`WAITS`). Running: the engine's, unless it names something of the PC's (a path in any shape, one of
its folders by name), then "Working…".

What a guest may cost the owner is one table, `core/guest.BOUNDS`, read only through `bound(name, own)` so a number
moves in one place and can later be a person's own: 5 GB on the disk, 20 songs or 1 GB brought an hour, 10 fetched,
60 searches, a song of 12 minutes, a speech of 5,000 characters. `spend` counts what isn't a job by the hour (all
of an ask or none, under one lock; in memory, so a restart starts the hour again), `check` refuses what is too long
or can't be measured, and `guest_api.disk(mark)` adds up everything of a guest's on the disk: covers with their edit
lists, speech with its sentences, songs held (in full for each holder) with their working files, and what of
theirs is in the trash, which is why moving a thing there frees nothing. `guest_api.check_room` refuses new work at
the bound and deletes nothing. A guest's jobs are counted per person (`jobs._phone_cap`), not per device. A refusal
is `guest.OverBound` with a plain sentence. The gate asks these; nothing does yet.

The gate for a guest (`app/server.RemoteHandler._gate_guest`, sharing). A person who is not the
owner is let in only with sharing on and a mark of their own (`core/remote.comes_in`), asked where the session is
let in (`Session._open`, before the relay is asked to vouch) and again at the gate. A route is a guest's when
`ROUTES`' sixth column gives it to every guest or to a group they have. A guest's request is answered under a
phone's rules, never as the PC's own, and only from the guest's own table (`app/guest_api.ANSWERS`, reached through
the first line after the gate in `do_GET`, `do_POST` and `do_DELETE`): nothing in the owner's routes is reached for
a guest, and a guest's route with no line there answers "not yet". Built so far: the page and its files, status,
their jobs, a job's live progress, Cancel, and the themes that come with UnderCover (never the owner's own; a
guest's read tidies nothing in the owner's themes folder); and what a guest reads: the covers page's data as
shipped, their own recent covers and speech and their own library, a song they hold and its key, a file whose
real path is one of theirs (`_file(may=)`: resolved once, asked, and that path opened), every voice on the PC by a
list of keys (`VOICE_KEYS`: never its source, the owner's thumbs or its training), SpeakEasy's voices, Readers,
plan and estimate by their keys (never where a voice's pitch was measured from: the engine words that with the
person's name). A voice a guest names is found by `guest_api.voice`: by its name as the lists give it, among the
voices people pick from, so one no list shows answers as one that isn't there; a reading's speed and nudge are
held to finite numbers in range first. A refusal of the engine's is said to a guest only when it names nothing of the
PC's. What a guest makes is made by the owner's own routes, asked on the guest's behalf: handed the song the
guest holds (`find`, from `songs.song_to_use`, with a guest's song length), asked for the guest's room on the disk
right before a job is made (`before`), and answering into a stand-in (`_Kept`), so the guest's answer is written in
`guest_api` (`_asked`): a list of keys, the owner's refusal only when it names nothing of the PC's, one fixed
sentence for a fault and a line in the Doctor's log that carries nothing the guest typed. A song a guest brings
(`_bring`) is refused in this order: its name's ending, its size, their songs and bytes this hour, their room, all
before the body is read; then its first bytes must be an audio container's (`core/guest.audio_kind`, which steps
over an mp3's tag and holds what follows to the same rule): the first, cheap no. Then it is read once
(`frontman/songs.remade`): by ffmpeg with the readers it may use named (plain audio containers, none that opens
another file), from the file only, with a time limit, and written again as a FLAC of this PC's making, in mono or
stereo, at most a guest's song long, without its tags and with one tag of the guest's own (`guest_api._own`: a
hash, not their mark). That FLAC is the song and names it; nothing after the door reads the bytes a guest sent. A
song is named by its content, and the tag makes a guest's kept file unlike anyone else's writing of the same sound:
whatever a guest brings or fetches, the song is theirs alone, never the owner's or another guest's, and nothing is
written on one of those. Every voice a cover names (the lead, a backing voice, a second
singer; for a cover made again, its own) is found by `guest_api.voice` first. A guest's cover stops only their own
song preparations. A guest's search and a song they fetch go out from the owner's address (`_search`, `_fetch`): each
is counted by the hour before anything goes out, one of each at a time for a person, and no address a guest gives is
ever fetched. A song is asked for by a YouTube video's id (a search result's, or read out of a YouTube link by
`_video_id`); its name and length are asked of YouTube (`songs.video`), never taken from the request; a video longer
than a guest's song, or with no length, is refused before the download, and the download and its decode are bounded to
the same length (`songs.download(upto=)`); what was fetched is then read once more as a song a guest brings is
(`songs.remade`), and only that is kept; the Doctor's log has a line with who asked and which video. What anyone
else has fetched plays no part in a guest's fetch: which videos are here is never asked for them
(`songs.download(known=False)`), their fetch is remembered for nobody (`youtube_songs.json` is the owner's alone),
and the kept file carries the same tag of theirs as a brought song's, so the song is theirs alone and the answer is
the same whoever else has the video. Only a video they fetched themselves and still hold alone is given again
without a fetch. What goes out to YouTube from the owner's address also has one total for all guests together, by
the hour (`guest.TOGETHER`: searches and fetches), because YouTube's own limit is on that address whoever asked.
A guest's speech (`guest_api._spoken`, `_speak`) is asked of SpeakEasy's own route with a body made by the gate, never
the guest's: the text held to a guest's length before anything is planned, the voice found by `guest_api.voice`, the
numbers held to their ranges, a Reader and a pace only by SpeakEasy's own names. The job is the guest's own, under the
person's cap, with their room asked right before it is made (`before`, as a cover's). The answer goes by its keys and
never says how much is waiting on the PC. Opening SpeakEasy warms nothing for a guest: their first speech starts the
engine, and its estimate says so.
A guest's rename (`guest_api._named_kept`) changes the name a cover or a speech is listed under and nothing else: no
file moves and no file's name is chosen by a guest (`speak.set_title`, a cover's `title`), so no answer can say
whether a file of some name is on the PC. Keep and unkeep set the flag the trays read. Each acts only on a thing
found as the guest's own first (`pipeline.cover_for`, `speak.speech_for`).
On the PC, Remote's card has Guests while sharing is on (`web/rooms.js`): Invite someone asks a name and shows its
one tick (every voice on the PC); the link is shown once with its QR, never taken for the owner's own link; invites
out have Cancel and each guest has Remove. A guest's arrival is said on the PC in any room, with Remove and no
question first (`remote_api.announce` keeps who came in; the PC's own status only). The Off switch says that waiting
work still finishes and that Remove stops a person's work at once. A guest is told once, per browser and PC
(`web/app.js guestSaid`, the PC's name from `guest_api.status`), that they may use every voice there and that the
owner can see and hear everything they make, the text of their speech included.
Every route a guest may have is answered from the guest's own table: Retry asks a failed job of theirs again through
that table, so every check runs again; the covers zip holds their covers only, at most 20 and 300 MB, made in memory,
each file named by its title made safe as a file name. A short preview and two octaves are not a guest's. A check asks
every route in the route table as a guest and fails on any a guest may have that the table doesn't answer.

A guest's cover in one go is not the owner's one-shot, which may find, install or train a voice and decides that while it
runs: `POST /api/auto` is never a guest's. Their `GET /api/auto/plan` (`guest_api._oneshot_plan`) reads the sentence (at
most 200 characters, asked before it is read) and says which voices on the PC it names, matched by what the guest's own
list shows and in the order of their names (`_here`), or which singer has none. Nothing goes out for it, nothing is
remembered, and the owner's library, thumbs and earlier answers play no part. The page (`web/oneshot.js`, `osg...`) then
searches, fetches the song and asks for a cover with `fit` on, each by the route and the bounds a guest has for it. With no
artist named it asks which of three songs is meant.

A guest's share of the connection is the connector's to keep (`core/remotelink.py`; the numbers sit with its others).
Places: a guest has two of the relay's eight and their oldest page ends for a newer one, guests together six, and
the owner is let in while a guest holds a place (the guest's page open longest ends, told only that the PC is full)
(`Link.vouch`). The relay's day: the relay takes from this PC's day for everything a let-in page causes, so one
count per guest (`Link._charge`) holds all of it: a message sent for their page (`_sender`), a message that
arrives from it whatever is in it (`_relay_data`), `LET_IN` for each page let in (held equal to the relay's
`CLIENT_COST` by a check) and one for the note that drops it; by the relay's day (UTC), in memory. A page ended
here is still the guest's to pay for until the relay has the note: its number is remembered (`Link._ended`) and
what arrives for it is counted and never fed. A guest's vouch tells the relay how many messages it may pass on from the page
(`{"t":"auth","s":N,"left":M}`): a slice (`SLICE`), never more than is left of their share or of all guests'
(`Link.left`), for the relay to end the page there itself. As the page uses it the PC tells the relay a new total
(`{"t":"left","s":N,"left":M}`, `Link._more`: M counted from when the page was let in, a slice beyond what has
arrived). The owner's vouch has no such field: no limit. At 1,000 for a
guest or 4,000 for all guests their open pages end then, and nothing more is answered, watched or let in for a
guest until the day turns (`Link.spent`); the sentence says how long that is. The queue: a guest's bytes
waiting for the connection have their own share (1 MiB, all guests 2 MiB), and the owner's body waits only for the
owner's own bytes, so it is never queued behind more than the guests' share (`Link._full`, `room`).

A removed guest's work stops: after every Remote route that writes (a person removed, a device removed with everyone
it invited, the PC unlinked, and any way added later), `remote_api._drop_work` (in `handle`, after Remote's lock is
let go: the order is a list's lock, then Remote's, never the other way) asks every job made for someone who is no
longer a person here to stop (`jobs.drop_strays`), and a job that reaches the worker anyway never starts
(`jobs.for_someone` in `run_job`). The owner's and the PC's own jobs are never asked; a record that can't be read
lets no guest's job run. What the guest finished stays, the owner's to keep or delete.

### Jobs

`core.jobs.Job(kind, title=None)` with SSE events at `/api/jobs/<id>/events`. `GET /api/jobs` lists jobs running or
finished in the last hour as `Job.snapshot()`: `id, kind, state, title, project, created, ended, pausing, stage,
message, events, progress`, and when known `epoch, epochs, eta, total_left, stage_left, index, of, elapsed`, `retry`
(`POST /api/jobs/<id>/retry` replays a failed cover, speech, one-shot or install), a one-shot's `plan`, a finished job's
`final`. A failed job's last event and `final` say `plain`: true when its message is a refusal written for the user (a
`ModelError`, a module's registered user error, or a sentence the job ends itself with; `jobs.fail`), false for an
unexpected error whose `friendly()` message is a guess, so the page decides Try again on it, not on the words. Kinds registered with `register_pausable` pause (a clean stop plus a resume spec); covers and speech never
pause. Every progress event carries `total_left` in seconds (`jobs.STAGES`, `cache/eta.json`). A heartbeat
(`logs/heartbeat*.jsonl`) records each running job's resume spec for the Doctor; `jobs.START_GATES` lets the game pause
ask before a queued GPU job starts.

A job can also describe itself as steps for the job sheet (1.3, `web/jobsheet.js`, opened from the work strip, the
Running room and the one-shot's Voice step). `Job.plan_steps()` lists them before they run, `step()` starts one (the one
before it is done, with its time taken), `step_done(sub)`, `step_say()`, `steps_skip()` and `facts(part, ...)` keep them
current, and `note()` adds a log line. An event carries `plan_steps` (`[{id, part, label, state, est_s, took_s, sub}]`,
state `next|now|done|skipped|failed`) and `engine` (Deep Cover's facts by part) only when they changed, `log` lines
added or updated since the last event (`{i, at, text}`; progress lines that only move on update the last line; 50 kept),
and on every progress event the running step's `sid` and `step_left`, plus its own `n, n_of, unit, step_frac, doing`
where it has them. The snapshot carries the same: the step fields only from the running step's own events, `log` only
while the job runs or for the job that ended last (within 15 minutes), and graphics memory now while it holds the GPU.
Times over 90 minutes are said in half hours ("about 4½ hours").

A restart or quit (`POST /api/restart`, `/api/quit`) never ends work that Pause doesn't set aside (`server._unfinished_work`:
every unfinished job but the pausable voice work, the speech engine's warm-up and a voice's preview line). It answers 409
with what's running; a restart's 409 offers `now_ok` ("Restart now" stops it), except for a Storage move, an add-on, Make
smaller or the yt-dlp update, which can't stop halfway and are waited for. A restart with voice work pauses it first
(resumed by the next process: `worklist.RESTARTING` keeps this one's loop from resuming it), then waits for work started
meanwhile, and is called off (the voice work resumes) if that hasn't finished in 10 minutes. A setting changed from the page
never asks for a restart: `/api/status.stale` follows the code and its shipped defaults, not the user's `config.toml`.
Every GPU job refuses to start with under 3 GB free on any drive holding the working files, covers or voices
(`storage.work_space`, the drive named); the Doctor's free-space check and the Library's free line use the same list.
While a Storage move runs, GPU jobs refuse, and uploads and installs (songs, voices, training recordings, themes) answer
409; a move doesn't start while one is under way (`storage.start_writing`).

### Overnight queue

`core/worklist.py` runs items one after another when the GPU is free, from a start time if set, and only items whose
estimate finishes before "finish by". A paused item is resumed first when the queue next starts; an item that does not
fit lets a shorter one go ahead. DoubleAgent's kinds are `improve`, `new`, `cadence` (follows its voice's item) and
`newcad`. An Improve is estimated on the new voice's estimator (`night._estimate_improve`): the clean minutes it
should add (about a quarter of the new raw minutes) at this PC's measured preparation rate for the kind of person, a
refine's fixed budget or a retrain's budget run past its plan as trainings here do, then the export and the frozen test.
An Improve's retrained voice waits as `<voice>-next` beside the current one (`doubleagent/improved.py`):
`GET /api/train/voices/<v>/improved`, `POST .../improved/ab`, `POST .../improved/keep {keep: "new"|"current"}`,
`POST .../improved/undo`. The voice not kept is set aside, never deleted.

## Why these engines

The numbers below were measured on an RX 7900 XTX (24 GB, ROCm on Windows, no Triton). Speed is "x realtime": seconds of
audio made per second of compute. Likeness is the cosine between WeSpeaker voice prints; the same speaker scores above
about 0.5, different speakers below 0.3. An engine ships only when its code and weights are OSI-licensed; the rest are
add-ons the person installs and accepts.

### Speech: Chatterbox-Turbo, with Chatterbox as the fallback

RVC copies timbre, not delivery: a stock Reader read a slow speaker faster than a fast one. So SpeakEasy reads with a
zero-shot cloning engine, given one 7-11 s clip of the person and its transcript, and puts the RVC voice on top.
Candidates were run on the same ten sentences and scored on likeness, Whisper word error rate, and the person's measured
cadence (speaking and articulation rate, pauses, pitch range, spread, movement and declination).

| Engine | Code / weights | Likeness with RVC | Cadence | Speed | VRAM |
|---|---|---|---|---|---|
| Kokoro + RVC (the Readers) | Apache-2.0 / Apache-2.0 | 0.75-0.82 | reads everyone the same way | 2.5-3.9x | 2 GB |
| Chatterbox, cfg_weight 0.3, + RVC | MIT / MIT | 0.74-0.83 | closest to each person; still 10-15% fast | 0.5-0.6x | 3.6 + 2 GB |
| F5-TTS + RVC | MIT / CC-BY-NC | 0.73-0.80 | right direction; flattens a deep voice | 1.9-2.9x | 0.9 + 2 GB |
| XTTS-v2 + RVC | MPL-2.0 / CPML | 0.74-0.82 | fast for everyone | 0.8x | 2.1 + 2 GB |
| CosyVoice 3 | Apache-2.0 / Apache-2.0 | 0.75 | close averages; 9.1 GB, needed a decode fix | 0.45x | 3.7 GB |

Chatterbox at `cfg_weight` 0.3 came closest to both test speakers' delivery and is MIT for code and weights, so it
became the cadence engine. RVC on top brings every engine to the same likeness and changes cadence by at most 0.03, so
the voice conversion stays the last step whichever engine reads. A short fine-tune of F5-TTS raised likeness but moved
delivery away from the person, so packs are zero-shot, not trained.

Chatterbox blurred some words inside a sentence ("evening" heard as "eving") and varied from take to take.
Chatterbox-Turbo, the same package family with a one-step decoder, was tested through the same path and chosen blind:
cleaner on hard words, about twice as fast, the same cadence and memory (`ENGINES["chatterbox-turbo"]`: rtf 2.5 for the
engine alone, 3.6 GB, 2.8 GB of files). It is the default (`[cadence] engine`). Turbo ignores `cfg_weight` and `exaggeration`, copies the pace
of its reference clip, and reads lower than the person, so `render` moves its median pitch onto where the person talks:
the pack's `speak_hz` (`cadence.speech_target`, held inside the voice's own `f0_range`), or the voice's `f0_median`
when there is none. The training median can be the wrong register for a calm reading: a voice trained on rallies sits
at its shouting pitch (180 Hz against 143 in its reading clip), and the lower one was chosen blind. Songs keep
`f0_median`. Speeding up or slowing a reading, through the reference clip or before RVC, was heard as slurred both
times it was tried; that code is inert. An install with only
Chatterbox's files keeps reading with it until Turbo's arrive. Every Chatterbox output carries Resemble's inaudible
watermark. Non-commercial engines (F5-TTS, XTTS-v2) are add-ons.

XTTS-v2 (1.1) is the `xtts` row of `ENGINES` and the `xtts` add-on: coqui-tts 0.27.5 and its own needs, installed
`--no-deps` from `installer/requirements/addon-xtts.txt` (`pin_hashes.py --addons` writes it from PyPI's hashes), and three
pinned model files (`model.pth`, `config.json`, `vocab.json`, 1.9 GB) in `models/tts/xtts/`. Like Chatterbox it reads from
the clip alone; it is not in the Chatterbox family, so a pack made with it reads with it, and a Chatterbox pack keeps
reading with Chatterbox. The worker (`XTTS` in `cadence/worker.py`) loads the files directly (no Coqui download or
terms prompt: the licence is accepted on the add-on page) with the model's own settings, and puts in three stand-ins for
English reading on torch 2.9 (a Korean romaniser its tokenizer imports, a transformers helper gone in 5.x, coqui's
torchcodec check; audio goes through soundfile). Its licence text is the copy in the model's repo at the pinned revision
(Coqui's own site is gone).

### The Readers: Kokoro

Kokoro (82M, Apache-2.0 code and weights, `kokoro-onnx` on the CPU) is the quick path for a voice without a cadence
pack and the timing reference for listen-back. It runs at 5.8x realtime in fp32 on the CPU (the int8 model is 4.5x
slower there). The automatic Reader is picked by sex, accent and pitch: the voice print's nearest labelled Readers vote
on sex (`core/speaker.sex_vote`, `assets/reader-prints.json`), the accent is American unless the voice is known British,
then the closest measured speaking pitch among Readers graded good enough to pick.

### Voice conversion: RVC v2 with RMVPE

Voices are RVC v2 pitch-guided models (`core/engine/convert.py`, a port of RVC's inference onto the vendored modules in
`core/engine/rvc/`, MIT). HuBERT gives content features, RMVPE the pitch, the optional `.index` pulls features toward
the voice's training set (`index_ratio` 0.75). A backing stem can hold a stack of voices, and RMVPE's strongest line then
changes every few frames: `f0fix.hold_line` keeps one line through every sung run that has a second one (a part that rests
for a moment is a rest, not a hop to another part), holds its place through quiet, and leaves runs of one voice as they are
(`Settings.one_line`, on every backing take, never on a lead). Inside one sung note, where two parts cross and the track would move from one to the other mid-word, `f0fix.hold_parts` keeps the part it was on until the note ends or that part stops singing; a step of the tune with no second part under it is left as sung. A cover's stems are decoded once: `load_16k` keeps the last four vocals as 16 kHz arrays, keyed by resolved path, size and mtime (a rewritten stem is read again), and hands each caller its own copy. Songs are converted in 60 s chunks cut near quiet points:
60 s halves VRAM against 120 s (3.8 vs 7.6 GB) at the same warm speed. Training (`doubleagent/trainer.py`) follows upstream RVC's recipe,
fine-tuning the official v2 base models in bf16, with a few held-out phrases for a validation loss and previews. The
budget scales with the data: 450 steps per kept minute, at least 8000, continued while the held-out loss falls, up to
twice the plan. A fixed budget had given a 130-minute retrain 8 passes over its data and made the voice worse.

### Voice prints: WeSpeaker

Speaker identity is a WeSpeaker ResNet34-LM embedding (VoxCeleb, 256-d, ONNX on the CPU, CC-BY-4.0). It keeps only
the target's phrases in a project (`match_threshold` 0.45), finds the reference speaker among the voices in the clips,
scores a voice's likeness, and gives the Readers' sex vote. Its limits are known: it says who, not how natural; it
saturates inside a person (every candidate of one person scores 0.75-0.85); and it barely hears a small pitch shift or a
muffled band.

### Separation: Mel-Band Roformer

`audio-separator` runs three Roformer models (`[separation]`). The vocal split is Mel-Band Roformer Kim FT (unwa): in a
side-by-side it left about 10 dB less instrument bleed in the vocal than BS-Roformer 1296 and ran about 2.5x faster. A
de-reverb pass (anvuew) runs by default, because reverb tails smear HuBERT features and pitch; the remix puts matched
space back. A karaoke model (aufr33 / viperx) splits lead from backing when asked. Quality presets set the overlap:
fast 12.3x realtime, high 6.6x (the default), max 3.4x. Before conversion, `frontman/leadgate.py` sends a pitched
instrument the split called "vocal" back into the instrumental. Lines the karaoke split left in the backing while the
lead is silent are handled by `chorus`: `convert` moves them into the conversion, `top` moves only their top voice, and
`keep` (the default) leaves them in the backing. With `keep`, what's left of the lead under those lines is silent (with
fades), so no voice sings the split's leftovers, and the note says who sings the lines: the original singers, or the
backing's voice when the backing is converted. Under `top`, a stretch where the backing's re-split finds no top voice
(`leadgate.top_missing`: its top 30 dB or more under the backing, as in Toxic's stacked choruses) is kept the same way.

### Listen-back: Whisper

Transcripts and the listen-back guard use openai-whisper large-v3-turbo on the GPU (MIT): 13-17x realtime, 4.6 GB,
0.4% word error on known text, with a short punctuated starting prompt so the text keeps its punctuation. faster-whisper
was ruled out: no ROCm build on Windows, and its OpenMP runtime cannot share a process with torch. After the engine
reads a sentence, listen-back (`speakeasy/listenback.py`) hears it back: a word missing, read with low confidence or
added inside the line gets the sentence read again with a new seed, and the least bad take is kept (`cost`, word by
word: ten extra words weigh ten, not one). Words past the text's last word are a stray ending (1.1: an engine repeated
its last phrase on every seed, so no re-read could mend it): `trim_ending` cuts the take TRAIL_S after that word,
never into the next word heard, with a short fade, and no re-read is spent on it.

A hang is caught the same way (`listenback.hangs`, heard in the take's audio): two words with no pause marked between
them, whose vowels are 0.2 s or more apart with one silence of 0.1 s or more in between. That's a held closure and a
restart. A consonant cluster spans as long, with short closures between noise. Each reading's first seed is
`speak.SEED` plus its sentence's index, kept with the speech, so the same text reads the same. A thumbs-down for its
pace or its pauses reads it again with a fresh seed (`reseed` on `/api/speak`).

Its word stretch and comma lengthening are off by
default: blind, the re-reads fixed the word and the other two did not. Whisper is language-model biased (it hears
"evening" in "eving"), so it catches gross slips; the ear is the judge.

### Directions in the text (tier 1)

SpeakEasy's text takes directions in square brackets (`speakeasy/tags.py`). A direction applies to the sentence it
sits in, and none is ever read out:
- `[pause]`, or `[pause 2s]` up to 5 s: silence at that spot. The sentence is read as two pieces, the first ending in
  that `hold`. A bare number is seconds (`[pause 2]`), `ms` is read (`[pause 500ms]`), a stop after the unit is fine;
  a length it can't read (`[pause 2 minutes]`, `[pause 500]`) is named as unknown. A pause before the text's first
  words is silence before them (`lead` on the first piece). A long sentence is never cut inside a bracket.
- `[louder]` / `[softer]`: ±4 dB, by the level the sentence is set to.
- `[higher]` / `[lower]`: ±2 semitones on the reading's pitch, held in the voice's `f0_range`
  (`cadence.held_pitch`).

One step each; they don't stack. These are done around the engine, in both reading paths.

Chatterbox-Turbo has tags of its own: sounds ([laugh], [chuckle], [sigh], [cough], [gasp], [groan], [sniff],
[shush], [clear throat]) and styles ([whispering], [happy], [angry]). The parser knows them, with friendly short forms
(`[whisper]` → `[whispering]`). None goes to the engine yet: in the blind pairs, [laugh] was heard but didn't sound
real, and the styles couldn't be told from none. They're taken out and named under the result as not used yet. Once
the ear passes one, it goes in `tags.ENGINE_ON`; for a cadence voice it's then passed through in Turbo's text (read
from its tokenizer's `added_tokens.json`).

An unknown tag is read as nothing and named once under the result. An editor's bracket stays text: [sic], a
capitalised [Name], a number. Text in another script is left out (the readers read English only), and the result
says so (`not_english` on the speech's record). Pieces keep their directions: `join_short` never joins across a written pause or a
change of direction. Listen-back hears only the words: a sound tag's noise is no extra word, and no stray ending to
cut.

Pace and energy aren't directions: a stretched reading was heard as slurred, twice.

### How a cadence pack is picked

"Train cadence" takes minutes, not hours: transcribe the project's clips, rebuild stretches of the person's talk and
measure how they speak, try `CANDIDATES` = 5 reference clips (different sources first), read the same test sentences
with each through the engine and the voice, and score each pack. The score is likeness minus weighted terms:

- the cadence gap (`W_GAP` 0.25) and word error (`W_WER` 1.0) of the readings against the person's measured cadence;
- the clip's sound (`W_SOUND` 1.0; `doubleagent/clipsound.py`), because a cloning engine copies the clip's room, mic and
  band along with the person, and likeness cannot hear that. Five plain measures from the frames where the person
  talks: energy above 4 kHz relative to 0.3-4 kHz (muffled below -22 dB), the spectrum's 50 dB edge (bandlimited below 9
  kHz), the per-band quiet floor (hiss above -30 dB), the decay after loud frames (a reverberant room above -240 dB/s)
  and the share of clipped samples (above 2e-4), each charged past its threshold, capped at 0.15 each and 0.30 in all.
  It ranked 96 of 96 degraded copies below their originals and agreed with the ear on the first blind pair it changed;
- pitch, corrected rather than penalised. A pack's pitch is steady across readings (spread 0.2-0.8 st) while the engine
  drifts by semitones through RVC's octave-only correction, so each candidate gets a `pitch_nudge` (0.1 st steps,
  nothing within 0.5 st) that puts its readings on the person's median, and packs are compared as heard (`pitch_pen`).
  Pitch inside the range of the person's own sources is theirs; only pitch past that range is corrected;
- pace is measured and kept but not scored: it moves about 10% between readings, and as a penalty it would have
  overturned a blind verdict.

A new pack replaces nothing by itself. For a voice that already speaks, it is offered only when it beats the live pack
by more than `KEEP_MARGIN` = 0.02 (the best of five noisy scores is biased upward; a 0.013 margin was a tie by ear), and
then waits in `tts/pending/` for the ear.

### Duets by sections

A cover can be shared by two voices taking turns (`frontman/duets.py`). The lead is converted once in each voice,
inside `Converter.shared_f0`, so the pitch track and the HuBERT features are read once. Both voices sing in one key for the song, each at its
own best octave: `duets.joint_fit` picks the key with the lowest `fit.pick_fit` cost, each voice's cost read on the
melody its sections hold and weighed by its share of the sung melody (so the fit runs after the plan). When one of
them sits `FAR_ST` (3) semitones or more from where they'd sing alone, the fit's note says so. The two takes are then
stitched by the plan.

- **Lines** are the lead's own: stretches of singing between silences of 100 ms or more, 35 dB under its loud level
  (`duets.phrases`). A line under 1.5 s joins the next across a gap under 0.6 s.
- **Cuts** fall in the middle of those silences, or at the lead's drop between two lines sung without one (below), with a
  40 ms equal-power crossfade there, so no voice changes inside a word. A gap in Whisper's word times is never a cut:
  they stop early on a held note.
- **A chorus** is a line most of whose words are inside a run of 6 that comes back 15 or more words later in Whisper's
  words on the whole vocal (lead and backing mixed, through the speech worker). A run of 2 or more such lines is a
  chorus block.
- **A pre-chorus** that repeats reads as chorus at first. `duets.mark_pre_chorus` gives it back to the verse: the lines
  opening a chorus block whose words come back in fewer chorus blocks than the chorus's own lines. A pre-chorus sung
  before every chorus can't be told from the chorus by repeats, and stays in it.
- **Between sentences** (`duets.sentence_edges`): a chorus's edge in a silence under `SENTENCE_GAP_S` (0.5 s) has to prove
  itself by the words. The chorus starts where the words that come back as far as its own lines start, and ends earlier
  when its last words don't come back, each at the first line start from there: Whisper's sentence end
  (`.?!:;`, not a comma) before the word, or its capital on it, unless that's a name (`duets._names`: capitals in a row
  that come back). When that line start has no silence, the row splits at the lead's own drop (`DIP_DB`, 15 dB or more
  down) within `DIP_BEFORE_S`/`DIP_AFTER_S` of Whisper's start of the word. A short drop that goes nearly silent
  (under `MIN_BREAK_S`, `STOP_DB` down) is a word's own consonant, and is passed over. With no such place, the edge stays
  where it was.
- **Ways** (`duets.WAYS`): `turns` puts one singer on the verses and the other on the choruses, so the voice changes at
  every verse-to-chorus boundary; `lines` alternates lines. One singer at a time: two converts of the same line sounded fake. `DUET_DEFAULT` is the
  one place the default is set.
- **Who takes what** (`duets.turns_by_register`, `by_register`): with both voices' ranges measured, each verse and
  chorus is priced for each singer (`fit.pick_fit` on its melody, at the two voices' key on the whole song and each
  one's octave; with the fit off, at the cover's own key and octaves), and the way round that suits the song better
  wins, each section's price gap capped at `REGISTER_MARGIN` (0.04). Without them, the first voice takes the verses. A
  section leaves its side only when the other's price is `REGISTER_MARGIN` or more below. Each singer keeps `MIN_SHARE`
  (15%) of the sung melody or more: first the exceptions go, and past that the two trade (verse and chorus, then the
  other way round). The plan line says who takes what ("B takes the verses and A the choruses, by range"). A plan from
  Make again is kept as it is.
- **The backing** (`duet_backing`, `duets.BACKINGS`): by the singer on the lead (`singers`, `BACKING_DEFAULT`), by the
  one who isn't (`other`, `duets.other_singer`: the same changes, each part in the other voice, so the backing changes
  hands with Turns), or the original. Each singer takes the backing at their own octave for the
  song, in either case, so `other` costs no third conversion. A backing voice isn't used in a duet. The one-shot keeps
  the original when the backing is stacked harmony (`oneshot.chordal_backing`); nothing is converted when there's
  hardly any backing (`pipeline._duet_backing`, under `BACKING_QUIET_LUFS`). When the song's lead and backing are
  already split in the cache, `/api/estimate` says so before Convert (`backing_quiet`, from `pipeline.backing_quiet`:
  the same line on the raw split, which the lead gate only makes quieter), and the duet controls say it. A song
  never split says nothing: nothing is separated just to know. The
  backing has its own plan (`duets.backing_plan`): its phrases are its singing between its own silences, each is sung
  whole by whoever sings most of the lead under it, and its voice changes only inside its own silence, at the point
  nearest the lead's change. Where a converted backing (a duet's or a backing voice's) is a chord one singer can't
  follow, 3 s or more with a second line (`f0fix._second_line` over `RIVAL`) on most of its singing, the cover's notes
  name the times, at most three and then "and N more" (`duets.chord_spans`, `chord_note`, `pipeline._chord_note`, one
  salience read of the stem); the audio isn't changed.
- **Too few words** (under 20 heard): there's no chorus to find, and the voices take every two lines in turn.
- **On the page** (`renderDuet`, `renderDuetPlan` in `app.js`): the second singer is picked from the same voice rows, and
  the Convert bar says the backing in words. The strip is the plan of the newest cover of this song by these two, from the
  history, and the sentence under it is that cover's note. Before the first cover the page shows a general sentence and
  no strip, because only the engine can find a plan. A way that isn't ready is hidden (`lines`; I'll choose isn't on the
  page until its editor is built). With one way shown, the box says it as a sentence ("They take turns.") instead of a
  lone button.
- **In the one-shot** (`oneshot.split_duet`): after "as", "A and B" (or "A & B") is always two singers, never one voice
  trained from clips of two people. The one exception is a whole name that is already one voice here (by its name or
  display name). A list with commas stays one act. "<song> by A and B" with no "as" (the name may be the song's artist)
  and "A with B" split only when one is a voice here, or when neither is but both are full names. The plan, the voice
  step and the done line name both, and the done line's key is the cover's own (the fit for two). A second singer who
  isn't a voice here is found the way the first is (`oneshot._second_singer`, its own plan: a shared voice downloaded
  and checked, or trained when nothing's found or Train is on), and the plan gives it its own path and times. With
  nothing usable for it, the first sings alone, said, with the second's training as the next step.

A song sung as a duet already (`separate.lead_missing`: the split finds no lead line) is sung by one voice, and the
notes say why; a duet's two singers take turns on its whole vocal instead, backing and all. The cover's
options take `duet_voice` (an installed voice that isn't the lead), `duet_way`, `duet_backing`, `duet_octave` (-2 to 2) and a plan in
`duets.check_plan`'s shape, all checked in `frontman/api._duet_options`. The one-shot reads "<song> as A and B" (also
"with", "&", "a duet of ...") as two singers, as above (`oneshot.split_duet`).

### Edit list

One list per cover, `cache/converted/edits/<cover id>/edit.json`, its snippets beside it (`frontman/edits.py`). A duet's is written
when the cover is recorded, keeping the words it heard. Any other cover's is made the first time it's opened (`POST
/api/history/<id>/edits/open`, about 18 s to hear the words). The history line only carries `edits: n`, how many the list holds,
redo included, and a kept edit's `edited_from: <id>`, which `/api/history` passes on (an id or null) for the row's
"from <cover>".

- **An edit** asks for a `singer` or an `octave` on the `lead` or the `backing`, over a stretch given by times, by words or by a
  section. The page and an AI send the same request (`by`, and `note`, plain text, at most 200 characters). `key` is reserved and
  refused. Later edits paint over earlier ones.
- **`check_edit` is the one gate**, and it answers before any GPU: every field, the stretch resolved, its edges snapped, and the plan it
  leaves through `check_plan`. A word index counts only against `words_hash`. An edge goes to the nearest silence (the backing's
  own, for the backing; the quiet before the first line and after the last count), or for the lead to a dip when there's no silence
  within 2 s, and an end never lands at or before its start. The edit says which word it took in or left out. With no place
  to land it's refused, naming the word. The list reads the stems through the cover's lead gate, chorus stretches included under
  every chorus mode, so an edit sings what the cover sang.
- **An octave edit is priced before it's sung** (`edits.price`): `fit.pick_fit` at the cover's key on the stretch's notes, at the
  edit's octave against the singer's own. When the cost rises by `POOR_COST` (0.25) or more, the answer says it's a poor fit and
  why (the share of notes out of the voice's range, or how far from where it's comfortable). It's said, never refused. The pitch
  tracks are read once and kept with the list (`pitch.npz`: the lead's, and the backing's one line held; read back as data, no
  pickles). They're read when a duet's cover is recorded, when the list is first opened, or with the next edit of an older list, and
  Keep carries them. `POST .../edits` answers `{job, edit, fit}`; `POST .../edits/price` runs the gate and the price and sings
  nothing, for the page to say it before the edit is offered: `{edit, fit, landed, if?}`, `landed` where the stretch lands (or
  ""), and `if` the backing that would follow this choice, as a condition.
- **`compile_list`** is pure: plans and edits as far as the cursor -> parts `[start, end, who, octave, src, base]`. `plan_of` makes
  the lead a plan, so `duet_plan` stays true. A stretch given back to what the base has there needs no snippet.
  Under "The other singer" (`duet_backing: "other"`) the backing is whoever isn't on the lead, so a lead edit that changes
  who sings takes the stretch's backing with it (`follow`: the backing's own stretch, its edges at the backing's silences when
  there are some within 2 s, so no phrase changes voice halfway; a second snippet `<id>-backing.flac`), except where a backing
  edit of the user's already stands. The made edit's sentence says "The backing went to <singer> with it" (", except where you
  changed it."); before the choice, the price says it as "If <singer> takes it, the backing goes to <other> with it.", shown
  under that choice.
- **Rendering** converts the stretch with 0.5 s of context either side, through the cover's own settings, lays it over the base takes
  with a voice change's crossfade, and mixes the **whole song** (`remix`): a stretch mixed alone comes out of balance. The cover isn't
  touched. **Undo and redo** move the cursor and mix again, with no conversion. A new edit cuts off what lay past the cursor.
- **Keep** writes a new cover beside the old one, with its list and its own copy of the base takes, and doesn't roll the old one off
  the tray. It's named "<title> (edited)", numbered as its file is (`edits.keep_name`; the page's sheet asks for it as `keep_as`), and
  that one name shows in the sheet, the kept line and Recent covers. A version is kept once. A cover with an unkept list rolls off like any other, its list with it. Make again takes a
  kept cover's singers from `duet_plan` and doesn't carry its octave edits yet.
- **Stored data:** `load()` checks every field of `edit.json` and answers "no list" for anything off, a file over 4 MB included. File
  names come from an edit's id and nothing else. The list goes with its cover through `storage.remove_files`, and Storage's "Temporary
  conversion files" leaves the base takes of a cover with edits, and offers nothing with no history to read. Clean up offers a folder
  with no line in the history, unticked, and nothing in that case either: the library may be on a drive that's away.
- **Routes** are in `frontman/api.py`, one job at a time per cover in the GPU queue, PC only (`app/phone_api`).
- **The page** (`web/shape.js`, "Shape it" on a Recent covers row; a paired phone's row says to use the PC): the words in lines, a
  stretch picked from one word to another, and a bar that sends each choice through `.../edits/price` first, so what it says is the
  gate's own sentence and the fit's. Keep always asks first. A redraw keeps the keyboard on the control it was on, and what the page
  says goes through one live region beside it (`#shape-say`), so a screen reader hears each sentence once. Heard words, sentences, notes and titles are shown as text, never as
  HTML (a lint in `tests/smoke.py` checks it). In basic view a changed stretch is underlined in one colour; Deep Cover adds, each word in
  its singer's colour and who made each edit, and for a duet **the bands**: the lead's plan as bands over its take's waveform
  (`edits.peaks_of`, 600 bins kept in `peaks.json` beside the list, drawn again for a new list), the backing's row only where it
  doesn't follow the lead. A band picks its words (the list scrolls to them, and the bar stays on screen while a stretch is
  picked), so the bar is its menu; an edge between two singers drags, or walks with the arrow
  keys, to the places `snap()` would land on (ticks on the rail, under the sections' names), and is sent as an edit by times: the stretch between where it was
  and where it lands goes to the singer it grew into. Every change is an ordinary edit (undo, Keep, the gate) and sings its stretch
  again.

### The one-shot's checks and gates

A community voice found for a one-shot is checked before it is used (`doubleagent/voicecheck.py`): phrases spoken by
other people in clips of the target (interviewers, hosts; the bundled Readers when the clips have none) are converted
with the model, shifted by whole octaves toward the target's pitch, and their voice prints are compared with the
target's real voice. The other speakers' own similarity is the baseline. Verdicts: good from 0.45, weak from 0.30, bad
below, with a bootstrap lower bound because few phrases leave a wide interval. A one-shot uses a good voice first, then
a weak one, then a rough one (`voicecheck.usable`: bad but from 0.15 and 0.10 over the baseline; on singing from 0.10
and holding the melody), each said plainly; wrong-person checks sit near 0 and are never used. A voice that fails never joins the
voices. What a check works out from the test alone (each phrase's pitch, voice print and HuBERT features, the person's
pitch range from their clips) is kept by the phrases' samples and the clips' files, so a training's saves and a
one-shot's candidates pay for it once. The subject of a request is read from what a search finds (`doubleagent/subject.py`): a real person gets
interviews and speeches (recent first; never talk about them), a singer their songs with the vocals separated, a
fictional character its scenes and voice lines, never cast interviews or podcasts about it. An ambiguous bare title
asks which song before anything starts (`frontman/ambiguity.py`); with no answer it runs with the first and says so.

### Improve: offered only when it measures better on the person's own lines

Several retrains of well-fed voices in a row were rejected by ear, and the likeness score disagreed with the ear in
both directions (one candidate measured better and lost; one measured the same and won). So `doubleagent/frozen.py`
builds each voice one frozen test when it is first improved (`<voice>/test/`): a donor pool of other people's clean
clips of the same sex, and 12 of the person's own transcribed lines read once through their cadence pack, the raw takes
frozen so every candidate converts the same reading. Scores are a vector per input (likeness, harmonicity, spectral
contrast, noise, spectral distance, content survival), compared as paired differences with a bootstrap interval. A
candidate is offered only when, on the person's own lines, likeness is not worse by more than the seed band (0.015),
harmonicity is up by at least 0.05 and spectral contrast by at least 0.35, each outside its interval, with donor
likeness as a guard. That bar reproduced every blind verdict on record; a false offer costs more than a missed
improvement, so these numbers are tightened, never loosened. Otherwise Improve reports "tried, no improvement: yours is
kept" and the candidate parks in Set aside.

A singer has no speech of their own to read back, so their frozen test (1.1) holds up to 12 of their own sung
phrases instead (3-9 s, three per song at most), cut from their songs and separated from the music. From the moment
the test is made they're held out of every training (`Phrase.frozen`): a candidate judged on them never learned
them (the approved voice was trained before, so it has: a lean against offering, the safe side). Each voice converts
them at their own key and is scored on the same measures plus two of singing's own against the source melody: the
median cents it strays from it (`pitch_err`) and the share of voiced frames that stay voiced (`voicing`). The bar on
them is the speech bar's terms with a pitch guard (no more than 10 cents further off the melody). It is provisional,
and a verdict judged on singing says so: no blind verdict on a singer's Improve exists yet to fit it to. The
Improve A/B plays two of the frozen sung phrases, each in its own key.

Before anything trains, a source gate (`frozen.GATE`) admits a source only if its kept phrases sit near the approved
voice (mean cosine to the reference at least 0.62, median phrase score at least 0.50), in its register (median pitch
within 5 semitones of the voice's own) and the pipeline kept more than a tenth of it; left-out sources are reported
with why. A well-fed voice (8 minutes or more, likeness 0.6 or more, new data under 1.5x the old) is refined from its
own weights (lr 2e-5, about 2000 steps for 10-20 minutes of new data); a thin voice or a big data jump is retrained from
scratch with the scaled budget, because refine learns little from a fivefold jump. The refine plan (`init_from`, `lr`,
`steps`) stays in the project's training state; every training that starts over drops it with the last run's progress
(`trainer.FRESH_KEYS`, one list for the form, Do it all, a queued project and the Improve). Whatever is offered, the person
listens to two of the test's own lines through both voices, blind, and keeps one.

## UI

### Shell

One page, one sticky top bar: the UnderCover wordmark (four bars in the module colours), the four modules as tabs with
an icon each, the training chip and the Deep Cover glasses. On a phone (under 680 px) the modules become a bottom tab
bar. Shared tokens come from `app.css`; each module sets `--accent` only, through `body[data-module]`: FrontMan amber,
DoubleAgent violet, SpeakEasy blue, SafeHouse grey. The look (`look.css`, "Case File") tells surfaces apart by tone
rather than borders. Fonts are bundled in `web/fonts` (OFL); no remote fonts or scripts. The pages carry a
Content-Security-Policy: own origin only, inline scripts by hash. Page files go out with `Cache-Control: no-cache` and an
ETag (a hash of the file, made once per change of its stat), so an unchanged file is a 304 with no body; over the
network (a phone) text files go gzipped when the browser takes it.

A running strip sits under the top bar on every module: a 2 px line of light in the owning module's colour, the job in
plain words (what it does and why), a realistic time left ("about 3 min left"), Pause / Resume / Queue, and "+N more"
into the queue drawer. Every waiting state says what it waits for (the GPU, a queue, a pause, a game); nothing looks
hung. A tab left open across an update compares `/api/status`'s `build` with the one it loaded and offers a reload
(`#uc-updated`); `whatsnew.js` shows the newest note from `whatsnew.json` once. Wherever the page says how to start
UnderCover again (Quit, a lost connection, a failed restart), it reads `/api/status`'s `launcher` (`about.launcher()`):
an installed copy says the Start menu; a source checkout's `scripts\UnderCover.bat` is said in Deep Cover only.

The First assignment (1.1) is a spotlight tour on a fresh install's first visit to FrontMan (`firstrun.js`): the page dims, the
control in question is cut out and lit, one card sits beside it in the dark (never over it). Four steps: the one-shot line
(with a one-press "Hold On as Agent Smoke", the sample song in the demo voice, its time the one-shot plan's own for this
PC, asked only while the sample song is in the library); listen and Send to SafeHouse; the SafeHouse tab,
then the kept cover in the Library; DoubleAgent's "Who should it sound like?". Doing the thing moves it on; Next only where
there's nothing to do. While the first cover is made the page stays dark: the app's own progress (the running strip, the
one-shot's steps) is lit but can't be pressed, and a panel says what the job is doing in its own words with a tip every ten
seconds; a failed cover offers Try again (the job's retry). When the job's time left is over three minutes (`TOUR_LONG`), the
panel offers "Leave it running and look around": the veil lifts and the job goes on. When it ends, a small "Your first cover
is ready" card in the corner (or "didn't finish") brings the tour back at step 2 on one press, not a jump. Skip asks once and ends it for good; Settings has Replay. The
page reads `/api/status`'s `tour` {step, skipped, done} (an existing install has it done) and posts `POST /api/firstrun`
{step | skip | done | replay} (`app/firstrun.py`, in `tutorial.json` beside the config). `first_run` on the status is the
models download's flag, not the tour's.

Low profile (1.0.2) sits in the top bar beside the glasses: one click keeps UnderCover to half the graphics card and
working in bursts, so a game gets the card most of the time; on, the mark lights with a small ½, and the strip reads
"Working at a low profile". The numbers are Deep Cover's, behind a "▾" on the control (no Settings row): the memory
limit in whole GB (the card's size as the top), the share of the time it works, and "on by itself for games". The
page reads `/api/status`'s `low_profile` {on, limit_gb, burst (a 0–1 share), auto} and `vram_gb` for the top of the
slider, and changes it with `POST /api/lowprofile` {on?, limit_gb?, burst?, auto?}; without `low_profile` in the
status the control stays hidden. The game pause's question offers "Low profile" first (`/api/gamepause` answer `low`)
when the control is there. The tray menu carries the same switch (`core/trayicon.py`).

### The modules

FrontMan: the one-shot line as the page ("Pink Pony Club as Plankton"), a plan card in three plain lines before anything
starts, "Set it up yourself" (song and voice side by side, each with its search first), the result, the recent tray
(the newest 5, Show more for all 15). A weak existing voice may
make the cover, labelled honestly, with training offered now or tonight.

DoubleAgent: voice cards (likeness as a word: great / good / fair / poor; speak or sing; the preview button; Listen and
choose for a waiting cadence or Improve; on a downloaded voice, Train my own with Now or Tonight on the card, Speaking or
singing taken from the voice's name when it says and asked when it doesn't), filter chips above the cards (likeness, can
speak, trained here or downloaded; they combine, All clears them, the browser remembers them), the overnight queue with its morning report in words ("better", "about the
same", "not better: yours is kept"), the four-step new-voice wizard.

SpeakEasy: a text box with a time estimate, a voice picker grouped "Trained in DoubleAgent" / "Downloaded" with each
voice's cadence status, Pace (Slower, Natural or Faster, made at generation, never time-stretched), "Now speaking"
sentence by sentence while the rest are made, WAV / MP3 when finished, Recent (the newest 5, Show more for all 15).

SafeHouse: a strip of rooms (`#safehouse/<room>`; on a phone all six show, three by two, the icon over the name): Library
(Kept / Recent views, counting the kind that's chosen), Running (now, tonight with its start time once a job waits, recent,
last night), Storage (usage in three groups, Clean up, where your files live and moving them, Make smaller, Set aside, the
Vault), Add-ons, System (the Doctor, GPU and models, the YouTube downloader, What's new, Restart, Quit, the diagnostics
file), Settings (Look, Deep Cover, themes, Your phone, the game pause). The Library's summary
(`/api/library/summary`) is kept for up to 15 s while the paths setting, the history file and the counted folders'
mtimes stay the same, and dropped by every SafeHouse route that writes, before it runs and again just before it
answers (a summary begun before a drop is never kept); its sizes come from one walk of the storage groups
(`storage.where(folders)`). `/api/status`'s stale-code stamp is re-walked at most every 5 s.

### Deep Cover

The default view shows only what a person would intuitively do: pick, press, listen, keep, train a voice, make speech.
Everything else is Deep Cover: advanced settings, scores and estimate breakdowns, engine names and times, storage
numbers, logs, ids, folder links. Elements carry `data-deep`; `body:not(.deep) [data-deep]` hides them; the switch is in
the top bar and remembered. Nothing is removed, only hidden. New screens are designed basic-first, and the engine's
judgement is fixed before a setting is added.

**Find a setting** (`web/findset.js`): one box at the top of SafeHouse's Settings, System and Add-ons searches all three and the
top bar's Low profile and Deep Cover. Each row carries its own find-words in `data-find`, next to it in the markup, so a renamed
row is still found by its old name; a typed word must start a word of the row's name, small text or find-words. Matches in the
open room stay in place and the rest fold away; matches elsewhere are listed with Go there. A Deep Cover row is never shown in
basic view, only counted for a line that offers Deep Cover. Typed text is only ever put into the page as text.

### Themes

A theme is a grading of the look plus a type change, tokens only (`core/themes.py`, `TOKENS`; the contract is
[THEMES.md](THEMES.md)), so a shared theme cannot break a page or hide anything, and nothing in a theme executes. Five
ship in `web/themes` (casefile, carbon, dossier, gaslight, midnight); the person's own live in `themes_dir`. One check
runs at import, at save and every time a library theme is served; import and export is one `.uctheme` zip of at most
4 MB. Theming is Deep Cover.

### Your phone

Off until the person sets it up. Since 1.2.1 there is one way in for every phone, at home and away: an HTTPS link,
`https://<name>.ts.net`, from a hidden userspace Tailscale (`core/tailnet.py`: pinned MSI, hashes checked, no driver,
no service; its CLI pipe is named after its state folder and a random key kept there, `platform.tailscale_socket`, so
two copies on one PC never share a daemon; one this folder left running is ended at the next start) whose Funnel points only at a dedicated listener on 127.0.0.1 (7870-7879). Never plain port forwarding, and
never the PC's own listener. Windows-only for now (`platform.supports("away")`). A release can ship without the link's setup (`tailnet.OFFERED`; off in 1.2, on from 1.2.1 after a live test, the user's
call): no Set up, no tray item, the link never starts and Forget never starts the daemon; a PC that had it on keeps its home-Wi-Fi phones and is told once
(web/whatsnew.js). The public link needs a Tailscale account of its own (`tailnet.peers`, `shared`): while any other device is on
it, even one that's off, the node is held off the tailnet (`down`, shields up, nothing published) until Check again finds it alone;
Funnel's own ingress peers aren't devices (an ingress tag and the ingress look together, as seen live), and the account is looked
at with shields up. The link counts as ready only when Funnel proxies to the away listener. Set up, on the PC, is the switch: it
fetches the piece, then waits for Tailscale's sign-in and its one approval (`/api/phone`'s `phase`, with the two links,
which never reach a phone). Turn off the phone link resets Funnel and stops the daemon, so nothing reaches the PC from a
phone. Private (Deep Cover, `phone.away_private`): Serve instead of Funnel, to the same listener and name, so only
devices on the person's tailnet reach it. Switching resets the serve config first, so the two are never on together, and a publish
chosen before the switch doesn't run (`_run_bg` checks the mode again). The daemon's log is set aside past 5 MB at a
start (`tailscaled.old.log`).

Connecting a phone: the card shows a QR code of `https://<name>/pair#<code>`, a 128-bit code in the fragment (never
sent to a server, taken out of the address bar at once), for five minutes. Wrong claims are counted for the card but
can't end it. A six-character typed code exists only when the person asks for it: two minutes, five tries. A claim
(`/api/phone/claim`) gets a nonce and a pending device; the PC shows it with Allow / No and a two-digit number from the nonce's hash, which the phone shows too (`phone.match_of`): the name is the claimant's own, the number is what ties the ask to the phone in hand. Allow mints the token, which
the phone collects once with its nonce (`/api/phone/wait`); wrong, used, expired and refused nonces all get the same
answer as "not yet". No forgets the device; a pending one is forgotten after ten minutes. The token is one cookie,
`__Host-uc`: Secure, HttpOnly, SameSite=Strict, Path=/, no Domain, 30 days from its last use (`phone.TOKEN_IDLE_S`),
stored on the PC as its SHA-256 and compared in constant time. A phone none of whose tokens has been used for 30
days is let go (`phone._quiet`, on every read: off the card, out of the count, logged), and pairs again. Remove ends it at the phone's next request and closes
its open job stream; that 401 carries `Clear-Site-Data: "cache", "storage"`. `/api/phone` and everything under it but
the claim, the wait and the move are the PC's.

At the link every request comes from outside (`Handler._gate_away`): the link's own name in Host, a same-origin Origin
on anything but GET, the token for everything but the open routes, and before a token only the generic
`Unauthorized` / `Forbidden`, so nothing says what exists. Before a token a request has `Handler.OPEN_S` (60 s) from its
first byte, and the open routes take 4 KB (`JSON_MAX_FOR`). `app/phone_api.ROUTES` is the one table of every route and
its policy (open / phone / pc). Each phone may have three jobs waiting or running and start twelve in an hour
(`jobs.PHONE_JOBS`, 429 past it), and keep three items in tonight's queue (`worklist.PHONE_ITEMS`); the PC has no cap, and UnderCover's own warm-up and preview jobs aren't counted. A job counts from the moment it's
made (`jobs._MADE` until it's in `JOBS`), under one lock, and a voice's preview waits once (`voicepreview.queue_job`:
asked again before it starts, the waiting one makes the newest line). Allow counts the phones already connected too. Forgetting every thumb at once is the PC's. Deletes that nothing brings back (covers, speech, songs, training
projects) are the PC's, and the pages don't offer them on a phone.

Phones paired on the home Wi-Fi before 1.2.1 hold a LAN token (`lan_hash`), good only from the PC's home network. For
them alone the home-network listener stays open (`phone.lan_needed`, stored as `lan` in `phone.json`, so a restart
opens it only then). Their page shows one line with Switch: a one-use move code bound to that phone (one live at a time)
(`/api/phone/move/link`, which needs the LAN token), opened at the link (`/move#<code>`), waits for Allow like a new
phone, then gets the one token. The LAN token is dropped at the new token's first use, and the listener closes for good
when no LAN token is left. A 1.1 `phone.json` is read as this one: its away token becomes the one token, and a phone that still sends it in the 1.2 cookie (`uc_away`) at the link gets it back as `__Host-uc`, the old one cleared. Link on and
off, Allow, No, Remove, the moves and the listener closing are logged in `logs/doctor.log`, never a code or a token.

The home-screen app lives at the link, the only HTTPS origin, so a service worker and notifications are allowed there.
It starts at `/pair`, which sends a connected phone straight on and lets one that isn't (an iPhone's home-screen app may
not share Safari's cookies) connect with a typed code. `web/sw.js` (served at the link only, policy open) caches and
keeps nothing; a page load that gets no answer in 20 s gets a small page of its own that links only to its own origin.
Job alerts are local only (`web/phonealerts.js`): while the page runs on a phone, a finished job gives a banner, a buzz
on Android, the app badge and, with the phone's permission, a notification through the worker. No push service, so a
locked phone or one that has stopped the page hears nothing. The words are generic ("Cover ready"), and the overnight
queue's results are silent.

Request rules on every listener (1.1): an Origin, when a request has one, is this server's own scheme, host and port;
a request another site's page makes (`Sec-Fetch-Site: cross-site`) is refused, except following a link to a page;
JSON bodies are capped per route (`JSON_MAX`, 1 MB; 413, never read) while uploads keep their own limits; every read of
a request times out after 30 s; every response says `X-Content-Type-Options: nosniff` and `Referrer-Policy:
no-referrer`. The link's and the home-network listeners take `MAX_LIVE` (32) connections at once (503 past it). The link's
`Server` header and its refusals before a token name nothing. A phone may not cancel or retry work only the PC starts. Links the app fetches for someone (a voice install, a
training source, a song from a link) reach only the internet: `core/safeurl.py` refuses a host that is or resolves to
this PC, the home network or a link-local address, and checks every redirect. Since 1.1.1 the check is also made at
connect time: inside `safeurl.guarded()` (per thread) every socket connect and send-to is checked by the address it
really uses, a name resolved there and the connection pinned to a checked address. Every yt-dlp call runs inside it
(`core/youtube.py`'s `YoutubeDL`, its `urlopen` too), only yt-dlp's own HTTP, HLS and DASH downloaders run (no program
gets a link), one stream at a time, one fragment thread. Never a part of a stream (`section_start` / `section_end`,
e.g. a YouTube clip link) and never a stream that is live, about to be, or just ended and still being processed
(`is_live`, `live_status`; a past stream kept as a video is an ordinary file), whatever downloader yt-dlp would pick,
so the answer doesn't depend on ffmpeg being there. No download grows past `youtube.MAX_BYTES` (2 GB): yt-dlp's
`max_filesize` for a size declared up front, and a progress hook on every download for what actually arrives, both
said plainly. The audio made from it is bounded by time too (ffmpeg `-t`): a song a second past its 20 minutes, by
ffmpeg's own pass (a file that came as FLAC skips yt-dlp's conversion, and its header may say less than it holds), and
refused when it gets there; a training source at what a source keeps. `open_ydl` bounds every audio conversion
yt-dlp runs at `files.MAX_AUDIO_S` in one place (`bounded_args`: on the list yt-dlp would really use, whichever key it
comes from, written under the key it reads first; a caller's tighter `-t` is kept). Every other decode
of a file it was given (the waveform, the loudness, a dropped recording) stops at `files.MAX_AUDIO_S` (3 hours); a
song is taken by the length its waveform pass decoded, not the one its header gives. It is refused past that bound,
and refused when nothing decodes at all. A stem's level (the backing measure, `separate._rms_db`) is measured over its
first `files.MAX_AUDIO_S`, read in blocks, never the whole file in memory; a stem that can't be read is remembered
(`pipeline.backing_quiet`), not read again on every estimate. A configured proxy is reached at its own address, and links behind it are checked by name. A voice zip unpacks under a running size
cap (`max_download_gb`) with a member limit, links in it skipped. Windows PowerShell is started by its full path.

### Remote (off until a person links their PC)

UnderCover Remote will let a person reach their own PC, or a friend's shared one, from a web page, signed in with
Discord, through a relay that can't read what passes: the tunnel's parts, the PC's side, the browser's shell, and
sharing with friends.

- **The sealed channel** is Noise_IK_25519_AESGCM_SHA256, written from the specification on both ends:
  `core/noise.py` (the PC, on `cryptography`'s X25519, AES-GCM and HMAC) and `remote/web/noise.js` (the browser, on
  WebCrypto, with a device key that can't be exported). The prologue binds a session to one PC. A session ends on any
  message that fails to open; nothing is retried. A session may be used by several callers at once (threads on the PC,
  calls in flight in the browser): each message takes its nonce before anything else happens, so none is used twice.
  Both ends are checked against a published vector and against each other's bytes (`tests/noise_cross.json`).
- **The relay's framing** (`core/relaywire.py`, `remote/web/wire.js`): a WebSocket message of at most 1 MiB holds a
  batch of length-prefixed Noise messages; on the PC's connection a session number comes first.
- **The PC's WebSocket client** (`core/wsclient.py`) is standard-library only: `wss://` with certificate checks
  (`ws://` to loopback only, for the tests), bounded handshake and message sizes, refusal on the declared length.
  After the handshake its socket never blocks: any thread may send (what the socket won't take yet waits in an outbox),
  one thread reads, and the reader pushes the outbox along. Opening a connection has one deadline, however the bytes
  are spaced; only the latest ping is owed a pong; a message may come in at most 4,096 fragments.
- **The relay** (`remote/worker/`, served at `goundercover.app/relay/*`) is a Cloudflare Worker with two Durable Object classes. `Relay` (one per PC) holds
  the PC's connection and its visitors' and passes sealed bytes by session number; what it must remember lives on the
  sockets, so it sleeps between messages (what a PC paid for and didn't use is kept for its next connection). `Ledger` (one for the whole relay) keeps the day's budget and the registered
  PCs. `door.js` checks every request first: a Discord login (a Supabase token, verified against the project's public
  keys), a PC's secret or its signed pass, then a one-minute ticket for the WebSocket. Logins, secrets and passes
  travel only in POST bodies. A registered pcid is registered again only with its own secret (made with the pcid, so
  the PC's own Link always shows it); unlinking takes the PC's secret, or the owner's login with its hash (a login alone
  only for a PC offline and unseen for 30 days). Unlinking a PC closes its connection at once. The sites whose pages may use the relay
  are one setting (`SITES` in `config.js`); `GET /relay/sites` publishes them signed with the relay's key (typ
  `uc-sites`, a version number that only goes up), so a PC learns where its invite links should point. With `RELAY_OPEN`
  anything but "1" (in `wrangler.jsonc`), only `/relay/health` and `/relay/sites` answer: the first deploy published
  its key's list before anyone could connect, and the relay opened after that.
  `POST /relay/pcs {token}` lists a login's own PCs (`[{pcid, on, seen, key}]`: `seen` cut to the UTC day), for a
  browser of theirs that isn't added yet; 30 lists an hour per account, an answered one charged to its PCs' share. `key` is the PC's public
  key as the PC's own connection said it (`{"t":"key","k":…}` on its socket, told to the `Ledger` once per
  connection, written only when it changes, forgotten when the PC is unlinked). A public value, and only a hint:
  the number the PC and the new browser both work out checks it.
- **The relay's budget.** Every Durable Object request is counted against a daily total, and each is charged to an
  account (as a visitor, or as the owner of a PC) or to one of two small ceilings (a PC's connections from strangers
  it hasn't vouched for yet, per PC; tries at a PC's secret that open nothing). A connection that can reach its PC is paid for as it opens; one to
  a PC that isn't registered or isn't online costs its account the one call that says so. After a PC vouches for a
  session its messages are bought in blocks of 250, so the `Ledger` is asked once per connection and once per block;
  each `Relay` tells it the PC's vouches promptly and when the PC goes. A vouch may say how many messages that page
  may still send (a guest's share, as the PC reckons it): the relay passes that many on and ends the page at the next,
  as if the PC had dropped it; a vouch that doesn't say sets no limit. The PC may later set such a page's figure again
  (the whole count since the vouch), so a guest's share goes out a slice at a time. No one account can fill the shared ceilings:
  each has a small daily allowance of connections no PC vouches for. Visitors come in three kinds: the PC's owner, an
  account the PC has let in within 30 days ("known": the `Ledger` learns it from the vouches and keeps a short hash,
  for at most 32 accounts a PC), and a stranger. Only strangers are counted in that PC's ceiling; the owner and the
  people the PC knows are charged to the PC's share, and each kind has its own waiting places at the `Relay` (the
  "open" note tells the PC which, `own` or `known`), so strangers can't keep them out. The owner's own connections that
  their PC doesn't vouch for have an allowance of their own, per address (30 a day from each, an IPv6 /48 counting as
  one; each vouch gives one back), because a login alone can list its PCs: someone signed in to the owner's Discord can
  spend that from where they are, not the PCs' share, and the owner's devices elsewhere aren't shut out. An account's share as a visitor never refuses its owner at their own PC (their login can spend it anywhere), and connections to a pcid nobody registered are also held per address. Tries at a PC's secret are held per address
  (an IPv6 site counts as its /48; a few wrong ones an hour, with room for a PC waiting to be linked). When a share is used up the relay says so with
  a WebSocket close code a browser can read, or a 503 with the time it ends, and the door stops asking until then.
  The limits are in `remote/worker/config.js`.

- **The shell** (`remote/web`, the same page as the public one) runs only at `https://goundercover.app`: it checks
  the origin before it touches a key or a store. A visitor signs in with Discord through Supabase's PKCE flow (no
  library), and the browser keeps a device key that can't be exported, the PCs it is linked to and each PC's saved
  page settings in IndexedDB. A PC's link address carries its id, its public key and a one-time code in the fragment,
  which no server sees; the shell registers the PC, gets the relay's assertion for its device key, opens a session and
  enrols. Only the link's own Continue carries it out. The browser that registered a PC keeps the hash of the PC's
  secret from that link beside it and shows it to the relay to unlink the PC; one without it can only forget the PC
  here, and says that unlinking is done at the PC. No cookies anywhere.
- **The account's own PCs.** The list also asks the relay (`POST /relay/pcs`, at most once a minute) which PCs this
  login linked, with whether each is online and its public key, and shows the ones this browser isn't added to as
  "Your PC (online). This browser isn't added yet". Never a friend's. That key is the relay's word and so only a hint:
  it is held in memory for one ask and kept with the browser's PCs only after the ask below has ended well. While a
  listed PC has said no key and never yet been offline (its Link is still finishing), the list is asked for again by
  itself, five times over two minutes, so its button appears without a reload; it stops when the relay says an
  allowance is used up. A list that can't be had is said, with "Try again in a while".
- **The session protocol** (`remote/web/session.js`): after the handshake, every sealed message is one frame
  (type, stream, payload): the PC's hello, then either one enrolment (a new device) or a ready frame (a known one),
  then HTTP-shaped streams (request, body, end, answer, cancel, credit) with a window each way, so neither end holds
  more than a window per stream. On the PC, an answer's body also waits while 8 MiB are already waiting for the
  connection, so what is queued can't grow faster than the connection carries it. A device is asked after by a short
  id: there is one device per id, and every later question names the key the session proved.
  `tests/session_frames.json` holds the frames as bytes for both ends.
- **A new browser asks to be added** (`core/remote.py` `new_ask`, `answer_ask`; `ASK`, `ASKED` in both ends). A browser
  that is signed in as the owner and has no code can ask, and the owner adds it by typing the six-digit number it
  shows, at the PC or on a device of theirs with full rights. HELLO to an unknown device carries `ask`, the hash of 32
  random bytes the PC has drawn; the browser sends `ASK {proof, name, r}` with the relay's assertion and 32 random
  bytes of its own; the PC answers `ASKED {r, left}` with the bytes it committed to and ends the session. Both ends
  work out the number from the handshake's hash and the two random parts (`tests/ask_number.json`). A relay that put
  itself in the middle with a key of its own holds two different handshakes, and neither side's part can be chosen
  after seeing the other's, so its two numbers agree once in a million tries. What keeps the tries few: two asks wait
  at once, six are taken an hour, a wrong number three times ends an ask, each lasts ten minutes, and the browser
  sends an ask, and later opens the PC, only on a person's press, never again by itself. The PC never says or
  offers the number: its screens show the name the browser gives itself, as its own words, and the time. It isn't me
  drops every ask and takes no more until the owner allows it again. An asker is told nothing about the PC, and asking
  is offered only while the PC has an owner. Answering takes full rights where Add a device doesn't: a device code is
  a 128-bit secret carried from a device that is in, while an ask starts at a browser whose only claim is a login.
- **Pushed status** (`core/remotelink.py`: `WATCH`, `STATE`, `Link._tell`): the page asks `/api/status` and `/api/jobs`
  every few seconds, and across the relay each of those would cost two messages. So HELLO offers `"watch"` (the longest
  the PC stays silent, in seconds), the shell sends `WATCH {on, hidden}` on stream 0, and the PC then sends `STATE` on
  stream 0: the whole state at first, afterwards only the part that changed (looked at every 5 s, 1 s after a request
  of that session that wasn't a GET, once a minute for a hidden tab), `{}` once a minute when nothing did,
  `{"ask": [part]}` for a part too large for one frame, and `{"off": true}` when watching ended on the PC. A part
  is written again with nothing spare before it is measured (no spaces, text as UTF-8: the same JSON value), and one
  that still doesn't fit is named in `ask` at most every 15 s, since the page's fetch makes it three messages where a
  part is one; a change inside those 15 s is named when they are up. Each part
  is the answer the device's own GET would get at that moment: the PC asks its own routes through the same handler
  and gate (`Kept`, a stream that keeps its answer), so a pushed state says nothing a request wouldn't, and an answer
  that isn't a plain 200 ends the watching. Nothing is looked at for a page that never sent `WATCH`.
- **The sealed frame** (`remote/web/host.js`, `shim.js`): the PC's own page, from `v/<hash>/` for its version, runs in
  a sandboxed `srcdoc` frame with no same-origin access, no network (`connect-src 'none'`) and no way to navigate
  (the shell's `frame-src 'none'`; a blocked navigation ends the session). The shim inside it carries `fetch`,
  uploads, the job feed, audio and images (as `blob:` URLs), downloads and storage over a message port; the shell
  passes only allow-listed headers and content types back to it, and serves the frame only files inside its own
  version folder (judged after the browser's own resolving). `versions.json` has a `min`: a PC older than it is
  asked to update.
  With a PC that pushes its status (`WATCH`, `STATE`), the shell keeps each session's latest status and jobs and the
  shim answers the page's polls of `/api/status` and `/api/jobs` from them while they are fresh (the PC's `watch` plus
  15 s). A part the PC says is too large is fetched once for each time it says so. A stale push, a `STATE` that
  doesn't read or the PC's `off` sends the page back to polls, which reach the PC only now and then (and never from a
  hidden tab).

The relay's rules run against stand-ins for Cloudflare's objects in `remote/tests`; `tests/smoke.py` runs them when
Node 20+ or Deno is installed.

**The PC's side.** Nothing listens: while Remote is on and the PC is linked (or a Link code is out), the PC keeps one
outgoing WebSocket to its relay (`core/remotelink.py`), asked for with a one-minute ticket it gets for its secret, then
for a signed pass so the secret is rarely sent. That request is never redirected. While a first Link code is out the
PC asks whether it is registered yet: after 15 s, every 10 s to two minutes, then every 30 s. The connection backs off from 1 s to
60 s, waits until 00:00 UTC when the relay says a share is used up, and hangs up within a second of Remote being
switched off. A copy run by the tests or a sandbox connects only to a relay on its own machine, or to the one host
its config's staging switch names (`[remote] host`, the full path of a profile file: `remote.chosen_host`), the
maintainers' staging copy of the site and relay with a signing key of its own; Link then links to that host. A
release never reads that key and pins only the live one.

- **Who may come in** is `core/remote.py` and its file `remote.json`, next to the config (this PC's name at the relay,
  its secret and its private key; the people and their device keys; codes, stored hashed). The vault and the
  diagnostics file leave it out. A device is known by its static key, proven by the Noise handshake. An unknown device
  may do one thing: enrol, with a single-use code this PC minted (128 bits, ten minutes, used up by any try) and the
  relay's signed word on who is signed in. That assertion must be EdDSA, signed by a key the PC pins for its host
  (`remote.HOME`, or another host's profile chosen when linking; the default host's relay address and keys are always the app's own, never a stored copy: one key, `uc-enrol-goundercover-1`, which signs the relay's tickets, passes, proofs and site list; a new key is a new version of the app), made for this PC and this device key, at most
  five minutes long and in date. A Link code makes the first account to use it the owner, and nobody else after; an
  Add a device code adds a device to the account that made it (five devices, three codes an hour) and dies with the
  device that made it. Removing a device can take everything it added with it. Unlink throws the PC's identity away,
  and so does choosing another host before anyone has linked.
- **Guests and invites** (behind `remote.SHARING`, on; off, no invite is made or taken). An
  invite is a third kind of code, the owner's alone: one use, a day, three an hour, eight people on a PC counting the
  invites still out. Whoever redeems it becomes a new person under the owner's name for them, with the account's own
  name kept beside it, the groups the invite gave (only `make` can be given today, and that is asked again when the
  invite is used), one device, and a **mark**: sixteen random hex characters that will say whose a job, a cover or a
  song is. The mark is looked up from the session's device and never read from a request; the owner has none; a
  removed person's mark is retired and never given again, Unlink included. Enrolling changes nothing in the record
  until every check has passed. `full` is the owner's alone. Until the gate reads the route table's sixth column a
  guest's device reaches nothing.
- **The relay's site list.** A relay may be reached from more than one site. It says which in a list it signs with
  the same pinned key (`GET <relay>/sites`: a compact JWS, `typ` `uc-sites`, claims `{sites, v, iat}`: one to eight bare
  https origins, the list's number, when it was signed). The PC asks for it as it connects, at most every six hours
  (`remotelink.Link._ask_sites`), and keeps it (`remote.keep_sites`) only if it was signed within the last day, its
  number isn't lower than the kept list's, and it isn't another list under the same number: a host raises `v` with
  every change, so a site it took off can't be handed back. A proof of who someone is has `typ` `uc-enrol`; neither
  passes as the other. Link and Add a device links lead to the list's first site, or to the owner's pick from it
  (`POST /api/remote/site`, at the PC only; the card shows the pick when there is more than one site). With no list
  the profile's pinned site is the only one. A refused list changes nothing and is said in the Doctor's log. So the
  relay's signing key also says where links lead, and a kept list is only ever its key's: it is stored with the kid
  that signed it and the relay it was asked of, and is dropped (with its number) when the profile no longer pins that
  kid or names that relay, at Unlink, and with another host. Addresses are taken in one written form (`remote._address`:
  a host name in lower case, no default port, no last slash), and a list's sites must be written that way already.
- **A session** (`remotelink.Session`) is one browser, by the relay's session number. After the handshake every frame
  is one sealed Noise message: `[type u8][stream u32][payload]`. HELLO says who the device is and what this PC is
  called, or that it must enrol; a known device answers READY, and it is vouched for, listed and marked as used on
  that first sealed frame and not before (within 10 s, or the session is dropped);
  REQ / BODY / END carry a request (`{m, p, h, n}`: method, path, a few allowed headers, the body's length), RES / BODY /
  END its answer, CANCEL ends either early, and CREDIT grants more body bytes: a stream may send 2 MiB of answer and
  take 1 MiB of upload before the other end grants more, so a slow reader holds memory to that. Sixteen requests at
  once per session, four with a body; a handshake or an enrolment has ten seconds; four sessions may wait to be vouched
  for, eight may be open. Frames wait 20 ms for company (100 ms on a job feed) and leave in relay messages of up to
  1 MiB, because the relay's budget counts messages. Anything a session gets wrong ends that session and no other.
- **Requests run through the same routes** as the PC's own page, with no socket: `server.RemoteHandler` builds the
  request in memory and its gate reads one thing, the fifth column of `app/phone_api.ROUTES`. `yes`: the owner's
  devices, as a paired phone (audio files only, a phone's cap on work) unless full rights are on. `owner`: the owner
  with "full rights from afar" on, answered as the PC's own page would be, written to the Doctor's log and kept as a
  notice when it changes something. `bin`: a delete that has a trash form (a cover, a speech, a song, a theme, a
  training project): the owner's with full rights, moved to the trash instead of deleted (below). `trash`: a delete
  with no trash form (a set-aside voice, Delete cadence, Clean up, Make smaller), refused from afar. `remote`:
  Remote's own routes the owner may use from afar. `never`: the PC's, for the owner too: a
  folder or file from outside UnderCover (storage moves, the vault's folder and restore, importing a theme file),
  opening a window on the PC, Doctor fixes, the phone link and pairing, the yt-dlp update, and Link, Unlink, Remote
  on or off, or switching full rights back on. A route that isn't in the table is `never`. The table's
  sixth column is for sharing: per route, what a person the owner invited needs (`all`: every guest; `make`: one who may make covers and speech; nothing: never a guest's,
  which is every route that isn't `yes` and every new row until someone decides otherwise). A row holds one route,
  or routes with the same answer for a guest; the gate doesn't read the column yet. A device is looked up again on every request and between a stream's events, so
  Remove ends what it was doing. Host, Origin, cookies and addresses are not read at all, and the checks for the PC's
  own page refuse if a remote request ever reaches one. Only a few response headers pass (never Set-Cookie: Remote
  has no cookies), and a job feed's keep-alive comments are dropped.
- **The trash** (`core/trash.py`, `app/trash_api.py`, `web/trash.js`): nothing asked from afar is deleted for good.
  A `bin` delete renames the thing into `<its folder>/.trash/<item id>/<the same relative path>` (uploads, output,
  themes or the working folder: a rename inside one folder, so it takes no space and moves with the library), with
  an `item.json` beside it: `{id, kind, label, at, who, state, parts: [{key, rel, dir}], record}`, paths as a folder
  key and a relative path only. `core/storage.rename_into` is the only mover: `os.rename`, everything checked before
  anything moves, never onto something that exists, all or nothing. Restore renames everything back where it was
  (refused, with nothing changed, when something is in the way) and its kind puts its record back (a cover's history
  line, a song's YouTube links). Each kind's module registers `{check, free, back}` in `trash.KINDS`.
  **The from-afar mark:** `RemoteHandler.run()` marks its thread for a `bin` request and clears it in a `finally`.
  Under the mark each kind's delete takes its trash form; the delete for good is a separate function whose first
  line refuses (`trash.never_afar`); and an audit hook (`sys.addaudithook`, added at the first mark, first line: is
  this thread marked?) refuses `os.remove`, `os.rmdir`, `shutil.rmtree`, a rename onto something that exists under
  the library and working folders and a rename that would carry anything out of them, except the re-made working files that delete named itself (`trash.allow`: stems,
  a key, a speech's sentences; never a training project or a trash). `item.json` is read as outside input every
  time: an item that doesn't check out, or whose folder is a link or a junction, is listed as unreadable and nothing
  acts on it; nothing goes into a trash folder that is itself a link. A take that was cut short is
  settled at the next start without deleting anything. Emptying is by hand, at the PC only; nothing empties on a
  timer. A tray's roll-off under a job that was asked from afar goes to the trash too (`jobs.running_afar`), and who
  asked stays with work that waits: a resume entry and a queue item keep it, so the job that Resume, a game's pause,
  a restart or tonight's queue makes from them is its asker's again (`jobs.asked_by`). A theme saved from afar over
  one of the same name sends the version it replaces to the trash (Restore needs its place free first). The
  vault neither copies a `.trash` nor restores into one. Routes: `GET /api/trash` (the PC; the owner from afar),
  `POST /api/trash/restore` (`{id}`; `{all: true}` at the PC only), `POST /api/trash/empty` (the PC only). On the
  page it is the Trash row of SafeHouse's Storage room.
- **Routes** (`app/remote_api.py`): `GET /api/remote` (the card: on, linked, the host, people and devices, the
  connection, what was done from afar lately), `POST /api/remote {on}`, `/api/remote/link` (a link and its QR; the
  address's fragment carries the PC's name, public key, the code and the hash of its secret, and a browser never sends
  a fragment to a server), `/api/remote/unlink`, `/api/remote/rights`, `/api/remote/device-code`,
  `/api/remote/remove-device`, `/api/remote/remove-person`, `/api/remote/may-add`, `/api/remote/name` (what this PC
  is called on its people's screens: the owner's own name for it, else the machine's; the PC, or the owner from afar),
  `/api/remote/site` (PC only).
- **The card** (`web/index.html` `#set-remote-row` and `#remote-box`, `web/rooms.js` `loadRemote`/`renderRemote`; PC
  only, in Settings under Your phone): Link to Discord shows the link's QR and address once, with its ten minutes;
  after that the devices with Remove, Add a device, the owner's full rights from afar, this PC's name, the site its
  links lead to (only when the relay lists several), the last things done from afar,
  Turn Remote off and Unlink this PC. `core/remote.OFFERED` is on; a release that hides Remote flips it, and the card
  is hidden and Link refused then (a PC that is linked keeps its card; a test copy always has it). Inviting people
  has its own switch (`core/remote.SHARING`, on).
- **What the PC calls itself to a relay.** Every request (the site list, a ticket, unregister, the WebSocket) carries
  `User-Agent: UnderCover` (`remotelink.AGENT`, no version): a relay's host may turn away a client that gives a
  library's name or none, before the relay hears of it. A 403 on a ticket is the relay's word only when it is the
  relay's own answer (JSON with its `error`); any other 403 came from something in between, so the pass is kept, the
  secret isn't shown for it, and the card says the relay can't be reached rather than that nobody has linked.
- **Said on the PC.** Everything announced from afar (an enrolment, Remote's own routes, every `pc`-class action) is
  a line in the Doctor's log and a notice (`remote_api.announce`). The PC's own `/api/status` carries `from_afar`
  (`{n, since, last}`: how many since UnderCover started, when that was, and the newest); a phone's and a visitor's don't. The tray icon
  (`trayicon.afar_notice`) and the PC's page in any room (`rooms.js` `afarSaid`) say each new one once, the newest
  with how many more; neither says anything old at its first look, and the page never covers a real error.
  `new_browsers` in the same status (the PC's page, and the owner's from afar with full rights; null for anyone else)
  lists the browsers waiting to be added, and `rooms.js` `newBrowsers` shows them in any room with a field for each
  number and It isn't me. Every ask, answer and refusal is a line in the Doctor's log.
- **A page opened from afar** gets `client: "remote"` from `/api/status`: `[data-pc]` controls are hidden as on a
  phone, and so are a phone's own (`[data-phone]`). The owner on a device of theirs has `body[data-owner]`: Remote's
  card then shows its status, Guests and what was done from afar, and nothing else of it. Inviting from there needs full
  rights, Cancel and Remove don't (`phone_api.ROUTES`, the fifth column). The sealed frame has no clipboard on purpose,
  so an invite's button selects the address. After a device is removed, a guest who came in on its invite (`invited_by`) and
  a device added from it (`added_by`) are named with Remove: they stay until the owner says.

### System tray

`core/trayicon.py` (`pythonw -m undercover.tray`, pystray) is its own light process over the HTTP API, with no torch.
The server starts it; one per user; it leaves with the server after a Quit. The icon shows idle, working (the module's
bar), problem or stopped. Menu: Open, the running jobs with time left, Pause / Resume, Phone link, Restart, Quit,
Start with Windows (off by default; a Startup-folder shortcut made only on the person's click). It also asks the game
pause's question (`core/gamepause.py`): when a game starts while UnderCover has GPU work, "Pause UnderCover
while you play?" (Pause / Keep both running / Don't ask for this game), asked and never assumed. Not `core/tray.py`,
which is the recent tray of covers and speech. A game is any one of (1.1, `gamepause._look`; the readers are in
`core/platform`): the program in front fills its monitor (exclusive, Windows' "busy", or a window covering the whole
monitor that isn't maximized); a program from a game library is running (`GAME_DIRS`: Steam's `steamapps\common`,
Epic, GOG, Xbox, Riot, EA, Ubisoft; its helpers, the launchers and always-on tools such as Wallpaper Engine are not),
which also sees a game in its menus or behind another window; or a program holds the 3D engine past `GPU_PCT` (30 %)
for `GPU_FOR_S` (15 s), from Windows' GPU Engine counters (UnderCover's own Python and Windows' own processes never
count).

### The ear

A thumb up or down on every cover and speech (`core/ear.py`, `ear.json` next to the config). A thumbs down asks why and
offers one fix when its reason has one (unlike: Improve tonight; key: an octave; pace: slower or faster). Liked voices
rise in FrontMan's basic list and break ties in the one-shot. Nothing is changed or deleted because of a thumb. Every
A/B in the app is blind: no labels, no reveal before the choice. A hidden classic-player skin (`html[data-skin=winamp]`)
is reached by triple-clicking the wordmark or typing "llama" outside a text box.

## Open-source goal

UnderCover is AGPL-3.0-or-later; "Hold On" and Agent Smoke are CC0 (see LICENSE and NOTICE). Rules that keep it
publishable:

- Engines that may use restricted weights are swappable: the default is the best OSI-licensed option for code and
  weights, and restricted models (CC-BY-NC, CPML) are optional add-ons a person enables and accepts themselves, never
  bundled. A module keeps working on its open default when an add-on is missing.
- Add-ons are managed in one registry (`core/addons.py`: licence, size, acceptance; SHA-256 checked installs) and reached
  three ways: SafeHouse's Add-ons room, the installer's optional unticked step, `python -m undercover.addons`.
- No personal data in the repository. Voices of real people, songs, covers, speech, training projects, `config.toml`,
  `manifest.json` and the demo voice's model files are git-ignored. Product docs never name a real person's voice.
- Shared voice packs, when they come, are self-describing and never pickles.

## Resilience and self-healing

The installer and the app survive version mismatches and fix common problems themselves (`core/doctor.py`, the Doctor).

- Pinned, verified installs. Every download (PyTorch per backend, packages, ffmpeg, Deno, uv, Python, models) has a
  fixed version and a checksum. Model files are in `core/setup_models.PINNED` (path under `models_dir`, sources tried in
  order, SHA-256, the part it belongs to); each module registers its own files on import. Downloads go to
  `<file>.part`, resume with an HTTP Range request, and replace the file only after the checksum passes. The installer
  downloads everything up front (`installer/downloads.tsv`), so no model downloads on first use.
- Self-healing yt-dlp, the one exception to "never latest" (`core/ytdlp.py`). YouTube changes something every few weeks
  and yt-dlp ships the fix within days, so a pinned pair breaks between releases. Only yt-dlp and the yt-dlp-ejs its own
  `pin` extra names may follow PyPI. Detect: the same breakage on several videos within a window, more failures than
  successes. Fetch: the newest yt-dlp and the solver its release pins, both checked against PyPI's published SHA-256,
  and both vouched for by GitHub too (1.1): the solver's wheel by its release asset's digest, yt-dlp's wheel package
  file by file against its release's source tarball (itself checked against the release's SHA2-256SUMS; `version.py`
  may differ only in two plain strings). No vouching, no update. A release younger than 48 h is never taken by itself:
  the System room offers it ("Update now").
  Stage and test: into `<cache>/ytdlp/<yt-dlp>+ejs<solver>/` (every file's SHA-256 kept in its `pair.json`, checked at
  every start: a pair whose files differ, or that has no hashes, falls back to the last known good, then the venv's,
  with a log line), then resolve known public videos; swap in only if at least as good, and only when nothing is using
  yt-dlp. Roll back: `state.json` keeps the last known good pair. Say so:
  `logs/doctor.log` and the System room, with a Deep Cover switch to turn it off. The venv's pinned pair
  (`installer/requirements/common.txt`) is the last resort and is never upgraded.
- Updates in place (1.3, `core/update.py`, `app/update_api.py`, `installer/update-helper.ps1`). Once a day, after a
  random delay, and on Check now, the app fetches `release.json` and `release.json.sig` from goundercover.app (no
  redirect), and from GitHub's latest release too when that host can't be read, and at least once a week whatever it said (up
  to three redirects, https, GitHub's own hosts only). The newer valid answer wins. A release counts only with an Ed25519
  signature over `undercover-release/1\n` plus the file's exact bytes, from a key pinned in `update.RELEASE_KEYS`
  (two, the second a spare); it's checked before the file is parsed, and no setting, variable or file adds a key.
  Then come the fields: a version strictly newer than this one and never older than the newest this PC has seen, the
  installer's address exactly this repository's asset for that version, and the notes on its release page. Below the
  release's `min_from` the System room shows the release page and no Update button. Tests, sandbox ports and source
  checkouts never install; tests and sandboxes never check.
  Update (the PC only: `never` from afar, refused for phones) downloads the installer into `<install>/update/`, a
  folder no setting chooses, under a name built from its version. The download is capped at the signed size and hashed
  as it arrives. The running version's own signed installer is fetched the same way, to put it back if needed. While
  something is being made, it waits ("Update when it's done"). Then voice work pauses with its resume spec, and
  `platform.start_update_helper` starts the helper (PowerShell by its full path, every value as `$env:UC_*`) and the
  app quits. The helper waits for the app's processes to end, opens the installer so nothing can write or delete it,
  hashes it through that handle against the hash it was given, and runs it silently (no add-on ids, no licence) while
  the handle is held. It then starts UnderCover and waits up to 3 minutes for it to answer. If the installer failed
  or the new version never answered, the helper puts the running version back from its own installer, the same way.
  The next start reads `pending.json` and the helper's `result.json`, says what happened in the System room, and
  removes the installers by their built names. Releases are signed with `installer/release_key.py` and
  `installer/sign_release.py`. The key file is sealed with a passphrase (scrypt, AES-256-GCM) and kept outside both
  repositories; the maintainer types the passphrase.
- A recorded manifest (`manifest.json` in the app folder, git-ignored; `core/manifest.py`): Python, venv, backend and torch
  file, GPU and driver, every pinned package's installed version, the tools, every model file's size and SHA-256.
  `kind: "installed"` is written by setup at its end; `"observed"` by the app, once, for an older or hand-built install.
  The pins in `installer/requirements/*.txt` are the source of truth for what a Fix installs.
- The Doctor (`python -m undercover.doctor [--full] [--json]`, `/api/doctor`, the System room) checks Python and the
  venv, the PyTorch build against `[gpu] backend`, the card and its driver (full mode), every pinned package, ffmpeg and
  Deno, the model files (size fast; SHA-256 in full mode), free space, the `[paths]` folders, the port, leftovers,
  interrupted work, your phone's link, and the network type and firewall while a phone still uses the home Wi-Fi. Fast mode runs under 2 s with no torch import; full mode
  is a job. Each result has `id, group, state (ok | info | warn | bad), title, say, detail, fix {id, label, how, detail?}`.
  Fixes: `stale`, `model:<path>` / `models` (the new copy checks out before the old is replaced), `packages` (only the
  differing hashed pin lines, on the person's click, never PyTorch), `cpu`, `resume`, `manifest`; the installer's repair
  is offered in words only (`how: offer`): the label names the Start menu's Repair UnderCover, and the fix's `detail`
  (Deep Cover) the `setup.ps1 -Repair` command. The Doctor never touches voices, songs, covers, speech or training projects and never changes Windows or
  driver settings.
- Safe healing at startup (`doctor.heal_at_startup`, before the server listens; `logs/doctor.log`): a pinned model file
  that is missing or the wrong size is fetched again; leftovers older than 6 h are removed through
  `storage.remove_files`, never inside training projects, previews or the voices, never in a folder that running or
  paused work owns; work a crash interrupted resumes once by itself (a training with its `resume.pt`, transcripts) or is
  put back as paused; work that died twice is held.
- Installer repair (`setup.ps1 -Repair`) runs the Doctor as JSON and redoes only what it reports; `-DryRun` shows the
  plan. It keeps the venv, `config.toml` and every data folder. One exception: a processor install whose backend was
  detected (`logs/setup-backend.txt` isn't "by hand") looks for a card again, and when one works now (nvidia-smi answers,
  or AMD's list has it) the repair installs PyTorch for it, reinstalls the packages and rewrites `[gpu]`; the new
  manifest names the torch file it just installed. Cover estimates keep a processor's measured speeds apart from a
  card's (`timings.jsonl` rows carry `cpu`), and a processor with nothing measured yet guesses 15 times a card's
  first guess (`pipeline.CPU_FIRST_GUESS`).
- A diagnostics file (`core/diagnostics.py`, `GET /api/doctor/bundle.zip`): the logs, the manifest, `config.toml`, a
  fresh report. Text only, no audio; the person's folders shortened to `<UnderCover>`, `<library>`, `<working files>`,
  `<model files>`, `<voices>` and `%USERPROFILE%`.
- Low profile (`core/lowprofile.py`, 1.0.2): UnderCover keeps to part of the graphics card and works in bursts, so a
  game gets the card most of the time. One number from the user, `limit_gb`, is the whole of UnderCover on the card:
  the server process is capped with PyTorch's per-process memory fraction (a hard limit on ROCm and CUDA: its allocator
  refuses more, as a full card would), the cadence worker gets the share of the job that starts it (speech: the largest
  engine it may read with, `engines.py` vram_gb, a voice's pinned one included; transcripts: Whisper's 5 GB; a cadence
  training: both), through its environment (`UNDERCOVER_GPU_LIMIT_GB`); its cap can't move, so a worker with less than
  the next job needs is ended first, and one holding more than a job that doesn't fit needs gives its share back and that share comes out of the server's cap while the worker is loaded; a
  training stops the worker first and gets the whole limit. A step inside a job of another kind that hears a song's
  words (a duet, Shape it's first open: `lowprofile.worker_step("hear")`) gets Whisper's share the same way, with the
  server's separator and converter let go for it; the worker goes after, and a limit that can't hold it says so.
  Under the cap, what the next step doesn't need is freed
  (`gpu.release`: the separator before a conversion or a speech; the separator, the converter and listen-back's ear
  before a training). Every GPU job records its peak (`gpu_peak_gb`, `gpu_alloc_gb`, `gpu_start_gb` on its snapshot);
  `cache/gpu_need.json` keeps each kind's allocated peaks, and a kind that needs more than the cap allows waits and says
  so ("needs about 9 GB; Low profile allows 6", `waits_for: "Low profile"`) instead of running out of memory; an
  out-of-memory under the cap teaches the need and the job is retried once the cap lifts. Under a tight cap a training
  step is made of two micro-batches whose gradients add up (gradient accumulation; the generator's random slice and
  noise replayed for its own pass): the plan's batch, samples and steps stay, so a voice trained under Low profile is
  the same voice, only slower. While a training runs under it, covers wait for its end instead of running between its
  steps; a job that doesn't fit goes to the back of the queue, so the ones behind it that fit run. An out-of-memory inside the
  worker is the worker's, not the job's: it never teaches the server-side need. An overnight item is sized by its own
  kind (new, improve, cadence, newcad), not as the queue's job. `burst` (0.25–0.75) is the share of the time it works: each step loop (training steps, conversion
  and separation chunks, sentences) calls `Pacer.tick()`, which waits for the GPU and pauses in proportion to the step
  (20 ms to 1 s). Speeds measured under it are kept apart (`-lp` keys in speak_speed.json, train_speed.json and
  eta.json; `low_profile: true` on timings.jsonl records), and an estimate with none yet takes 1/burst as its first
  guess. The game pause's answer `low` turns it on for that game (remembered in `[low_profile] for_games`; `auto`
  turns it on for any game without asking) and the game's closing turns it off again, only then. Settings:
  `[low_profile] on, limit_gb, burst, auto, for_games`; `POST /api/lowprofile` and `/api/status.low_profile`
  (absent on a PC with no card to share, which hides the control). Test servers (`UNDERCOVER_TEST_ROOTS`) run with it on
  at 12 GB unless `UNDERCOVER_LOW_PROFILE` says otherwise ("0" off, or a limit), so a test run leaves half the card.
- Vaulting (`core/vault.py`): a quiet, incremental backup of what cannot be downloaded again (voices trained here, kept
  covers and speech, settings, the ear) to a folder on another drive, as plain files named by the SHA-256 of their
  original bytes, with a snapshot per run and a Restore that asks before replacing. Off until a folder is picked.
  Replace puts every file it writes over into the vault first (whatever the vault's size) or replaces nothing; Keep both
  brings a voice or project back as `<name>-from-vault` (then `-2`, ...) under its own name, a file as "(from vault)",
  never over an earlier copy; settings have one place, so they offer Replace only. A restored config.toml keeps this
  install's `[paths]` or isn't written. Clean up waits for every job, queued or running, and offers only old leftovers
  from the separator's working folder.

## Tests, scripts and the installer

`tests/smoke.py` is the one test suite, about 180 checks. `--unit-only` runs without a server in about a minute; the
plain run adds the API, one cover and one speech; `--full` adds a short training with Pause / Resume, transcripts and
cadence (10-25 minutes). For anything that makes or deletes files it starts its own sandbox server on the first free
port of 7862-7869 (or `UNDERCOVER_SANDBOX_PORT`) with scratch folders, its own settings file (`UNDERCOVER_CONFIG`) and
`UNDERCOVER_TEST_ROOTS` set, and it compares every real folder before and after the run: any change fails it.
`--port N` checks a running server read-only. Smoke also checks the dependency rules, the platform helper rule, the
`EventSource` rule, that every tab and view exists, that every route is in the phone table, and the roll-off's
properties. The golden-set bookkeeping check reads the maintainers' own notes and runs only when `UNDERCOVER_DEV_ROOT`
names them; unset, it's skipped. `tests/fake_tailscale.py` stands in for Tailscale; `tests/installer_e2e.ps1` runs the real installer end to
end, and with `-UpgradeCheck` (also after every `-CancelCheck`) the update in place: the released 1.0.0 installed and
used (a kept cover and speech, a setting, a voice of its own name), this installer over it, and what survived checked. `scripts/check_env.py` verifies the torch build and the GPU; `scripts/make_demo_voice.py` builds Agent Smoke from
a Kokoro Reader reading a public-domain text, inside smoke's sandbox; `scripts/reader_prints.py` builds
`assets/reader-prints.json`.

The installer (`installer/UnderCover.iss`, Inno Setup) installs per user with no admin prompt. `build.ps1` writes
`addons.isi` from the add-ons registry and `downloads.tsv` from the pinned lists (one line per file: group, destination,
URLs, SHA-256, bytes, pin), then runs ISCC. A release's exe is built on GitHub by `.github/workflows/installer.yml`
(by hand or on a `v*` tag, never for a pull request, read-only, nothing secret) with that same script: Inno Setup at one
pinned version, checked by SHA-256 and its publisher's signature; the build's few packages from the hashed list; the demo
voice's model files checked against their manifest. `build.ps1 -Reproducible` dates every packed file by the last commit
that changed any of them, so the same commit builds the same bytes on the runner and on a maintainer's PC. The run's
artifact is the exe and its SHA-256; it is signed afterwards, off the runner. The wizard's download page fetches every file and checks each hash; after it
nothing goes online. Files kept from an earlier run (Stop, or a run that broke off) are checked by SHA-256 again before
they count (`keptcheck.ps1`, run hidden so the page stays live); a damaged one is deleted and downloaded again. LICENSE,
NOTICE and README.md go into the install folder.
An update downloads only what changed (1.0.3): `installer/installed.ps1` lists what the install being updated already
has (a package at its exact pin in its own setup-made `.venv`, read from the venv itself; uv, Python, ffmpeg and Deno
where setup reuses them), the download page skips those, and setup installs only the pins that differ (still
`--require-hashes`, offline). A venv setup didn't make, one on the wrong Python, or one that won't start counts as
having nothing; a repair reinstalls the packages as before. `setup.ps1` unpacks a private Python itself (`python.ps1`: the pinned python-build-standalone archive, with Windows' tar; uv installs only the packages), the packages for the detected backend
(`detect_gpu.ps1`: rocm, cuda128, cuda126 or cpu; `requirements/*.txt`, hashed by `pin_hashes.py` and constrained by
`constraints.txt`), ffmpeg and Deno, puts the models in place (`python -m undercover.models install --offline`), writes
the GPU settings, runs `selftest.py`, writes the manifest and makes a launcher. `detect_gpu.ps1`'s JSON carries
`nodriver` when Windows lists an NVIDIA card but nvidia-smi doesn't answer: the install is the processor's, and the
wizard's Ready and finished pages say so and what to do (install the driver, then Repair UnderCover). `space.ps1` and
`sizes.json` give the wizard real disk needs per drive (its output lines: `backend|`, `nodriver|`, `total|`, `need|`,
`parts|`, `short|`); a folder left at the install folder is counted where `config.toml`'s `[paths]` already keeps it,
so an update after a Storage move isn't asked for room on a drive it won't use. The uninstaller removes the app's own
caches by name and keeps the user's files, the models, the training projects and the few `cache/` files that hold the
user's picks or point at their files (`u_uninstall_kept_paths` holds the list against the app's cache names). A fresh install seeds the sample song and the demo voice once (`app/firstrun.py`);
a seed the person deletes does not come back.
