"""Your phone, on the server (phase 11; one link since 1.2.1): the route table, the listeners, and the /api/phone routes.

ROUTES is the one list of every route and what a phone may do with it (the handoff's security table is made from it;
tests/smoke.py checks that every route the code answers is in it):
    "open"   no token needed from the network: the pairing page, its claim and its wait, the move page and its redeem,
             the home-screen manifest and icons, the service worker (no data in any of them)
    "phone"  a paired phone may use it (everything on the basic pages, the page itself included)
    "pc"     refused for phones with a plain message: Restart, Quit, storage moves and clean-up, add-on installs, the
             Doctor's Fixes and diagnostics file, Your phone itself, things that open a window on the PC, deletes, and
             the Deep Cover actions that change a voice's files
A route a phone asks for that isn't in the table is refused too (a new route is PC-only until it's listed).

The fifth column is Remote's (core/remote.py; server.RemoteHandler's gate reads nothing else): what may be done through
a sealed session from afar.
    "yes"     the owner's devices (and, when sharing arrives, the people the owner invited, by their groups)
    "owner"   the owner's devices only, while "Owner's full rights from afar" is on; said in the Doctor's log and
              announced on the PC when it changes something
    "bin"     a delete that has a trash form (core/trash.py): the owner's, with full rights. It runs with the from-afar
              mark on its thread, so the thing is moved to the trash and nothing is deleted for good
    "trash"   a delete with no trash form yet: refused from afar, done at the PC
    "remote"  Remote's own routes that the owner may use from afar with or without full rights (never Link, Unlink,
              Remote on or off, or switching full rights back on: those are the PC's)
    "never"   the PC's, for the owner too: anything that takes a folder or a file from outside UnderCover, opens a window
              on the PC, runs a program, opens a listener or pairs a phone, or updates a program from the internet
A route that isn't in the table is "never".

The sixth column is a guest's (a person the owner invited; sharing, being built: the gate still lets in nobody but
the owner). It is given per route, and only a "yes" route can have one:
    "all"     every guest
    "make"    a guest who may make covers and speech
    None      never a guest's, whatever their groups (also every route that isn't "yes")
A row holds one route, or routes that need exactly the same answer for a guest; where the answers differ the row is
split. A new row is None until someone decides otherwise.

Two listeners besides the PC's own (127.0.0.1): the link's, on loopback, the one target of Tailscale Funnel (or Serve,
in Private mode), where every request comes from outside and passes server._gate_away; and, only while a phone paired on
the home Wi-Fi before the link still holds its LAN token, the home-network one (server._gate). Nothing the network can
reach without a token says what exists: refusals are the generic 401 / 403.

    GET  /api/phone                  the setup's step (fetching, starting, sign-in, approve, ready) and its sign-in and approval
                                     links, the link, the phones (pending ones for Allow / No), the code shown (PC)
    POST /api/phone                  {on}: setup, or "Turn off the phone link" (nothing reaches this PC from a phone);
                                     {private} (Deep Cover): the link on the tailnet only (PC)
    POST /api/phone/forget           sign this PC out of Tailscale (Deep Cover) (PC)
    POST /api/phone/pair             a pairing window: the QR of https://<name>/pair#<128-bit code> (PC)
    POST /api/phone/pair/short       "Type a code instead": a 6-character code for 2 minutes (PC)
    POST /api/phone/pair/cancel
    POST /api/phone/allow | refuse   {id}: the phone that claimed may come in, or is forgotten (PC)
    POST /api/phone/revoke           {id}; /api/phone/revoke-all (PC)
    POST /api/phone/claim            {code, name} at the link -> {nonce} (no token yet)
    POST /api/phone/wait             {nonce} at the link -> {ok: false} until the PC allows; then the token, once
    GET  /pair                       the pairing page (static, generic)
    POST /api/phone/move/link        a phone from before, on the home Wi-Fi, asks for its move (a single-use code)
    POST /api/phone/move             {code} at the link -> {nonce}: the move waits for Allow, then /api/phone/wait
    GET  /move                       the page that redeems it
The setup (core/tailnet.py) is PC only, like the rest of Your phone: the sign-in and approval links never reach a phone.
"""
import re
import threading
import time

from ..core import phone, qr
from ..core.doctor import log as doctor_log
from ..core.phone import PhoneError

_ID = r"[^/]+"
ROUTES = [
    # the shell
    ("GET", r"/|/index\.html", "phone", "the page (a token everywhere since 1.2.1)", "yes", "all"),
    ("GET", r"/sw\.js", "open", "the phone app's service worker (no data; answered at the link only)", "never", None),
    ("GET", r"/static/(manifest\.webmanifest|icon-192\.png|icon-512\.png)", "open", "home-screen manifest and icons", "yes", "all"),
    ("GET", r"/static/.+", "phone", "the page's scripts, styles, fonts", "yes", "all"),
    ("GET", r"/files/.+", "phone", "playing and downloading results (audio files only for a phone)", "yes", "make"),
    ("GET", r"/pair", "open", "the pairing page", "never", None),
    ("POST", r"/api/phone/claim", "open", "pair at the link with the code the PC shows (a nonce; the token comes on Allow)", "never", None),
    ("GET", r"/api/status", "phone", "status", "yes", "all"),
    ("GET", r"/api/voices", "phone", "the voices", "yes", "make"),
    ("GET", r"/api/search", "phone", "looking for a voice online", "yes", None),
    ("GET", r"/api/jobs", "phone", "jobs", "yes", "all"),
    ("GET", r"/api/work", "phone", "the queue", "yes", None),
    ("GET", rf"/api/jobs/{_ID}/events", "phone", "a job's live progress", "yes", "all"),
    ("POST", rf"/api/jobs/{_ID}/cancel", "phone", "Cancel", "yes", "all"),
    ("POST", rf"/api/jobs/{_ID}/retry", "phone", "Retry", "yes", "make"),
    ("POST", r"/api/work/(pause|resume|forget|add|remove|order|start|settings|dismiss|to-queue|estimate)", "phone", "Pause / Resume and the queue", "yes", None),
    ("POST", r"/api/voices/(install|upload)", "phone", "get a voice", "yes", None),
    ("DELETE", rf"/api/voices/{_ID}", "phone", "remove a voice (set aside; Bring it back undoes it)", "yes", None),
    ("POST", r"/api/open-folder", "pc", "opens Explorer on the PC", "never", None),
    ("POST", r"/api/restart", "pc", "Restart", "owner", None),
    ("POST", r"/api/quit", "pc", "Quit", "owner", None),
    ("GET", r"/api/update", "pc", "updates: the newer release, if any, and Check for updates", "never", None),
    ("POST", r"/api/update/(check|settings|install|cancel)", "pc", "Check now, Check for updates on or off, Update (runs a program)", "never", None),
    # the ear (thumbs on covers and speech)
    ("GET", r"/api/ear", "phone", "your thumbs", "yes", None),
    ("POST", r"/api/ear/(rate|forget)", "phone", "a thumb, or forgetting thumbs", "yes", None),
    # FrontMan
    ("GET", r"/api/config", "phone", "covers page data", "yes", "make"),
    ("GET", r"/api/history", "phone", "the covers made", "yes", "make"),
    ("GET", r"/api/songs/search", "phone", "song search", "yes", "make"),
    ("GET", r"/api/auto/plan", "phone", "the one-shot's plan", "yes", "make"),   # (a guest's is another: guest_api._oneshot_plan)
    ("GET", rf"/api/songs/{_ID}(/key)?", "phone", "a song", "yes", "make"),
    ("POST", r"/api/upload", "phone", "bring a song", "yes", "make"),
    ("POST", r"/api/estimate", "phone", "how long a cover would take", "yes", "make"),
    ("POST", r"/api/covers", "phone", "make a cover", "yes", "make"),
    ("POST", r"/api/preview", "phone", "a short preview of a cover", "yes", None),   # (a guest's: later, with a place for its files)
    ("POST", r"/api/songs/youtube", "phone", "fetch a song from a link", "yes", "make"),
    ("POST", r"/api/auto", "phone", "the one-shot: it may find, install and train voices", "yes", None),   # (never a guest's: their page searches, fetches and asks for a cover)
    ("POST", rf"/api/history/{_ID}/again", "phone", "make a cover again (the ear's fix)", "yes", "make"),
    ("POST", rf"/api/history/{_ID}/octaves", "phone", "two octaves of a cover, for a quick blind pick", "yes", None),   # (as the preview)
    ("GET|POST", rf"/api/history/{_ID}/edits(/(open|undo|redo|keep|price))?", "pc", "a cover's edit list: the words editor is the PC's", "owner", None),
    ("POST", rf"/api/songs/{_ID}/presep", "phone", "prepare a song", "yes", "make"),
    # DoubleAgent
    ("GET", r"/api/work/candidates|/api/work/lookup", "phone", "voices to improve tonight", "yes", None),
    ("GET|POST", r"/api/train/projects", "phone", "training projects", "yes", None),
    ("GET", rf"/api/train/projects/{_ID}", "phone", "a project", "yes", None),
    ("DELETE", rf"/api/train/projects/{_ID}", "pc", "delete a training project (the PC's; from afar it goes to the trash)", "bin", None),
    ("POST", rf"/api/train/projects/{_ID}/(search|sources|upload|prepare|reference|phrases|train|pause|stop|export|auto|transcribe)",
     "phone", "the training steps", "yes", None),
    ("GET", rf"/api/train/voices/{_ID}/cadence(/sample/(current|pending))?", "phone", "Keep this one: the two readings", "yes", None),
    ("POST", rf"/api/train/voices/{_ID}/cadence/(ab|verdict)", "phone", "Keep this one: listen and choose", "yes", None),
    ("GET", rf"/api/train/voices/{_ID}/improved", "phone", "an improved voice waiting: the two readings", "yes", None),
    ("POST", rf"/api/train/voices/{_ID}/improved/(ab|keep|undo)", "phone", "an improved voice: listen, keep, undo", "yes", None),
    # SpeakEasy
    ("GET", r"/api/speak/(voices|readers|recent|plan|estimate)", "phone", "speech page data", "yes", "make"),
    ("POST", r"/api/speak/estimate", "phone", "how long a speech would take", "yes", "make"),
    ("POST", r"/api/speak/warm", "phone", "SpeakEasy opened: its speech engine warmed while idle", "yes", "make"),
    ("POST", r"/api/speak", "phone", "make speech", "yes", "make"),
    ("POST", r"/api/speak/(cadence|newvoice)", "phone", "speech that trains a cadence or makes a voice", "yes", None),
    ("POST", rf"/api/speak/{_ID}/(rename|keep|unkeep)", "phone", "rename / keep speech", "yes", "make"),
    ("DELETE", rf"/api/speak/{_ID}", "pc", "remove speech (the PC's; from afar it goes to the trash)", "bin", None),
    # SafeHouse
    ("GET", r"/api/library/(summary|covers|speech|songs|voices)", "phone", "the library", "yes", "make"),
    ("GET", r"/api/library/training", "phone", "the library's training list", "yes", None),
    ("GET", r"/api/library/covers/zip", "phone", "download covers", "yes", "make"),
    ("POST", rf"/api/library/(covers|speech)/{_ID}/(rename|keep|unkeep)", "phone", "rename / keep", "yes", "make"),
    ("DELETE", rf"/api/library/(covers|speech|songs)/{_ID}", "pc", "delete a cover, a speech or a song (the PC's; from afar it goes to the trash)", "bin", None),
    ("POST", rf"/api/library/voices/{_ID}/display", "phone", "a voice's display name", "yes", None),
    ("POST", rf"/api/library/voices/{_ID}/rename", "pc", "Rename folder (Deep Cover)", "owner", None),
    ("GET", rf"/api/library/voices/{_ID}/export", "pc", "Export .zip (Deep Cover)", "owner", None),
    ("GET", rf"/api/library/voices/{_ID}/pack", "pc", "a voice pack's export form", "owner", None),
    ("POST", rf"/api/library/voices/{_ID}/pack", "pc", "Export as a voice pack (.ucvoice)", "owner", None),
    ("DELETE", rf"/api/library/voices/{_ID}/cadence", "pc", "Delete cadence (Deep Cover)", "trash", None),
    ("GET", r"/api/library/cleanup", "pc", "Storage: what Clean up would remove", "owner", None),
    ("POST", r"/api/library/cleanup", "pc", "Storage: Clean up", "trash", None),
    ("GET", r"/api/library/aside", "pc", "Storage: voices set aside", "owner", None),
    ("DELETE", r"/api/library/aside/[a-z0-9-]+", "pc", "delete a set-aside voice (the page asks twice)", "trash", None),
    ("POST", r"/api/library/aside/[a-z0-9-]+/restore", "phone", "bring a removed voice back", "yes", None),
    ("GET", r"/api/library/smaller", "pc", "Make smaller: what each voice and project would save", "owner", None),
    ("POST", r"/api/library/smaller/(start|keep|undo)", "pc", "Make smaller, Keep, Undo", "trash", None),
    ("POST", rf"/api/library/voices/{_ID}/full-index", "pc", "a new voice's full index back (Deep Cover)", "owner", None),
    ("POST", r"/api/library/tools/ytdlp-(update|auto)", "pc", "the YouTube downloader's update and its switch", "never", None),
    ("GET", r"/api/addons|/api/storage", "phone", "the Add-ons and Storage rooms (reading)", "yes", None),
    ("POST", rf"/api/addons/{_ID}/(install|remove|use)", "pc", "add-on installs", "owner", None),
    ("POST", r"/api/storage/(check|move)", "pc", "storage moves", "never", None),
    # the Doctor
    ("GET", r"/api/doctor", "phone", "the System room's checks", "yes", None),
    ("POST", r"/api/doctor/full", "phone", "Check everything", "yes", None),
    ("POST", r"/api/doctor/fix/.+", "pc", "the Doctor's Fixes", "never", None),
    ("GET", r"/api/doctor/bundle|/api/doctor/bundle\.zip", "pc", "the diagnostics file", "owner", None),
    ("POST", r"/api/doctor/open-logs", "pc", "opens the logs folder on the PC", "never", None),
    ("GET", r"/api/vault", "phone", "the vault's state", "yes", None),
    ("GET", r"/api/gamepause", "phone", "the game pause's question", "yes", None),
    ("POST", r"/api/gamepause", "phone", "answer the game pause from the sofa", "yes", None),
    ("POST", r"/api/gamepause/settings", "pc", "the game pause's settings", "owner", None),
    ("POST", r"/api/lowprofile", "phone", "Low profile from the sofa: half the card, in bursts", "yes", None),
    ("POST", r"/api/firstrun", "phone", "the First assignment's tour: its step, skip, done, replay", "yes", None),
    ("POST", r"/api/vault/check", "pc", "the vault's folder check", "never", None),
    ("GET", r"/api/vault/contents", "pc", "what the vault holds", "never", None),
    ("POST", r"/api/vault/settings|/api/vault/restore", "pc", "the vault: its folder, a restore", "never", None),
    ("POST", r"/api/vault/run", "pc", "the vault: a run to the folder already set", "owner", None),
    # Themes (phase 14): a phone may read and use them; making, importing and deleting are done on the PC
    ("GET", r"/api/themes", "phone", "the theme list", "yes", "all"),
    ("GET", rf"/api/themes/{_ID}/(theme\.css|preview\.png|fonts/[^/]+)", "phone", "a theme's css, fonts, preview", "yes", "all"),
    ("GET", rf"/api/themes/{_ID}/export", "phone", "a theme's file", "yes", None),
    ("POST", r"/api/themes", "pc", "saving a theme", "owner", None),
    ("POST", r"/api/themes/import", "pc", "importing a theme (a file)", "never", None),
    ("DELETE", rf"/api/themes/{_ID}", "pc", "deleting a theme", "bin", None),
    # Your phone itself
    ("GET|POST", r"/api/phone", "pc", "Your phone: its state, the setup's step and sign-in links; the link on or off; Private", "never", None),
    ("POST", r"/api/phone/(pair|pair/cancel|pair/short|allow|refuse|revoke|revoke-all)", "pc", "pairing, Allow / No, Remove", "never", None),
    ("POST", r"/api/phone/forget", "pc", "sign this PC out of Tailscale", "never", None),
    ("POST", r"/api/phone/wait", "open", "the phone that claimed asks for its token with its nonce (at the link only)", "never", None),
    ("POST", r"/api/phone/(move|away)/link", "phone", "a phone paired on the home Wi-Fi before asks for its move to the link", "never", None),
    ("POST", r"/api/phone/(move|away)", "open", "redeem the move code at the link (the code is the credential)", "never", None),
    ("GET", r"/move|/away", "open", "the page that redeems the move code", "never", None),
    # Remote itself (the fifth column says what may be done through Remote; these are the PC's for a phone)
    ("GET", r"/api/remote", "pc", "Remote: its state, the people and their devices", "remote", None),
    ("POST", r"/api/remote", "pc", "Remote on or off", "never", None),
    ("POST", r"/api/remote/(link|unlink)", "pc", "Link to Discord, Unlink", "never", None),
    ("GET", r"/api/trash", "pc", "the trash: what a delete from afar left, to bring back", "owner", None),
    ("POST", r"/api/trash/restore", "pc", "Restore from the trash (all of it: at the PC)", "owner", None),
    ("POST", r"/api/trash/empty", "pc", "Empty the trash (for good)", "never", None),
    ("POST", r"/api/remote/site", "pc", "which of the relay's sites this PC's links lead to", "never", None),
    ("POST", r"/api/remote/name", "pc", "what this PC is called on its people's screens", "remote", None),
    ("POST", r"/api/remote/rights", "pc", "the owner's full rights from afar (off from anywhere, on at the PC)", "remote", None),
    ("POST", r"/api/remote/device-code", "pc", "Add a device", "remote", None),
    ("POST", r"/api/remote/(remove-device|remove-person|may-add)", "pc", "Remove a device or a person; may add own devices", "remote", None),
    ("POST", r"/api/remote/invite", "pc", "Invite a guest", "owner", None),
    ("POST", r"/api/remote/(ask|ask-no|ask-allow)", "pc", "Answer a browser that asks to be added", "owner", None),
    ("POST", r"/api/remote/cancel-invite", "pc", "Cancel an invite", "remote", None),
]
REMOTE_RULES = ("yes", "owner", "bin", "trash", "remote", "never")
GUEST_RULES = ("all", "make", None)
_COMPILED = [(set(m.split("|")), re.compile(rx), pol, what, afar, guest) for m, rx, pol, what, afar, guest in ROUTES]


def policy(method: str, p: str) -> tuple[str, str]:
    """(policy, what) for a request from the network; ("pc", ...) for a route the table doesn't list."""
    for methods, rx, pol, what, _, _ in _COMPILED:
        if method in methods and rx.fullmatch(p):
            return pol, what
    return "pc", "not in the phone's list"


def remote_policy(method: str, p: str) -> tuple[str, str, str]:
    """(remote rule, phone policy, what) for a request through Remote; ("never", "pc", ...) for a route the table
    doesn't list."""
    for methods, rx, pol, what, afar, _ in _COMPILED:
        if method in methods and rx.fullmatch(p):
            return afar, pol, what
    return "never", "pc", "not in Remote's list"


def guest_rule(method: str, p: str) -> str | None:
    """What a guest needs for this route: "all", "make", or None (never a guest's; also a route the table doesn't
    list, and every route that isn't "yes" from afar)."""
    for methods, rx, _, _, afar, guest in _COMPILED:
        if method in methods and rx.fullmatch(p):
            return guest if afar == "yes" else None
    return None


# ---------------------------------------------------------------- the second listener

_L = {"srv": None, "addr": None, "problem": None, "make": None, "port": None}
_LLOCK = threading.Lock()
_QR: dict = {}


def setup(make_server, port: int, make_away=None):
    """Called once at startup. make_server(addr, port): the home-network listener, opened only while a phone paired
    before the link still holds its LAN token (phone.lan_needed) and checked every minute then: opened when the PC gets a
    home-network address after UnderCover started (Wi-Fi comes up after login), moved when the router hands out a new one,
    closed for good when the last such phone has moved. make_away: the link's listener, opened while the link is on."""
    _L["make"], _L["port"] = make_server, port
    _A["make"] = make_away
    from ..core import tailnet
    try:
        tailnet.end_leftovers()   # (a release without the link: an older version's daemon doesn't outlive the update)
    except Exception:   # noqa: BLE001 - never block startup
        pass
    if phone.lan_needed():
        listen()
    if phone.enabled():
        try:
            away_open()
        except Exception as e:   # noqa: BLE001 - never block startup; the card shows the problem
            _A["problem"] = str(e)

    def keep():
        while True:
            try:
                tidy_lan()
            except Exception:   # noqa: BLE001 - try again next minute
                pass
            time.sleep(60)
    threading.Thread(target=keep, daemon=True, name="phone-keep").start()


def tidy_lan():
    """The home-network listener as the phones need it: open (and warm) while a phone from before holds its LAN token,
    closed for good once none does."""
    if phone.lan_needed():
        listen()
        warm()
    elif _L["srv"] is not None:
        close()
        doctor_log("Your phone: the home-network listener closed; every phone uses the link now.")


def warm():
    """Read the network type and the firewall now (~1 s, cached), so the Doctor's fast check finds them ready."""
    from ..core import doctor
    if _L["addr"]:
        phone.home_net(_L["addr"])   # (its prefix read ahead, so a phone's first request doesn't wait for it)
    if _L["addr"] and phone.usable(_L["addr"]):
        phone.windows_check(_L["addr"], _L["port"], doctor.phone_programs())   # reads again only when older than WIN_KEEP


def listen() -> bool:
    """Open the phone listener on the home-network address (again, if that address changed)."""
    with _LLOCK:
        addr = phone.lan_address()
        srv = _L["srv"]
        if srv is not None and _L["addr"] == addr:
            return True
        _close()
        if _L["make"] is None:
            _L["problem"] = "The server isn't running."
            return False
        if not addr:
            _L["problem"] = "This PC isn't on a home network (no private address found): connect it to your Wi-Fi or router."
            return False
        try:
            srv = _L["make"](addr, _L["port"])
        except OSError as e:
            _L["problem"] = f"Couldn't listen on {addr}:{_L['port']} ({e.strerror or e})."
            return False
        _L["srv"], _L["addr"], _L["problem"] = srv, addr, None
        threading.Thread(target=srv.serve_forever, daemon=True, name="phone-listener").start()
        return True


def _close():
    srv, _L["srv"], _L["addr"] = _L["srv"], None, None
    if srv is not None:
        srv.shutdown()
        srv.server_close()


def close():
    with _LLOCK:
        _close()
        _L["problem"] = None


def url() -> str | None:
    return f"http://{_L['addr']}:{_L['port']}" if _L["srv"] is not None else None


# ---------------------------------------------------------------- the link's listener (phase 20; the one link since 1.2.1)

_A = {"srv": None, "port": None, "make": None, "problem": None}
AWAY_PORTS = range(7870, 7880)


def away_open():
    """The away listener on loopback (the first free port of AWAY_PORTS), then Tailscale toward it. Nothing while the
    link isn't offered in this release (tailnet.OFFERED)."""
    from ..core import tailnet
    if not tailnet.OFFERED:
        return
    with _LLOCK:
        if _A["srv"] is None:
            if _A["make"] is None:
                raise PhoneError("The server isn't running.", 409)
            for p in AWAY_PORTS:
                try:
                    _A["srv"] = _A["make"]("127.0.0.1", p)
                    _A["port"] = p
                    break
                except OSError:
                    continue
            if _A["srv"] is None:
                raise PhoneError("No free port for your phone's link (7870-7879). Restart UnderCover, or the PC.", 409)
            threading.Thread(target=_A["srv"].serve_forever, daemon=True, name="away-listener").start()
    tailnet.start(_A["port"], private=phone.away_private())


def away_close():
    from ..core import tailnet
    tailnet.stop()
    with _LLOCK:
        srv, _A["srv"], _A["port"] = _A["srv"], None, None
        if srv is not None:
            srv.shutdown()
            srv.server_close()


def state() -> dict:
    """Your phone's state for the PC's card, one answer for every step:
    - the setup (core/tailnet.py): "phase" is off, fetching (with "progress"), starting, sign-in (with "auth_url"),
      approve (with "approve_url") or ready (with "link"); "error" is the last thing that went wrong while it retries,
      "problem" what stops the link's listener; "supported"/"why" say whether this OS can have the link at all;
    - "private" (Deep Cover: the tailnet only), "name" (this PC's name on Tailscale, once signed in);
    - the phones (the pending ones apart, for Allow / No), the pairing window (the QR of the link's pair page with the
      128-bit code; the typed code only when asked for; how many wrong claims it has had), and the home-network listener
      while a phone from before still needs it."""
    from ..core import tailnet
    on = phone.enabled()
    snap = tailnet.snapshot()
    lan = None
    if on and phone.lan_needed():
        listen()   # the PC's address may have changed since (a new Wi-Fi, the router's DHCP)
        lan = {"listening": _L["srv"] is not None, "url": url(), "problem": _L["problem"]}
    elif _L["srv"] is not None:
        tidy_lan()
    link = snap["link"] if on else None
    p = phone.pairing()
    out = {"enabled": on, "supported": snap["supported"], "why": snap["why"], "offered": snap["offered"],
           "phase": snap["phase"] if on else "off",
           "progress": snap["progress"] if on else None, "error": snap["error"] if on else "",
           "auth_url": snap["auth_url"] if on and snap["phase"] == "sign-in" else None, "auth_qr": None,
           "approve_url": snap["approve_url"] if on and snap["phase"] == "approve" else None,
           "link": link, "private": phone.away_private(), "name": snap["name"],
           "peers": snap["peers"] if on else 0, "account": snap["account"] if on else None,
           "listening": _A["srv"] is not None, "port": _A["port"], "problem": _A["problem"] if on else None,
           "lan": lan, "devices": phone.devices(), "pending": phone.pending(), "pairing": None}
    if out["auth_url"]:   # Tailscale's sign-in as a QR code too: signed in on the phone, where the person already is
        if _QR.get("auth") != out["auth_url"]:
            _QR.update(auth=out["auth_url"], auth_svg=qr.svg(out["auth_url"]))
        out["auth_qr"] = _QR["auth_svg"]
    if p and link:
        plink = f"{link}/pair#{p['code']}"
        if _QR.get("link") != plink:   # the card asks every few seconds while a code is shown
            _QR.update(link=plink, svg=qr.svg(plink))
        s = p["short"]
        out["pairing"] = {"until": p["until"], "url": f"{link}/pair", "link": plink, "qr": _QR["svg"], "wrong": p["wrong"],
                          "short": {"code": s["code"], "until": s["until"]} if s else None, "code": s["code"] if s else ""}
    return out


# ---------------------------------------------------------------- routes

def handle(h, method: str, p: str) -> bool:
    if p != "/api/phone" and not p.startswith("/api/phone/"):
        return False
    try:
        _route(h, method, p)
    except PhoneError as e:
        _refuse(h, e)
    return True


def _refuse(h, e: PhoneError):
    """A PhoneError as the listener answers it: the generic refusal where nothing may be said (the link, before a
    token), else the plain sentence."""
    if e.generic:
        from .server import AWAY_401, AWAY_403
        h._deny(e.status, (AWAY_401 if e.status == 401 else AWAY_403) if getattr(h, "away", False) else None)
    else:
        h._error(str(e), e.status)


def _route(h, method, p):
    if p == "/api/phone/claim" and method == "POST":
        return _claim(h)
    if p == "/api/phone/wait" and method == "POST":   # the phone that claimed, at the link: its token once the PC allows it
        if not getattr(h, "away", False):
            raise PhoneError("", 401, generic=True)
        nonce = h._body().get("nonce")
        if not isinstance(nonce, str) or not nonce:
            raise PhoneError("", 401, generic=True)
        got = phone.collect(nonce)
        if got is None:
            return h._json({"ok": False})   # (not yet; the same bytes for a wrong, used, expired or refused nonce)
        token, dev = got
        h.set_cookie = main_cookie(token)
        return h._json({"ok": True, "device": dev})
    if p in ("/api/phone/move/link", "/api/phone/away/link") and method == "POST":   # a phone from before, on the home Wi-Fi
        from ..core import tailnet
        if not h.remote or getattr(h, "away", False) or h.device is None:
            raise PhoneError("Ask for the move from the phone itself, on the home Wi-Fi.", 400)
        snap = tailnet.snapshot()
        if not snap["link"]:
            raise PhoneError("The PC hasn't finished setting up your phone's link yet.", 409)
        h._body()
        return h._json({"url": f"{snap['link']}/move#{phone.move_code(h.device['id'])}"})   # (the node's name, never this request's Host)
    if p in ("/api/phone/move", "/api/phone/away") and method == "POST":   # at the link: the code -> a nonce, then Allow
        if not getattr(h, "away", False):
            raise PhoneError("", 401, generic=True)
        nonce, dev = phone.redeem_move(str(h._body().get("code") or ""))
        doctor_log(f"Your phone: {dev['name']} asked to move to the link.")
        return h._json({"ok": True, "nonce": nonce, "match": dev["match"], "device": {"name": dev["name"]}})
    if h.remote:   # the gate refuses these for phones already; never let a phone change Your phone
        raise PhoneError("Your phone is managed on the PC.", 403)
    if p == "/api/phone" and method == "GET":
        return h._json(state())
    if method != "POST":
        raise LookupError("Not found")
    b = h._body()
    if p == "/api/phone" and b.get("recheck") and "on" not in b:   # Check again: the account, after devices were removed
        from ..core import tailnet
        tailnet.recheck()
        return h._json(state())
    if p == "/api/phone" and "private" in b and "on" not in b:   # Deep Cover: "Private: my phone runs Tailscale"
        from ..core import tailnet
        phone.set_away_private(bool(b["private"]))
        if tailnet.STATE["want"]:
            tailnet.set_private(bool(b["private"]))
        doctor_log("Your phone: the link is " + ("on the tailnet only (Private)." if b["private"] else "public (Funnel)."))
        return h._json(state())
    if p == "/api/phone/forget":   # sign this PC out of Tailscale: the link off, and setup starts from the sign-in again
        from ..core import tailnet
        phone.set_enabled(False)
        tailnet.forget()   # first: the logout needs the daemon running
        close()
        away_close()
        doctor_log("Your phone: this PC was signed out of Tailscale; the link is off.")
        return h._json(state())
    if p == "/api/phone":
        on = bool(b.get("on"))
        from ..core import tailnet
        if on and not tailnet.OFFERED and not phone.enabled():   # (a copy from before with it on keeps its phones)
            raise PhoneError(tailnet.NOT_OFFERED_WHY, 409)
        phone.set_enabled(on)
        if on:
            _A["problem"] = None
            try:
                away_open()
            except Exception as e:   # noqa: BLE001 - the card shows the problem
                _A["problem"] = str(e)
            if phone.lan_needed():
                listen()
                threading.Thread(target=warm, daemon=True, name="phone-warm").start()
            doctor_log("Your phone: the link is on.")
        else:
            close()
            away_close()   # (funnel reset and down: nothing reaches this PC from a phone, at home or away)
            doctor_log("Your phone: the link is off; nothing reaches this PC from a phone.")
        return h._json(state())
    if p == "/api/phone/pair":
        if not phone.enabled():
            raise PhoneError("Set up your phone first.", 409)
        phone.new_pairing()
        return h._json(state())
    if p == "/api/phone/pair/short":
        phone.short_code()
        return h._json(state())
    if p == "/api/phone/pair/cancel":
        phone.cancel_pairing()
        return h._json(state())
    if p == "/api/phone/allow":
        d = phone.allow(str(b.get("id") or ""))
        doctor_log(f"Your phone: {d['name']} was allowed" + (" to move to the link." if d["moving"] else "."))
        return h._json(state())
    if p == "/api/phone/refuse":
        d = phone.refuse(str(b.get("id") or ""))
        doctor_log(f"Your phone: {d['name']} was refused.")
        return h._json(state())
    if p == "/api/phone/revoke":
        d = phone.revoke(str(b.get("id") or ""))
        doctor_log(f"Your phone: {d['name']} was removed.")
        return h._json(state())
    if p == "/api/phone/revoke-all":
        n = phone.revoke_all()
        doctor_log(f"Your phone: all phones removed ({n}).")
        return h._json(state())
    raise LookupError("Not found")


def home_cookie(token: str) -> str:
    """A LAN token (a phone from before the link) as a cookie: it lasts TOKEN_IDLE_S, and every answer to that phone
    sends it again, so its life runs from the last use (1.1)."""
    return f"{phone.LAN_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={phone.TOKEN_IDLE_S}"


def gone_cookie(name: str) -> str:
    """A cookie the phone should drop (1.2's away token, once it's carried over to the one name)."""
    return f"{name}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0"


def main_cookie(token: str) -> str:
    """The one token as a cookie, at the link: a __Host- name, so the browser takes it only Secure, with Path=/ and no
    Domain; HttpOnly; SameSite=Strict; the same life as above."""
    return f"{phone.MAIN_COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age={phone.TOKEN_IDLE_S}"




def _claim(h):
    """A claim at the link: the code the PC shows, and a name -> {ok, nonce, device}. No token yet: the phone waits for
    the PC's Allow (/api/phone/wait). Nowhere else, and nothing of it is logged (the code is a secret for its five
    minutes). The address is Funnel's loopback: no forwarded header is read for anything."""
    if not getattr(h, "away", False):
        raise PhoneError("", 401, generic=True)
    b = h._body()
    nonce, dev = phone.claim(b.get("code"), b.get("name") or phone.name_from_agent(h.headers.get("User-Agent")), "")
    h._json({"ok": True, "nonce": nonce, "match": dev["match"], "device": dev})
