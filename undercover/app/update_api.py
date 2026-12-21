"""Check for updates, update in place (core/update.py): the System room's UnderCover row and the Settings switch. All of it
is the PC's: refused for phones, "never" from afar (app/phone_api.ROUTES).

    GET  /api/update             -> state: {version, auto, checked, offer {version, date, notes, size, min_from}, checking,
                                    fetching, armed, error, can_install, why_not, by_hand, last, keys}
    POST /api/update/check       Check now (at most once a minute) -> state
    POST /api/update/settings    {auto}: Check for updates on or off -> state
    POST /api/update/install     {when: "now" | "idle" | "anyway"} -> state. The version, the installer and its hash come
                                 from this server's own verified state; the body says only when. "now" while something
                                 is being made: 409 (the page offers "Update when this finishes", "idle"). "anyway":
                                 go ahead when the running version's own installer couldn't be fetched (no way back).
    POST /api/update/cancel      an armed "when this finishes" is called off -> state
"""
import threading
import time

from ..core import update
from ..core.update import UpdateError

WHENS = ("now", "idle", "anyway")
IDLE_POLL_S = 10


def handle(h, method: str, p: str) -> bool:
    if not p.startswith("/api/update"):
        return False
    if method == "GET" and p == "/api/update":
        h._json(update.state())
        return True
    if method != "POST" or p not in ("/api/update/check", "/api/update/settings", "/api/update/install", "/api/update/cancel"):
        return False
    b = h._body()
    try:
        if p == "/api/update/check":
            update.check_now()
        elif p == "/api/update/settings":
            update.set_auto(bool(b.get("auto")))
        elif p == "/api/update/cancel":
            with update._LOCK:
                update._S["armed"] = False
        else:
            when = b.get("when")
            if when not in WHENS:
                return h._error("Say when: now, or when this finishes.") or True
            err = install(when)
            if err:
                h._json({**update.state(), "error": err[0]}, err[1])
                return True
    except UpdateError as e:
        h._json({**update.state(), "error": str(e)}, 400)
        return True
    h._json(update.state())
    return True


def _busy() -> list:
    from . import server
    return server._unfinished_work()


def install(when: str):
    """(error, status) or None when the update is under way (or armed for when the work finishes)."""
    ok, why = update.can_install()
    if not ok:
        return why, 400
    o = update.offer()
    if not o:
        return "There's no update to install. Check again first.", 400
    st = update.state()
    if st.get("by_hand"):
        return f"This version is too old to update itself. Download {o['version']} from its release page.", 400
    with update._LOCK:
        if update._S["fetching"]:
            return None
        busy = _busy()
        title = (busy[0].title or "").strip()[:80] if busy else ""
        if busy and when == "now":
            return (f"\u201c{title}\u201d is still being made." if title else "Something is still being made."), 409
        update._S["armed"], update._S["waiting_for"] = bool(busy), title
        update._S["fetching"] = not busy
    if busy:
        threading.Thread(target=_when_idle, args=(when,), daemon=True, name="update-armed").start()
    else:
        threading.Thread(target=_go, args=(when,), daemon=True, name="update").start()
    return None


def _when_idle(when: str):
    while True:
        time.sleep(IDLE_POLL_S)
        with update._LOCK:
            if not update._S["armed"]:
                return
            if _busy():
                continue
            update._S["armed"], update._S["fetching"] = False, True
        return _go(when)


def _go(when: str):
    """Fetch and check both installers, then pause voice work (it resumes in the new version), start the helper and
    quit the way Quit does."""
    from ..core import worklist
    from ..core.doctor import log
    from . import server
    try:
        prep = update.prepare()
        back = prep.get("back") or {}
        if back.get("error") and when != "anyway":
            raise UpdateError(f"The installer of this version couldn't be fetched, so it couldn't be put back if the update "
                              f"failed ({back['error']}). Update anyway?")
        if worklist.active():
            worklist.pause_all()
            t0 = time.time()
            while worklist.active() and time.time() - t0 < 180:
                time.sleep(1)
        if not server._wait_late_work() or _busy():
            raise UpdateError("Something new started first. The update waits; try again when it's done.")
        with update._LOCK:
            update._S["handing"] = prep["to"]   # (the page's last word before the server goes)
        update.start(prep, server.jobs.PORT)
        log(f"update: {update.VERSION} -> {prep['to']}: the helper started; quitting")
        server.SERVER.shutdown()
    except UpdateError as e:
        log(f"update: {e}")
        with update._LOCK:
            update._S["error"], update._S["handing"] = str(e), None
    except Exception as e:   # noqa: BLE001 - said, never a crash of the server
        log(f"update: {type(e).__name__}: {e}")
        with update._LOCK:
            update._S["error"], update._S["handing"] = f"The update couldn't start ({type(e).__name__}).", None
    finally:
        with update._LOCK:
            update._S["fetching"] = False
