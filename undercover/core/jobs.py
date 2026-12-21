"""Jobs: the single GPU worker thread, its queue, live progress events (SSE) and friendly error messages.

Every module's GPU work is a Job run by `gpu_worker`, so the models stay loaded and jobs queue. Long voice work
(training) runs queued jobs between its steps (`Control.service`), so covers don't wait for it.
"""
import contextlib
import os
import queue
import re
import threading
import time
import traceback
import uuid
from pathlib import Path

from .config import CONFIG, path


class Cancelled(Exception):
    pass


class Paused(Exception):
    """Training was paused (Pause at the top of the page, or on the Train tab): the job ends as "paused" and
    Resume starts it again from the same point."""


class Control:
    """Set from the UI thread, read by the training loop between steps."""
    def __init__(self):
        self.pause = False   # save a resume point and return
        self.stop = False    # finish now and export the best save
        self.service = lambda: None   # called between steps; the server runs queued covers here

    def wants_out(self) -> bool:
        return self.pause or self.stop


# ---------------------------------------------------------------- friendly errors

USER_ERRORS: list = []   # exception classes whose message is already meant for the user (modules add theirs)


def _platform_errors():   # core/platform's "not on this OS" is written for the user (phase 18); so are the phone's cap and Low profile's NoRoom
    from .platform import NotOnThisOS
    from .lowprofile import NoRoom
    USER_ERRORS.extend((NotOnThisOS, NoRoom))


_platform_errors()


def _cap_error():
    USER_ERRORS.append(TooManyJobs)


def register_user_error(cls):
    if cls not in USER_ERRORS:
        USER_ERRORS.append(cls)
    return cls


ERRORS_MAX = 5 << 20   # errors.log past this is kept as errors.log.1 (one old copy) and starts again (1.1 hardening)


def log_error(text: str):
    """A line in logs/errors.log, which never grows past ERRORS_MAX."""
    f = path("logs_dir") / "errors.log"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.exists() and f.stat().st_size > ERRORS_MAX:
            os.replace(f, f.with_name("errors.log.1"))
        with open(f, "a", encoding="utf-8") as out:
            out.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}")
    except OSError:
        pass


def is_plain(e: BaseException) -> bool:
    """Is this error's message a refusal in plain words, already meant for the user (a ModelError, or a module's own user
    error)? Then a job ended by it is final as it stands: the page needn't offer Try again for it. Anything else is
    unexpected, and its friendly() message is a guess at what to do."""
    from .voices import ModelError
    return isinstance(e, (ModelError, *USER_ERRORS))


def fail(job: "Job", e: BaseException, stage: str = ""):
    """End a job with an error: friendly()'s message, and `plain` from is_plain()."""
    nxt = getattr(e, "next", None)   # (what the page offers instead: a refusal that says the next step, as data)
    job.finish("error", message=friendly(e, stage), plain=is_plain(e), **({"next": nxt} if isinstance(nxt, dict) else {}))


def friendly(e: BaseException, stage: str = "") -> str:
    """Turn an exception into a message that says what to do. Full traceback goes to logs/errors.log."""
    from .voices import ModelError
    if isinstance(e, (ModelError, *USER_ERRORS)):
        return str(e)
    if isinstance(e, Cancelled):
        return "Cancelled."
    name = e.__class__.__name__
    text = str(e)
    if name == "OutOfMemoryError" or "out of memory" in text.lower():
        return ("The GPU ran out of memory. Close other apps using the GPU (games, other AI tools) and try again, "
                "or pick 'Fast' separation quality.")
    if name in ("NoBackendError", "LibsndfileError") or "could not be opened" in text.lower():
        return "That audio file couldn't be read. Try converting it to mp3, wav or flac first."
    if isinstance(e, MemoryError):
        return ("The PC ran out of memory (RAM). Close other big programs and try again; a shorter song needs less.")
    if isinstance(e, OSError) and (e.errno == 28 or getattr(e, "winerror", None) in (39, 112)):   # ENOSPC; Windows' disk full
        return ("The disk is full. Free some space, or move UnderCover's files to another drive in SafeHouse, Storage, "
                "and try again.")
    if (name in ("URLError", "gaierror", "ConnectTimeout", "ConnectTimeoutError", "NewConnectionError", "MaxRetryError")
            or (name == "ConnectionError" and type(e).__module__.startswith("requests"))
            or "getaddrinfo failed" in text or "Failed to establish a new connection" in text):
        return "UnderCover couldn't reach the internet. Check the connection and try again."
    if isinstance(e, FileNotFoundError):
        return f"A file is missing: {Path(getattr(e, 'filename', '') or text).name}. If you deleted something from the output folder, run the cover again."
    if isinstance(e, PermissionError):
        return "Windows blocked writing a file. Close any app that has the output file open (e.g. a media player) and try again."
    log_error(f"{stage}\n{traceback.format_exc()}")
    where = f" while {stage}" if stage else ""
    return f"Something went wrong{where} ({name}). Details were saved to logs/errors.log."


# ---------------------------------------------------------------- time left (phase 4c: an ETA on every bar)

# Kinds whose progress restarts at 0 in each stage, in stage order: their time left = this stage's (extrapolated) + the
# typical length of the stages still to come (learned from past runs). Every other kind reports whole-job progress.
STAGES = {"auto": ["song", "voice", "cover"]}
_ETA_FILE = None
_ETA_LOCK = threading.Lock()


def _eta_file():
    return path("cache_dir") / "eta.json"


def _eta_load() -> dict:
    global _ETA_FILE
    if _ETA_FILE is None:
        try:
            import json
            _ETA_FILE = json.loads(_eta_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _ETA_FILE = {}
    return _ETA_FILE


def _median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def typical(kind: str, stage: str | None = None) -> float | None:
    """How long a kind (or one of its stages) usually takes, in seconds: the median of its last runs."""
    from . import lowprofile
    rec = _eta_load().get(lowprofile.speed_key(kind)) or {}
    return _median(rec.get("stages", {}).get(stage, [])) if stage else _median(rec.get("total", []))


def _eta_learn(job: "Job"):
    """Remember how long a finished job (and each of its stages) took, for the next one's estimate."""
    if job.state != "done" or not job.started:
        return
    import json
    from . import fsutil
    with _ETA_LOCK:
        from . import lowprofile
        st = _eta_load()
        rec = st.setdefault(lowprofile.speed_key(job.kind), {"total": [], "stages": {}})
        rec["total"] = (rec["total"] + [round(job.ended - job.started, 1)])[-12:]
        for name, secs in job.stage_secs.items():
            rec["stages"][name] = (rec["stages"].get(name, []) + [round(secs, 1)])[-12:]
        try:
            fsutil.write_text(_eta_file(), json.dumps(st))
        except OSError:
            pass


# ---------------------------------------------------------------- jobs

USES_VOICES = ("cover", "speech", "auto", "voicepreview")   # job kinds that read with a voice


def jobs_using(voice: str) -> list:
    """Unfinished jobs that read with this voice: covers, previews and speech say which (job.voices); a job that
    doesn't (a one-shot still choosing its voice) counts as using any voice."""
    return [j for j in list(JOBS.values()) if j.kind in USES_VOICES and not j.finished
            and (getattr(j, "voices", None) is None or voice in j.voices)]

ORIGIN = threading.local()   # .h = the HTTP request this thread is answering (Retry tags the jobs it starts; phase 10)
PHONE_JOBS, PHONE_JOBS_HOUR = 3, 12   # one phone's jobs: waiting or running at once, and started in an hour (1.2.1)
UNCAPPED = {"speakwarm", "voicepreview"}   # what UnderCover queues for itself while a phone looks around: never counted


class TooManyJobs(Exception):
    """A phone asked for more work than one phone may have: its message says so plainly (the server answers 429)."""


_cap_error()


def phone_of_request() -> str | None:
    """The phone (its id) whose request this thread is answering, or None for the PC."""
    h = getattr(ORIGIN, "h", None)
    dev = getattr(h, "device", None) if getattr(h, "remote", False) else None
    return dev.get("id") if isinstance(dev, dict) else None


_MARK = re.compile(r"[0-9a-f]{16}")


def _pid(who) -> str | None:
    """A guest's mark in what is known of an asker, or None (the owner, the PC, or nothing that is a mark)."""
    pid = who.get("pid") if isinstance(who, dict) else None
    return pid if is_mark(pid) else None


def is_mark(v) -> bool:
    """A guest's mark as it is written: sixteen hex. Nothing else is one (and nothing else is read as none)."""
    return isinstance(v, str) and _MARK.fullmatch(v) is not None


def afar_of_request() -> dict | None:
    """Who asked from afar (UnderCover Remote) for what this thread is answering: {label, device}, and for a guest
    {pid} (their mark: core/remote.py); None at the PC or for a phone."""
    who = getattr(getattr(ORIGIN, "h", None), "afar", None)
    if not isinstance(who, dict):
        return None
    pid = _pid(who)
    return {"label": str(who.get("label") or "someone"), "device": str(who.get("name") or ""), **({"pid": pid} if pid else {})}


RUNNING = threading.local()   # .job = the job this thread is running now (run_job)
ASKED = threading.local()     # .afar = who asked for the work this thread is starting again (asked_by)


def _asker(who) -> dict | None:
    """Who asked, as kept with work that waits (a resume entry, a queue item): two short strings or nothing."""
    if not isinstance(who, dict):
        return None
    pid = _pid(who)   # (a guest's work that waits is still theirs when it starts again)
    return {"label": str(who.get("label") or "someone")[:80], "device": str(who.get("device") or "")[:80], **({"pid": pid} if pid else {})}


@contextlib.contextmanager
def asked_by(who):
    """Work that is started again (Resume, after a game's pause, after a restart, from tonight's queue) is still its
    asker's: a Job made inside this is from afar when the first one was, so what it makes room for goes to the trash
    too. who: what the waiting work kept ({label, device}), or None."""
    before, was = getattr(ASKED, "afar", None), getattr(ASKED, "again", False)
    ASKED.afar, ASKED.again = _asker(who) or before, True
    try:
        yield
    finally:
        ASKED.afar, ASKED.again = before, was


def asked_afar() -> dict | None:
    return getattr(ASKED, "afar", None)


def _made_for() -> dict | None:
    """Who a job made on this thread now is for. Work being started again (asked_by) is its first asker's, whoever
    started it again and whatever job this thread is running: if nobody asked for it from afar it is the owner's, so
    it never takes a guest's mark from the request or the job that set it going (it is still "from afar" when they
    are: what it makes room for goes to the trash)."""
    now = afar_of_request() or running_afar()
    if not getattr(ASKED, "again", False):
        return now
    return asked_afar() or (now and {k: v for k, v in now.items() if k != "pid"})


def running_afar() -> dict | None:
    """Who asked from afar for the job this thread is running, or None. What such a job makes room for by removing
    goes to the trash instead (core/trash.py): nothing asked from afar deletes for good."""
    return getattr(getattr(RUNNING, "job", None), "afar", None)


def mark() -> str | None:
    """Whose the thing this thread is making is: a guest's mark, or None for the owner's and the PC's own. It is read
    from the request this thread is answering, else from the job this thread is running, and from nothing else: no
    thread carries a mark of its own from one job or request to the next. A thing and its mark are written together;
    a thing with no mark is the owner's, so a mark that is lost costs a guest the thing and never hands them one."""
    who = getattr(getattr(ORIGIN, "h", None), "afar", None)
    if isinstance(who, dict):
        return _pid(who)
    return _pid(running_afar())


_CAP_LOCK = threading.Lock()
_MADE: dict = {}   # id -> a phone's job made but not in JOBS yet (counted from the moment it's made; see _Jobs)
MADE_S = 60.0      # a job made and never put in JOBS (its route failed after) stops counting after this


def _phone_cap(job: "Job"):
    """Every phone is on the internet now, so a stolen token is worth more: one phone may have PHONE_JOBS jobs waiting or
    running at once, and start PHONE_JOBS_HOUR in an hour. The PC has no cap. Counted and reserved under one lock, so
    requests from one phone at the same moment can't all pass the count before their jobs reach JOBS."""
    now = time.time()
    with _CAP_LOCK:
        for k in [k for k, j in _MADE.items() if now - j.created > MADE_S]:
            _MADE.pop(k)
        every = {**_MADE, **dict(JOBS)}
        by = job.by   # a guest is counted as one person, whichever of their devices asked: a second phone isn't a second share
        same = ((lambda j: getattr(j, "by", None) == by and getattr(j, "device", None)) if by is not None   # (asked from a device:
                else (lambda j: getattr(j, "device", None) == job.device))          # what a job starts for itself was never counted)
        mine = [j for j in every.values() if same(j) and j.kind not in UNCAPPED]
        who, pc = ("You have", ".") if by is not None else ("This phone has", ", or start it on the PC.")
        if sum(not j.finished for j in mine) >= PHONE_JOBS:
            raise TooManyJobs(f"{who} {PHONE_JOBS} jobs waiting or running already. Wait for one to finish{pc}")
        if sum(now - j.created < 3600 for j in mine) >= PHONE_JOBS_HOUR:
            raise TooManyJobs(f"{who} started {PHONE_JOBS_HOUR} jobs in the last hour. Wait a while{pc}")
        _MADE[job.id] = job


def eta_words(seconds: float) -> str:
    """A time as the page says it (web/oneshot.js etaWords, for one value): "about 7 min", "about 2½ hours"."""
    m = max(0.0, float(seconds)) / 60
    if m < 1:
        return "under a minute"
    if m >= 90:
        x = round(m / 30) / 2
        h = str(int(x)) if x == int(x) else f"{int(x) or ''}½"
        return f"about {h} hour{'' if h == '1' else 's'}"
    return f"about {max(1, round(m))} min"


def counted_down(said: float, since: float) -> float:
    """The time left the job said, counted down since it said it: the one rule the strip (this snapshot) and the
    stage panel (the page, from the same event) both follow (rc-fix4: they read 22 s and "almost done"). A said value
    of 5 s or more holds at 5 ("about 5 s left"), never "almost done" before the job says so."""
    left = max(0.0, float(said) - max(0.0, since))
    return round(left if said < 5 else max(5.0, left), 1)


LOG_N, LOG_TEXT = 50, 300   # a job's log: its last lines, each cut to this many characters (they carry video titles)
# a progress line that only moves on: the same line with other numbers. Numbers inside a quoted name (“pg-2”) or joined to
# a word or a dash (v2, pg-1) are part of a name, not progress, so lines about two different voices never fold into one
_LOG_QUOTED = re.compile(r"“[^”]*”|\"[^\"]*\"")
_LOG_NUM = re.compile(r"(?<![\w-])\d+(?:[.,:]\d+)*(?![\w-])\s*%?")


def _log_key(text: str) -> str:
    parts, at = [], 0
    for m in _LOG_QUOTED.finditer(text):
        parts += [_LOG_NUM.sub("#", text[at:m.start()]), m.group(0)]
        at = m.end()
    return "".join(parts + [_LOG_NUM.sub("#", text[at:])])


STEP_FIELDS = ("step_frac", "step_left", "n", "n_of", "unit", "kept_min", "target_min", "doing")   # the running step's own


def _secs(v) -> float | None:
    return round(float(v), 1) if v is not None else None


class Job:
    @property
    def by(self) -> str | None:
        """The mark of the guest it was made for, or None (the owner's)."""
        return _pid(getattr(self, "afar", None))

    @property
    def resume_spec(self):
        return getattr(self, "_resume_spec", None)

    @resume_spec.setter
    def resume_spec(self, spec):
        """The spec carries who asked from afar, so the job that Resume (or a restart) makes from it is theirs too."""
        who = getattr(self, "afar", None)
        if isinstance(spec, dict) and who and "afar" not in spec:
            spec = {**spec, "afar": dict(who)}
        self._resume_spec = spec

    def __init__(self, kind: str, title: str | None = None):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.origin = getattr(ORIGIN, "h", None)   # which request made it (not serialised; only compared)
        self.device = phone_of_request()   # the phone that asked for it (None: the PC)
        self.afar = _made_for()   # who asked from afar: also for what such a job starts, and when its work is started again
        self.created = time.time()
        self.state = "queued"     # (before the count: another phone request's count reads this one from then on)
        if self.device and kind not in UNCAPPED:
            _phone_cap(self)
        self.title = title        # what the page's job list calls it ("Hello · obama-uc"); None: the kind's label
        self.events: list[dict] = []
        self.cond = threading.Condition()
        self.cancel = False
        self.result = None
        self.pausing = False      # Pause at the top of the page: stop cleanly, then resume later
        self.resume_spec = None   # how to start this work again (worklist.resume); says who asked from afar, if anyone
        self.project = None       # the training project it writes under (cache/training/<name>), once it knows
        self.control = None       # trainer Control, for jobs that train
        self.retry_req = None     # (route, body) that started it: Retry on a failed one (app/server.py, phase 10)
        self.ended = None
        self.started = None       # when it started running (time left is measured from here)
        self.stage_secs: dict = {}   # finished stages -> seconds (learned for the next estimate)
        self._stage = None        # (name, started, first progress (t, p))
        self._p0 = None           # first whole-job progress (t, p)
        self.planned_s = None     # the whole job's own estimate, when it has one (queue items, Do it all)
        self.after_eta_s = 0.0    # what follows a training's own eta (export, compare, cadence)
        self.plan_min = None      # the estimate behind planned_s, by step ({prepare, train, compare, total} minutes)
        self._left = None         # the last time left said (value, t): it never climbs fast (P8-3)
        self.stage_est = {}       # {stage: seconds} the job's own estimate of a stage still to come (the one-shot's
                                  # training), over that stage's typical length (rc-fix7: "about 5 min" before a 2 h training)
        # drill into a running job (1.3): the job as steps, Deep Cover's facts and a short log (the job sheet reads them)
        self.steps: list[dict] = []   # [{id, part, label, state: next|now|done|skipped|failed, est_s, took_s, sub}]
        self.part = None              # the part a step named by its key alone belongs to ("voice:Plankton")
        self.engine: dict = {}        # Deep Cover's facts, by step: {"song": {...}, "check": {...}, "train": {...}}
        self.log: list[dict] = []     # the last LOG_N lines worth keeping: [{i, at, text}]
        self._step_t = None           # (the running step's id, when it started)
        self._dirty = set()           # what the next event carries: "steps", "engine", ("log", line number)
        self._log_i = 0

    def push(self, **ev):
        with self.cond:
            ev.setdefault("state", self.state)
            ev.setdefault("at", round(time.time(), 1))   # when it was said: the snapshot counts down from it
            if not ev.get("final"):
                self._time_left(ev)
            self._attach(ev)
            self.events.append(ev)
            self.cond.notify_all()

    # ------------------------------------------------------------ steps, engine facts and the log (drill-in, 1.3)

    def _sid(self, key: str, part: str | None = None) -> str:
        part = part if part is not None else self.part
        return f"{part}/{key}" if part else key

    def _find(self, sid: str):
        return next((s for s in self.steps if s["id"] == sid), None)

    def _now_step(self):
        return next((s for s in self.steps if s["state"] == "now"), None)

    def running_step(self) -> dict | None:
        """The step running now (a copy), or None."""
        with self.cond:
            s = self._now_step()
            return dict(s) if s else None

    def plan_steps(self, steps: list[dict]):
        """Say the job's steps before they run: [{key, part, label, est_s, sub?}]. A step that exists already keeps its
        state and time (said again with a new estimate or label, it takes them)."""
        with self.cond:
            for s in steps:
                sid = self._sid(s["key"], s.get("part"))
                old = self._find(sid)
                if old:
                    old.update({k: s[k] for k in ("label", "est_s", "sub") if s.get(k) is not None})
                    continue
                self.steps.append({"id": sid, "part": s.get("part", self.part), "label": s["label"], "state": "next",
                                   "est_s": _secs(s.get("est_s")), "took_s": None, "sub": s.get("sub")})
            self._dirty.add("steps")

    def step(self, key: str, label: str | None = None, part: str | None = None, est_s: float | None = None):
        """This step runs now (the one before it is done). A step not planned is added after its part's last step."""
        now = time.time()
        with self.cond:
            sid = self._sid(key, part)
            cur = self._now_step()
            if cur is not None and cur["id"] == sid:
                return
            if cur is not None:
                self._close(cur, "done", now)
            s = self._find(sid)
            if s is None:
                s = {"id": sid, "part": part if part is not None else self.part, "label": label or key, "state": "next",
                     "est_s": _secs(est_s), "took_s": None, "sub": None}
                at = max((i for i, x in enumerate(self.steps) if x["part"] == s["part"]), default=len(self.steps) - 1)
                self.steps.insert(at + 1, s)
            if label:
                s["label"] = label
            if est_s is not None:
                s["est_s"] = _secs(est_s)
            s["state"] = "now"
            self._step_t = (sid, now)
            self._dirty.add("steps")

    def step_done(self, sub: str | None = None):
        """The running step is done; sub: one plain line of what came of it."""
        with self.cond:
            cur = self._now_step()
            if cur is not None:
                self._close(cur, "done", time.time())
                if sub:
                    cur["sub"] = sub
                self._dirty.add("steps")

    def step_say(self, key: str, sub: str | None = None, part: str | None = None, label: str | None = None,
                 est_s: float | None = None):
        """A step's line of what came of it (or its label, or its estimate), whatever its state."""
        with self.cond:
            s = self._find(self._sid(key, part))
            if s is None:
                return
            if sub is not None:
                s["sub"] = sub
            if label:
                s["label"] = label
            if est_s is not None:
                s["est_s"] = _secs(est_s)
            self._dirty.add("steps")

    def steps_skip(self, part: str | None = None, but: tuple = ()):
        """The part's steps still to come won't run (the voice was found, so nothing is trained): said as skipped."""
        part = part if part is not None else self.part
        with self.cond:
            for s in self.steps:
                if s["part"] == part and s["state"] == "next" and s["id"] not in {self._sid(k, part) for k in but}:
                    s["state"] = "skipped"
                    self._dirty.add("steps")

    def _close(self, s: dict, state: str, now: float):
        s["state"] = state
        if self._step_t and self._step_t[0] == s["id"]:
            s["took_s"] = round(now - self._step_t[1], 1)
            self._step_t = None

    def facts(self, part: str, **kw):
        """Deep Cover's facts for one part of the job (the engine block): merged into what it said before."""
        with self.cond:
            new = {**self.engine.get(part, {}), **{k: v for k, v in kw.items() if v is not None}}
            if new != self.engine.get(part):   # (said again unchanged, every batch of a training: nothing to send)
                self.engine[part] = new
                self._dirty.add("engine")

    def note(self, text: str):
        """A line for the job's log that stays (a source kept, one left out and why), apart from the progress lines."""
        with self.cond:
            self._log_add(str(text), keep=True)

    def _log_add(self, text: str, keep: bool = False):
        """Progress lines that only move on (a percentage, an epoch number, the same source further along) update the
        last line instead of adding one, so the log keeps what happened rather than every tick."""
        text = text.strip()[:LOG_TEXT]
        if not text:
            return
        key = _log_key(text)
        last = self.log[-1] if self.log else None
        if any(x["text"] == text for x in self.log[-3:]):   # (said again after a note in between: once is enough)
            return
        if last is not None and not keep and not last.get("keep") and last["key"] == key:
            last.update(text=text, at=round(time.time(), 1))
        else:
            self._log_i += 1
            last = {"i": self._log_i, "at": round(time.time(), 1), "text": text, "key": key, "keep": keep}
            self.log.append(last)
            del self.log[:-LOG_N]
        self._dirty.add(("log", last["i"]))

    def log_lines(self) -> list[dict]:
        return [{"i": x["i"], "at": x["at"], "text": x["text"]} for x in self.log]

    def _attach(self, ev: dict):
        """The drill-in's data on an event (under self.cond): the steps (plan_steps; "steps" is Do it all's count) and the
        facts whole when they changed, the log lines added or updated since the event before, and the running step's id
        and time left on every event."""
        msg = ev.get("message")
        if msg and not ev.get("final") and ev.get("stage") != "queued":
            self._log_add(msg)
        if "steps" in self._dirty:
            ev["plan_steps"] = [dict(s) for s in self.steps]
        if "engine" in self._dirty:
            import copy
            ev["engine"] = copy.deepcopy(self.engine)
        lines = {d[1] for d in self._dirty if isinstance(d, tuple)}
        if lines:
            ev["log"] = [{"i": x["i"], "at": x["at"], "text": x["text"]} for x in self.log if x["i"] in lines]
        self._dirty.clear()
        cur = self._now_step()
        if cur is not None and not ev.get("final"):
            ev["sid"] = cur["id"]
            left = self._step_left(cur, ev, time.time())
            if left is not None:
                ev["step_left"] = left

    def _step_left(self, s: dict, ev: dict, now: float) -> float | None:
        """The running step's own time left: a training's own eta, else its progress within the step weighed against
        its estimate (measured takes over from halfway, as a stage's does), else the estimate counted down."""
        if ev.get("eta") is not None and s["id"].endswith("train"):
            return round(max(0.0, float(ev["eta"])), 1)
        el = now - self._step_t[1] if self._step_t and self._step_t[0] == s["id"] else 0.0
        est, f = s.get("est_s"), ev.get("step_frac")
        if f is not None and 0.05 < f < 1 and el > 2:
            meas = el / f * (1 - f)
            if not est:
                return round(meas, 1)
            w = min(1.0, max(0.0, (f - 0.05) / 0.45))
            return round(w * meas + (1 - w) * max(est * (1 - f), est - el, 0.0), 1)
        if est:
            return round(max(0.0, est - el), 1)
        return None

    def _time_left(self, ev: dict):
        """Every progress event gets total_left (seconds), unless the job already said: from its own eta, else
        extrapolated from its progress so far (+ the typical length of the stages still to come)."""
        now = time.time()
        if self.started is None:
            self.started = now
        stage = ev.get("stage")
        if stage and (self._stage is None or self._stage[0] != stage):
            if self._stage is not None:
                self.stage_secs[self._stage[0]] = now - self._stage[1]
            self._stage = (stage, now, None)
        if ev.get("total_left") is not None:   # said by the job itself: what the next one is held to (rc-eta T2: the first
            self._left = (float(ev["total_left"]), now)   # training eta, with nothing said before, went up 29 min)
            return
        if ev.get("left_est") is not None:   # a step that knows its own remaining work (rc-fix3: Do it all's preparation)
            # (new_work: work found mid-step, a model download: measured, so the time left may rise for it)
            ev["total_left"] = self._said(max(0.0, float(ev.pop("left_est"))), now, rise=bool(ev.pop("new_work", False)))
            return
        if ev.get("eta") is not None:   # (new_work: a training run on past its plan: its epochs added, said at once)
            ev["total_left"] = self._said(ev["eta"] + (self.after_eta_s or 0.0), now, rise=bool(ev.pop("new_work", False)))
            return
        p = ev.get("frac", ev.get("fraction"))
        if p is None or p < 0:
            return
        if p >= 1 and (not STAGES.get(self.kind) or stage == STAGES[self.kind][-1]):
            ev["total_left"] = 0.0   # all done but the saving
            return
        if p >= 1:
            return
        order = STAGES.get(self.kind)
        if order and stage in order:   # per-stage progress: this stage's left + the typical later stages
            name, t0, first = self._stage
            if first is None and p > 0:
                self._stage = (name, t0, (now, p))
                first = self._stage[2]
            left, own = None, self.stage_est.get(stage)
            if own:   # the job's own estimate leads (rc-polish1): the song step's quick download (0.02 -> 0.38 in 10 s)
                # extrapolated to 17 s for a 70 s separation. Measured progress takes over from halfway
                el = now - t0
                plan_left = max(own * (1 - p), own - el, 0.0)
                w = min(1.0, max(0.0, (p - 0.4) / 0.5))
                left = w * (el / p * (1 - p)) + (1 - w) * plan_left if p > 0.05 else plan_left
            elif first and p - first[1] > 0.01 and now - first[0] > 2:
                left = (now - first[0]) * (1 - p) / (p - first[1])
            elif typical(self.kind, stage):
                left = max(0.0, typical(self.kind, stage) - (now - t0))
            later = [self.stage_est.get(x) or typical(self.kind, x) for x in order[order.index(stage) + 1:]]
            if left is not None and all(x is not None for x in later):
                ev["total_left"] = round(left + sum(later), 1)
            return
        if self._p0 is None and p > 0:
            self._p0 = (now, p)
        left = None
        if self.planned_s:   # the whole job's estimate first, its measured progress taking over as it goes
            el = now - self.started
            plan_left = max(self.planned_s * (1 - p), self.planned_s - el, 0.0)
            w = min(1.0, max(0.0, (p - 0.05) / 0.45))
            left = w * (el / p * (1 - p)) + (1 - w) * plan_left if p > 0.05 else plan_left
        elif self._p0 and p - self._p0[1] > 0.01 and now - self._p0[0] > 2:
            left = (now - self._p0[0]) * (1 - p) / (p - self._p0[1])
        elif typical(self.kind):
            left = max(0.0, typical(self.kind) - (now - self.started))
        if left is not None:
            ev["total_left"] = self._said(left, now)

    def _said(self, left: float, now: float, rise: bool = False) -> float:
        """Time left as said: it counts down, and rises at most 5 % a minute (P8-3: 766 s -> 4817 s in two minutes
        while one step's progress restarted). rise: measured new work (a model download found mid-step) is said as it is."""
        if self._left is not None and not rise:
            v, t = self._left
            dt = max(0.0, now - t)
            left = min(left, max(0.0, v - dt) + max(5.0, v * 0.05 * dt / 60.0))
        self._left = (left, now)
        return round(max(0.0, left), 1)

    def finish(self, state: str, **ev):
        """The job's last event. An error's says `plain`: True for a sentence written for the user (a job that ends itself
        with one, or a ModelError's; jobs.fail), False for an unexpected error."""
        if state == "error":
            ev.setdefault("plain", True)
        with self.cond:
            self.state = state
            self.ended = time.time()
            if self._stage is not None:
                self.stage_secs[self._stage[0]] = self.ended - self._stage[1]
            cur = self._now_step()   # the step running at the end: done, or the one that failed (paused: it stays lit)
            if cur is not None and state in ("done", "error"):
                self._close(cur, "done" if state == "done" else "failed", self.ended)
                self._dirty.add("steps")
            if state == "done":   # a step it never needed (a cover from stems kept): not left saying it's still to come
                for s in self.steps:
                    if s["state"] == "next":
                        s["state"] = "skipped"
                        self._dirty.add("steps")
            if state == "error" and ev.get("message"):
                self._log_add(str(ev["message"]), keep=True)
        self.push(state=state, final=True, **ev)
        _eta_learn(self)

    @property
    def finished(self):
        return self.state in ("done", "error", "cancelled", "paused")

    def snapshot(self, log: bool | None = None) -> dict:
        """The job's latest progress in one small dict (GET /api/jobs): the page's fallback when its event stream
        stalls, how it finds running work after a reload, and SafeHouse's job list.
        log: carry the job's log lines (default: while it runs; /api/jobs also asks for the one that ended last)."""
        with self.cond:
            evs = list(self.events)
            steps = [dict(s) for s in self.steps]
            import copy
            engine = copy.deepcopy(self.engine)
            lines = self.log_lines() if (not self.finished if log is None else log) else None
        snap = self._snap(evs)
        if steps:
            snap["plan_steps"] = steps
            cur = next((s for s in steps if s["state"] == "now"), None)
            last = evs[-1] if evs else {}
            if cur is not None and not last.get("final"):   # the running step's own fields, from its own events only
                for ev in reversed(evs[-60:]):
                    if ev.get("sid") != cur["id"]:
                        break
                    for k in STEP_FIELDS:
                        if ev.get(k) is not None:
                            snap.setdefault(k, ev[k])
                snap["sid"] = cur["id"]
                if snap.get("step_left") is not None and last.get("at"):
                    snap["step_left"] = counted_down(snap["step_left"], time.time() - last["at"])
        if engine:
            snap["engine"] = engine
        if lines is not None:
            snap["log"] = lines
        if CURRENT[0] is self:   # graphics memory while it runs (the job sheet's Engine block), not only at its end
            from . import gpu as G
            a = G.alloc_gb()
            snap["gpu_now_gb"], snap["gpu_peak_now_gb"] = (a[0] if a else None), G.peak_gb()
        return snap

    def _snap(self, evs: list) -> dict:
        last = evs[-1] if evs else {}
        ref = evs[-2] if last.get("final") and len(evs) > 1 else last   # a finished job: how far it got
        stage = ref.get("stage")
        snap = {"id": self.id, "kind": self.kind, "state": self.state, "title": self.title or (self.resume_spec or {}).get("label"),
                "project": self.project or (self.resume_spec or {}).get("project"), "created": round(self.created, 1),
                "ended": round(self.ended, 1) if self.ended else None, "pausing": self.pausing, "stage": stage,
                "retry": self.state == "error" and self.retry_req is not None,
                "message": last.get("message") or last.get("label") or last.get("note"), "events": len(evs),
                "next": last.get("next") if last.get("final") else None,
                "target": getattr(self, "target", None),   # what a job works on, as data ({kind, name, display}): no title parsing
                "gpu_peak_gb": getattr(self, "gpu_peak_gb", None), "gpu_alloc_gb": getattr(self, "gpu_alloc_gb", None),
                "gpu_start_gb": getattr(self, "gpu_start_gb", None)}
        # the newest value of each progress field within the current stage (some events carry only a note)
        said_at = None
        for ev in reversed(evs[-40:]):
            if ev.get("stage") != stage and not ev.get("final"):
                break
            if ev.get("total_left") is not None and "total_left" not in snap:
                said_at = ev.get("at")
            for k in ("frac", "fraction", "epoch", "epochs", "eta", "total_left", "stage_left", "index", "of", "elapsed",
                      "step", "step_n", "steps", "waits_for", "download"):
                if ev.get(k) is not None:
                    snap.setdefault(k, ev[k])
        if snap.get("total_left") is not None and said_at and not last.get("final"):
            snap["total_left"] = counted_down(snap["total_left"], time.time() - said_at)
        frac, fraction = snap.pop("frac", None), snap.pop("fraction", None)
        snap["progress"] = frac if frac is not None else fraction
        plan = next((ev["plan"] for ev in reversed(evs) if isinstance(ev.get("plan"), dict)), None)
        if plan and self.kind == "auto":   # the one-shot: its request and what it chose
            name = lambda v, k: v.get(k) if isinstance(v, dict) else v
            snap["title"] = snap["title"] or plan.get("request")
            vid = name(plan.get("voice"), "name")
            snap["plan"] = {"request": plan.get("request"), "song": name(plan.get("song"), "title"), "voice": vid}
            if vid:   # ids stay in the data; this is what the strip and the drawer show (the plan carries it)
                snap["plan"]["voice_display"] = name(plan.get("voice"), "display") or vid
        if last.get("final"):
            snap["final"] = {"state": last.get("state"), "message": last.get("message")}
            if last.get("state") == "error":
                snap["final"]["plain"] = bool(last.get("plain"))
            # the voice a training made (Do it all: voice=; a queue item: its result), so the page needn't look it up
            res = last.get("result")
            voice = last.get("voice") or (res.get("voice") if isinstance(res, dict) else None)
            if voice:
                snap["voice"] = voice
        return snap


class _Jobs(dict):
    """JOBS: every job by id. A phone's job is counted from the moment it's made (_MADE) until it's here."""

    def __setitem__(self, k, v):
        super().__setitem__(k, v)
        _MADE.pop(k, None)

    def update(self, *a, **kw):
        for k, v in dict(*a, **kw).items():
            self[k] = v


JOBS: dict[str, Job] = _Jobs()
GPU_QUEUE: "queue.Queue[tuple[Job, callable]]" = queue.Queue()
START_GATES: list = []   # gate(job): called before a queued GPU job starts and may wait (the game pause asks first)
CURRENT: list = [None]   # the job the GPU worker is running now (the game pause asks only about real GPU work)
STATUS = {"models": "starting", "gpu": None, "vram_gb": None, "started": time.time()}
PORT = None   # the port this server listens on (set at startup): a test server keeps its own queue file


def gpu_worker():
    """Single thread that owns the GPU: warm-up first, then queued jobs."""
    from .gpu import MODELS
    try:
        import torch
        if torch.cuda.is_available():
            STATUS["gpu"] = torch.cuda.get_device_name(0)
            STATUS["vram_gb"] = round(torch.cuda.get_device_properties(0).total_memory / 2**30)
            from . import lowprofile
            lowprofile.apply()   # Low profile's cap, when it's on (STATUS gpu_limit_gb says the server's share)
        # Which torch build this install expects ([gpu].backend; the installer writes it). Never fall back to the
        # CPU silently when a GPU build was expected (a cover would take ages, training hours): say what's wrong instead.
        want = CONFIG["gpu"].get("backend", "rocm")
        from . import gpu
        have = gpu.build()
        STATUS["backend"] = have
        if have != want:
            names = {"rocm": "AMD's ROCm build", "cuda": "the NVIDIA CUDA build", "cpu": "the CPU-only build"}
            STATUS["gpu_problem"] = (f"UnderCover's PyTorch ({torch.__version__}) isn't {names[want]}, so the GPU can't be "
                                     "used. Something reinstalled torch; run setup again to restore it.")
        elif have == "cpu":
            STATUS["cpu_mode"] = True   # no supported GPU: covers work but slowly; training is refused (trainer.py)
        elif not torch.cuda.is_available():
            STATUS["gpu_problem"] = ("The graphics card isn't available. Check Device Manager → Display adapters (it may be "
                                     "disabled or showing an error after a crash), update the graphics driver or restart the "
                                     "PC if needed, then restart UnderCover.")
        if STATUS.get("gpu_problem"):
            STATUS["models"] = "error: " + STATUS["gpu_problem"]   # the loop below keeps running, refusing jobs
        elif CONFIG["ui"]["preload_models"]:
            from . import setup_models
            from .separate import SEP, SEPARATOR_SIZE, fetch_model
            # the first start fetches every model a first cover or one-shot uses (rc-fix4: the backing-vocal model came
            # mid-cover, 913 MB behind "Separating vocals"): the vocal, de-reverb and backing-vocal separation models and
            # the conversion models, about 3 GB, once. The status says how far (models_progress) and how much (models_mb).
            first = [SEP["vocal_model"], SEP["dereverb_model"], SEP["karaoke_model"]]
            todo = setup_models.missing({**setup_models.FILE_SIZES,
                                         **{k: n for k, n in SEPARATOR_SIZE.items() if k in {f"separator/{m}" for m in first}}})
            STATUS["first_run"] = bool(todo)
            if todo:
                STATUS["models_mb"] = round(sum(todo.values()) / 1e6)
            STATUS["models"] = "loading"
            fetched = threading.Event()

            def watch():
                while not fetched.wait(0.5):
                    share = round(min(0.99, setup_models.fetched_share(todo)), 3)
                    if not fetched.is_set():
                        STATUS["models_progress"] = share
            watcher = threading.Thread(target=watch, daemon=True, name="models-progress")
            if todo:
                STATUS["models_progress"] = 0.0
                watcher.start()
            try:
                for m in first[1:]:   # downloaded only (loaded when a cover needs them)
                    try:
                        fetch_model(m)
                    except Exception as e:   # noqa: BLE001 - a cover fetches it then, and says so
                        print(f"Couldn't download {m} at the first start ({type(e).__name__}: {e}).", flush=True)
                MODELS.separator._get(SEP["vocal_model"])
                MODELS.converter
            finally:
                fetched.set()
                if watcher.is_alive():
                    watcher.join(5)   # (its last value must not land after the pop)
                STATUS.pop("models_progress", None)
        if not STATUS.get("gpu_problem"):
            STATUS["models"] = "ready"
    except Exception as e:  # warm-up failure shouldn't kill the server; the job will report it
        STATUS["models"] = "error: " + friendly(e, "loading models")
    deferred: set = set()
    while True:
        _take_one(deferred)


DEFER_REST_S = 2.0   # the GPU worker's rest once every queued job has been looked at and none fits Low profile's cap


def _take_one(deferred: set):
    """The GPU worker's one turn: the next queued job runs, or (it doesn't fit Low profile's cap) goes to the back of
    the queue. deferred: the ids put back since a job last ran; once every queued job is among them, the worker rests
    DEFER_REST_S before looking again (two or more waiting jobs once went round a million times in 2 s, each look
    enumerating processes and reading files: the maintainers' notes, bug hunt 2026-11-08)."""
    job, fn = GPU_QUEUE.get()
    try:
        for gate in START_GATES:
            gate(job)
        CURRENT[0] = job
        from . import gpu as G, lowprofile
        go = lowprofile.before_job(job)   # (Low profile: freed, the whole limit for a training, a fit check)
        if go is None:   # doesn't fit the cap (said): to the back of the queue, the jobs behind it run; looked at again
            CURRENT[0] = None
            deferred.add(job.id)
            GPU_QUEUE.put((job, fn))
            if len(deferred) >= GPU_QUEUE.qsize():   # (a whole pass and nothing fits: no spinning)
                deferred.clear()
                time.sleep(DEFER_REST_S)
            return
        deferred.clear()   # (something runs or ends: what fits may change, the waiting jobs are looked at afresh)
        if go is False:
            job.finish("cancelled", message="Cancelled.")
            CURRENT[0] = None
            return
        G.reset_peak()
        job.gpu_start_gb = (G.alloc_gb() or (None,))[0]   # what was already held when it started (models from before)
        try:
            run_job(job, fn)
        finally:
            CURRENT[0] = None
            job.gpu_peak_gb = G.peak_gb()   # the most graphics memory this job held (Low profile's measure)
            job.gpu_alloc_gb = (G.alloc_gb() or (None, None))[1]   # of it, the most in tensors (the rest is cache)
            lowprofile.after_job(job)
    except BaseException as e:   # never let the only GPU thread die: later jobs would wait forever
        deferred.discard(job.id)   # (it's gone from the queue: it mustn't count toward a whole pass)
        try:
            job.finish("error", message=f"Something went wrong ({e.__class__.__name__}).", plain=False)
        except Exception:
            pass


def serve_between(before=None):
    """A training's Control.service: covers queued meanwhile run between its steps (its models stay loaded). Not under
    Low profile: the training holds the cap, and a cover beside it would run out of it; they wait for its end.
    before(): called before each job runs (a training says "paused for a cover")."""
    from . import lowprofile
    if lowprofile.on():
        return
    while not GPU_QUEUE.empty():
        try:
            other, fn = GPU_QUEUE.get_nowait()
        except Exception:   # noqa: BLE001
            return
        if before is not None:
            before()
        run_job(other, fn)


def for_someone(job: "Job") -> bool:
    """Whether a job may still run for whom it was made: the owner's and the PC's own always, a guest's only while
    its mark is a person's on this PC (core/remote.py). A record that can't be read lets no guest's job run."""
    by = job.by
    if by is None:
        return True
    try:
        from . import remote
        return by in remote.current_marks()
    except Exception:   # noqa: BLE001 - not knowing is a no
        return False


def drop_strays() -> list:
    """Ask every job made for a guest who is no longer a person here to stop: the waiting ones end when their turn
    comes, the running one at its next look (as Cancel does). -> their ids. Called once Remote's record has changed
    and its lock is let go (a person removed, the PC unlinked): never while Remote's lock is held."""
    with _CAP_LOCK:
        every = list({**_MADE, **dict(JOBS)}.values())
    gone = []
    for j in every:
        if not j.finished and not for_someone(j):
            j.cancel = True
            gone.append(j.id)
    return gone


def run_job(job: "Job", fn):
    """Run one queued GPU job (also called between training steps, so covers don't wait for training)."""
    if STATUS.get("gpu_problem"):
        job.finish("error", message=STATUS["gpu_problem"])
        return
    from . import storage
    low = storage.low_work_space()   # (separations, conversions and trainings write GBs where the working files,
    if low:                          # covers and voices are: failing halfway leaves partial files)
        job.finish("error", message=f"Only {low[1] / 1e9:.1f} GB free on drive {low[0]}. "
                                    "Free some space (Library → Clean up) and try again.")
        return
    if job.cancel or not for_someone(job):   # (made for a guest who has been removed since: it never starts)
        job.finish("cancelled", message="Cancelled.")
        return
    if storage.MOVING:   # SafeHouse is moving UnderCover's files: nothing may read or write them meanwhile
        job.finish("error", message=storage.MOVING_WHY)
        return
    from . import worklist
    if job.kind in worklist.PAUSABLE and job.kind not in worklist.PARTLY_PAUSABLE and (job.pausing or worklist.held()):
        job.finish("paused", message="Voice work is paused (top of the page). Resume starts it.")
        worklist.remember(job)
        return
    if job.kind in worklist.PARTLY_PAUSABLE and worklist.held():
        job.pausing = True   # e.g. a one-shot still makes its cover, but sets aside any voice training
    with job.cond:
        job.state = "running"
    for attempt in (1, 2):
        try:
            outer, RUNNING.job = getattr(RUNNING, "job", None), job   # (a training runs other jobs between its steps, on its thread)
            try:
                fn(job)
            finally:
                RUNNING.job = outer
        except Cancelled:
            job.finish("cancelled", message="Cancelled.")
        except Exception as e:
            if type(e).__name__ == "Paused":   # Pause at the top of the page
                if not job.finished:
                    job.finish("paused", message="Paused. Resume (top of the page) continues where it stopped.")
                worklist.remember(job)   # its resume point (before 2026-10-11 this returned first: Resume did nothing)
                return
            # Out of GPU memory: free what UnderCover holds (cached voices, allocator cache) and try once more.
            # Separations are cached, so the retry picks up where it was; mostly hits smaller cards or a game open.
            from . import lowprofile
            if attempt == 1 and _is_oom(e) and lowprofile.on() and type(e).__name__ != "WorkerError":
                # under Low profile's cap: the kind needs more than the cap allowed. Remember that, free everything, and
                # wait for the cap to lift (off, or a higher limit) before the one retry: never an error for the user
                from . import gpu
                kind = lowprofile.kind_of(job)
                lowprofile.learn_from_oom(kind, (gpu.alloc_gb() or (None, None))[1], lowprofile.server_limit_gb())
                gpu.free()
                gpu.release("train")
                if not lowprofile.wait_to_fit(job, kind):
                    job.finish("cancelled", message="Cancelled.")
                    return
                job.push(stage=(job.events[-1].get("stage") if job.events else "") or "converting",
                         message="Low profile's share of the card ran out; trying again")
                continue
            if attempt == 1 and _is_oom(e) and job.kind in ("cover", "preview", "auto"):
                from . import gpu
                gpu.free()
                job.push(stage=(job.events[-1].get("stage") if job.events else "") or "converting",
                         message="The GPU ran out of memory; freed some and trying again")
                continue
            fail(job, e, job.events[-1].get("stage", "") if job.events else "")
        if job.state == "paused":
            worklist.remember(job)
        return


def _is_oom(e: Exception) -> bool:
    return type(e).__name__ == "OutOfMemoryError" or "out of memory" in str(e).lower()
