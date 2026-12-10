"""Agent Babysitter - keeps a Windows PC awake while an AI agent is working,
sends alerts to your phone, and can resume Claude if it crashes.

How it works
------------
* Claude Code hooks call this script when you send a prompt, when Claude uses a
  tool, when it needs your attention, and when it finishes. Each working session
  is recorded as a small file in ~/.agent-babysitter/sessions/.
* A background process (`babysitter.py run`) checks those files every few
  seconds. While at least one session is working, it asks Windows not to sleep,
  shows a tray icon, watches for crashes, internet drops and power problems,
  and answers "status" requests from your phone. When everything is done, it
  lets Windows sleep normally again and exits by itself.
* Phone alerts go through ntfy (https://ntfy.sh), a free app with no account.

Commands
--------
  python babysitter.py check [--fix-lid] is everything ready before I leave?
  python babysitter.py status            what is being watched right now
  python babysitter.py set KEY VALUE     change a setting (e.g. set auto_resume on)
  python babysitter.py setup-phone       turn on phone alerts
  python babysitter.py test-notify       send a test alert to your phone
  python babysitter.py install-hooks     add the hooks to Claude Code settings
  python babysitter.py uninstall-hooks   remove them again
  python babysitter.py run [--watch X]   run in the foreground (e.g. --watch ollama.exe)
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

HOME = Path(os.environ.get("AGENT_BABYSITTER_HOME", Path.home() / ".agent-babysitter"))
SESSIONS = HOME / "sessions"
PIDFILE = HOME / "babysitter.pid"
LOGFILE = HOME / "babysitter.log"
CONFIG = HOME / "config.json"

POLL_SECONDS = 10           # how often the background process checks
IDLE_EXIT_SECONDS = 120     # exit after being idle this long (auto mode)
STALE_SECONDS = 3 * 3600    # forget a session with no activity for this long
OFFLINE_ALERT_SECONDS = 60  # report internet outages at least this long

DEFAULT_CONFIG = {
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",               # empty = phone alerts off
    "notify_after_minutes": 5,      # only announce "finished" for tasks at least this long
    "stuck_minutes": 20,            # alert when an agent shows no activity this long
    "battery_warn_percent": 20,     # alert when battery drops below this while working
    "auto_resume": False,           # restart Claude once if it closes in the middle of a task
    "tray": True,                   # show a tray icon while agents work
}

RESUME_PROMPT = (
    "Your previous run was interrupted unexpectedly (the program closed in the middle "
    "of the task). Check what was already done, then continue the task from where it stopped."
)

SCRIPT = Path(__file__).resolve()
# Claude Code runs this installed copy, so the project folder can be renamed or moved freely.
APP_SCRIPT = HOME / "app" / "babysitter.py"
HOOK_MARKER = "babysitter.py"

# --------------------------------------------------------------------------- Windows API

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.OpenProcess.restype = wintypes.HANDLE
k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                           ctypes.POINTER(wintypes.DWORD)]
k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
k32.SetThreadExecutionState.restype = wintypes.DWORD
k32.SetThreadExecutionState.argtypes = [wintypes.DWORD]

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD),
    ]


def set_keep_awake(on: bool) -> None:
    """Tell Windows to stay awake (on=True) or allow sleep again (on=False).
    The request belongs to the calling thread, so always call it from the same thread."""
    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
    if not k32.SetThreadExecutionState(flags):
        log("Warning: Windows rejected the keep-awake request")


def pid_alive(pid: int) -> bool:
    """Check a process exists without touching it (os.kill would terminate it on Windows)."""
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def process_path(pid: int) -> str | None:
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        return buf.value if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) else None
    finally:
        k32.CloseHandle(handle)


def process_table() -> dict[int, tuple[int, str]]:
    """Map pid -> (parent pid, exe name) for every running process."""
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == INVALID_HANDLE_VALUE:
        return {}
    table = {}
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            table[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return table


def find_claude_ancestor() -> int | None:
    """The Claude Code process that ran this hook (hook -> shell -> claude.exe)."""
    table = process_table()
    pid = os.getpid()
    for _ in range(8):
        parent = table.get(pid, (0, ""))[0]
        if not parent or parent not in table:
            return None
        if table[parent][1].lower() == "claude.exe":
            return parent
        pid = parent
    return None


def power_status() -> tuple[bool | None, int | None]:
    """Return (plugged_in, battery_percent); None where Windows doesn't know."""
    s = SYSTEM_POWER_STATUS()
    if not k32.GetSystemPowerStatus(ctypes.byref(s)):
        return None, None
    plugged = {0: False, 1: True}.get(s.ACLineStatus)
    percent = None if s.BatteryLifePercent == 255 or s.BatteryFlag == 128 else s.BatteryLifePercent
    return plugged, percent


LID_GUIDS = ("4f971e89-eebd-4455-a8de-9e59040e7347", "5ca83367-6e45-459f-a27b-476b1d01c936")


def lid_action_plugged_in() -> int | None:
    """What closing the lid does while plugged in: 0 nothing, 1 sleep, 2 hibernate, 3 shut down."""
    try:
        out = subprocess.run(["powercfg", "/qh", "SCHEME_CURRENT", *LID_GUIDS], capture_output=True,
                             text=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout
    except OSError:
        return None
    m = re.search(r"AC Power Setting Index:\s*0x([0-9a-fA-F]+)", out)
    return int(m.group(1), 16) if m else None


# --------------------------------------------------------------------------- utils

def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        with LOGFILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if sys.stdout is not None and sys.stdout.isatty():
        print(line)


def babysitter_pid() -> int | None:
    try:
        pid = int(PIDFILE.read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) else None


def session_file(session_id: str) -> Path:
    safe = "".join(c for c in session_id if c.isalnum() or c in "-_") or "unknown"
    return SESSIONS / f"{safe}.json"


def read_session(session_id: str) -> dict | None:
    try:
        return json.loads(session_file(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_session(session: dict) -> None:
    SESSIONS.mkdir(parents=True, exist_ok=True)
    data = {k: v for k, v in session.items() if k != "last_activity"}
    session_file(session["session_id"]).write_text(json.dumps(data), encoding="utf-8")


def active_sessions() -> list[dict]:
    """Return working sessions, dropping ones that have gone silent for too long."""
    result = []
    if not SESSIONS.exists():
        return result
    now = time.time()
    for f in SESSIONS.glob("*.json"):
        try:
            if now - f.stat().st_mtime > STALE_SECONDS:
                f.unlink(missing_ok=True)
                log(f"Forgot stale session {f.stem}")
                continue
            data = json.loads(f.read_text(encoding="utf-8"))
            data["last_activity"] = f.stat().st_mtime
            result.append(data)
        except (OSError, ValueError):
            continue
    return result


def format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{max(0, int(seconds))} s"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


# --------------------------------------------------------------------------- settings

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def set_setting(key: str, value: str) -> None:
    if key not in DEFAULT_CONFIG:
        sys.exit(f"Unknown setting '{key}'. Settings: {', '.join(DEFAULT_CONFIG)}")
    default = DEFAULT_CONFIG[key]
    try:
        if isinstance(default, bool):
            if value.lower() not in ("on", "off", "true", "false", "yes", "no", "1", "0"):
                raise ValueError
            parsed = value.lower() in ("on", "true", "yes", "1")
        elif isinstance(default, (int, float)):
            parsed = float(value) if "." in value else int(value)
        else:
            parsed = value
    except ValueError:
        sys.exit(f"'{value}' is not a valid value for {key}.")
    cfg = load_config()
    cfg[key] = parsed
    save_config(cfg)
    shown = ("on" if parsed else "off") if isinstance(parsed, bool) else parsed
    print(f"{key} = {shown}")


# --------------------------------------------------------------------------- phone alerts

def command_topic(cfg: dict) -> str:
    """Topic the phone sends commands to (e.g. 'status'); the laptop listens on it."""
    return cfg["ntfy_topic"] + "-cmd" if cfg.get("ntfy_topic") else ""


def notify(title: str, message: str, high: bool = False, tags: list[str] | None = None,
           status_button: bool = True) -> bool:
    """Send an alert to the phone via ntfy. Returns True on success; never raises."""
    cfg = load_config()
    topic = cfg.get("ntfy_topic")
    if not topic:
        return False
    server = cfg["ntfy_server"].rstrip("/")
    payload = {
        "topic": topic, "title": title, "message": message,
        "priority": 4 if high else 3, "tags": tags or [],
    }
    if status_button:
        # Tapping "Status" on the phone posts "status" to the command topic;
        # the babysitter sees it and replies with a progress report.
        payload["actions"] = [{
            "action": "http", "label": "Status", "url": f"{server}/{command_topic(cfg)}",
            "method": "POST", "body": "status", "clear": False,
        }]
    req = urllib.request.Request(
        server + "/", data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "agent-babysitter"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            ok = 200 <= resp.status < 300
    except Exception as e:  # noqa: BLE001 - no internet must never break anything
        log(f"Phone alert failed ({title}): {e!r}")
        return False
    log(f"Phone alert sent: {title} - {message}")
    return ok


def fetch_commands(cfg: dict, since: str) -> tuple[list[str], str]:
    """Read new messages the phone sent to the command topic since `since`."""
    url = f"{cfg['ntfy_server'].rstrip('/')}/{command_topic(cfg)}/json?poll=1&since={since}"
    req = urllib.request.Request(url, headers={"User-Agent": "agent-babysitter"})
    commands = []
    with urllib.request.urlopen(req, timeout=5) as resp:
        for line in resp.read().decode("utf-8").splitlines():
            if not line.strip():
                continue
            msg = json.loads(line)
            if msg.get("event") == "message":
                commands.append(str(msg.get("message", "")).strip().lower())
                since = msg.get("id", since)
    return commands, since


def status_report(sessions: list[dict], paused: bool = False) -> str:
    now = time.time()
    lines = []
    for s in sessions:
        line = f"{s.get('project')}: working {format_duration(now - float(s.get('started_ts', now)))}"
        line += f", {s.get('steps', 0)} steps"
        if s.get("last_tool"):
            last = s["last_tool"] + (f" ({s['last_desc']})" if s.get("last_desc") else "")
            line += f". Last step {format_duration(now - s['last_activity'])} ago: {last}"
        lines.append(line)
    if not lines:
        lines.append("No agents working right now.")
    if paused:
        lines.append("Keep-awake is PAUSED from the tray icon.")
    plugged, percent = power_status()
    if percent is not None:
        lines.append(f"Power: {'plugged in' if plugged else 'on battery'}, {percent}%")
    return "\n".join(lines)


def setup_phone(topic: str | None) -> None:
    cfg = load_config()
    if topic:
        cfg["ntfy_topic"] = topic
    elif not cfg.get("ntfy_topic"):
        # A long random name works like a password: only people who know it get your alerts.
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alike characters
        cfg["ntfy_topic"] = "babysitter-" + "".join(secrets.choice(alphabet) for _ in range(12))
    save_config(cfg)
    print(f"""Phone alerts are ON.

1. Install the free "ntfy" app on your phone (Google Play or App Store).
2. In the app, tap "+" (Subscribe to topic) and enter exactly:

       {cfg['ntfy_topic']}

3. Back here, run:  python babysitter.py test-notify

Keep this topic name private - anyone who knows it can read your alerts.""")


# --------------------------------------------------------------------------- auto-resume

def handle_crash(session: dict, cfg: dict) -> None:
    """Claude's process vanished while a task was still running."""
    sid = session["session_id"]
    project = session.get("project", "Claude Code")
    exe = session.get("claude_exe") or shutil.which("claude")
    cwd = session.get("cwd") or ""

    if session.get("resumed"):
        # The resumed run has ended too. Don't loop; let the person look.
        session_file(sid).unlink(missing_ok=True)
        notify("Resumed run ended", f"{project}: the resumed Claude run has ended. "
               "Check the result when you're back.", tags=["information_source"])
        return

    if cfg.get("auto_resume") and exe and cwd and Path(cwd).is_dir():
        try:
            out = (HOME / f"resume-{sid}.log").open("a", encoding="utf-8")
            proc = subprocess.Popen(
                [exe, "--resume", sid, "-p", RESUME_PROMPT], cwd=cwd,
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        except OSError as e:
            log(f"Auto-resume failed for {sid}: {e!r}")
        else:
            session.update(resumed=True, claude_pid=proc.pid, claude_exe=exe)
            write_session(session)
            log(f"Claude closed mid-task in {project}; resumed it (pid {proc.pid})")
            notify("Claude crashed - resumed", f"{project}: Claude closed in the middle of the task, "
                   "so I restarted it to continue. It can only use tools you already allowed.",
                   high=True, tags=["arrows_counterclockwise"])
            return

    session_file(sid).unlink(missing_ok=True)
    hint = "" if cfg.get("auto_resume") else " (Auto-resume is off.)"
    log(f"Claude closed mid-task in {project}{hint}")
    notify("Claude stopped unexpectedly",
           f"{project}: Claude closed in the middle of the task.{hint}", high=True, tags=["x"])


# --------------------------------------------------------------------------- tray icon

def tray_image(color: str):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=color, outline="white", width=4)
    d.ellipse((24, 24, 40, 40), fill="white")
    return img


TRAY_COLORS = {"awake": "#2e9d57", "idle": "#8a8a8a", "paused": "#e08a1e"}


def make_tray(state: dict):
    """Create the tray icon, or None if the tray libraries aren't installed."""
    try:
        import pystray
    except ImportError:
        return None

    def show_status(icon, item):
        ctypes.windll.user32.MessageBoxW(None, status_report(active_sessions(), state["paused"]),
                                         "Agent Babysitter", 0x40)

    def toggle_pause(icon, item):
        state["paused"] = not state["paused"]
        log("Keep-awake paused from tray" if state["paused"] else "Keep-awake resumed from tray")
        state["wake"].set()

    def open_log(icon, item):
        os.startfile(LOGFILE)

    def quit_app(icon, item):
        state["stop"] = True
        state["wake"].set()

    menu = pystray.Menu(
        pystray.MenuItem("Status", show_status, default=True),
        pystray.MenuItem("Allow sleep (pause)", toggle_pause, checked=lambda item: state["paused"]),
        pystray.MenuItem("Open log", open_log),
        pystray.MenuItem("Quit", quit_app),
    )
    return pystray.Icon("agent-babysitter", tray_image(TRAY_COLORS["idle"]), "Agent Babysitter", menu)


def update_tray(icon, state: dict) -> None:
    if icon is None:
        return
    mode = "paused" if state["paused"] else ("awake" if state["awake"] else "idle")
    if state.get("mode") != mode:
        state["mode"] = mode
        icon.icon = tray_image(TRAY_COLORS[mode])
    icon.title = ("Agent Babysitter: " + state["text"])[:120]


# --------------------------------------------------------------------------- background loop

def run(watch: list[str], auto_exit: bool) -> None:
    existing = babysitter_pid()
    if existing and existing != os.getpid():
        log(f"Babysitter already running (pid {existing}); not starting another.")
        return
    HOME.mkdir(parents=True, exist_ok=True)
    PIDFILE.write_text(str(os.getpid()))
    log(f"Babysitter started (pid {os.getpid()})" + (f", watching {', '.join(watch)}" if watch else ""))

    state = {"stop": False, "paused": False, "awake": False, "text": "starting",
             "wake": threading.Event()}
    icon = make_tray(state) if load_config().get("tray") else None
    try:
        if icon is None:
            monitor_loop(watch, auto_exit, state, None)
        else:
            worker = threading.Thread(target=monitor_loop, args=(watch, auto_exit, state, icon), daemon=True)
            worker.start()
            icon.run()  # returns when monitor_loop calls icon.stop()
            state["stop"] = True
            state["wake"].set()
            worker.join(timeout=30)
    except KeyboardInterrupt:
        state["stop"] = True
    finally:
        if babysitter_pid() in (None, os.getpid()):
            PIDFILE.unlink(missing_ok=True)
        log("Babysitter stopped")


def monitor_loop(watch: list[str], auto_exit: bool, state: dict, icon) -> None:
    idle_since: float | None = None
    stuck_alerted: set[str] = set()
    was_plugged: bool | None = None
    battery_alerted = False
    cmd_since = str(int(time.time()))  # only answer commands sent from now on
    offline_since: float | None = None
    try:
        while not state["stop"]:
            cfg = load_config()
            now = time.time()
            table = process_table()

            # Crash detection: the Claude process of a working session has disappeared.
            for s in active_sessions():
                pid = s.get("claude_pid")
                if pid and not (pid in table and table[pid][1].lower() == "claude.exe"):
                    handle_crash(s, cfg)

            sessions = active_sessions()
            running = {name.lower() for _, name in table.values()}
            programs = [w for w in watch if w.lower() in running]
            busy = bool(sessions or programs)
            want_awake = busy and not state["paused"]

            if want_awake != state["awake"]:
                set_keep_awake(want_awake)
                state["awake"] = want_awake
                if want_awake:
                    what = [s.get("project", "?") for s in sessions] + programs
                    log(f"Agent working ({', '.join(what)}) -> keeping PC awake")
                else:
                    log("PC may sleep normally again" + (" (paused)" if busy else " - all agents finished"))

            # Commands from the phone; the same request tells us if the internet works.
            if cfg.get("ntfy_topic"):
                try:
                    commands, cmd_since = fetch_commands(cfg, cmd_since)
                except Exception:  # noqa: BLE001 - offline
                    commands = []
                    if offline_since is None:
                        offline_since = now
                        log("Internet seems to be down")
                else:
                    if offline_since is not None:
                        down = now - offline_since
                        log(f"Internet is back after {format_duration(down)}")
                        if down >= OFFLINE_ALERT_SECONDS and busy:
                            notify("Internet was down",
                                   f"No internet for {format_duration(down)} "
                                   f"(from {datetime.fromtimestamp(offline_since):%H:%M}). "
                                   "Claude may have stopped with a connection error - tap Status.",
                                   high=True, tags=["signal_strength"])
                        offline_since = None
                    if any(c in ("status", "s", "?") for c in commands):
                        notify("Agent status", status_report(sessions, state["paused"]), tags=["bar_chart"])
                    elif commands:
                        notify("Unknown command", 'Send "status" to see what your agents are doing.')

            # Stuck detection: no hook activity for a long time.
            stuck_after = float(cfg["stuck_minutes"]) * 60
            for s in sessions:
                sid = s.get("session_id", "?")
                quiet = now - s["last_activity"]
                if quiet >= stuck_after and sid not in stuck_alerted:
                    stuck_alerted.add(sid)
                    notify("Claude may be stuck",
                           f"{s.get('project')}: no activity for {format_duration(quiet)}. "
                           "It may be stuck or waiting for you.", high=True, tags=["hourglass"])
                elif quiet < stuck_after:
                    stuck_alerted.discard(sid)

            # Power: warn if unplugged or battery low while an agent works.
            plugged, percent = power_status()
            if busy and was_plugged is True and plugged is False:
                notify("Laptop unplugged", f"An agent is working but the laptop is on battery ({percent}%).",
                       high=True, tags=["electric_plug"])
            if busy and plugged is False and percent is not None \
                    and percent <= int(cfg["battery_warn_percent"]) and not battery_alerted:
                battery_alerted = True
                notify("Battery low", f"Battery at {percent}% while an agent is working.",
                       high=True, tags=["battery"])
            if plugged:
                battery_alerted = False
            was_plugged = plugged

            if state["paused"]:
                state["text"] = "paused - PC may sleep"
            elif busy:
                state["text"] = "keeping PC awake (" + ", ".join(
                    [s.get("project", "?") for s in sessions] + programs) + ")"
            else:
                state["text"] = "idle"
            update_tray(icon, state)

            if busy:
                idle_since = None
            elif auto_exit:
                idle_since = idle_since or now
                if now - idle_since >= IDLE_EXIT_SECONDS:
                    break

            state["wake"].wait(POLL_SECONDS)
            state["wake"].clear()
    finally:
        set_keep_awake(False)
        state["awake"] = False
        if icon is not None:
            icon.stop()


def start_background() -> None:
    """Launch `run --auto-exit` as a hidden, detached process if not already running."""
    if babysitter_pid():
        return
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        [str(pythonw if pythonw.exists() else exe), str(SCRIPT), "run", "--auto-exit"],
        creationflags=flags, close_fds=True,
        cwd=str(HOME),  # don't hold a project folder open, which would stop it being renamed
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


# --------------------------------------------------------------------------- hooks

def project_name(data: dict, session: dict | None) -> str:
    if session and session.get("project"):
        return session["project"]
    cwd = data.get("cwd") or ""
    return Path(cwd).name if cwd else "Claude Code"


def hook(event: str) -> None:
    """Called by Claude Code. Must never fail or block Claude, so errors are only logged."""
    try:
        raw = (sys.stdin.read() if sys.stdin else "").lstrip("﻿")  # Windows tools may add a BOM
        data = json.loads(raw) if raw.strip() else {}
        sid = str(data.get("session_id") or "unknown")
        f = session_file(sid)

        if event == "start":
            cwd = data.get("cwd") or ""
            previous = read_session(sid) or {}
            claude_pid = find_claude_ancestor()
            write_session({
                "session_id": sid,
                "project": Path(cwd).name if cwd else sid[:8],
                "cwd": cwd,
                "started": datetime.now().isoformat(timespec="seconds"),
                "started_ts": time.time(),
                "claude_pid": claude_pid,
                "claude_exe": process_path(claude_pid) if claude_pid else None,
                "resumed": previous.get("resumed", False),
            })
            start_background()

        elif event == "ping":
            # Claude used a tool: record progress (this also refreshes the timestamp).
            session = read_session(sid)
            if session is not None:
                tool_input = data.get("tool_input")
                desc = tool_input.get("description") if isinstance(tool_input, dict) else None
                session["steps"] = int(session.get("steps", 0)) + 1
                session["last_tool"] = str(data.get("tool_name") or "")
                session["last_desc"] = str(desc)[:80] if desc else ""
                write_session(session)

        elif event == "stop":
            # Claude finished its reply. Announce it if the task ran long enough
            # that you probably walked away.
            session = read_session(sid)
            f.unlink(missing_ok=True)
            if session and session.get("started_ts"):
                took = time.time() - float(session["started_ts"])
                if took >= float(load_config()["notify_after_minutes"]) * 60 or session.get("resumed"):
                    notify("Claude finished",
                           f"{project_name(data, session)}: task finished after {format_duration(took)}.",
                           tags=["white_check_mark"])

        elif event == "end":
            f.unlink(missing_ok=True)  # session closed normally; nothing to announce

        elif event == "attention":
            # Claude Code's Notification event: permission needed, or idle at the prompt.
            message = str(data.get("message") or "Claude needs your attention.")
            kind = str(data.get("notification_type") or "")
            if kind == "idle_prompt" or "waiting for your input" in message.lower():
                return  # already covered by the "finished" alert
            if f.exists():
                os.utime(f)
            notify("Claude needs you", f"{project_name(data, read_session(sid))}: {message}",
                   high=True, tags=["warning"])
    except Exception as e:  # noqa: BLE001 - a hook must never crash
        log(f"Hook '{event}' error: {e!r}")


HOOK_EVENTS = {
    "UserPromptSubmit": "start",    # you sent a prompt -> agent starts working
    "PostToolUse": "ping",          # agent used a tool -> still working
    "Notification": "attention",    # agent needs permission / attention
    "Stop": "stop",                 # agent finished its reply
    "SessionEnd": "end",            # session closed
}


def hook_command(action: str) -> str:
    # Forward slashes work in both cmd and Git Bash, which Claude Code may use for hooks.
    # If the script is missing, Python would exit with code 2, which makes Claude Code BLOCK
    # the prompt in every project. So check that it exists first, and do nothing if it doesn't.
    code = ("import os,sys,runpy;p=sys.argv[1];sys.argv=sys.argv[1:];"
            "os.path.isfile(p) and runpy.run_path(p,run_name='__main__')")
    return f'"{Path(sys.executable).as_posix()}" -c "{code}" "{APP_SCRIPT.as_posix()}" hook {action}'


def default_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def load_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8-sig").strip()
    return json.loads(text) if text else {}


def remove_our_hooks(settings: dict) -> None:
    hooks = settings.get("hooks", {})
    for event in list(hooks):
        groups = []
        for group in hooks[event]:
            kept = [h for h in group.get("hooks", []) if HOOK_MARKER not in h.get("command", "")]
            if kept:
                groups.append({**group, "hooks": kept})
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)


def install_hooks(path: Path, uninstall: bool = False) -> None:
    settings = load_settings(path)
    backup = path.with_name(path.name + ".babysitter-backup")
    if path.exists() and not backup.exists():  # keep the very first, untouched copy
        shutil.copy2(path, backup)
        print(f"Backed up {path} -> {backup}")

    remove_our_hooks(settings)  # avoids duplicates when installing twice
    if not uninstall:
        if SCRIPT != APP_SCRIPT.resolve():
            APP_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SCRIPT, APP_SCRIPT)
        hooks = settings.setdefault("hooks", {})
        for event, action in HOOK_EVENTS.items():
            group = {"hooks": [{"type": "command", "command": hook_command(action), "timeout": 10}]}
            if event == "PostToolUse":
                group = {"matcher": "*", **group}
            hooks.setdefault(event, []).append(group)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    print(("Removed" if uninstall else "Installed") + f" Agent Babysitter hooks in {path}")
    if not uninstall:
        print("New Claude Code sessions will now keep the PC awake while they work.")


def hook_interpreter(path: Path) -> str | None:
    """The Python the installed hooks run with (it may differ from the one you type
    'python' to get). None if any hook is missing."""
    if not APP_SCRIPT.is_file():
        return None
    try:
        hooks = load_settings(path).get("hooks", {})
    except (OSError, ValueError):
        return None
    exe = None
    for event, action in HOOK_EVENTS.items():
        tail = f'"{APP_SCRIPT.as_posix()}" hook {action}'
        found = [h.get("command", "") for g in hooks.get(event, []) for h in g.get("hooks", [])
                 if h.get("command", "").endswith(tail)]
        if not found:
            return None
        exe = found[0].split('"')[1]
    return exe if exe and Path(exe).is_file() else None


# --------------------------------------------------------------------------- status / check

def status() -> None:
    pid = babysitter_pid()
    print(f"Babysitter: {'running (pid ' + str(pid) + ')' if pid else 'not running'}")
    sessions = active_sessions()
    if sessions:
        print("Agents working now:")
        for s in sessions:
            ago = int(time.time() - s["last_activity"])
            print(f"  - {s.get('project')}  (started {s.get('started')}, {s.get('steps', 0)} steps, "
                  f"last activity {ago}s ago)")
    else:
        print("No agents working. The PC can sleep normally.")
    cfg = load_config()
    print(f"Phone alerts: {'ON (topic ' + cfg['ntfy_topic'] + ')' if cfg['ntfy_topic'] else 'off - run setup-phone'}")
    if cfg["ntfy_topic"]:
        print(f"Ask for status anytime: send \"status\" at {cfg['ntfy_server'].rstrip('/')}/{command_topic(cfg)}")
    print(f"Auto-resume: {'on' if cfg['auto_resume'] else 'off'}")
    plugged, percent = power_status()
    if percent is not None:
        print(f"Power: {'plugged in' if plugged else 'on battery'}, {percent}%")
    print(f"Log: {LOGFILE}")


def check(fix_lid: bool) -> None:
    """Pre-departure checklist."""
    cfg = load_config()
    problems = 0

    def row(ok: bool | None, text: str, fix: str = "") -> None:
        nonlocal problems
        mark = {True: "[ OK ]", False: "[FIX ]", None: "[ -- ]"}[ok]
        print(f"{mark} {text}")
        if ok is False:
            problems += 1
            if fix:
                print(f"         -> {fix}")

    if fix_lid:
        for args in (["powercfg", "/setacvalueindex", "SCHEME_CURRENT", *LID_GUIDS, "0"],
                     ["powercfg", "/setactive", "SCHEME_CURRENT"]):
            subprocess.run(args, creationflags=subprocess.CREATE_NO_WINDOW)
        print("Lid setting changed: closing the lid while plugged in now does nothing.\n")

    print("Agent Babysitter - ready to leave?\n")
    hook_python = hook_interpreter(default_settings_path())
    row(bool(hook_python), "Connected to Claude Code",
        "run: python babysitter.py install-hooks  (then open a NEW Claude Code session)")

    if cfg["ntfy_topic"]:
        try:
            fetch_commands(cfg, "1s")
            row(True, f"Phone alerts on, internet OK (topic {cfg['ntfy_topic']})")
        except Exception:  # noqa: BLE001
            row(False, "Phone alerts on, but ntfy can't be reached", "check the Wi-Fi / internet")
    else:
        row(False, "Phone alerts are off", "run: python babysitter.py setup-phone")

    plugged, percent = power_status()
    if percent is None:
        row(True, "Desktop PC (no battery)")
    else:
        row(bool(plugged), f"Charger {'plugged in' if plugged else 'NOT plugged in'} (battery {percent}%)",
            "plug in the charger")

    lid = lid_action_plugged_in()
    if percent is None:
        pass
    elif lid == 0:
        row(True, "Closing the lid won't put the laptop to sleep (while plugged in)")
    else:
        what = {1: "sleep", 2: "hibernate", 3: "shut down"}.get(lid, "probably sleep")
        row(False, f"Closing the lid will make the laptop {what}",
            "leave the lid OPEN, or run: python babysitter.py check --fix-lid")

    tray_python = hook_python or sys.executable  # the Python that actually shows the icon
    tray_ok = subprocess.run([tray_python, "-c", "import pystray, PIL"], capture_output=True,
                             creationflags=subprocess.CREATE_NO_WINDOW).returncode == 0
    row(tray_ok if cfg["tray"] else None,
        "Tray icon available" if tray_ok else "Tray icon libraries missing",
        f'run: & "{tray_python}" -m pip install --user pystray pillow')

    row(None, f"Auto-resume after a crash is {'ON' if cfg['auto_resume'] else 'OFF'}"
        + ("" if cfg["auto_resume"] else "  (turn on: python babysitter.py set auto_resume on)"))

    print()
    if problems:
        print(f"{problems} thing(s) to fix before you leave.")
    else:
        print("All good. Start your task in Claude Code, check the tray icon turns green, then go.")


# --------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> None:
    if os.name != "nt":
        sys.exit("Agent Babysitter currently supports Windows only.")

    p = argparse.ArgumentParser(prog="babysitter", description="Keep Windows awake while AI agents work.")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the babysitter in the foreground")
    r.add_argument("--watch", action="append", default=[], metavar="PROGRAM.exe",
                   help="also stay awake while this program runs (repeatable)")
    r.add_argument("--auto-exit", action="store_true", help=argparse.SUPPRESS)

    h = sub.add_parser("hook", help="(used by Claude Code hooks)")
    h.add_argument("event", choices=["start", "ping", "stop", "end", "attention"])

    for name in ("install-hooks", "uninstall-hooks"):
        s = sub.add_parser(name)
        s.add_argument("--settings", type=Path, default=default_settings_path())

    sp = sub.add_parser("setup-phone", help="turn on phone alerts (ntfy app)")
    sp.add_argument("--topic", help="use this ntfy topic instead of a random one")

    c = sub.add_parser("check", help="checklist before you leave the computer")
    c.add_argument("--fix-lid", action="store_true",
                   help="make closing the lid do nothing while plugged in")

    st = sub.add_parser("set", help="change a setting, e.g. set auto_resume on")
    st.add_argument("key", choices=list(DEFAULT_CONFIG))
    st.add_argument("value")

    sub.add_parser("test-notify", help="send a test alert to your phone")
    sub.add_parser("status", help="show what is being watched")

    args = p.parse_args(argv)
    if args.cmd == "run":
        run(args.watch, args.auto_exit)
    elif args.cmd == "hook":
        hook(args.event)
    elif args.cmd == "install-hooks":
        install_hooks(args.settings)
    elif args.cmd == "uninstall-hooks":
        install_hooks(args.settings, uninstall=True)
    elif args.cmd == "setup-phone":
        setup_phone(args.topic)
    elif args.cmd == "check":
        check(args.fix_lid)
    elif args.cmd == "set":
        set_setting(args.key, args.value)
    elif args.cmd == "test-notify":
        if not load_config().get("ntfy_topic"):
            sys.exit("Phone alerts are off. Run:  python babysitter.py setup-phone")
        ok = notify("Agent Babysitter test", "If you can read this, phone alerts work!", tags=["tada"],
                    status_button=False)
        print("Sent! Check your phone." if ok else f"Sending failed - see {LOGFILE}")
    elif args.cmd == "status":
        status()


if __name__ == "__main__":
    main()
