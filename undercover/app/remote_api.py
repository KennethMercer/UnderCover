"""Remote, on the server (the maintainers' notes, Remote): the connector's life, the routes of Remote's card, and what
is said on the PC about things done from afar. core/remote.py is the record, core/remotelink.py the connection.

    GET  /api/remote                 its state: on, linked, the host, the people and their devices, the connection,
                                     what was done from afar lately (PC; the owner from afar)
    POST /api/remote                 {on}: Remote on or off (PC only: off, nothing connects out to the relay)
    POST /api/remote/link            Link to Discord: a link (and its QR) that makes whoever opens it and signs in the
                                     owner, for 10 minutes, once (PC only)
    POST /api/remote/unlink          Unlink: everyone dropped, a new identity next time (PC only)
    POST /api/remote/rights          {on}: the owner's full rights from afar (off from anywhere; on at the PC only)
    POST /api/remote/device-code     Add a device: a link for one more device of the SAME account. At the PC: {sub}
                                     (default the owner). From afar: one's own account only.
    POST /api/remote/remove-device   {id, cascade}: cascade also removes every device and person it added
    POST /api/remote/remove-person   {sub}
    POST /api/remote/may-add         {sub, on}: may this person add their own devices
    POST /api/remote/invite          {label}: a link that makes whoever opens it and signs in a guest here, for a day,
                                     once (the PC, or the owner from afar with full rights). Refused until sharing
                                     is part of a release (core/remote.SHARING)
    POST /api/remote/ask             {id, number}: a new browser asks to be added, and this is the number it shows (the PC,
                                     or the owner from afar with full rights): right, and it is one of the owner's devices
    POST /api/remote/ask-no          It isn't me: every browser that asks is dropped, and none may ask until ask-allow
    POST /api/remote/ask-allow       new browsers may ask again
    POST /api/remote/cancel-invite   {id}: an invite that is still out, or all of them with no id
    POST /api/remote/site            {site}: which of the relay's sites this PC's links lead to (PC only)
    POST /api/remote/name            {name}: what this PC is called on its people's screens (nothing: the machine's
                                     name); the PC, or the owner from afar

Nothing done from afar can take the PC's own control away: at the PC every route here works with no device key.
"""
import threading
import time
from collections import deque

from ..core import jobs, qr, remote, remotelink
from ..core.doctor import log as doctor_log
from ..core.remote import RemoteError

LINK: list = [None]            # the connector (core/remotelink.Link), once setup() has run
NOTICES: deque = deque(maxlen=30)   # what was done from afar, newest last: {at, who, device, what}
SAID = [0]                     # how many there have been since UnderCover started (the tray and the page say new ones)
REFUSED: deque = deque(maxlen=20)   # when the last refused asks were written to the Doctor's log (at most 20 an hour)
SINCE = time.time()            # ... and when that was: a count from another run starts over
_LOCK = threading.Lock()


def setup(answer, version: str = ""):
    """answer(request): run one request that came through a session (server.RemoteHandler). The connector starts now
    if Remote is on, and whenever it is switched on."""
    with _LOCK:
        if LINK[0] is None:
            LINK[0] = remotelink.Link(answer, _heard, version)
    if remote.enabled():
        LINK[0].start()


def _heard(kind: str, info: dict):
    if kind == "enrolled":
        what = "became this PC's owner from afar (Link to Discord)" if info.get("new_owner") else "was added as a device"
        if info.get("new_guest"):   # (what the account calls itself, which is whatever its holder wants: said, never a check)
            theirs = f"their account calls itself {info['account']}" if info.get("account") else "their account gave no name"
            what = f"came in as a guest with an invite ({theirs})"
        announce(info, what, guest=info.get("sub") if info.get("new_guest") else None)
    elif kind == "asked":   # (the name is what the browser calls itself, and the account's is its holder's: said, never a check)
        doctor_log(f"Remote: a browser that calls itself {info['name']!r} asked to be added, signed in as {info.get('account') or 'the owner'!r}. "
                   "It waits ten minutes for its number.")
    elif kind == "ask-refused":
        now = time.time()
        if len(REFUSED) < REFUSED.maxlen or now - REFUSED[0] > 3600:
            REFUSED.append(now)
            doctor_log(f"Remote: a browser that calls itself {info['name']!r} asked to be added and was refused: {info['why']}")
    elif kind == "sites":
        doctor_log(f"Remote: the relay's site list wasn't taken ({info.get('why')}). The one this PC has stays.")


def announce(who: dict, what: str, guest=None):
    """Something done from afar: one line in the Doctor's log, and a notice the PC's page shows. guest: the person who
    just came in as a guest (their sub), so the notice can offer Remove."""
    label, device = who.get("label") or "someone", who.get("name") or "a device"
    doctor_log(f"From afar: {label}'s {device}: {what}.")
    with _LOCK:
        NOTICES.append({"at": time.time(), "who": label, "device": device, "what": what, **({"guest": guest} if isinstance(guest, str) and guest else {})})
        SAID[0] += 1


def said() -> dict:
    """For the PC's own status (the tray icon, the page in any room): how many things were done from afar since
    UnderCover started, and the newest."""
    with _LOCK:
        return {"n": SAID[0], "since": SINCE, "last": dict(NOTICES[-1]) if NOTICES else None}


def asking(afar: dict | None) -> list | None:
    """The browsers waiting to be added, for a page that may answer them: the PC's, or the owner's from afar with full
    rights. None for every other."""
    return remote.asks() if afar is None or afar.get("full") is True else None


def state(afar: dict | None = None) -> dict:
    link = LINK[0]
    with _LOCK:
        notices = list(NOTICES)
    return {**remote.public(), "offered": remote.offered(), "asks": asking(afar) or [],
            "link": link.status() if link is not None else {"state": "off", "text": "", "until": None, "sessions": []},
            "notices": notices}


def _poke(start: bool = False):
    link = LINK[0]
    if link is None:
        return
    if start:
        link.start()
    link.poke()


def _drop_work():
    """After anything that may have changed who is a person here (a person removed, a device removed with everyone
    it invited, the PC unlinked), with Remote's lock let go: the jobs made for anyone who is no longer a person here
    are asked to stop. What they finished stays on the PC, the owner's to keep or delete."""
    gone = jobs.drop_strays()
    if gone:
        try:   # (it runs after the route has answered: a log that can't be written must not follow that answer with an error)
            doctor_log(f"Remote: {len(gone)} job{'s' if len(gone) != 1 else ''} of someone no longer on this PC "
                       f"{'were' if len(gone) != 1 else 'was'} stopped ({', '.join(gone)}).")
        except Exception:   # noqa: BLE001 - the jobs were asked; only the line about it is lost
            pass


def handle(h, method: str, p: str) -> bool:
    if p != "/api/remote" and not p.startswith("/api/remote/"):
        return False
    try:
        _route(h, method, p)
    except RemoteError as e:
        h._error(str(e), e.status)
    finally:
        if method == "POST":   # whichever it was, and however it ended: one place, so a new way to lose a person can't forget it
            _drop_work()
    return True


def _route(h, method: str, p: str):
    afar = getattr(h, "afar", None)   # None: asked at the PC
    if p == "/api/remote" and method == "GET":
        return h._json(state(afar))
    if method != "POST":
        raise LookupError("Not found")
    b = h._body()
    link = LINK[0]
    if p == "/api/remote":
        if afar is not None:
            raise RemoteError("Remote is switched on and off at the PC.", 403)
        if b.get("on") and not remote.offered():
            raise RemoteError(remote.NOT_OFFERED_WHY, 409)
        remote.set_enabled(bool(b.get("on")))
        doctor_log("Remote: switched " + ("on." if b.get("on") else "off (nothing connects out to the relay)."))
        if not b.get("on") and link is not None:
            link.drop_all()
        _poke(start=bool(b.get("on")))
        return h._json(state(afar))
    if p == "/api/remote/link":
        if afar is not None:
            raise RemoteError("Linking is done at the PC.", 403)
        if not remote.offered():
            raise RemoteError(remote.NOT_OFFERED_WHY, 409)
        host = remote.chosen_host()   # (a test copy's staging switch; None in a release)
        got = remote.link_code(host if host is not None and host != remote.profile() else None)
        if not remote.enabled():
            remote.set_enabled(True)
        doctor_log("Remote: a link was made at the PC (10 minutes, one use).")
        _poke(start=True)
        return h._json({**state(afar), "url": got["url"], "until": got["until"], "qr": qr.svg(got["url"])})
    if p == "/api/remote/unlink":
        if afar is not None:
            raise RemoteError("Unlinking is done at the PC.", 403)
        if link is not None:
            link.drop_all()
        old = remote.unlink()
        doctor_log("Remote: unlinked at the PC. Everyone was dropped; the next link starts fresh.")
        if old is not None:   # tell the relay to forget the old name (best effort: it is useless without the key anyway)
            threading.Thread(target=remotelink.unregister, args=(old,), daemon=True, name="remote-unlink").start()
        _poke()
        return h._json(state(afar))
    if p == "/api/remote/rights":
        remote.set_full_rights(bool(b.get("on")), at_pc=afar is None)
        doctor_log("Remote: the owner's full rights from afar are " + ("on." if b.get("on") else "off."))
        if afar is not None:
            announce(afar, "switched off full rights from afar")
        return h._json(state(afar))
    if p == "/api/remote/device-code":
        if afar is not None:
            got = remote.device_code(afar["sub"], afar["id"])
            announce(afar, "made an Add a device link")
        else:
            owner = next((x["sub"] for x in remote.public()["people"] if x["owner"]), None)
            got = remote.device_code(str(b.get("sub") or owner or ""), "pc")
        return h._json({**state(afar), "url": got["url"], "until": got["until"], "qr": qr.svg(got["url"])})
    if p == "/api/remote/remove-device":
        gone = remote.remove_device(str(b.get("id") or ""), cascade=bool(b.get("cascade")))
        if link is not None:
            link.drop_devices(gone)
        if afar is not None:
            announce(afar, f"removed {len(gone)} device{'s' if len(gone) != 1 else ''}")
        else:
            doctor_log(f"Remote: {len(gone)} device{'s' if len(gone) != 1 else ''} removed at the PC.")
        return h._json({**state(afar), "removed": gone})
    if p == "/api/remote/remove-person":
        gone = remote.remove_person(str(b.get("sub") or ""))
        if link is not None:
            link.drop_devices(gone)
        if afar is not None:
            announce(afar, "removed a person")
        else:
            doctor_log("Remote: a person was removed at the PC.")
        return h._json({**state(afar), "removed": gone})
    if p == "/api/remote/site":
        if afar is not None:
            raise RemoteError("The site is chosen at the PC.", 403)
        remote.set_site(b.get("site") if isinstance(b.get("site"), str) and b.get("site") else None)
        doctor_log(f"Remote: this PC's links lead to {remote.site()}.")
        return h._json(state(afar))
    if p == "/api/remote/name":
        if afar is not None and not afar.get("owner"):
            raise RemoteError("Only the owner names this PC.", 403)
        remote.set_name(b.get("name"))
        if afar is not None:
            announce(afar, f"named this PC {remote.pc_name()}")
        else:
            doctor_log("Remote: this PC was named at the PC.")
        return h._json(state(afar))
    if p == "/api/remote/invite":
        if afar is not None and not afar.get("full"):   # (the gate's rule says so too)
            raise RemoteError("Inviting people from afar needs the owner's full rights.", 403)
        groups = b.get("groups") if isinstance(b.get("groups"), list) else ["make"]
        got = remote.invite_code(b.get("label"), groups, afar["id"] if afar is not None else "pc")
        if afar is None:
            doctor_log("Remote: an invite was made at the PC (a day, one use).")
        return h._json({**state(afar), "url": got["url"], "until": got["until"], "qr": qr.svg(got["url"])})
    if p in ("/api/remote/ask", "/api/remote/ask-no", "/api/remote/ask-allow"):   # (from afar: with full rights, which core/remote asks again)
        by = afar["id"] if afar is not None else "pc"
        where = f"on {afar['name']}" if afar is not None else "at the PC"
        if p == "/api/remote/ask-no":
            n = remote.refuse_asks(by)
            doctor_log(f"Remote: It isn't me, pressed {where}: {n} browser{'s' if n != 1 else ''} dropped, and none may ask until that is allowed again.")
        elif p == "/api/remote/ask-allow":
            remote.allow_asks(by)
            doctor_log(f"Remote: new browsers may ask to be added again ({where}).")
        else:
            try:
                got = remote.answer_ask(b.get("id"), b.get("number"), by)
            except RemoteError as e:
                if e.status == 403:
                    doctor_log(f"Remote: a number typed {where} for a new browser wasn't taken: {e}")
                raise
            announce(got, f"was added as a device (its number was typed {where})")
        return h._json(state(afar))
    if p == "/api/remote/cancel-invite":
        if afar is not None and not afar.get("owner"):
            raise RemoteError("Only the owner cancels an invite.", 403)
        n = remote.cancel_invite(b.get("id"))   # (no id: all of them)
        if afar is not None:
            announce(afar, f"cancelled {n} invite{'s' if n != 1 else ''}")
        else:
            doctor_log(f"Remote: {n} invite{'s' if n != 1 else ''} cancelled at the PC.")
        return h._json(state(afar))
    if p == "/api/remote/may-add":
        remote.set_may_add(str(b.get("sub") or ""), bool(b.get("on")))
        if afar is not None:
            announce(afar, "changed who may add their own devices")
        return h._json(state(afar))
    raise LookupError("Not found")
