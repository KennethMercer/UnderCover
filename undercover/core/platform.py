"""Everything that depends on the operating system, in one place (phase 18; CLAUDE.md: portable by design, a Linux version
is planned). Every Windows-only call in UnderCover goes through here, and smoke checks that no other module makes one.

Each function works on Windows and, on another OS, either does the portable thing (open a folder with xdg-open, exit
with os._exit) or raises NotOnThisOS with a plain sentence. `supports(feature)` -> (bool, why) lets the page, the tray
and the Doctor hide what can't work here.

Kept light on purpose: the standard library only at the top, so the restart helper and the tray can import it without
torch, the config or the jobs.
"""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

WINDOWS = os.name == "nt"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED = NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
# How a program's text output is read everywhere (subprocess text=True): UTF-8, a bad byte shown as U+FFFD, never a
# UnicodeDecodeError in a reader thread. Python's own children print UTF-8 (PYTHONIOENCODING, -X utf8); ffmpeg and
# yt-dlp do; PowerShell is told to below.
TEXT = {"text": True, "encoding": "utf-8", "errors": "replace"}
# Windows' own processes, never a game: what the process list shows for the desktop itself
SYSTEM_PROCESSES = {"dwm.exe", "explorer.exe", "csrss.exe", "searchhost.exe", "shellexperiencehost.exe",
                    "startmenuexperiencehost.exe", "textinputhost.exe", "applicationframehost.exe", "svchost.exe",
                    "system", "idle"}
WINGET_IDS = {"ffmpeg": "Gyan.FFmpeg", "deno": "DenoLand.Deno"}   # the package names winget knows the tools by
APT_NAMES = {"ffmpeg"}   # the tools Debian and Ubuntu package (deno isn't one)


def exe_name(name: str) -> str:
    """A program's file name on this OS: "ffmpeg.exe" on Windows, "ffmpeg" elsewhere."""
    return name + ".exe" if WINDOWS else name


def console_python() -> str:
    """The interpreter to start the server with: on Windows python.exe, never pythonw.exe (with a hidden console, the
    tools the server runs share it, so ffmpeg and the rest never pop a window up)."""
    exe = Path(sys.executable)
    if WINDOWS and exe.name.lower() == "pythonw.exe":
        return str(exe.with_name("python.exe"))
    return str(exe)


def install_hint(tool: str) -> str:
    """How to get a program on this OS, for a message: winget on Windows, brew on a Mac, apt elsewhere."""
    if WINDOWS:
        return f"winget install {WINGET_IDS.get(tool, tool)}"
    if sys.platform == "darwin":
        return f"brew install {tool}"
    if tool in APT_NAMES:
        return f"sudo apt install {tool} (or your distribution's package manager)"
    return f"{tool} from its own site, or your distribution's package manager"


def _powershell() -> str:
    """Windows PowerShell by its full path (1.1 hardening), never whichever powershell.exe comes first on the PATH."""
    return str(Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def _ps(command: str) -> list[str]:
    """A PowerShell command line that never prompts and whose output comes back as UTF-8 (so TEXT reads it right; the
    console's own code page would turn an accented network or adapter name into the wrong letters)."""
    utf8 = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
    return [*_ps_start(), "-Command", utf8 + command]


def _ps_start() -> list[str]:
    """PowerShell by its full path, never prompting: the one way it's started (a command, or the update's script)."""
    return [_powershell(), "-NoProfile", "-NonInteractive"]


def _ps_values(**values) -> dict:
    """The environment for a PowerShell child that reads these values as $env:UC_<NAME> (hardening): a path is never
    put inside the command itself, so no quote in it (PowerShell ends a quoted string at ' and at the curly ones too)
    is ever read as PowerShell."""
    return {**os.environ, **{f"UC_{k.upper()}": str(v) for k, v in values.items()}}


class NotOnThisOS(Exception):
    """This needs Windows (for now); the message says what, plainly."""


def _not(what: str) -> NotOnThisOS:
    return NotOnThisOS(f"{what} works on Windows only for now (this is {sys.platform}).")


def supports(feature: str) -> tuple[bool, str]:
    """(can it work here?, why not). Features: tray, startup, firewall, keep_awake, drives, gpu_driver, show_in_folder,
    fullscreen (seeing a full-screen game: the game pause), away (Tailscale for away from home, phase 20)."""
    if feature == "tray":
        if not WINDOWS:
            return False, "The tray icon is Windows-only for now."
        try:
            import pystray  # noqa: F401
        except ImportError:
            return False, "pystray isn't installed (installer/requirements/common.txt)."
        return True, ""
    if feature in ("startup", "firewall", "keep_awake", "drives", "gpu_driver", "show_in_folder", "fullscreen", "away",
                   "update"):
        return (True, "") if WINDOWS else (False, f"{feature} is Windows-only for now.")
    return False, f"Unknown feature '{feature}'."


# ---------------------------------------------------------------- away from home (phase 20)

def extract_msi(msi, target) -> None:
    """An administrative extraction of an .msi into `target` (msiexec /a: the files only, no install, no service, no
    driver, nothing in the registry). Tailscale publishes Windows binaries only inside its installer."""
    if not WINDOWS:
        raise _not("Unpacking a Windows installer")
    r = subprocess.run(["msiexec", "/a", str(msi), "/qn", f"TARGETDIR={target}"], capture_output=True, **TEXT,
                       timeout=300, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise OSError(f"msiexec /a ended with code {r.returncode}")


def tailscale_names() -> tuple[str, str]:
    """(the daemon's, the command line's) file names on this OS."""
    return ("tailscaled.exe", "tailscale.exe") if WINDOWS else ("tailscaled", "tailscale")


def tailscale_socket(state_dir, key: str = "") -> str:
    """Where our tailscaled listens for its CLI: our own named pipe on Windows (never the system Tailscale's), named
    after its state folder and that folder's own random key (core/tailnet keeps it there), so two copies of UnderCover
    on one PC (an install and a sandbox, two test runs) each reach their own daemon, and nobody can guess the name to
    take it first; a socket in its state folder elsewhere."""
    if not WINDOWS:
        return str(Path(state_dir) / "tailscaled.sock")
    import hashlib
    where = os.path.normcase(os.path.abspath(str(state_dir))).rstrip("\\/") + "|" + str(key)
    return r"\\.\pipe\undercover-tailscaled-" + hashlib.sha256(where.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def tailscaled_os_args() -> list:
    """The daemon's OS-specific flags: on Windows, run as this user with our own pipe (dev mode: the pipe accepts only
    this user; measured in the phase 20 spike)."""
    return ["--windows-mode=dev"] if WINDOWS else []


# ---------------------------------------------------------------- a full-screen game (the game pause)

def fullscreen_app() -> dict | None:
    """The program filling the screen right now, or None: {"exe", "path", "title", "how", "pid"}. Read only.
    how: "exclusive" (a game holding the screen: Windows' QUNS_RUNNING_D3D_FULL_SCREEN), "busy" (Windows' own
    "something is full-screen", QUNS_BUSY), or "borderless" (the foreground window covers its whole monitor and isn't
    a maximized one: many modern games, windowed full-screen with or without a title bar style). The desktop and the
    taskbar are never it. A game that isn't in front (menus, alt-tab) is for processes() and gpu_3d_load() to see."""
    if not WINDOWS:
        raise _not("Seeing a full-screen game")
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    quns = ctypes.c_int(0)
    how = None
    if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(quns)) == 0:
        how = {3: "exclusive", 2: "busy"}.get(quns.value)
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    cls = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls, 256)
    if cls.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        return None
    if how is None:   # borderless: the window covers its whole monitor (a title bar style or not: windowed full-screen)
        if user32.IsZoomed(hwnd):   # maximized, not full-screen: a browser or an editor with its own title bar
            return None

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD)]
        rect, mi = wintypes.RECT(), MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)) or not user32.GetMonitorInfoW(
                user32.MonitorFromWindow(hwnd, 2), ctypes.byref(mi)):   # MONITOR_DEFAULTTONEAREST
            return None
        m = mi.rcMonitor
        if not (rect.left <= m.left and rect.top <= m.top and rect.right >= m.right and rect.bottom >= m.bottom):
            return None
        how = "borderless"
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = process_path(pid.value)
    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title, 512)
    return {"exe": Path(exe).name if exe else "", "path": exe, "title": title.value, "how": how, "pid": pid.value}


def process_path(pid: int) -> str:
    """A process's program file ("" when it can't be read: gone, or another user's). Read only."""
    if not WINDOWS:
        raise _not("Reading a program's path")
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    h = kernel32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION: no rights to change it
    if not h:
        return ""
    try:
        n, buf = wintypes.DWORD(1024), ctypes.create_unicode_buffer(1024)
        return buf.value if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) else ""
    finally:
        kernel32.CloseHandle(h)


def process_started(pid: int) -> int | None:
    """When a process started (its creation time, in 100 ns ticks), or None when it can't be read: with a pid, it tells
    the same process from a later one Windows gave that pid again. Read only."""
    if not WINDOWS:
        raise _not("Reading when a program started")
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    h = kernel32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        t = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(h, *(ctypes.byref(x) for x in t)):
            return None
        return (t[0].dwHighDateTime << 32) | t[0].dwLowDateTime
    finally:
        kernel32.CloseHandle(h)


def processes() -> dict:
    """{pid: program file} of the processes this user can read. Read only."""
    if not WINDOWS:
        raise _not("Listing programs")
    import ctypes
    from ctypes import wintypes
    psapi = ctypes.windll.psapi
    n = 4096
    while True:
        arr, got = (wintypes.DWORD * n)(), wintypes.DWORD()
        if not psapi.EnumProcesses(arr, ctypes.sizeof(arr), ctypes.byref(got)):
            return {}
        if got.value < ctypes.sizeof(arr):
            break
        n *= 2
    out = {}
    for pid in arr[:got.value // ctypes.sizeof(wintypes.DWORD)]:
        if pid:
            p = process_path(pid)
            if p:
                out[int(pid)] = p
    return out


_GPU_Q: dict = {}   # the 3D engine counters' query, kept open: their values are rates between two reads
_GPU_REOPEN_S = 30.0   # opened again this often, so programs started since are in its list of instances


def gpu_3d_load() -> dict | None:
    """{pid: % of the graphics card's 3D engine} since the last call (Windows' "GPU Engine" counters, the ones Task
    Manager shows), or None on the first call and every _GPU_REOPEN_S (a rate needs two reads). Read only; safe from
    several threads (one read at a time)."""
    if not WINDOWS:
        raise _not("Reading the graphics card's load")
    import threading
    lock = _GPU_Q.setdefault("lock", threading.Lock())
    with lock:
        return _gpu_3d_read()


def _gpu_3d_read() -> dict | None:
    import ctypes
    from ctypes import wintypes
    pdh = ctypes.windll.pdh
    if "q" in _GPU_Q and time.monotonic() - _GPU_Q["t"] > _GPU_REOPEN_S:
        pdh.PdhCloseQuery(_GPU_Q.pop("q"))
        _GPU_Q.pop("c", None)
    if "q" not in _GPU_Q:
        q, c = wintypes.HANDLE(), wintypes.HANDLE()
        if pdh.PdhOpenQueryW(None, None, ctypes.byref(q)) != 0:
            return None
        if pdh.PdhAddEnglishCounterW(q, "\\GPU Engine(*engtype_3D)\\Utilization Percentage", None, ctypes.byref(c)) != 0:
            pdh.PdhCloseQuery(q)
            return None
        pdh.PdhCollectQueryData(q)
        _GPU_Q.update(q=q, c=c, t=time.monotonic())
        return None
    if pdh.PdhCollectQueryData(_GPU_Q["q"]) != 0:
        return None

    class VALUE(ctypes.Structure):
        _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]

    class ITEM(ctypes.Structure):
        _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", VALUE)]
    size, count = wintypes.DWORD(0), wintypes.DWORD(0)
    PDH_FMT_DOUBLE, PDH_MORE_DATA = 0x200, 0x800007D2
    r = pdh.PdhGetFormattedCounterArrayW(_GPU_Q["c"], PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), None)
    if r & 0xFFFFFFFF != PDH_MORE_DATA or not size.value:
        return {}
    buf = ctypes.create_string_buffer(size.value)
    if pdh.PdhGetFormattedCounterArrayW(_GPU_Q["c"], PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), buf) != 0:
        return {}
    items = ctypes.cast(buf, ctypes.POINTER(ITEM))
    out: dict = {}
    for i in range(count.value):
        it = items[i]
        name = it.szName or ""
        if it.FmtValue.CStatus in (0, 1) and name.startswith("pid_"):   # PDH_CSTATUS_VALID_DATA / NEW_DATA
            pid = int(name.split("_")[1])
            out[pid] = round(out.get(pid, 0.0) + max(0.0, it.FmtValue.doubleValue), 1)
    return out


# ---------------------------------------------------------------- files and folders

def open_folder(path):
    """Show a folder in the file manager."""
    import shutil
    path = str(path)
    if WINDOWS:
        os.startfile(path)   # noqa: S606 - a folder of ours, never a URL from a request
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    elif shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", path])
    else:
        raise NotOnThisOS(f"There's no file manager to open here (xdg-open isn't installed). The folder is {path}.")


def show_in_folder(file):
    """Show a file selected in its folder (other OSes: just open the folder). A file that's gone: its folder, or the
    nearest one that's still there."""
    p = Path(file).resolve()
    if not p.is_file():
        d = p.parent
        while not d.is_dir() and d != d.parent:
            d = d.parent
        return open_folder(d)
    if WINDOWS:
        # one command line, the path in its own quotes: given a list, Popen quotes the whole "/select,..." when the path
        # has a space (C:\Users\John Smith\...), and Explorer, not understanding it, opens Documents instead
        subprocess.Popen(f'explorer /select,"{p}"')   # noqa: S602 - our own file's path, never text from a request
    else:
        open_folder(p.parent)


def drives() -> list[dict]:
    """Drives to offer as storage targets: letter, free and total bytes, removable, whether `app_root` is on it.
    Windows: fixed and removable drives (not network, CD, RAM disk). Elsewhere: the root filesystem."""
    import shutil
    out = []
    if WINDOWS:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if not mask & (1 << i):
                continue
            root = f"{chr(65 + i)}:\\"
            kind = ctypes.windll.kernel32.GetDriveTypeW(root)
            if kind not in (2, 3):   # removable, fixed
                continue
            try:
                du = shutil.disk_usage(root)
            except OSError:
                continue
            out.append({"drive": root[:2], "free": du.free, "total": du.total, "removable": kind == 2})
    else:
        du = shutil.disk_usage("/")
        out.append({"drive": "/", "free": du.free, "total": du.total, "removable": False})
    return out


# ---------------------------------------------------------------- processes

def own_executable() -> str:
    """The program this process really runs (in a Windows venv, sys.executable is the venv's launcher, which only starts
    the base interpreter: the base one is what listens, and what a firewall rule must name)."""
    if WINDOWS:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.kernel32.GetModuleFileNameW(None, buf, len(buf)):
            return buf.value
    return sys.executable


def wait_for_exit(pid: int, timeout: float | None = 60.0) -> bool:
    """Wait until process `pid` has exited (True) or the timeout passed (False). timeout=None waits for as long as it
    takes. On Windows the wait holds the process itself (a new process given the same pid can't fool it); elsewhere
    the pid is asked about, and a child's parent counts as gone once this process has a different one."""
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
        if not h:   # (no such process: gone; refused: there, only not ours to watch)
            return ctypes.get_last_error() != 5   # ERROR_ACCESS_DENIED
        try:
            wait = 0xFFFFFFFF if timeout is None else int(timeout * 1000)   # INFINITE
            return k32.WaitForSingleObject(h, wait) == 0   # WAIT_OBJECT_0
        finally:
            k32.CloseHandle(h)
    parent = pid == os.getppid()   # (a parent that died is gone even before it's reaped)
    end = None if timeout is None else time.time() + timeout
    while end is None or time.time() < end:
        if parent and os.getppid() != pid:
            return True
        try:
            os.kill(pid, 0)
        except PermissionError:
            pass   # (someone else's process with that pid: still there)
        except OSError:
            return True
        time.sleep(0.2 if end is not None else 1.0)
    return False


def when_gone(pid: int, fn):
    """Call fn() once process `pid` has exited, from a background thread (a helper process that must not outlive the
    process that started it: the cadence worker, the maintainers' notes, orphanworker)."""
    import threading

    def watch():
        if wait_for_exit(pid, None):
            fn()
    t = threading.Thread(target=watch, daemon=True, name=f"when-gone-{pid}")
    t.start()
    return t


def hard_exit(code: int = 0):
    """End this process at once. On Windows a normal exit (even os._exit) can hang while the GPU runtime's DLLs shut down,
    leaving a zombie holding RAM / VRAM: TerminateProcess skips that (the OS still frees everything)."""
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # declared types: without them the pseudo-handle (-1) is passed as a 32-bit int and TerminateProcess fails
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL
        if not k32.TerminateProcess(k32.GetCurrentProcess(), code):
            print(f"TerminateProcess failed (error {ctypes.get_last_error()})", flush=True)
    os._exit(code)


_CONSOLE_HANDLER = None


def on_console_close(fn):
    """Call fn(reason) when the console window closes, the user logs off or the PC shuts down (Windows skips Python's
    own exit path then). Elsewhere: SIGHUP (terminal closed) and SIGTERM."""
    global _CONSOLE_HANDLER
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        reasons = {2: "window closed", 5: "log off", 6: "shutdown"}   # CTRL_CLOSE, CTRL_LOGOFF, CTRL_SHUTDOWN

        def handler(event):
            if event in reasons:
                fn(reasons[event])
            return False   # Ctrl+C / Ctrl+Break: Python raises KeyboardInterrupt as before
        _CONSOLE_HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(handler)   # kept, or it's collected
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_CONSOLE_HANDLER, True)
        return
    import signal
    for sig, reason in ((getattr(signal, "SIGHUP", None), "terminal closed"), (signal.SIGTERM, "stopped")):
        if sig is not None:
            signal.signal(sig, lambda *_a, r=reason: fn(r))


def start_detached(cmd: list, cwd=None, log=None) -> subprocess.Popen:
    """A process that outlives this one: no console window on Windows, its own session elsewhere (so closing the
    terminal this one runs in doesn't take it down too)."""
    out = log if log is not None else subprocess.DEVNULL
    return subprocess.Popen(cmd, cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                            creationflags=DETACHED, close_fds=True, start_new_session=not WINDOWS)


UPDATE_INSTALLER_RX = re.compile(r"UnderCover-Setup-(\d{1,4}\.\d{1,4}\.\d{1,4})\.exe")   # the Windows release's installer


def update_installer(version: str) -> str:
    """The release's installer for this OS, by name (the Windows one for now; a Linux release will have its own)."""
    return f"UnderCover-Setup-{version}.exe"


def start_update_helper(script, **values) -> subprocess.Popen:
    """The update's helper (installer/update-helper.ps1, core/update.py): Windows PowerShell by its full path with an
    argument list, the script's own path as the one argument; every other value (paths, the expected hash, the port) as
    $env:UC_<NAME>, never inside a command. It outlives this process, which quits right after."""
    if not WINDOWS:
        raise _not("Updating in place")
    cmd = [*_ps_start(), "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(script)]
    return subprocess.Popen(cmd, cwd=str(Path(script).parent), env=_ps_values(**values), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=DETACHED, close_fds=True)


def windowless_python() -> str:
    """The interpreter to start a background helper with (pythonw.exe on Windows, so no console flashes)."""
    if WINDOWS:
        w = Path(sys.executable).with_name("pythonw.exe")
        if w.exists():
            return str(w)
    return sys.executable


def exclusive_bind(sock):
    """Bind a listening socket exclusively: on Windows a second server could otherwise take the same port (and requests
    would go to either at random). Elsewhere the default (no SO_REUSEADDR) is already exclusive."""
    import socket
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)


_INSTANCES: dict = {}


def single_instance(name: str) -> bool:
    """Claim a one-per-user name (the tray): True if this process has it, False if another one does. Held until exit
    (or release_instance)."""
    if name in _INSTANCES:
        return True
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        h = k32.CreateMutexW(None, False, f"Local\\{name}")
        if not h:
            return False
        if ctypes.get_last_error() == 183:   # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            return False
        _INSTANCES[name] = h
        return True
    import fcntl
    import tempfile
    f = open(Path(tempfile.gettempdir()) / f"{name}.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _INSTANCES[name] = f
    return True


def release_instance(name: str):
    h = _INSTANCES.pop(name, None)
    if h is None:
        return
    if WINDOWS:
        import ctypes
        ctypes.WinDLL("kernel32").CloseHandle(h)
    else:
        h.close()


# ---------------------------------------------------------------- power

def keep_awake(on: bool) -> bool:
    """Don't let the PC sleep while voice work runs (a per-thread request, released when it ends). False when this OS
    can't (the caller carries on)."""
    if not WINDOWS:
        return False
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
        return True
    except (OSError, AttributeError):
        return False


# ---------------------------------------------------------------- starting with the OS

def startup_folder() -> Path:
    """The folder whose shortcuts start when the user signs in."""
    if not WINDOWS:
        raise _not("Starting with the computer")
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


STARTUP_NAME = "UnderCover.lnk"


def startup_entry_state(folder=None) -> bool:
    folder = Path(folder) if folder else startup_folder()
    return (folder / STARTUP_NAME).exists()


def startup_entry(on: bool, target, folder=None, icon=None) -> bool:
    """Add or remove the "start UnderCover when I sign in" shortcut (only on the user's own click). folder: the Startup
    folder (tests pass their own). Returns the new state."""
    folder = Path(folder) if folder else startup_folder()
    link = folder / STARTUP_NAME
    if not on:
        link.unlink(missing_ok=True)
        return False
    if not WINDOWS:
        raise _not("Starting with the computer")
    target = Path(target)
    ps = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:UC_LINK); $s.TargetPath = $env:UC_TARGET; "
          "$s.WorkingDirectory = $env:UC_DIR; $s.WindowStyle = 7; "
          + ("$s.IconLocation = $env:UC_ICON; " if icon else "")
          + "$s.Description = 'UnderCover'; $s.Save()")
    env = _ps_values(link=link, target=target, dir=target.parent, **({"icon": icon} if icon else {}))
    folder.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(_ps(ps), capture_output=True, **TEXT, timeout=30, creationflags=NO_WINDOW, env=env)
    if r.returncode or not link.exists():
        raise OSError(f"The startup shortcut couldn't be made: {(r.stderr or r.stdout).strip()[:200]}")
    return True


def repoint_shortcuts(old, new, folders=None) -> list[str]:
    """Shortcuts (.lnk) whose target is `old` aimed at `new` instead (their arguments, working folder and icon kept):
    the desktop (where Windows keeps it, OneDrive's too) and the Start menu with its Startup folder. folders: tests pass
    their own, and every folder is searched to any depth then. -> the shortcuts changed."""
    if not WINDOWS:
        raise _not("Moving shortcuts")
    # (hashtables, not pairs: PowerShell flattens a one-item list of arrays into its items)
    folders = list(folders) if folders is not None else None
    if folders is not None:
        where = "@(" + ", ".join(f"@{{p=$env:UC_F{i}; r=$true}}" for i in range(len(folders))) + ")"
    else:   # the desktop's own shortcuts only; the Start menu (Startup is inside it) to any depth
        where = "@(@{p=[Environment]::GetFolderPath('Desktop'); r=$false}, @{p=[Environment]::GetFolderPath('Programs'); r=$true})"
    ps = ("$sh = New-Object -ComObject WScript.Shell; $old = $env:UC_OLD; $new = $env:UC_NEW; "
          f"foreach ($w in {where}) {{ $d = $w.p; if (-not $d -or -not (Test-Path -LiteralPath $d)) {{ continue }}; "
          "Get-ChildItem -LiteralPath $d -Filter *.lnk -Recurse:$w.r -ErrorAction SilentlyContinue | ForEach-Object { "
          "$l = $sh.CreateShortcut($_.FullName); if ($l.TargetPath -ieq $old) { $l.TargetPath = $new; $l.Save(); "
          "Write-Output $_.FullName } } }")
    env = _ps_values(old=old, new=new, **{f"f{i}": f for i, f in enumerate(folders or [])})
    r = subprocess.run(_ps(ps), capture_output=True, **TEXT, timeout=60, creationflags=NO_WINDOW, env=env)
    if r.returncode:
        raise OSError(f"The shortcuts couldn't be moved: {(r.stderr or r.stdout).strip()[:200]}")
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


# ---------------------------------------------------------------- the system's own reports

# Windows' own console tools (netstat, tasklist, netsh) print in the console's OEM code page, not UTF-8: an accented
# user name in a firewall rule's program path reads right only in it
CONSOLE = "oem" if WINDOWS else "utf-8"


def run_text(cmd: list, timeout: float = 20, encoding: str = "utf-8") -> str:
    """A system tool's output as text (no window on Windows). PowerShell commands come through _ps(), so their output is
    UTF-8; Windows' console tools are read with encoding=CONSOLE."""
    r = subprocess.run(cmd, capture_output=True, **{**TEXT, "encoding": encoding}, timeout=timeout, creationflags=NO_WINDOW)
    return r.stdout


def tcp_client_pid(client: tuple, local: tuple) -> int | None:
    """The process that holds the client end of a local TCP connection: the row whose own end is `client` (ip, port) and
    whose far end is `local` (this server's end). None when it isn't in the table (closed already) or can't be read.
    Read only (GetExtendedTcpTable, the owner-PID connection table)."""
    if not WINDOWS:
        raise _not("Naming the program at the other end of a connection")
    import ctypes
    import ipaddress
    import socket
    import struct
    try:
        cip, cport = ipaddress.ip_address(str(client[0]).split("%")[0]), int(client[1])
        lip, lport = ipaddress.ip_address(str(local[0]).split("%")[0]), int(local[1])
    except (ValueError, TypeError, IndexError):
        return None
    if getattr(cip, "ipv4_mapped", None) and getattr(lip, "ipv4_mapped", None):   # (a dual-stack socket's view of IPv4)
        cip, lip = cip.ipv4_mapped, lip.ipv4_mapped
    v6 = cip.version == 6
    af, row = (socket.AF_INET6, 56) if v6 else (socket.AF_INET, 24)
    get = ctypes.windll.iphlpapi.GetExtendedTcpTable
    size = ctypes.c_ulong(0)
    for _ in range(4):   # (the table can grow between the size call and the read)
        buf = ctypes.create_string_buffer(max(size.value, 4))
        r = get(buf, ctypes.byref(size), False, af, 4, 0)   # 4: TCP_TABLE_OWNER_PID_CONNECTIONS
        if r == 0:
            break
        if r != 122:   # (ERROR_INSUFFICIENT_BUFFER: size now says how much)
            return None
    else:
        return None
    raw = buf.raw
    n = struct.unpack_from("<I", raw, 0)[0]
    want = (socket.htons(cport), socket.htons(lport))   # (a port is in network order in a DWORD's low half)
    for k in range(n):   # (ports first, as integers: the table can hold thousands of rows)
        o = 4 + k * row
        if o + row > len(raw):
            break
        if v6:   # MIB_TCP6ROW_OWNER_PID: local addr[16], scope, port, remote addr[16], scope, port, state, pid
            lp, rp = struct.unpack_from("<I", raw, o + 20)[0], struct.unpack_from("<I", raw, o + 44)[0]
            if (lp & 0xFFFF, rp & 0xFFFF) == want and raw[o:o + 16] == cip.packed and raw[o + 24:o + 40] == lip.packed:
                return int(struct.unpack_from("<I", raw, o + 52)[0])
        else:    # MIB_TCPROW_OWNER_PID: state, local addr, local port, remote addr, remote port, pid
            _, a1, lp, a2, rp, pid = struct.unpack_from("<6I", raw, o)
            if (lp & 0xFFFF, rp & 0xFFFF) == want and struct.pack("<I", a1) == cip.packed and struct.pack("<I", a2) == lip.packed:
                return int(pid)
    return None


def port_owner(port: int) -> str | None:
    """The program listening on a local TCP port, by name ("python.exe"), or None when nothing is or it can't be told.
    netstat's columns are read, not its words (they're translated): a listener's remote end is 0.0.0.0:0 or [::]:0."""
    if not WINDOWS:
        raise _not("Naming the program that holds a port")
    pid = None
    for line in run_text(["netstat", "-ano", "-p", "TCP"], encoding=CONSOLE).splitlines() + run_text(["netstat", "-ano", "-p", "TCPv6"], encoding=CONSOLE).splitlines():
        parts = line.split()
        if (len(parts) >= 5 and parts[0].upper() == "TCP" and parts[1].rsplit(":", 1)[-1] == str(port)
                and parts[2] in ("0.0.0.0:0", "[::]:0") and parts[4].isdigit()):
            pid = parts[4]
            break
    if not pid:
        return None
    row = run_text(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], encoding=CONSOLE).strip()
    return row.split('","')[0].strip('"') if row.startswith('"') else None


def _ipv4(addr: str) -> str:
    """The one way an address goes into a command line: a plain IPv4 address, written back by ipaddress itself (an
    IPv6 address may carry a zone part with any characters in it, so it never gets this far). ValueError otherwise."""
    import ipaddress
    return str(ipaddress.IPv4Address(addr))


def network_and_firewall(addr: str) -> tuple[str, str, str]:
    """(the network profile of the connection holding `addr` as JSON, the firewall profiles' state, the inbound rules):
    the raw reports core/phone.py parses. Read only; run side by side (~1 s)."""
    addr = _ipv4(addr)   # (first: a bad address is refused the same way on every OS)
    if not WINDOWS:
        raise _not("Checking the network type and the firewall")
    import concurrent.futures
    ps = (f"$i = (Get-NetIPAddress -IPAddress '{addr}' -ErrorAction SilentlyContinue | Select-Object -First 1).InterfaceIndex; "
          "if ($i) { Get-NetConnectionProfile -InterfaceIndex $i | Select-Object Name,InterfaceAlias,NetworkCategory | "
          "ConvertTo-Json -Compress }")
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        f_net = ex.submit(run_text, _ps(ps))
        f_state = ex.submit(run_text, ["netsh", "advfirewall", "show", "allprofiles", "state"], encoding=CONSOLE)
        f_rules = ex.submit(run_text, ["netsh", "advfirewall", "firewall", "show", "rule", "name=all", "dir=in", "verbose"], encoding=CONSOLE)
        return f_net.result().strip(), f_state.result(), f_rules.result()


def prefix_length(addr: str) -> int | None:
    """The network prefix of the interface holding `addr` (24 for a 255.255.255.0 home network), or None when the OS
    doesn't say. Read only (~0.5 s on Windows: PowerShell; Linux: `ip`)."""
    import re
    addr = _ipv4(addr)
    try:
        if WINDOWS:
            out = run_text(_ps(f"(Get-NetIPAddress -IPAddress '{addr}' -ErrorAction SilentlyContinue | Select-Object -First 1).PrefixLength"))
            m = re.search(r"\d+", out or "")
        else:
            out = run_text(["ip", "-o", "-f", "inet", "addr", "show"])
            m = re.search(rf"inet {re.escape(addr)}/(\d+)", out or "")
            m = m and re.search(r"\d+", m.group(1))
    except (OSError, subprocess.SubprocessError):
        return None
    n = int(m.group(0)) if m else None
    return n if n is not None and 8 <= n <= 32 else None


def video_controllers() -> list[dict]:
    """The graphics adapters Windows reports: [{Name, DriverVersion, DriverDate}] (~1 s, PowerShell)."""
    if not WINDOWS:
        raise _not("Reading the graphics driver")
    import json
    out = run_text(_ps("Get-CimInstance Win32_VideoController | Select-Object Name,DriverVersion,DriverDate | ConvertTo-Json -Compress"))
    rows = json.loads(out or "null")
    return rows if isinstance(rows, list) else [rows] if rows else []
