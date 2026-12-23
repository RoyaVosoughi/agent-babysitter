"""Agent Babysitter - keeps a Windows PC awake while an AI agent is working,
sends alerts to your phone, and can resume Claude if it crashes.

How it works
------------
* Antigravity's own agent reports the same way, through Antigravity's hooks.
  (Claude Code running inside Antigravity uses the Claude Code hooks.)
* Anything else (downloads, renders, scripts) is covered by activity detection,
  a list of programs to watch, or a manual "keep awake" switch.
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
  python babysitter.py check --window    the same, as a green or red window
  python babysitter.py status            what is being watched right now
  python babysitter.py set KEY VALUE     change a setting (e.g. set auto_resume on)
  python babysitter.py setup-phone       turn on phone alerts
  python babysitter.py test-notify       send a test alert to your phone
  python babysitter.py keep-awake [--hours N]  stay awake, whatever is running
  python babysitter.py allow-sleep       turn that off again
  python babysitter.py away on|off       "I'm out": stay awake and accept work from your phone
  python babysitter.py autostart on|off  run in the tray whenever Windows starts
  python babysitter.py install-hooks     connect to Claude Code and Antigravity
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
import urllib.error
import urllib.request
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

HOME = Path(os.environ.get("AGENT_BABYSITTER_HOME", Path.home() / ".agent-babysitter"))
SESSIONS = HOME / "sessions"
PIDFILE = HOME / "babysitter.pid"
LOGFILE = HOME / "babysitter.log"
CONFIG = HOME / "config.json"
MANUAL = HOME / "keep-awake.json"   # exists while the manual "keep awake" switch is on
TAKEOVER = HOME / "takeover"        # a newer babysitter asks the running one to leave
PAUSED = HOME / "paused"            # exists while keep-awake is paused from the tray
AWAY = HOME / "away.json"           # exists while "I'm away" is on

POLL_SECONDS = 10           # how often the background process checks
IDLE_EXIT_SECONDS = 120     # exit after being idle this long (auto mode)
STALE_SECONDS = 3 * 3600    # forget a session with no activity for this long
ANTIGRAVITY_STALE_SECONDS = 30 * 60  # shorter: its "stop" hook doesn't always fire
ACTIVITY_START_SECONDS = 60  # CPU/network must stay busy this long to count
OFFLINE_ALERT_SECONDS = 60  # report internet outages at least this long

DEFAULT_CONFIG = {
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",               # empty = phone alerts off
    "notify_after_minutes": 5,      # only announce "finished" for tasks at least this long
    "stuck_minutes": 20,            # alert when an agent shows no activity this long
    "battery_warn_percent": 20,     # alert when battery drops below this while working
    "auto_resume": False,           # restart Claude once if it closes in the middle of a task
    "tray": True,                   # show a tray icon while agents work
    "away_projects": "",            # folders for "I'm away", separated by ";" (empty = recent ones)
    "watch_programs": "",           # e.g. "ffmpeg.exe,blender.exe": awake while they run
    "watch_activity": False,        # awake while the CPU or network is busy
    "cpu_busy_percent": 30,         # "busy" means at least this much CPU ...
    "network_busy_kbps": 500,       # ... or this many KB per second on the network
    "activity_quiet_minutes": 5,    # may sleep after this long without activity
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


class MIB_IFROW(ctypes.Structure):
    _fields_ = (
        [("wszName", wintypes.WCHAR * 256)]
        + [(n, wintypes.DWORD) for n in ("dwIndex", "dwType", "dwMtu", "dwSpeed", "dwPhysAddrLen")]
        + [("bPhysAddr", ctypes.c_ubyte * 8)]
        + [(n, wintypes.DWORD) for n in (
            "dwAdminStatus", "dwOperStatus", "dwLastChange",
            "dwInOctets", "dwInUcastPkts", "dwInNUcastPkts", "dwInDiscards", "dwInErrors",
            "dwInUnknownProtos", "dwOutOctets", "dwOutUcastPkts", "dwOutNUcastPkts",
            "dwOutDiscards", "dwOutErrors", "dwOutQLen", "dwDescrLen")]
        + [("bDescr", ctypes.c_ubyte * 256)]
    )


def cpu_times() -> tuple[int, int] | None:
    """(idle, total) processor time since Windows started."""
    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    ticks = [(t.dwHighDateTime << 32) | t.dwLowDateTime for t in (idle, kernel, user)]
    return ticks[0], ticks[1] + ticks[2]  # kernel time already includes idle time


def network_bytes() -> dict[int, int]:
    """Bytes sent + received so far, per network adapter (loopback excluded)."""
    iphlpapi = ctypes.WinDLL("iphlpapi")
    size = wintypes.ULONG(0)
    iphlpapi.GetIfTable(None, ctypes.byref(size), False)  # asks how big the table is
    buf = ctypes.create_string_buffer(size.value or 1)
    if iphlpapi.GetIfTable(buf, ctypes.byref(size), False) != 0:
        return {}
    count = wintypes.DWORD.from_buffer(buf).value
    rows = (MIB_IFROW * count).from_buffer(buf, ctypes.sizeof(wintypes.DWORD))
    return {r.dwIndex: r.dwInOctets + r.dwOutOctets for r in rows if r.dwType != 24}


class ActivityMonitor:
    """Decides whether the computer is doing real work, from CPU and network use."""

    def __init__(self) -> None:
        self.previous = None
        self.busy_since: float | None = None
        self.last_busy = 0.0
        self.active = False

    def update(self, cfg: dict, now: float) -> bool:
        sample = (now, cpu_times(), network_bytes())
        previous, self.previous = self.previous, sample
        if previous is None or not previous[1] or not sample[1]:
            return self.active
        seconds = now - previous[0]
        total = sample[1][1] - previous[1][1]
        if seconds <= 0 or seconds > 60 or total <= 0:  # e.g. just woke from sleep
            self.busy_since = None
            return self.active
        cpu = 100 * (1 - (sample[1][0] - previous[1][0]) / total)
        # Windows lists one adapter several times, so take the busiest one instead of adding up.
        # The modulo handles the 32-bit counters wrapping around to zero.
        moved = [(v - previous[2][i]) % 2**32 for i, v in sample[2].items() if i in previous[2]]
        kbps = max(moved, default=0) / 1024 / seconds
        if cpu >= float(cfg["cpu_busy_percent"]) or kbps >= float(cfg["network_busy_kbps"]):
            self.busy_since = self.busy_since or previous[0]
            if self.active or now - self.busy_since >= ACTIVITY_START_SECONDS:
                self.active = True
                self.last_busy = now
        else:
            self.busy_since = None
            if now - self.last_busy >= float(cfg["activity_quiet_minutes"]) * 60:
                self.active = False
        return self.active


# --------------------------------------------------------------------------- manual switch

def manual_until() -> float | None:
    """None = off, 0 = on until switched off, otherwise the time it ends."""
    try:
        until = float(json.loads(MANUAL.read_text(encoding="utf-8"))["until"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if until and time.time() >= until:
        MANUAL.unlink(missing_ok=True)
        return None
    return until


def set_manual(on: bool, hours: float = 0) -> None:
    if on:
        HOME.mkdir(parents=True, exist_ok=True)
        MANUAL.write_text(json.dumps({"until": time.time() + hours * 3600 if hours else 0}),
                          encoding="utf-8")
    else:
        MANUAL.unlink(missing_ok=True)


# --------------------------------------------------------------------------- away mode
# Runs `claude remote-control` in your project folders, so the Claude phone app can start
# work there. It is restarted if it closes (it gives up after a long internet outage).

AWAY_MAX_PROJECTS = 8       # how many recent projects to offer
AWAY_RECENT_DAYS = 30


def recent_projects() -> list[str]:
    """Folders where Claude Code was used lately (in any editor), newest first."""
    chosen = str(load_config()["away_projects"]).strip()
    if chosen:
        return [d.strip() for d in chosen.split(";") if Path(d.strip()).is_dir()]
    newest = []
    for folder in (Path.home() / ".claude" / "projects").glob("*"):
        times = [(f.stat().st_mtime, f) for f in folder.glob("*.jsonl")]
        if times:
            newest.append(max(times))
    result: list[str] = []
    for mtime, transcript in sorted(newest, reverse=True):
        if len(result) >= AWAY_MAX_PROJECTS or time.time() - mtime > AWAY_RECENT_DAYS * 86400:
            break
        try:
            with transcript.open(encoding="utf-8") as f:
                for _, line in zip(range(50), f):
                    cwd = json.loads(line).get("cwd")
                    if cwd:
                        path = Path(cwd)
                        if (path.is_dir() and path != Path.home() and not path.name.startswith(".")
                                and str(path) not in result):
                            result.append(str(path))
                        break
        except (OSError, ValueError, AttributeError):
            continue
    return result


def find_claude_exe() -> str | None:
    """The `claude` command, or the copy that ships inside the editor extension."""
    found = shutil.which("claude")
    if found:
        return found
    copies = [p for editor in (".antigravity-ide", ".vscode", ".antigravity")
              for p in (Path.home() / editor / "extensions").glob(
                  "anthropic.claude-code-*/resources/native-binary/claude.exe")]
    return str(max(copies, key=lambda p: p.stat().st_mtime)) if copies else None


def load_away() -> dict | None:
    try:
        return json.loads(AWAY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_away(away: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    AWAY.write_text(json.dumps(away), encoding="utf-8")


def start_server(exe: str, folder: str) -> int | None:
    """Open a Remote Control window for one project; returns its process id."""
    # Don't pass on the settings of a Claude session we may have been started from.
    env = {k: v for k, v in os.environ.items()
           if k == "CLAUDE_CONFIG_DIR" or not k.upper().startswith("CLAUDE")}
    try:
        return subprocess.Popen([exe, "remote-control", "--name", Path(folder).name,
                                 "--spawn", "same-dir"], cwd=folder,
                                env=env, creationflags=subprocess.CREATE_NEW_CONSOLE).pid
    except OSError as e:
        log(f"Could not start Remote Control in {folder}: {e!r}")
        return None


def server_alive(pid: int | None) -> bool:
    path = process_path(pid) if pid and pid_alive(pid) else None
    return bool(path) and Path(path).name.lower() == "claude.exe"


def tend_away(away: dict, online: bool) -> None:
    """Restart any Remote Control window that has closed."""
    exe = find_claude_exe()
    changed = False
    for folder, server in away["servers"].items():
        if server_alive(server.get("pid")) or server.get("failed") or not exe or not online:
            continue
        if time.time() - server.get("started", 0) < 60:
            continue  # wait a minute between attempts
        name = Path(folder).name
        if time.time() - server.get("started", 0) < 180:
            server["failed"] = True
            notify("Remote Control closed",
                   f"{name}: the window closed right away. Check it on the laptop.",
                   high=True, tags=["x"])
        else:
            server.update(pid=start_server(exe, folder), started=time.time())
            log(f"Restarted Remote Control for {name}")
        changed = True
    if changed and AWAY.exists():  # don't switch away mode back on if it was just turned off
        save_away(away)


def away_on(folder: str) -> str:
    """Start away mode for one project. Returns a message saying what happened."""
    exe = find_claude_exe()
    if not exe:
        return "Claude Code wasn't found."
    away_off()  # only one project at a time
    name = Path(folder).name
    save_away({"since": time.time(),
               "servers": {folder: {"pid": start_server(exe, folder), "started": time.time()}}})
    notify("Away mode on", f"In the Claude app, open Code. Ready for: {name}", tags=["house"])
    return f"Away mode is on for {name}. If its window asks a question, type y and press Enter."


def away_off() -> str:
    away = load_away()
    AWAY.unlink(missing_ok=True)
    for server in (away or {}).get("servers", {}).values():
        if server_alive(server.get("pid")):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(server["pid"])], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    return "Away mode is off." if away else "Away mode was not on."


def pick_project() -> None:
    """A small window: choose one project, then start away mode for it."""
    import tkinter as tk
    from tkinter import filedialog, messagebox

    folders = recent_projects()
    root = tk.Tk()
    root.title("Agent Babysitter - I'm away")
    root.attributes("-topmost", True)
    tk.Label(root, text="Which project do you want to work on from your phone?",
             padx=16, pady=10).pack()
    box = tk.Listbox(root, width=50, height=max(4, len(folders)), exportselection=False)
    for folder in folders:
        box.insert("end", Path(folder).name)
    if folders:
        box.selection_set(0)
    box.pack(padx=16)
    tk.Label(root, text="A black window will open. If it asks a question, type y and press Enter.",
             padx=16, pady=8).pack()

    def start(folder: str) -> None:
        root.destroy()
        message = away_on(folder)
        log(message)
        if load_away():
            start_background()
        else:
            messagebox.showerror("Agent Babysitter", message)

    def start_selected(event=None) -> None:
        if box.curselection():
            start(folders[box.curselection()[0]])

    def other_folder() -> None:
        folder = filedialog.askdirectory(parent=root, title="Choose a project folder")
        if folder:
            start(str(Path(folder)))

    buttons = tk.Frame(root, pady=10)
    buttons.pack()
    for text, action in (("Start", start_selected), ("Other folder...", other_folder),
                         ("Cancel", root.destroy)):
        tk.Button(buttons, text=text, width=14, command=action).pack(side="left", padx=4)
    box.bind("<Double-Button-1>", start_selected)
    root.bind("<Return>", start_selected)
    root.focus_force()
    root.mainloop()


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
            limit = ANTIGRAVITY_STALE_SECONDS if f.stem.startswith("ag-") else STALE_SECONDS
            if now - f.stat().st_mtime > limit:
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

    def toggle_manual(icon, item):
        on = manual_until() is None
        set_manual(on)
        if on:
            state["paused"] = False
        state["wake"].set()

    def can_i_leave(icon, item):
        # A separate process, for the same reason as the project picker below.
        subprocess.Popen([sys.executable, str(SCRIPT), "check", "--window"], cwd=str(HOME),
                         creationflags=subprocess.CREATE_NO_WINDOW)

    def choose_project(icon, item):
        # A separate process: the picker window can't share a thread with the tray icon.
        state["paused"] = False
        subprocess.Popen([sys.executable, str(SCRIPT), "away", "on"], cwd=str(HOME),
                         creationflags=subprocess.CREATE_NO_WINDOW)

    def stop_away(icon, item):
        away_off()
        state["wake"].set()

    def open_log(icon, item):
        os.startfile(LOGFILE)

    def quit_app(icon, item):
        away_off()  # otherwise its windows would reopen the next time the babysitter starts
        state["stop"] = True
        state["wake"].set()

    menu = pystray.Menu(
        pystray.MenuItem("Can I leave now?", can_i_leave),
        pystray.MenuItem("Status", show_status, default=True),
        pystray.MenuItem("I'm away - choose a project...", choose_project),
        pystray.MenuItem("Turn OFF away mode", stop_away,
                         enabled=lambda item: load_away() is not None),
        pystray.MenuItem("Keep awake now", toggle_manual,
                         checked=lambda item: manual_until() is not None),
        pystray.MenuItem("Allow sleep (pause)", toggle_pause, checked=lambda item: state["paused"]),
        pystray.MenuItem("Open log", open_log),
        pystray.MenuItem("Quit", quit_app),
    )
    return pystray.Icon("agent-babysitter", tray_image(TRAY_COLORS["idle"]), "Agent Babysitter", menu)


def update_tray(icon, state: dict) -> None:
    if icon is None:
        return
    away = load_away() is not None
    if state.get("away") != away:
        state["away"] = away
        icon.update_menu()  # so "Turn OFF away mode" becomes clickable
    mode = "paused" if state["paused"] else ("awake" if state["awake"] else "idle")
    if state.get("mode") != mode:
        state["mode"] = mode
        icon.icon = tray_image(TRAY_COLORS[mode])
    icon.title = ("Agent Babysitter: " + state["text"])[:120]


# --------------------------------------------------------------------------- background loop

def run(watch: list[str], auto_exit: bool) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    existing = babysitter_pid()
    if existing and existing != os.getpid():
        if auto_exit:
            log(f"Babysitter already running (pid {existing}); not starting another.")
            return
        # A permanent babysitter replaces a temporary or older one.
        TAKEOVER.write_text(str(os.getpid()))
        while (other := babysitter_pid()) and other != os.getpid():
            time.sleep(2)
            try:
                if TAKEOVER.read_text() != str(os.getpid()):
                    return  # an even newer one is waiting; let it take over
            except OSError:
                TAKEOVER.write_text(str(os.getpid()))  # ask again
    TAKEOVER.unlink(missing_ok=True)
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
    activity = ActivityMonitor()
    try:
        while not state["stop"]:
            cfg = load_config()
            now = time.time()
            table = process_table()
            if TAKEOVER.exists():
                log("A newer babysitter is taking over")
                break

            # Antigravity was closed: its sessions are over.
            for s in active_sessions():
                if s.get("app_pid") and s["app_pid"] not in table:
                    session_file(s["session_id"]).unlink(missing_ok=True)

            # Crash detection: the Claude process of a working session has disappeared.
            for s in active_sessions():
                pid = s.get("claude_pid")
                if pid and not (pid in table and table[pid][1].lower() == "claude.exe"):
                    handle_crash(s, cfg)

            sessions = active_sessions()
            running = {name.lower() for _, name in table.values()}
            wanted = watch + [w.strip() for w in str(cfg["watch_programs"]).split(",") if w.strip()]
            programs = [w for w in wanted if w.lower() in running]
            other = list(programs)
            away = load_away()
            if away:
                tend_away(away, online=offline_since is None)
                other.append("away mode")
            if manual_until() is not None:
                other.append("switched on by you")
            if cfg["watch_activity"] and activity.update(cfg, now):
                other.append("computer activity")
            busy = bool(sessions or other)
            want_awake = busy and not state["paused"]

            if state["paused"]:  # lets the "Can I leave now?" window know
                PAUSED.touch()
            else:
                PAUSED.unlink(missing_ok=True)

            if want_awake != state["awake"]:
                set_keep_awake(want_awake)
                state["awake"] = want_awake
                if want_awake:
                    what = [s.get("project", "?") for s in sessions] + other
                    log(f"Busy ({', '.join(what)}) -> keeping PC awake")
                else:
                    log("PC may sleep normally again" + (" (paused)" if busy else " - nothing left to do"))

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
                    notify(f"{s.get('agent', 'Claude')} may be stuck",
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
                    [s.get("project", "?") for s in sessions] + other) + ")"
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
        PAUSED.unlink(missing_ok=True)
        if icon is not None:
            icon.stop()


def start_background(permanent: bool = False) -> None:
    """Launch `run` as a hidden, detached process. Unless permanent, it exits when
    there is nothing to do, and isn't started if one is already running."""
    if babysitter_pid() and not permanent:
        return
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        [str(pythonw if pythonw.exists() else exe), str(APP_SCRIPT if permanent else SCRIPT), "run",
         *([] if permanent else ["--auto-exit"])],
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
                session.pop("waiting", None)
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
            session = read_session(sid)
            if session is not None:
                if kind == "permission_prompt" or "permission" in message.lower():
                    session["waiting"] = True  # "Can I leave now?" shows this until the next step
                write_session(session)
            notify("Claude needs you", f"{project_name(data, session)}: {message}",
                   high=True, tags=["warning"])
    except Exception as e:  # noqa: BLE001 - a hook must never crash
        log(f"Hook '{event}' error: {e!r}")


def find_antigravity_ancestor() -> int | None:
    table = process_table()
    pid = os.getpid()
    for _ in range(8):
        pid = table.get(pid, (0, ""))[0]
        if not pid or pid not in table:
            return None
        if table[pid][1].lower().startswith(("antigravity", "language_server")):
            return pid
    return None


def antigravity_hook(event: str) -> None:
    """Called by Antigravity, which expects a JSON answer. Must never fail or block it."""
    try:
        raw = (sys.stdin.read() if sys.stdin else "").lstrip("\ufeff")
        data = json.loads(raw) if raw.strip() else {}
        sid = "ag-" + str(data.get("conversationId") or "unknown")
        session = read_session(sid)

        if event == "stop":
            if data.get("fullyIdle") is False:  # background tasks still running
                return
            session_file(sid).unlink(missing_ok=True)
            if session:
                took = time.time() - float(session.get("started_ts", time.time()))
                if data.get("terminationReason") == "ERROR":
                    notify("Antigravity stopped with an error", f"{session['project']}: "
                           f"{str(data.get('error') or 'unknown error')[:200]}", high=True, tags=["x"])
                elif took >= float(load_config()["notify_after_minutes"]) * 60:
                    notify("Antigravity finished", f"{session['project']}: task finished after "
                           f"{format_duration(took)}.", tags=["white_check_mark"])
            return

        if session is None:
            paths = data.get("workspacePaths") or []
            session = {
                "session_id": sid, "agent": "Antigravity",
                "project": Path(paths[0]).name if paths else "Antigravity",
                "started": datetime.now().isoformat(timespec="seconds"),
                "started_ts": time.time(), "app_pid": find_antigravity_ancestor(),
            }
        if event == "ping":
            session["steps"] = int(session.get("steps", 0)) + 1
            session["last_tool"] = str((data.get("toolCall") or {}).get("name") or "")
        write_session(session)
        start_background()
    except Exception as e:  # noqa: BLE001 - a hook must never crash
        log(f"Antigravity hook '{event}' error: {e!r}")
    finally:
        print(json.dumps({"decision": "stop"} if event == "stop" else {}))


ANTIGRAVITY_HOOKS = Path.home() / ".gemini" / "config" / "hooks.json"
ANTIGRAVITY_WRAPPER = HOME / "app" / "antigravity-hook.cmd"
ANTIGRAVITY_NAME = "agent-babysitter"


def install_antigravity(uninstall: bool = False) -> None:
    if not uninstall and not (Path.home() / ".gemini").is_dir():
        return  # Antigravity isn't installed
    if uninstall and not ANTIGRAVITY_HOOKS.exists():
        return
    hooks = load_settings(ANTIGRAVITY_HOOKS)
    backup = ANTIGRAVITY_HOOKS.with_name("hooks.json.babysitter-backup")
    if ANTIGRAVITY_HOOKS.exists() and not backup.exists():
        shutil.copy2(ANTIGRAVITY_HOOKS, backup)
    hooks.pop(ANTIGRAVITY_NAME, None)
    if not uninstall:
        # A small .cmd file avoids quoting problems with the way Windows runs hook commands.
        python = Path(sys.executable).with_name("python.exe")
        ANTIGRAVITY_WRAPPER.parent.mkdir(parents=True, exist_ok=True)
        ANTIGRAVITY_WRAPPER.write_text(
            "@echo off\n"
            f'if exist "{APP_SCRIPT}" "{python}" "{APP_SCRIPT}" antigravity %1\n',
            encoding="mbcs")
        path = str(ANTIGRAVITY_WRAPPER)
        path = f'"{path}"' if " " in path else path

        def handler(action: str) -> dict:
            return {"type": "command", "command": f"{path} {action}", "timeout": 10}

        hooks[ANTIGRAVITY_NAME] = {
            "PreInvocation": [handler("start")],
            "PostToolUse": [{"matcher": "*", "hooks": [handler("ping")]}],
            "Stop": [handler("stop")],
        }
    ANTIGRAVITY_HOOKS.parent.mkdir(parents=True, exist_ok=True)
    ANTIGRAVITY_HOOKS.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
    print(("Removed" if uninstall else "Installed") + f" Antigravity hooks in {ANTIGRAVITY_HOOKS}")


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "AgentBabysitter"


def autostart_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_NAME)
        return True
    except OSError:
        return False


def set_autostart(on: bool) -> None:
    import winreg
    if on:
        if not APP_SCRIPT.is_file():
            sys.exit("Run install-hooks first.")
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, f'"{pythonw}" "{APP_SCRIPT}" run')
        start_background(permanent=True)
    elif autostart_enabled():
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_NAME)
    print(f"Start with Windows: {'on' if on else 'off'}")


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

    if path == default_settings_path():  # not when testing with --settings
        install_antigravity(uninstall)
        if uninstall:
            away_off()
            set_autostart(False)
            set_manual(False)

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

def cfg_bool(key: str) -> bool:
    return bool(load_config()[key])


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
        print("No agents working.")
    if manual_until() is not None:
        print("Keep awake: switched ON by you")
    away = load_away()
    print("Away mode: " + ("ON for " + ", ".join(Path(f).name for f in away["servers"]) if away else "off"))
    print(f"Watch CPU/network activity: {'on' if cfg_bool('watch_activity') else 'off'}")
    print(f"Start with Windows: {'on' if autostart_enabled() else 'off'}")
    cfg = load_config()
    print(f"Phone alerts: {'ON (topic ' + cfg['ntfy_topic'] + ')' if cfg['ntfy_topic'] else 'off - run setup-phone'}")
    if cfg["ntfy_topic"]:
        print(f"Ask for status anytime: send \"status\" at {cfg['ntfy_server'].rstrip('/')}/{command_topic(cfg)}")
    print(f"Auto-resume: {'on' if cfg['auto_resume'] else 'off'}")
    plugged, percent = power_status()
    if percent is not None:
        print(f"Power: {'plugged in' if plugged else 'on battery'}, {percent}%")
    print(f"Log: {LOGFILE}")


RESTART_KEYS = (r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired",
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending")


def windows_restart_waiting() -> bool:
    """True if Windows has installed an update and is waiting to restart."""
    import winreg
    for key in RESTART_KEYS:  # these keys only exist while a restart is waiting
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key))
            return True
        except OSError:
            continue
    return False


def internet_works(cfg: dict) -> bool:
    try:
        if cfg["ntfy_topic"]:
            fetch_commands(cfg, "1s")
        else:
            urllib.request.urlopen("https://api.anthropic.com", timeout=5).close()
    except urllib.error.HTTPError:
        return True  # a server answered, so the internet works
    except Exception:  # noqa: BLE001
        return False
    return True


def fix_lid_setting() -> None:
    for args in (["powercfg", "/setacvalueindex", "SCHEME_CURRENT", *LID_GUIDS, "0"],
                 ["powercfg", "/setactive", "SCHEME_CURRENT"]):
        subprocess.run(args, creationflags=subprocess.CREATE_NO_WINDOW)


def departure_checks() -> list[dict]:
    """Everything that could stop the work while you are out.

    ok: True = fine, False = fix it before you leave, None = good to know.
    button: optional (text, function) that helps to fix it.
    """
    cfg = load_config()
    rows: list[dict] = []

    def row(ok: bool | None, text: str, fix: str = "", button: tuple | None = None) -> None:
        rows.append({"ok": ok, "text": text, "fix": fix, "button": button})

    plugged, percent = power_status()
    if percent is None:
        row(True, "This computer has no battery to run out")
    elif plugged:
        row(True, f"The charger is connected (battery {percent}%)")
    else:
        row(False, f"The charger is not connected (battery {percent}%)", "Plug in the charger.")

    lid = lid_action_plugged_in()
    if percent is not None:
        if lid == 0:
            row(True, "Closing the lid won't stop the work (while plugged in)")
        else:
            what = {1: "sleep", 2: "hibernate", 3: "shut down"}.get(lid, "probably sleep")
            row(False, f"Closing the lid will make the laptop {what}",
                "Change this setting with: python babysitter.py check --fix-lid",
                ("Fix it", fix_lid_setting))

    if internet_works(cfg):
        row(True, "The internet works")
    else:
        row(False, "The internet or the alert service can't be reached", "Check your Wi-Fi.",
            ("Open Wi-Fi settings", lambda: os.startfile("ms-settings:network-status")))

    if windows_restart_waiting():
        row(False, "Windows is waiting to restart",
            "Save your work and restart before you start a long task.",
            ("Open Windows Update", lambda: os.startfile("ms-settings:windowsupdate")))
    else:
        row(True, "Windows is not waiting to restart")

    if hook_interpreter(default_settings_path()):
        row(True, "Babysitter is connected to Claude Code")
    else:
        row(False, "Babysitter is not connected to Claude Code",
            "Run: python babysitter.py install-hooks  (then open a NEW Claude Code session)")
    if (Path.home() / ".gemini").is_dir():
        try:
            connected = ANTIGRAVITY_NAME in load_settings(ANTIGRAVITY_HOOKS)
        except (OSError, ValueError):
            connected = False
        row(True if connected else None,
            f"Babysitter is {'' if connected else 'not '}connected to Antigravity's own agent",
            "" if connected else "Only needed if you use it. Run: python babysitter.py install-hooks")

    if PAUSED.exists() and babysitter_pid():
        row(False, "Keeping the PC awake is paused",
            'Right-click the tray icon and untick "Allow sleep (pause)".')

    sessions = active_sessions()
    for s in sessions:
        if s.get("waiting"):
            row(False, f"{s.get('project')}: Claude asked for your permission",
                "Answer it before you go. Already answered? Then this disappears after the step ends.")
    if not sessions:
        row(None, "No agent is working right now", "Start your task first, then check again.")
    elif babysitter_pid():
        row(True, "Working now: " + ", ".join(str(s.get("project")) for s in sessions))
    else:
        row(False, "An agent is working, but Babysitter is not running",
            "The PC may sleep. Click Start.", ("Start", start_background))

    if cfg["ntfy_topic"]:
        row(True, "Phone alerts are on")
    else:
        row(None, "Phone alerts are off", "You won't get a message if the work stops. "
            "Run: python babysitter.py setup-phone")
    return rows


def check(fix_lid: bool) -> None:
    """Pre-departure checklist in the terminal."""
    if fix_lid:
        fix_lid_setting()
        print("Lid setting changed: closing the lid while plugged in now does nothing.\n")
    print("Agent Babysitter - can I leave now?\n")
    rows = departure_checks()
    for r in rows:
        print({True: "[ OK ]", False: "[FIX ]", None: "[NOTE]"}[r["ok"]], r["text"])
        if r["fix"]:
            print(f"         -> {r['fix']}")
    cfg = load_config()
    if cfg["tray"]:  # ask the Python that actually shows the icon
        python = hook_interpreter(default_settings_path()) or sys.executable
        if subprocess.run([python, "-c", "import pystray, PIL"], capture_output=True,
                          creationflags=subprocess.CREATE_NO_WINDOW).returncode:
            print(f'[NOTE] Tray icon libraries are missing\n         -> run: & "{python}" -m pip install '
                  "--user pystray pillow")
    print()
    problems = sum(r["ok"] is False for r in rows)
    print(f"NOT YET: {problems} thing(s) to fix before you leave." if problems
          else "YES, you can leave. No problems found." if active_sessions()
          else "READY. No problems found. Start your task, then go.")


def check_window() -> None:
    """The "Can I leave now?" window: one big green or red answer, and the reasons."""
    import queue
    import tkinter as tk

    green, red, grey = "#1f7a43", "#b3261e", "#5f6368"
    root = tk.Tk()
    root.title("Agent Babysitter")
    root.configure(bg="white")
    root.resizable(False, False)
    root.attributes("-topmost", True)
    banner = tk.Label(root, fg="white", font=("Segoe UI", 20, "bold"), width=30, pady=20)
    banner.pack(fill="x")
    body = tk.Frame(root, bg="white", padx=20, pady=12)
    body.pack(fill="x")
    results: queue.Queue = queue.Queue()

    def work() -> None:  # in the background, so the window doesn't freeze without internet
        try:
            results.put(departure_checks())
        except Exception as e:  # noqa: BLE001 - never show green after a failed check
            log(f"Check failed: {e!r}")
            results.put([{"ok": False, "text": "The check itself failed",
                          "fix": f"See {LOGFILE}", "button": None}])

    def refresh() -> None:
        again.configure(state="disabled")
        banner.configure(text="Checking...", bg=grey)
        threading.Thread(target=work, daemon=True).start()
        root.after(100, wait)

    def wait() -> None:
        try:
            show(results.get_nowait())
        except queue.Empty:
            root.after(100, wait)

    def press(action) -> None:
        try:
            action()
        except OSError as e:
            log(f"Could not open the fix: {e!r}")
        refresh()

    def show(rows: list[dict]) -> None:
        for child in body.winfo_children():
            child.destroy()
        problems = sum(r["ok"] is False for r in rows)
        if problems:
            banner.configure(bg=red, text=f"Not yet: {problems} thing{'s' * (problems > 1)} to fix")
        elif active_sessions():
            banner.configure(bg=green, text="Yes, you can leave")
        else:
            banner.configure(bg=green, text="Ready: start your task")
        for r in sorted(rows, key=lambda r: {False: 0, None: 1, True: 2}[r["ok"]]):
            mark, color = {True: ("\u2714", green), False: ("\u2716", red), None: ("i", grey)}[r["ok"]]
            line = tk.Frame(body, bg="white", pady=4)
            line.pack(fill="x")
            tk.Label(line, text=mark, fg=color, bg="white", width=2,
                     font=("Segoe UI", 12, "bold")).pack(side="left", anchor="n")
            words = tk.Frame(line, bg="white")
            words.pack(side="left", fill="x", expand=True)
            tk.Label(words, text=r["text"], bg="white", font=("Segoe UI", 11), anchor="w",
                     justify="left", wraplength=400).pack(fill="x")
            if r["button"]:
                text, action = r["button"]
                tk.Button(line, text=text, command=lambda a=action: press(a)).pack(side="right", padx=4)
            if r["fix"] and not (r["button"] and r["button"][0] == "Fix it"):
                tk.Label(words, text=r["fix"], bg="white", fg=grey, font=("Segoe UI", 9), anchor="w",
                         justify="left", wraplength=400).pack(fill="x")
        again.configure(state="normal")

    tk.Label(root, text="This checks for common problems. Claude may still stop to ask you a question.",
             bg="white", fg=grey, font=("Segoe UI", 9), padx=20).pack(fill="x")
    buttons = tk.Frame(root, bg="white", pady=14)
    buttons.pack()
    again = tk.Button(buttons, text="Check again", width=14, command=refresh)
    again.pack(side="left", padx=4)
    tk.Button(buttons, text="Close", width=14, command=root.destroy).pack(side="left", padx=4)
    root.bind("<Escape>", lambda event: root.destroy())
    refresh()
    root.focus_force()
    root.mainloop()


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

    ag = sub.add_parser("antigravity", help="(used by Antigravity hooks)")
    ag.add_argument("event", choices=["start", "ping", "stop"])

    aw = sub.add_parser("away", help="stay awake and accept work from your phone")
    aw.add_argument("value", choices=["on", "off"])
    aw.add_argument("--project", help="project folder (without it, a window lets you choose)")
    k = sub.add_parser("keep-awake", help="stay awake until switched off")
    k.add_argument("--hours", type=float, default=0, help="switch off by itself after this long")
    sub.add_parser("allow-sleep", help="turn keep-awake off")
    a = sub.add_parser("autostart", help="start in the tray with Windows")
    a.add_argument("value", choices=["on", "off"])

    for name in ("install-hooks", "uninstall-hooks"):
        s = sub.add_parser(name)
        s.add_argument("--settings", type=Path, default=default_settings_path())

    sp = sub.add_parser("setup-phone", help="turn on phone alerts (ntfy app)")
    sp.add_argument("--topic", help="use this ntfy topic instead of a random one")

    c = sub.add_parser("check", help="checklist before you leave the computer")
    c.add_argument("--fix-lid", action="store_true",
                   help="make closing the lid do nothing while plugged in")
    c.add_argument("--window", action="store_true", help="show the answer in a window")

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
    elif args.cmd == "antigravity":
        antigravity_hook(args.event)
    elif args.cmd == "away":
        if args.value == "off":
            print(away_off())
        elif args.project:
            print(away_on(str(Path(args.project).resolve())))
            start_background()
        else:
            pick_project()
    elif args.cmd == "keep-awake":
        set_manual(True, args.hours)
        start_background()
        print(f"Keeping the PC awake {f'for {args.hours:g} h' if args.hours else 'until allow-sleep'}.")
    elif args.cmd == "allow-sleep":
        set_manual(False)
        print("Keep-awake switched off.")
    elif args.cmd == "autostart":
        set_autostart(args.value == "on")
    elif args.cmd == "install-hooks":
        install_hooks(args.settings)
    elif args.cmd == "uninstall-hooks":
        install_hooks(args.settings, uninstall=True)
    elif args.cmd == "setup-phone":
        setup_phone(args.topic)
    elif args.cmd == "check":
        if args.window:
            check_window()
        else:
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
