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
  python babysitter.py app               the main window (what the desktop icon opens)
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
  python babysitter.py setup [--language fa]  graphical installer (English or Persian)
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
import uuid
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

VERSION = "0.5.2"

HOME = Path(os.environ.get("AGENT_BABYSITTER_HOME", Path.home() / ".agent-babysitter"))
SESSIONS = HOME / "sessions"
PIDFILE = HOME / "babysitter.pid"
LOGFILE = HOME / "babysitter.log"
CONFIG = HOME / "config.json"
MANUAL = HOME / "keep-awake.json"   # exists while the manual "keep awake" switch is on
TAKEOVER = HOME / "takeover"        # a newer babysitter asks the running one to leave
PAUSED = HOME / "paused"            # exists while keep-awake is paused from the tray
AWAY = HOME / "away.json"           # exists while "I'm away" is on
STATE = HOME / "state.json"         # what the background process is doing, for the main window

POLL_SECONDS = 10           # how often the background process checks
IDLE_EXIT_SECONDS = 120     # exit after being idle this long (auto mode)
STALE_SECONDS = 3 * 3600    # forget a session with no activity for this long
ANTIGRAVITY_STALE_SECONDS = 30 * 60  # shorter: its "stop" hook doesn't always fire
ACTIVITY_START_SECONDS = 60  # CPU/network must stay busy this long to count
OFFLINE_ALERT_SECONDS = 60  # report internet outages at least this long

DEFAULT_CONFIG = {
    "away_share_chats": True,       # in away mode, show open Claude chats in the phone app
    "language": "en",               # "en" or "fa" (Persian): tray, windows and phone alerts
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
APP_ICON = APP_SCRIPT.with_name("icon.ico")

# The .exe version (see installer/) has Python inside it. It has two programs: one for windows
# and the tray, and one for Claude Code's hooks and the terminal, because only that kind of
# program can read what the hooks send.
FROZEN = getattr(sys, "frozen", False)
WINDOW_EXE = Path(sys.executable).with_name("AgentBabysitter.exe")
CLI_EXE = Path(sys.executable).with_name("babysitter-cli.exe")
if FROZEN:
    APP_ICON = SCRIPT.with_name("icon.ico")

HOOK_MARKERS = ("babysitter.py", CLI_EXE.name)


def installed() -> bool:
    return FROZEN or APP_SCRIPT.is_file()


def window_command(*args: str, script: Path = SCRIPT) -> list[str]:
    """The command that runs this app without a black terminal window."""
    if FROZEN:
        return [str(WINDOW_EXE), *args]
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return [str(pythonw if pythonw.exists() else sys.executable), str(script), *args]

# --------------------------------------------------------------------------- language
# Everything shown in the tray, in windows and on the phone goes through t(). The terminal
# stays in English, because Windows terminals can't show right-to-left text properly.

LANGUAGES = {"en": "English", "fa": "فارسی"}

PERSIAN = {
    "Your open Claude chats are there too.": "گفتگوهای باز Claude هم آنجا هستند.",
    "Open my screen": "صفحهٔ کامپیوترم",
    "Chrome Remote Desktop is running: you can open your screen from the phone":
        "Chrome Remote Desktop روشن است: می‌توانید صفحهٔ کامپیوتر را از گوشی ببینید",
    "Chrome Remote Desktop is not running": "Chrome Remote Desktop روشن نیست",
    "You can't open your screen from the phone. Restart the computer, then check again.":
        "صفحهٔ کامپیوتر را از گوشی نمی‌توانید ببینید. کامپیوتر را Restart کنید و دوباره بررسی کنید.",
    # tray icon
    "Can I leave now?": "الان می‌توانم بروم؟",
    "Status": "وضعیت",
    "I'm away - choose a project...": "بیرون هستم - انتخاب پروژه...",
    "Turn OFF away mode": "خاموش کردن حالت بیرون",
    "Keep awake now": "بیدار نگه داشتن کامپیوتر",
    "Allow sleep (pause)": "اجازهٔ خواب (توقف موقت)",
    "Open log": "باز کردن گزارش برنامه",
    "Quit": "خروج",
    "starting": "در حال شروع",
    "idle": "بیکار",
    "paused - PC may sleep": "توقف موقت - کامپیوتر ممکن است بخوابد",
    "keeping PC awake ({what})": "کامپیوتر بیدار می‌ماند ({what})",
    "away mode": "حالت بیرون",
    "switched on by you": "روشن‌شده توسط شما",
    "computer activity": "فعالیت کامپیوتر",

    # durations and the status report
    "{n} s": "{n} ثانیه",
    "{n} min": "{n} دقیقه",
    "{h} h {m} min": "{h} ساعت و {m} دقیقه",
    "{project}: working {time}, {steps} steps": "{project}: {time} است که کار می‌کند، {steps} مرحله",
    ". Last step {time} ago: {step}": ". آخرین مرحله {time} پیش: {step}",
    "No agents working right now.": "الان هیچ ایجنتی کار نمی‌کند.",
    "Keep-awake is PAUSED from the tray icon.": "بیدار نگه داشتن کامپیوتر موقتاً متوقف شده است.",
    "Power: plugged in, {percent}%": "برق: وصل به شارژر، {percent}٪",
    "Power: on battery, {percent}%": "برق: روی باتری، {percent}٪",

    # phone alerts
    "Agent status": "وضعیت ایجنت‌ها",
    "Unknown command": "دستور ناشناخته",
    'Send "status" to see what your agents are doing.':
        "برای دیدن کار ایجنت‌ها، کلمهٔ «وضعیت» را بفرستید.",
    "Claude finished": "کار Claude تمام شد",
    "Antigravity finished": "کار Antigravity تمام شد",
    "{project}: task finished after {time}.": "{project}: کار بعد از {time} تمام شد.",
    "Claude needs you": "Claude منتظر شماست",
    "Claude needs your attention.": "Claude به توجه شما نیاز دارد.",
    "Claude needs your permission": "Claude به اجازهٔ شما نیاز دارد",
    "Claude needs your permission to use {tool}": "Claude برای استفاده از {tool} اجازهٔ شما را می‌خواهد",
    "{agent} may be stuck": "شاید {agent} گیر کرده باشد",
    "{project}: no activity for {time}. It may be stuck or waiting for you.":
        "{project}: {time} است که هیچ فعالیتی ندارد. شاید گیر کرده یا منتظر شماست.",
    "Internet was down": "اینترنت قطع شده بود",
    "No internet for {time} (from {clock}). Claude may have stopped with a connection error - tap Status.":
        "اینترنت به مدت {time} قطع بود (از ساعت {clock}). شاید Claude با خطای اتصال متوقف شده باشد. "
        "دکمهٔ «وضعیت» را بزنید.",
    "Laptop unplugged": "لپ‌تاپ از برق جدا شد",
    "An agent is working but the laptop is on battery ({percent}%).":
        "یک ایجنت در حال کار است ولی لپ‌تاپ روی باتری است ({percent}٪).",
    "Battery low": "باتری کم است",
    "Battery at {percent}% while an agent is working.": "باتری {percent}٪ است و یک ایجنت در حال کار است.",
    "Antigravity stopped with an error": "کار Antigravity با خطا متوقف شد",
    "unknown error": "خطای ناشناخته",
    "Resumed run ended": "اجرای ازسرگرفته‌شده تمام شد",
    "{project}: the resumed Claude run has ended. Check the result when you're back.":
        "{project}: اجرای دوبارهٔ Claude تمام شد. وقتی برگشتید نتیجه را ببینید.",
    "Claude crashed - resumed": "Claude بسته شد و دوباره شروع شد",
    "{project}: Claude closed in the middle of the task, so I restarted it to continue. "
    "It can only use tools you already allowed.":
        "{project}: برنامهٔ Claude وسط کار بسته شد و برای ادامهٔ کار دوباره اجرا شد. "
        "فقط از ابزارهایی استفاده می‌کند که قبلاً اجازه داده‌اید.",
    "Claude stopped unexpectedly": "Claude ناگهان متوقف شد",
    "{project}: Claude closed in the middle of the task.": "{project}: برنامهٔ Claude وسط کار بسته شد.",
    "(Auto-resume is off.)": "(ادامهٔ خودکار خاموش است.)",
    "Remote Control closed": "پنجرهٔ Remote Control بسته شد",
    "{name}: the window closed right away. Check it on the laptop.":
        "{name}: پنجره بلافاصله بسته شد. آن را روی لپ‌تاپ بررسی کنید.",
    "Away mode on": "حالت بیرون روشن شد",
    "In the Claude app, open Code. Ready for: {name}":
        "در برنامهٔ Claude روی گوشی، بخش Code را باز کنید. پروژهٔ آماده: {name}",
    "Agent Babysitter test": "آزمایش Agent Babysitter",
    "If you can read this, phone alerts work!": "اگر این پیام را می‌بینید، هشدارهای گوشی کار می‌کنند!",

    # "I'm away" window
    "Agent Babysitter - I'm away": "Agent Babysitter - بیرون هستم",
    "Which project do you want to work on from your phone?": "می‌خواهید با گوشی روی کدام پروژه کار کنید؟",
    "A black window will open. If it asks a question, type y and press Enter.":
        "یک پنجرهٔ سیاه باز می‌شود. اگر سؤالی پرسید، حرف y را تایپ کنید و Enter را بزنید.",
    "Claude Code wasn't found.": "برنامهٔ Claude Code پیدا نشد.",
    "Choose a project folder": "پوشهٔ پروژه را انتخاب کنید",
    "Start": "شروع",
    "Other folder...": "پوشهٔ دیگر...",
    "Cancel": "انصراف",

    # "Can I leave now?" window
    "Checking...": "در حال بررسی...",
    "Not yet: 1 thing to fix": "هنوز نه: ۱ مورد باید درست شود",
    "Not yet: {n} things to fix": "هنوز نه: {n} مورد باید درست شود",
    "Yes, you can leave": "بله، می‌توانید بروید",
    "Ready: start your task": "آماده است: کارتان را شروع کنید",
    "This checks for common problems. Claude may still stop to ask you a question.":
        "این پنجره مشکلات رایج را بررسی می‌کند. باز هم ممکن است Claude برای پرسیدن سؤال متوقف شود.",
    "Check again": "بررسی دوباره",
    "Close": "بستن",
    "The check itself failed": "خودِ بررسی با خطا روبه‌رو شد",
    "See {file}": "این فایل را ببینید: {file}",
    "This computer has no battery to run out": "این کامپیوتر باتری ندارد که تمام شود",
    "The charger is connected (battery {percent}%)": "شارژر وصل است (باتری {percent}٪)",
    "The charger is not connected (battery {percent}%)": "شارژر وصل نیست (باتری {percent}٪)",
    "Plug in the charger.": "شارژر را وصل کنید.",
    "Closing the lid won't stop the work (while plugged in)":
        "بستن درِ لپ‌تاپ کار را متوقف نمی‌کند (وقتی شارژر وصل است)",
    "Closing the lid will make the laptop sleep": "با بستن در، لپ‌تاپ به خواب می‌رود",
    "Closing the lid will make the laptop hibernate": "با بستن در، لپ‌تاپ به خواب عمیق (Hibernate) می‌رود",
    "Closing the lid will make the laptop shut down": "با بستن در، لپ‌تاپ خاموش می‌شود",
    "Closing the lid will probably make the laptop sleep": "با بستن در، لپ‌تاپ احتمالاً به خواب می‌رود",
    "Change this setting with: python babysitter.py check --fix-lid":
        "برای تغییر این تنظیم، دکمهٔ «درستش کن» را بزنید.",
    "Fix it": "درستش کن",
    "The internet works": "اینترنت وصل است",
    "The internet or the alert service can't be reached": "اینترنت یا سرویس هشدار در دسترس نیست",
    "Check your Wi-Fi.": "وای‌فای را بررسی کنید.",
    "Open Wi-Fi settings": "تنظیمات وای‌فای",
    "Windows is waiting to restart": "ویندوز منتظر راه‌اندازی دوباره (Restart) است",
    "Save your work and restart before you start a long task.":
        "کارهایتان را ذخیره کنید و قبل از شروع یک کار طولانی، ویندوز را Restart کنید.",
    "Open Windows Update": "باز کردن Windows Update",
    "Windows is not waiting to restart": "ویندوز منتظر راه‌اندازی دوباره نیست",
    "Babysitter is connected to Claude Code": "برنامه به Claude Code وصل است",
    "Babysitter is not connected to Claude Code": "برنامه به Claude Code وصل نیست",
    "Open Agent Babysitter, click Connect, then open a NEW Claude Code session.":
        "برنامه را باز کنید، دکمهٔ «وصل کردن» را بزنید و بعد یک گفتگوی جدید در Claude Code باز کنید.",
    "Babysitter is connected to Antigravity's own agent": "برنامه به ایجنت خودِ Antigravity وصل است",
    "Babysitter is not connected to Antigravity's own agent": "برنامه به ایجنت خودِ Antigravity وصل نیست",
    "Only needed if you use it. To connect it, install Agent Babysitter again.":
        "فقط اگر از آن استفاده می‌کنید لازم است. برای وصل کردن، برنامه را دوباره نصب کنید.",
    "Keeping the PC awake is paused": "بیدار نگه داشتن کامپیوتر موقتاً متوقف شده است",
    'Right-click the tray icon and untick "Allow sleep (pause)".':
        "روی آیکون برنامه کنار ساعت راست‌کلیک کنید و تیک «اجازهٔ خواب (توقف موقت)» را بردارید.",
    "{project}: Claude asked for your permission": "{project}: برنامهٔ Claude از شما اجازه خواسته است",
    "Answer it before you go. Already answered? Then this disappears after the step ends.":
        "قبل از رفتن به آن جواب بدهید. اگر جواب داده‌اید، این پیام بعد از پایان همان مرحله پاک می‌شود.",
    "No agent is working right now": "الان هیچ ایجنتی کار نمی‌کند",
    "Start your task first, then check again.": "اول کارتان را شروع کنید، بعد دوباره بررسی کنید.",
    "Working now: {projects}": "در حال کار: {projects}",
    "An agent is working, but Babysitter is not running": "یک ایجنت کار می‌کند، ولی این برنامه روشن نیست",
    "The PC may sleep. Click Start.": "ممکن است کامپیوتر بخوابد. دکمهٔ «شروع» را بزنید.",
    "Phone alerts are on": "هشدارهای گوشی روشن است",
    "Phone alerts are off": "هشدارهای گوشی خاموش است",
    "You won't get a message if the work stops. Open Agent Babysitter to turn them on.":
        "اگر کار متوقف شود پیامی نمی‌گیرید. برای روشن کردن، برنامه را باز کنید.",

    # main window
    "Open Agent Babysitter": "باز کردن Agent Babysitter",
    "Agent Babysitter - Status and settings": "Agent Babysitter - وضعیت و تنظیمات",
    "Your PC stays awake": "کامپیوتر بیدار می‌ماند",
    "Your PC may sleep": "کامپیوتر ممکن است بخوابد",
    "Ready": "آماده",
    "It keeps the PC awake by itself when an agent starts working.":
        "وقتی یک ایجنت شروع به کار کند، برنامه خودش کامپیوتر را بیدار نگه می‌دارد.",
    "Connect": "وصل کردن",
    "Settings": "تنظیمات",
    "Start with Windows": "اجرا همراه با ویندوز",
    "Also stay awake during downloads, renders and other heavy work":
        "هنگام دانلود، رندر و کارهای سنگین دیگر هم بیدار بماند",
    "Restart Claude once if it closes in the middle of a task":
        "اگر Claude وسط کار بسته شد، یک بار دوباره اجرا شود",
    "Turn on phone alerts": "روشن کردن هشدارهای گوشی",
    "Turn off": "خاموش کردن",
    "Turn off phone alerts? If you turn them on again, you get a new name.":
        "هشدارهای گوشی خاموش شود؟ اگر دوباره روشن کنید، یک نام جدید می‌گیرید.",
    "Phone alerts (optional)": "هشدارهای گوشی (اختیاری)",
    "Get a message on your phone when Claude finishes or needs you. The messages go through the "
    "public ntfy.sh service and include your project folder name and short step descriptions.":
        "وقتی کار Claude تمام شود یا به شما نیاز داشته باشد، پیامی روی گوشی می‌گیرید. پیام‌ها از سرویس "
        "عمومی ntfy.sh فرستاده می‌شوند و نام پوشهٔ پروژه و توضیح کوتاهی از مراحل کار در آن‌ها هست.",
    "In the ntfy app on your phone, tap + and enter this name:":
        "در برنامهٔ ntfy روی گوشی، دکمهٔ + را بزنید و این نام را وارد کنید:",
    "That did not work": "انجام نشد",

    # setup window
    "Icon on the desktop": "آیکون روی دسکتاپ",
    "Could not add the desktop icon. Everything else still works.":
        "آیکون روی دسکتاپ ساخته نشد. بقیهٔ برنامه بدون آن هم کار می‌کند.",
    "To open the app later, double-click its icon on the desktop.":
        "برای باز کردن برنامه، روی آیکون آن در دسکتاپ دو بار کلیک کنید.",
    "Agent Babysitter - Install": "نصب Agent Babysitter",
    "Installing...": "در حال نصب...",
    "Installed": "نصب شد",
    "Installation failed": "نصب انجام نشد",
    "Tray icon": "آیکون کنار ساعت",
    "Could not install the tray icon. Everything else still works.":
        "آیکون کنار ساعت نصب نشد. بقیهٔ برنامه بدون آن هم کار می‌کند.",
    "Connection to Claude Code": "اتصال به Claude Code",
    "Phone alerts": "هشدارهای گوشی",
    "Now connect your phone:": "حالا گوشی خود را وصل کنید:",
    "1. Install the free ntfy app on your phone (Google Play or App Store).":
        "۱. برنامهٔ رایگان ntfy را روی گوشی نصب کنید (از Google Play یا App Store).",
    "2. In the app, tap + and enter exactly this name:":
        "۲. در برنامه، دکمهٔ + را بزنید و دقیقاً این نام را وارد کنید:",
    "3. Then click the test button. A message should arrive on your phone.":
        "۳. بعد دکمهٔ آزمایش را بزنید. باید یک پیام روی گوشی شما بیاید.",
    "Keep this name private. Anyone who knows it can read your alerts.":
        "این نام را به کسی ندهید. هر کس آن را بداند می‌تواند هشدارهای شما را بخواند.",
    "Copy": "کپی",
    "Send a test alert": "ارسال پیام آزمایشی",
    "Sent! Check your phone.": "فرستاده شد! گوشی را نگاه کنید.",
    "Sending failed. Check your internet connection.": "ارسال نشد. اتصال اینترنت را بررسی کنید.",
    "Last step: open a NEW Claude Code session.": "قدم آخر: یک گفتگوی جدید در Claude Code باز کنید.",
}

PHONE_NOTICE = (  # shown before phone alerts are turned on: nothing is sent without a yes
    "Get a message on your phone when Claude finishes or needs you. The messages go through the "
    "public ntfy.sh service and include your project folder name and short step descriptions.")

terminal_only = False  # set by commands whose translated text would end up in the terminal


def language() -> str:
    code = load_config().get("language")
    return code if code in LANGUAGES and not terminal_only else "en"


def persian_digits(text: str) -> str:
    return text.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def t(text: str, **values) -> str:
    """Translate `text` into the chosen language, then fill in its {placeholders}."""
    if language() == "fa":
        text = PERSIAN.get(text, text)
        values = {k: persian_digits(str(v)) if isinstance(v, int) else v for k, v in values.items()}
    return text.format(**values) if values else text


def rtl(text: str) -> str:
    """Mark each line as right-to-left, so mixed Persian and English keeps its order."""
    if language() != "fa":
        return text
    return "\n".join(f"\u202b{line}\u202c" for line in text.split("\n"))


def rtl_wrap(text: str, font: tuple, width: int) -> str:
    """Like rtl(), but breaks long lines first: Tk's own wrapping would lose the direction."""
    if language() != "fa":
        return text
    from tkinter.font import Font
    measure = Font(font=font).measure
    lines = [""]
    for word in text.split():
        longer = f"{lines[-1]} {word}".strip()
        if lines[-1] and measure(longer) > width:
            lines.append(word)
        else:
            lines[-1] = longer
    return rtl("\n".join(lines))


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
k32.LocalFree.argtypes = [ctypes.c_void_p]
k32.LocalFree.restype = ctypes.c_void_p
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
            notify(t("Remote Control closed"),
                   t("{name}: the window closed right away. Check it on the laptop.", name=name),
                   high=True, tags=["x"])
        else:
            server.update(pid=start_server(exe, folder), started=time.time())
            log(f"Restarted Remote Control for {name}")
        changed = True
    if changed and AWAY.exists():  # don't switch away mode back on if it was just turned off
        save_away(away)


# Claude Code's own "Enable Remote Control for all sessions" switch. The editor extensions watch
# this file, so chats that are already open connect too.
SHARE_KEY = "remoteControlAtStartup"
SHARE_BEFORE = HOME / "remote-before.json"  # what the switch was before away mode turned it on


def write_claude_settings(path: Path, settings: dict) -> None:
    temp = path.with_name(path.name + ".babysitter-tmp")
    temp.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)  # never leaves a half-written file


def share_chats() -> bool:
    """Turn the switch on, remembering how it was. False if the settings can't be changed."""
    path = default_settings_path()
    try:
        settings = load_settings(path)
        if settings.get(SHARE_KEY) is not True:
            HOME.mkdir(parents=True, exist_ok=True)
            SHARE_BEFORE.write_text(json.dumps({"value": settings.get(SHARE_KEY)}), encoding="utf-8")
            path.parent.mkdir(parents=True, exist_ok=True)
            write_claude_settings(path, {**settings, SHARE_KEY: True})
    except (OSError, ValueError, AttributeError) as e:
        log(f"Couldn't connect open chats to the phone: {e!r}")
        return False
    return True


def unshare_chats() -> None:
    """Put the switch back, unless the user has changed it since."""
    try:
        before = json.loads(SHARE_BEFORE.read_text(encoding="utf-8"))["value"]
    except (OSError, ValueError, KeyError, TypeError):
        return
    path = default_settings_path()
    try:
        settings = load_settings(path)
        if settings.get(SHARE_KEY) is True:
            if before is None:
                del settings[SHARE_KEY]
            else:
                settings[SHARE_KEY] = before
            write_claude_settings(path, settings)
        SHARE_BEFORE.unlink(missing_ok=True)
    except (OSError, ValueError, AttributeError) as e:
        log(f"Couldn't restore the Remote Control setting: {e!r}")


def away_on(folder: str) -> str:
    """Start away mode for one project. Returns a message saying what happened."""
    exe = find_claude_exe()
    if not exe:
        return "Claude Code wasn't found."
    away_off()  # only one project at a time
    name = Path(folder).name
    save_away({"since": time.time(),
               "servers": {folder: {"pid": start_server(exe, folder), "started": time.time()}}})
    message = t("In the Claude app, open Code. Ready for: {name}", name=name)
    if load_config()["away_share_chats"] and share_chats():
        message += "\n" + t("Your open Claude chats are there too.")
    notify(t("Away mode on"), message, tags=["house"])
    return f"Away mode is on for {name}. If its window asks a question, type y and press Enter."


def away_off() -> str:
    away = load_away()
    AWAY.unlink(missing_ok=True)
    unshare_chats()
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
    root.title(t("Agent Babysitter - I'm away"))
    use_app_icon(root)
    root.attributes("-topmost", True)
    tk.Label(root, text=rtl(t("Which project do you want to work on from your phone?")),
             padx=16, pady=10).pack()
    box = tk.Listbox(root, width=50, height=max(4, len(folders)), exportselection=False)
    for folder in folders:
        box.insert("end", Path(folder).name)
    if folders:
        box.selection_set(0)
    box.pack(padx=16)
    tk.Label(root, text=rtl(t("A black window will open. If it asks a question, type y and press Enter.")),
             padx=16, pady=8).pack()

    def start(folder: str) -> None:
        root.destroy()
        message = away_on(folder)
        log(message)
        if load_away():
            start_background()
        else:
            messagebox.showerror("Agent Babysitter", rtl(t(message)))

    def start_selected(event=None) -> None:
        if box.curselection():
            start(folders[box.curselection()[0]])

    def other_folder() -> None:
        folder = filedialog.askdirectory(parent=root, title=t("Choose a project folder"))
        if folder:
            start(str(Path(folder)))

    buttons = tk.Frame(root, pady=10)
    buttons.pack()
    for text, action in ((t("Start"), start_selected), (t("Other folder..."), other_folder),
                         (t("Cancel"), root.destroy)):
        tk.Button(buttons, text=rtl(text), width=14, command=action).pack(
            side="right" if language() == "fa" else "left", padx=4)
    box.bind("<Double-Button-1>", start_selected)
    root.bind("<Return>", start_selected)
    root.focus_force()
    root.mainloop()


LID_GUIDS = ("4f971e89-eebd-4455-a8de-9e59040e7347", "5ca83367-6e45-459f-a27b-476b1d01c936")


def lid_action_plugged_in() -> int | None:
    """What closing the lid does while plugged in: 0 nothing, 1 sleep, 2 hibernate, 3 shut down."""
    # Asks Windows directly: the text printed by powercfg depends on the Windows language.
    powrprof = ctypes.WinDLL("powrprof")
    group, setting = (ctypes.create_string_buffer(uuid.UUID(g).bytes_le, 16) for g in LID_GUIDS)
    scheme = ctypes.c_void_p()
    if powrprof.PowerGetActiveScheme(None, ctypes.byref(scheme)):
        return None
    try:
        value = wintypes.DWORD()
        failed = powrprof.PowerReadACValueIndex(None, scheme, group, setting, ctypes.byref(value))
        return None if failed else value.value
    finally:
        k32.LocalFree(scheme)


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
        return t("{n} s", n=max(0, int(seconds)))
    minutes = int(seconds // 60)
    if minutes < 60:
        return t("{n} min", n=minutes)
    return t("{h} h {m} min", h=minutes // 60, m=minutes % 60)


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
    if key == "language" and value not in LANGUAGES:
        sys.exit(f"Unknown language '{value}'. Languages: {', '.join(LANGUAGES)}")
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


# --------------------------------------------------------------------------- remote screen

SCREEN_URL = "https://remotedesktop.google.com/access"


def screen_service_running() -> bool | None:
    """Is Chrome Remote Desktop running? None means it isn't installed."""
    try:
        result = subprocess.run(["sc", "query", "chromoting"], capture_output=True, text=True,
                                errors="replace", timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:  # 1060: there is no such service
        return None
    return bool(re.search(r"STATE\s*:\s*4\b", result.stdout))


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
    if language() == "fa":  # an invisible mark, so phones show each line right-to-left
        title, message = ("\n".join("\u200f" + line for line in text.split("\n"))
                          for text in (title, message))
    server = cfg["ntfy_server"].rstrip("/")
    payload = {
        "topic": topic, "title": title, "message": message,
        "priority": 4 if high else 3, "tags": tags or [],
    }
    actions = []
    if status_button:
        # Tapping "Status" on the phone posts "status" to the command topic;
        # the babysitter sees it and replies with a progress report.
        actions.append({
            "action": "http", "label": t("Status"), "url": f"{server}/{command_topic(cfg)}",
            "method": "POST", "body": "status", "clear": False,
        })
    if AWAY.exists() and screen_service_running() is not None:
        actions.append({"action": "view", "label": t("Open my screen"), "url": SCREEN_URL, "clear": False})
    if actions:
        payload["actions"] = actions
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
        line = t("{project}: working {time}, {steps} steps", project=s.get("project"),
                 time=format_duration(now - float(s.get("started_ts", now))), steps=s.get("steps", 0))
        if s.get("last_tool"):
            last = s["last_tool"] + (f" ({s['last_desc']})" if s.get("last_desc") else "")
            line += t(". Last step {time} ago: {step}",
                      time=format_duration(now - s["last_activity"]), step=last)
        lines.append(line)
    if not lines:
        lines.append(t("No agents working right now."))
    if paused:
        lines.append(t("Keep-awake is PAUSED from the tray icon."))
    plugged, percent = power_status()
    if percent is not None:
        lines.append(t("Power: plugged in, {percent}%", percent=percent) if plugged
                     else t("Power: on battery, {percent}%", percent=percent))
    return "\n".join(lines)


def send_test() -> bool:
    return notify(t("Agent Babysitter test"), t("If you can read this, phone alerts work!"),
                  tags=["tada"], status_button=False)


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
        notify(t("Resumed run ended"),
               t("{project}: the resumed Claude run has ended. Check the result when you're back.",
                 project=project), tags=["information_source"])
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
            notify(t("Claude crashed - resumed"),
                   t("{project}: Claude closed in the middle of the task, so I restarted it to continue. "
                     "It can only use tools you already allowed.", project=project),
                   high=True, tags=["arrows_counterclockwise"])
            return

    session_file(sid).unlink(missing_ok=True)
    hint = "" if cfg.get("auto_resume") else " " + t("(Auto-resume is off.)")
    log(f"Claude closed mid-task in {project}")
    notify(t("Claude stopped unexpectedly"),
           t("{project}: Claude closed in the middle of the task.", project=project) + hint, high=True, tags=["x"])


# --------------------------------------------------------------------------- tray icon

def tray_image(color: str):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=color, outline="white", width=4)
    d.ellipse((24, 24, 40, 40), fill="white")
    return img


TRAY_COLORS = {"awake": "#2e9d57", "idle": "#8a8a8a", "paused": "#e08a1e"}


def open_check_window() -> None:
    # A separate process: a window can't share a thread with the tray icon.
    subprocess.Popen(window_command("check", "--window"), cwd=str(HOME),
                     creationflags=subprocess.CREATE_NO_WINDOW)


def open_app_window() -> None:
    subprocess.Popen(window_command("app"), cwd=str(HOME),
                     creationflags=subprocess.CREATE_NO_WINDOW)


def make_tray(state: dict):
    """Create the tray icon, or None if the tray libraries aren't installed."""
    try:
        import pystray
    except ImportError:
        return None

    def show_status(icon, item):
        style = 0x40 | (0x180000 if language() == "fa" else 0)  # right-aligned, right-to-left
        ctypes.windll.user32.MessageBoxW(None, status_report(active_sessions(), state["paused"]),
                                         "Agent Babysitter", style)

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
        open_check_window()

    def choose_project(icon, item):
        # A separate process: the picker window can't share a thread with the tray icon.
        state["paused"] = False
        subprocess.Popen(window_command("away", "on"), cwd=str(HOME),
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

    def text(english: str):
        return lambda item: rtl(t(english))  # looked up each time, so the language can change

    def language_item(code: str):
        def choose(icon, item):
            save_config({**load_config(), "language": code})
            state["wake"].set()  # updates the tooltip
        return pystray.MenuItem(LANGUAGES[code], choose, radio=True,
                                checked=lambda item: language() == code)

    menu = pystray.Menu(
        pystray.MenuItem(text("Open Agent Babysitter"), lambda icon, item: open_app_window()),
        pystray.MenuItem(text("Can I leave now?"), can_i_leave),
        pystray.MenuItem(text("Status"), show_status, default=True),
        pystray.MenuItem(text("I'm away - choose a project..."), choose_project),
        pystray.MenuItem(text("Turn OFF away mode"), stop_away,
                         enabled=lambda item: load_away() is not None),
        pystray.MenuItem(text("Keep awake now"), toggle_manual,
                         checked=lambda item: manual_until() is not None),
        pystray.MenuItem(text("Allow sleep (pause)"), toggle_pause, checked=lambda item: state["paused"]),
        pystray.MenuItem("Language / زبان", pystray.Menu(*map(language_item, LANGUAGES))),
        pystray.MenuItem(text("Open log"), open_log),
        pystray.MenuItem(text("Quit"), quit_app),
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
    icon.title = rtl(("Agent Babysitter: " + state["text"])[:120])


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

    state = {"stop": False, "paused": False, "awake": False, "text": t("starting"),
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
                        log(f"Internet is back after {down:.0f} s")
                        if down >= OFFLINE_ALERT_SECONDS and busy:
                            clock = f"{datetime.fromtimestamp(offline_since):%H:%M}"
                            notify(t("Internet was down"),
                                   t("No internet for {time} (from {clock}). Claude may have stopped "
                                     "with a connection error - tap Status.",
                                     time=format_duration(down), clock=clock),
                                   high=True, tags=["signal_strength"])
                        offline_since = None
                    if any(c in ("status", "s", "?", "وضعیت", "؟") for c in commands):
                        notify(t("Agent status"), status_report(sessions, state["paused"]), tags=["bar_chart"])
                    elif commands:
                        notify(t("Unknown command"),
                               t('Send "status" to see what your agents are doing.'))

            # Stuck detection: no hook activity for a long time.
            stuck_after = float(cfg["stuck_minutes"]) * 60
            for s in sessions:
                sid = s.get("session_id", "?")
                quiet = now - s["last_activity"]
                if quiet >= stuck_after and sid not in stuck_alerted:
                    stuck_alerted.add(sid)
                    notify(t("{agent} may be stuck", agent=s.get("agent", "Claude")),
                           t("{project}: no activity for {time}. It may be stuck or waiting for you.",
                             project=s.get("project"), time=format_duration(quiet)), high=True, tags=["hourglass"])
                elif quiet < stuck_after:
                    stuck_alerted.discard(sid)

            # Power: warn if unplugged or battery low while an agent works.
            plugged, percent = power_status()
            if busy and was_plugged is True and plugged is False:
                notify(t("Laptop unplugged"),
                       t("An agent is working but the laptop is on battery ({percent}%).", percent=percent),
                       high=True, tags=["electric_plug"])
            if busy and plugged is False and percent is not None \
                    and percent <= int(cfg["battery_warn_percent"]) and not battery_alerted:
                battery_alerted = True
                notify(t("Battery low"), t("Battery at {percent}% while an agent is working.", percent=percent),
                       high=True, tags=["battery"])
            if plugged:
                battery_alerted = False
            was_plugged = plugged

            if state["paused"]:
                state["text"] = t("paused - PC may sleep")
            elif busy:
                state["text"] = t("keeping PC awake ({what})", what=", ".join(
                    [s.get("project", "?") for s in sessions] + [t(o) for o in other]))
            else:
                state["text"] = t("idle")
            update_tray(icon, state)
            write_state([s.get("project", "?") for s in sessions] + other if want_awake else [])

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
        STATE.unlink(missing_ok=True)
        if icon is not None:
            icon.stop()


def stop_background() -> None:
    """Ask the background process to close, and wait for it (used by the .exe installer)."""
    if babysitter_pid():
        TAKEOVER.write_text("0")
        for _ in range(100):
            if not babysitter_pid():
                break
            time.sleep(0.25)
        TAKEOVER.unlink(missing_ok=True)
    print("Babysitter is still running" if babysitter_pid() else "Babysitter is not running")


def finish_install() -> None:
    """The .exe installer runs this after copying the files, also when updating."""
    install_hooks(default_settings_path())
    set_desktop_icon(True)
    if autostart_enabled():
        set_autostart(True)  # an older version may have been in another place
    elif active_sessions():
        start_background()


def write_state(reasons: list[str]) -> None:
    """Tell the main window why the PC is being kept awake (empty = it isn't)."""
    try:
        STATE.write_text(json.dumps({"awake_for": reasons}), encoding="utf-8")
    except OSError as e:
        log(f"Could not write {STATE.name}: {e!r}")


def awake_reasons() -> list[str]:
    """Why the PC is being kept awake right now, as far as the main window can tell."""
    if not babysitter_pid() or PAUSED.exists():
        return []
    # Read the switches directly: the background process only updates its file every few seconds.
    reasons = [str(s.get("project", "?")) for s in active_sessions()]
    if load_away():
        reasons.append("away mode")
    if manual_until() is not None:
        reasons.append("switched on by you")
    try:
        reported = json.loads(STATE.read_text(encoding="utf-8"))["awake_for"]
    except (OSError, ValueError, KeyError, TypeError):
        reported = []
    watched = [w.strip() for w in str(load_config()["watch_programs"]).split(",")]
    return reasons + [r for r in reported if r == "computer activity" or r in watched]


def start_background(permanent: bool = False) -> None:
    """Launch `run` as a hidden, detached process. Unless permanent, it exits when
    there is nothing to do, and isn't started if one is already running."""
    if babysitter_pid() and not permanent:
        return
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        window_command("run", *([] if permanent else ["--auto-exit"]),
                       script=APP_SCRIPT if permanent else SCRIPT),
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


def read_hook_input() -> dict:
    """The JSON sent by the editor. It is always UTF-8, which is not what sys.stdin expects."""
    raw = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace") if sys.stdin else ""
    return json.loads(raw) if raw.strip() else {}


def translate_claude_message(message: str) -> str:
    """Claude Code's own messages are in English; translate the common ones."""
    message = message.strip()
    m = re.fullmatch(r"Claude needs your permission to use (.+?)\.?", message, re.DOTALL)
    if m:
        return t("Claude needs your permission to use {tool}", tool=m.group(1))
    return t(message)


def hook(event: str) -> None:
    """Called by Claude Code. Must never fail or block Claude, so errors are only logged."""
    try:
        data = read_hook_input()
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
                    notify(t("Claude finished"),
                           t("{project}: task finished after {time}.",
                             project=project_name(data, session), time=format_duration(took)),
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
            notify(t("Claude needs you"),
                   f"{project_name(data, session)}: {translate_claude_message(message)}",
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
        data = read_hook_input()
        sid = "ag-" + str(data.get("conversationId") or "unknown")
        session = read_session(sid)

        if event == "stop":
            if data.get("fullyIdle") is False:  # background tasks still running
                return
            session_file(sid).unlink(missing_ok=True)
            if session:
                took = time.time() - float(session.get("started_ts", time.time()))
                if data.get("terminationReason") == "ERROR":
                    error = str(data.get("error") or t("unknown error"))[:200]
                    notify(t("Antigravity stopped with an error"), f"{session['project']}: {error}", high=True, tags=["x"])
                elif took >= float(load_config()["notify_after_minutes"]) * 60:
                    notify(t("Antigravity finished"),
                           t("{project}: task finished after {time}.", project=session["project"],
                             time=format_duration(took)), tags=["white_check_mark"])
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
        # Its paths avoid the user name, which cmd can't read if it is in Persian, for example.
        exe = str(CLI_EXE if FROZEN else Path(sys.executable).with_name("python.exe")).replace(
            str(Path.home()), "%USERPROFILE%")
        command = (f'if exist "{exe}" "{exe}"' if FROZEN else
                   f'if exist "%~dp0{APP_SCRIPT.name}" "{exe}" "%~dp0{APP_SCRIPT.name}"')
        ANTIGRAVITY_WRAPPER.parent.mkdir(parents=True, exist_ok=True)
        ANTIGRAVITY_WRAPPER.write_text(
            "@echo off\n"
            f"{command} antigravity %1\n",
            encoding="mbcs", errors="replace")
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
        if not installed():
            sys.exit("Run install-hooks first.")
        command = subprocess.list2cmdline(window_command("run", script=APP_SCRIPT))
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, command)
        start_background(permanent=True)
    elif autostart_enabled():
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_NAME)
    print(f"Start with Windows: {'on' if on else 'off'}")


# --------------------------------------------------------------------------- desktop icon

def desktop_shortcut() -> Path:
    folder = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
    # Ask Windows: with OneDrive, the desktop is often not in the user's own folder.
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, folder):  # CSIDL_DESKTOPDIRECTORY
        raise OSError("Windows did not say where the desktop is")
    return Path(folder.value) / "Agent Babysitter.lnk"


def create_shortcut(link: Path, target: Path, arguments: str, icon: Path) -> None:
    """Write a .lnk file with the Windows API. (The usual scripting way, WScript.Shell,
    breaks paths with Persian letters, for example in the user name.)"""
    ole32 = ctypes.OleDLL("ole32")  # raises OSError when a call fails

    def guid(text: str):
        return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)

    def call(obj, index: int, *args) -> None:
        """Call method number `index` of a COM object."""
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        kinds = [ctypes.c_wchar_p if isinstance(a, str) else ctypes.c_int if isinstance(a, int)
                 else ctypes.c_void_p for a in args]
        ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *kinds)(table[index])(obj, *args)

    def release(obj) -> None:
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(obj)

    ole32.CoInitialize(None)
    try:
        shell_link, file = ctypes.c_void_p(), ctypes.c_void_p()
        ole32.CoCreateInstance(guid("00021401-0000-0000-c000-000000000046"), None, 1,
                               guid("000214f9-0000-0000-c000-000000000046"), ctypes.byref(shell_link))
        try:
            call(shell_link, 20, str(target))                 # SetPath
            call(shell_link, 11, arguments)                   # SetArguments
            call(shell_link, 9, str(HOME))                    # SetWorkingDirectory
            call(shell_link, 7, "Status and settings")        # SetDescription
            if icon.is_file():
                call(shell_link, 17, str(icon), 0)            # SetIconLocation
            call(shell_link, 0, guid("0000010b-0000-0000-c000-000000000046"),
                 ctypes.byref(file))                          # QueryInterface: IPersistFile
            try:
                call(file, 6, str(link), 1)                   # Save
            finally:
                release(file)
        finally:
            release(shell_link)
    finally:
        # Not through `ole32`: this returns nothing, which OleDLL could mistake for an error.
        ctypes.windll.ole32.CoUninitialize()


def set_desktop_icon(on: bool) -> bool:
    """Add or remove the desktop icon. Returns False if that failed; never raises."""
    try:
        link = desktop_shortcut()
        if on:
            exe, *arguments = window_command("app", script=APP_SCRIPT)
            create_shortcut(link, Path(exe), subprocess.list2cmdline(arguments), APP_ICON)
        else:
            link.unlink(missing_ok=True)
    except OSError as e:
        log(f"Desktop icon failed: {e!r}")
        print("Could not change the desktop icon. Everything else still works.")
        return False
    print("Desktop icon: " + ("added" if on else "removed"))
    return True


HOOK_EVENTS = {
    "UserPromptSubmit": "start",    # you sent a prompt -> agent starts working
    "PostToolUse": "ping",          # agent used a tool -> still working
    "Notification": "attention",    # agent needs permission / attention
    "Stop": "stop",                 # agent finished its reply
    "SessionEnd": "end",            # session closed
}


def hook_command(action: str) -> str:
    if FROZEN:
        return f'"{CLI_EXE.as_posix()}" hook {action}'
    # Forward slashes work in both cmd and Git Bash, which Claude Code may use for hooks.
    # If the script is missing, Python would exit with code 2, which makes Claude Code BLOCK
    # the prompt in every project. So check that it exists first, and do nothing if it doesn't.
    code = ("import os,sys,runpy;p=sys.argv[1];sys.argv=sys.argv[1:];"
            "os.path.isfile(p) and runpy.run_path(p,run_name='__main__')")
    # Always python.exe: the main window runs in pythonw.exe, which is not meant for hooks.
    python = Path(sys.executable).with_name("python.exe")
    return f'"{python.as_posix()}" -c "{code}" "{APP_SCRIPT.as_posix()}" hook {action}'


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
            kept = [h for h in group.get("hooks", []) if not any(
                m in h.get("command", "") for m in HOOK_MARKERS)]
            if kept:
                groups.append({**group, "hooks": kept})
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)


def install_hooks(path: Path, uninstall: bool = False) -> None:
    if uninstall and path == default_settings_path():
        away_off()  # first: it changes the same file
    settings = load_settings(path)
    backup = path.with_name(path.name + ".babysitter-backup")
    if path.exists() and not backup.exists():  # keep the very first, untouched copy
        shutil.copy2(path, backup)
        print(f"Backed up {path} -> {backup}")

    remove_our_hooks(settings)  # avoids duplicates when installing twice
    if not uninstall:
        if not FROZEN and SCRIPT != APP_SCRIPT.resolve():
            APP_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SCRIPT, APP_SCRIPT)
            if SCRIPT.with_name(APP_ICON.name).is_file():
                shutil.copy2(SCRIPT.with_name(APP_ICON.name), APP_ICON)
        hooks = settings.setdefault("hooks", {})
        for event, action in HOOK_EVENTS.items():
            group = {"hooks": [{"type": "command", "command": hook_command(action), "timeout": 10}]}
            if event == "PostToolUse":
                group = {"matcher": "*", **group}
            hooks.setdefault(event, []).append(group)

    if path == default_settings_path():  # not when testing with --settings
        install_antigravity(uninstall)
        if uninstall:
            set_autostart(False)
            set_manual(False)
            set_desktop_icon(False)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    print(("Removed" if uninstall else "Installed") + f" Agent Babysitter hooks in {path}")
    if not uninstall:
        print("New Claude Code sessions will now keep the PC awake while they work.")


def hook_interpreter(path: Path) -> str | None:
    """The program the installed hooks run with (for Python, it may differ from the one you
    type 'python' to get). None if any hook is missing."""
    if not installed():
        return None
    try:
        hooks = load_settings(path).get("hooks", {})
    except (OSError, ValueError):
        return None
    exe = None
    for event, action in HOOK_EVENTS.items():
        tail = f'"{(CLI_EXE if FROZEN else APP_SCRIPT).as_posix()}" hook {action}'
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
        row(True, t("This computer has no battery to run out"))
    elif plugged:
        row(True, t("The charger is connected (battery {percent}%)", percent=percent))
    else:
        row(False, t("The charger is not connected (battery {percent}%)", percent=percent),
            t("Plug in the charger."))

    lid = lid_action_plugged_in()
    if percent is not None:
        if lid == 0:
            row(True, t("Closing the lid won't stop the work (while plugged in)"))
        else:
            what = {1: t("Closing the lid will make the laptop sleep"),
                    2: t("Closing the lid will make the laptop hibernate"),
                    3: t("Closing the lid will make the laptop shut down")}
            row(False, what.get(lid, t("Closing the lid will probably make the laptop sleep")),
                t("Change this setting with: python babysitter.py check --fix-lid"),
                (t("Fix it"), fix_lid_setting))

    if internet_works(cfg):
        row(True, t("The internet works"))
    else:
        row(False, t("The internet or the alert service can't be reached"), t("Check your Wi-Fi."),
            (t("Open Wi-Fi settings"), lambda: os.startfile("ms-settings:network-status")))

    if windows_restart_waiting():
        row(False, t("Windows is waiting to restart"),
            t("Save your work and restart before you start a long task."),
            (t("Open Windows Update"), lambda: os.startfile("ms-settings:windowsupdate")))
    else:
        row(True, t("Windows is not waiting to restart"))

    if hook_interpreter(default_settings_path()):
        row(True, t("Babysitter is connected to Claude Code"))
    else:
        row(False, t("Babysitter is not connected to Claude Code"),
            t("Open Agent Babysitter, click Connect, then open a NEW Claude Code session."))
    if (Path.home() / ".gemini").is_dir():
        try:
            connected = ANTIGRAVITY_NAME in load_settings(ANTIGRAVITY_HOOKS)
        except (OSError, ValueError):
            connected = False
        row(True if connected else None,
            t("Babysitter is connected to Antigravity's own agent") if connected
            else t("Babysitter is not connected to Antigravity's own agent"),
            "" if connected else t("Only needed if you use it. To connect it, install Agent Babysitter again."))

    if PAUSED.exists() and babysitter_pid():
        row(False, t("Keeping the PC awake is paused"),
            t('Right-click the tray icon and untick "Allow sleep (pause)".'))

    sessions = active_sessions()
    for s in sessions:
        if s.get("waiting"):
            row(False, t("{project}: Claude asked for your permission", project=s.get("project")),
                t("Answer it before you go. Already answered? Then this disappears after the step ends."))
    if not sessions:
        row(None, t("No agent is working right now"), t("Start your task first, then check again."))
    elif babysitter_pid():
        row(True, t("Working now: {projects}",
                    projects=", ".join(str(s.get("project")) for s in sessions)))
    else:
        row(False, t("An agent is working, but Babysitter is not running"),
            t("The PC may sleep. Click Start."), (t("Start"), start_background))

    screen = screen_service_running()
    if screen:
        row(True, t("Chrome Remote Desktop is running: you can open your screen from the phone"))
    elif screen is False:
        row(False, t("Chrome Remote Desktop is not running"),
            t("You can't open your screen from the phone. Restart the computer, then check again."))

    if cfg["ntfy_topic"]:
        row(True, t("Phone alerts are on"))
    else:
        row(None, t("Phone alerts are off"), t(
            "You won't get a message if the work stops. Open Agent Babysitter to turn them on."))
    return rows


def check(fix_lid: bool) -> None:
    """Pre-departure checklist in the terminal."""
    global terminal_only
    terminal_only = True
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
    if cfg["tray"] and not FROZEN:  # ask the Python that actually shows the icon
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
    right = language() == "fa"  # mirror the window for right-to-left text
    side, other_side, anchor = ("right", "left", "e") if right else ("left", "right", "w")
    root = tk.Tk()
    root.title("Agent Babysitter")
    use_app_icon(root)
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
            results.put([{"ok": False, "text": t("The check itself failed"),
                          "fix": t("See {file}", file=LOGFILE), "button": None}])

    def refresh() -> None:
        again.configure(state="disabled")
        banner.configure(text=t("Checking..."), bg=grey)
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

    def sentence(parent, text: str, font: tuple, color: str) -> None:
        tk.Label(parent, text=rtl_wrap(text, font, 400), bg="white", fg=color, font=font, anchor=anchor,
                 justify=side, wraplength=0 if right else 400).pack(fill="x")

    def show(rows: list[dict]) -> None:
        for child in body.winfo_children():
            child.destroy()
        problems = sum(r["ok"] is False for r in rows)
        if problems:
            banner.configure(bg=red, text=t("Not yet: 1 thing to fix") if problems == 1
                             else t("Not yet: {n} things to fix", n=problems))
        elif active_sessions():
            banner.configure(bg=green, text=t("Yes, you can leave"))
        else:
            banner.configure(bg=green, text=t("Ready: start your task"))
        for r in sorted(rows, key=lambda r: {False: 0, None: 1, True: 2}[r["ok"]]):
            mark, color = {True: ("\u2714", green), False: ("\u2716", red), None: ("i", grey)}[r["ok"]]
            line = tk.Frame(body, bg="white", pady=4)
            line.pack(fill="x")
            tk.Label(line, text=mark, fg=color, bg="white", width=2,
                     font=("Segoe UI", 12, "bold")).pack(side=side, anchor="n")
            words = tk.Frame(line, bg="white")
            words.pack(side=side, fill="x", expand=True)
            sentence(words, r["text"], ("Segoe UI", 11), "black")
            if r["button"]:
                text, action = r["button"]
                tk.Button(line, text=rtl(text), command=lambda a=action: press(a)).pack(
                    side=other_side, padx=4)
            if r["fix"] and not (r["button"] and r["button"][0] == t("Fix it")):
                sentence(words, r["fix"], ("Segoe UI", 9), grey)
        again.configure(state="normal")

    tk.Label(root, text=rtl(t(
        "This checks for common problems. Claude may still stop to ask you a question.")),
             bg="white", fg=grey, font=("Segoe UI", 9), padx=20).pack(fill="x")
    buttons = tk.Frame(root, bg="white", pady=14)
    buttons.pack()
    again = tk.Button(buttons, text=t("Check again"), width=14, command=refresh)
    again.pack(side=side, padx=4)
    tk.Button(buttons, text=t("Close"), width=14, command=root.destroy).pack(side=side, padx=4)
    root.bind("<Escape>", lambda event: root.destroy())
    refresh()
    root.focus_force()
    root.mainloop()


# --------------------------------------------------------------------------- main window

APP_TITLE = "Agent Babysitter - Status and settings"


def use_app_icon(root) -> None:
    """Show our icon, not Python's, in the window and on the taskbar."""
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AgentBabysitter")
    icon = SCRIPT.with_name(APP_ICON.name)
    if icon.is_file():
        root.iconbitmap(default=str(icon))


def first_app_window() -> bool:
    """False if the main window is already open or opening. Windows frees the name on exit."""
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW(None, False, "AgentBabysitterMainWindow")
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def show_open_app_window() -> bool:
    """If the main window is already open, bring it to the front."""
    user32 = ctypes.WinDLL("user32")
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    for title in (APP_TITLE, PERSIAN[APP_TITLE]):
        if window := user32.FindWindowW("TkTopLevel", title):
            user32.ShowWindow(wintypes.HWND(window), 9)  # SW_RESTORE
            user32.SetForegroundWindow(wintypes.HWND(window))
            return True
    return False


def app_window() -> None:
    """The main window, opened from the desktop icon: status, main actions and settings."""
    import tkinter as tk
    from tkinter import messagebox

    if not first_app_window():
        for _ in range(50):  # the other one may still be starting
            if show_open_app_window():
                return
            time.sleep(0.1)
        return
    green, orange, grey, red = "#1f7a43", "#a85b00", "#5f6368", "#b3261e"
    normal, small, bold = ("Segoe UI", 11), ("Segoe UI", 9), ("Segoe UI", 12, "bold")
    root = tk.Tk()
    use_app_icon(root)
    root.configure(bg="white")
    root.resizable(False, False)
    updaters: list = []  # functions that bring the window up to date

    def failed(kind, error, trace) -> None:  # there is no terminal to show errors in
        log(f"Main window error: {error!r}")
        messagebox.showerror("Agent Babysitter", rtl(f"{t('That did not work')}: {error}"))

    root.report_callback_exception = failed

    def refresh() -> None:
        for update in updaters:
            update()

    def tick() -> None:
        try:
            refresh()
        finally:
            root.after(2000, tick)

    def build() -> None:
        """Fill the window; called again when the language changes."""
        updaters.clear()
        for child in root.winfo_children():
            child.destroy()
        right = language() == "fa"
        side, anchor = ("right", "e") if right else ("left", "w")
        root.title(t(APP_TITLE))

        def wrapped(widget: tk.Label, text: str, font: tuple, **options) -> None:
            widget.configure(text=rtl_wrap(text, font, 440), font=font, justify=side,
                             wraplength=0 if right else 440, **options)

        def label(parent, text: str, font: tuple = normal, color: str = "black") -> tk.Label:
            widget = tk.Label(parent, bg=parent["bg"], fg=color, anchor=anchor, pady=2)
            wrapped(widget, text, font)
            widget.pack(fill="x")
            return widget

        def button(parent, text: str, action, width: int = 0) -> tk.Button:
            return tk.Button(parent, text=rtl(text), font=("Segoe UI", 10), width=width,
                             command=lambda: (action(), refresh()))

        banner = tk.Label(root, fg="white", font=("Segoe UI", 20, "bold"), width=30)
        banner.pack(fill="x", ipady=12)
        body = tk.Frame(root, bg="white", padx=24, pady=12)
        body.pack(fill="both")
        detail = label(body, "", normal, grey)

        def update_status() -> None:
            reasons = awake_reasons()
            if PAUSED.exists() and babysitter_pid():
                color, title = orange, t("Your PC may sleep")
                text = (t("Keeping the PC awake is paused") + ". "
                        + t('Right-click the tray icon and untick "Allow sleep (pause)".'))
            elif reasons:
                color, title = green, t("Your PC stays awake")
                text = ", ".join(t(r) if r in PERSIAN else r for r in reasons)
            else:
                color, title = grey, t("Ready")
                text = t("It keeps the PC awake by itself when an agent starts working.")
            banner.configure(text=title, bg=color)
            wrapped(detail, text, normal)

        updaters.append(update_status)

        if not hook_interpreter(default_settings_path()):
            label(body, t("Babysitter is not connected to Claude Code"), normal, red)

            def connect() -> None:
                install_hooks(default_settings_path())
                build()

            button(body, t("Connect"), connect, 14).pack(anchor=anchor)

        actions = tk.Frame(body, bg="white", pady=10)
        actions.pack(fill="x")
        button(actions, t("Can I leave now?"), open_check_window, 20).pack(side=side)

        def away() -> None:
            if load_away():
                away_off()
            else:
                subprocess.Popen(window_command("away", "on"), cwd=str(HOME),
                                 creationflags=subprocess.CREATE_NO_WINDOW)

        away_button = button(actions, "", away, 30)
        away_button.pack(side=side, padx=8)
        updaters.append(lambda: away_button.configure(text=rtl(
            t("Turn OFF away mode") if load_away() else t("I'm away - choose a project..."))))

        label(body, t("Settings"), bold)

        def switch(text: str, read, write) -> None:
            value = tk.BooleanVar(root)
            # The words are a separate label, so that in Persian the box can be on the right.
            line = tk.Frame(body, bg="white")
            line.pack(fill="x")

            def changed() -> None:
                try:
                    write(value.get())
                finally:
                    refresh()  # shows what is really set, also after an error

            box = tk.Checkbutton(line, variable=value, command=changed, bg="white",
                                 activebackground="white")
            box.pack(side=side)
            words = tk.Label(line, text=rtl(text), font=normal, bg="white")
            words.pack(side=side)
            words.bind("<Button-1>", lambda event: box.invoke())
            updaters.append(lambda: value.set(read()))

        def keep_awake(on: bool) -> None:
            set_manual(on)
            if on:
                start_background()

        def setting(key: str):
            return lambda: cfg_bool(key), lambda on: save_config({**load_config(), key: on})

        switch(t("Keep awake now"), lambda: manual_until() is not None, keep_awake)
        if installed():
            switch(t("Start with Windows"), autostart_enabled, set_autostart)
        switch(t("Also stay awake during downloads, renders and other heavy work"),
               *setting("watch_activity"))
        switch(t("Restart Claude once if it closes in the middle of a task"), *setting("auto_resume"))

        label(body, "", small)
        label(body, t("Phone alerts"), bold)
        topic = load_config()["ntfy_topic"]
        if topic:
            label(body, t("In the ntfy app on your phone, tap + and enter this name:"))
            line = tk.Frame(body, bg="white", pady=4)
            line.pack(fill="x")
            name = tk.Entry(line, width=26, font=("Consolas", 12), justify="center")
            name.insert(0, topic)
            name.configure(state="readonly")
            name.pack(side=side)

            def copy() -> None:
                root.clipboard_clear()
                root.clipboard_append(topic)

            def test() -> None:
                wrapped(result, "...", small, fg=grey)
                root.update_idletasks()
                ok = send_test()
                wrapped(result, t("Sent! Check your phone.") if ok
                        else t("Sending failed. Check your internet connection."), small,
                        fg=green if ok else red)

            button(line, t("Copy"), copy).pack(side=side, padx=6)
            button(line, t("Send a test alert"), test).pack(side=side)

            def turn_off() -> None:
                if messagebox.askyesno("Agent Babysitter", rtl(t(
                        "Turn off phone alerts? If you turn them on again, you get a new name."))):
                    save_config({**load_config(), "ntfy_topic": ""})
                    build()

            button(line, t("Turn off"), turn_off).pack(side=side, padx=6)
            result = label(body, t("Keep this name private. Anyone who knows it can read your alerts."),
                           small, grey)
        else:
            def turn_on() -> None:
                setup_phone(None)
                build()

            label(body, t(PHONE_NOTICE), small, grey)
            button(body, t("Turn on phone alerts"), turn_on).pack(anchor=anchor, pady=4)

        languages = tk.Frame(body, bg="white", pady=8)
        languages.pack(fill="x")
        tk.Label(languages, text="Language / زبان", font=normal, bg="white").pack(side=side)
        chosen = tk.StringVar(root, language())

        def choose_language() -> None:
            save_config({**load_config(), "language": chosen.get()})
            root.after_idle(build)  # not now: this would remove the button being clicked

        for code, text in LANGUAGES.items():
            tk.Radiobutton(languages, text=text, value=code, variable=chosen, font=normal, bg="white",
                           activebackground="white", command=choose_language).pack(side=side, padx=4)
        languages.variable = chosen  # Tk forgets the choice if Python deletes the variable
        refresh()

    build()
    root.bind("<Escape>", lambda event: root.destroy())
    root.after(2000, tick)
    root.focus_force()
    root.mainloop()


# --------------------------------------------------------------------------- graphical installer

def setup_window(lang: str | None) -> None:
    """Graphical installer: the same steps as install.bat, readable in any language."""
    import queue
    import tkinter as tk

    if lang:
        save_config({**load_config(), "language": lang})
    green, red, grey = "#1f7a43", "#b3261e", "#5f6368"
    right = language() == "fa"
    side, anchor, justify = ("right", "e", "right") if right else ("left", "w", "left")
    normal, small = ("Segoe UI", 11), ("Segoe UI", 9)
    root = tk.Tk()
    root.title(t("Agent Babysitter - Install"))
    use_app_icon(root)
    root.configure(bg="white")
    root.resizable(False, False)
    banner = tk.Label(root, text=t("Installing..."), bg=grey, fg="white",
                      font=("Segoe UI", 20, "bold"), width=30, pady=16)
    banner.pack(fill="x")
    body = tk.Frame(root, bg="white", padx=20, pady=12)
    body.pack(fill="both")
    results: queue.Queue = queue.Queue()

    def label(text: str, font: tuple = normal, color: str = "black", parent=body) -> tk.Label:
        widget = tk.Label(parent, text=rtl_wrap(text, font, 460), font=font, fg=color, bg="white",
                          anchor=anchor, justify=justify, wraplength=0 if right else 460, pady=2)
        widget.pack(fill="x")
        return widget

    add_label = label

    def done(text: str) -> None:
        # The tick has its own label: next to Persian text it would mix up the word order.
        line = tk.Frame(body, bg="white")
        line.pack(fill="x")
        for part in ("\u2714", rtl(text)):
            tk.Label(line, text=part, font=normal, fg=green, bg="white", pady=2).pack(side=side)

    def work() -> None:
        try:
            if not FROZEN:  # the .exe version already contains them
                pip = subprocess.run([sys.executable, "-m", "pip", "install", "--user", "--quiet",
                                      "--disable-pip-version-check", "pystray", "pillow"],
                                     capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                if pip.returncode:
                    log(f"Tray libraries not installed: {pip.stderr.decode(errors='replace')[-500:]}")
                results.put(("tray", pip.returncode == 0))
            install_hooks(default_settings_path())
            results.put(("hooks", True))
            results.put(("icon", set_desktop_icon(True)))
            results.put(("done", True))
        except Exception as e:  # noqa: BLE001 - show every failure in the window
            log(f"Setup failed: {e!r}")
            results.put(("failed", str(e)))

    def wait() -> None:
        try:
            step, value = results.get_nowait()
        except queue.Empty:
            root.after(100, wait)
            return
        if step == "tray":
            if value:
                done(t("Tray icon"))
            else:
                label(t("Could not install the tray icon. Everything else still works."), color=grey)
        elif step == "hooks":
            done(t("Connection to Claude Code"))
        elif step == "icon":
            if value:
                done(t("Icon on the desktop"))
            else:
                label(t("Could not add the desktop icon. Everything else still works."), color=grey)
        elif step == "done":
            banner.configure(text=t("Installed"), bg=green)
            show_phone() if load_config()["ntfy_topic"] else ask_phone()
            show_end()
            return
        else:
            banner.configure(text=t("Installation failed"), bg=red)
            label(value, color=red)
            label(t("See {file}", file=LOGFILE), small, grey)
            tk.Button(body, text=t("Close"), width=14, command=root.destroy).pack(pady=8)
            return
        root.after(100, wait)

    phone = tk.Frame(root, bg="white", padx=20)
    phone.pack(fill="both")

    def ask_phone() -> None:
        label(t("Phone alerts (optional)"), ("Segoe UI", 12, "bold"), parent=phone)
        label(t(PHONE_NOTICE), parent=phone)

        def turn_on() -> None:
            setup_phone(None)
            for child in phone.winfo_children():
                child.destroy()
            show_phone()

        tk.Button(phone, text=rtl(t("Turn on phone alerts")), width=24, command=turn_on).pack(pady=6)

    def show_phone() -> None:
        def label(text: str, font: tuple = normal, color: str = "black") -> None:
            add_label(text, font, color, parent=phone)

        topic = load_config()["ntfy_topic"]
        label(t("Now connect your phone:"), ("Segoe UI", 12, "bold"))
        label(t("1. Install the free ntfy app on your phone (Google Play or App Store)."))
        label(t("2. In the app, tap + and enter exactly this name:"))
        line = tk.Frame(phone, bg="white", pady=4)
        line.pack()
        name = tk.Entry(line, width=30, font=("Consolas", 13), justify="center")
        name.insert(0, topic)
        name.configure(state="readonly")
        name.pack(side=side, padx=4)

        def copy() -> None:
            root.clipboard_clear()
            root.clipboard_append(topic)

        tk.Button(line, text=t("Copy"), width=8, command=copy).pack(side=side, padx=4)
        label(t("Keep this name private. Anyone who knows it can read your alerts."), small, grey)
        label(t("3. Then click the test button. A message should arrive on your phone."))

        def test() -> None:
            result.configure(text="...", fg=grey)
            root.update_idletasks()
            ok = send_test()
            result.configure(fg=green if ok else red, text=rtl(
                t("Sent! Check your phone.") if ok
                else t("Sending failed. Check your internet connection.")))

        tk.Button(phone, text=t("Send a test alert"), width=24, command=test).pack(pady=4)
        result = tk.Label(phone, bg="white", font=normal)
        result.pack()

    def show_end() -> None:
        end = tk.Frame(root, bg="white", padx=20, pady=8)
        end.pack(fill="both")
        label(t("Last step: open a NEW Claude Code session."), ("Segoe UI", 12, "bold"), parent=end)
        if desktop_shortcut().exists():
            label(t("To open the app later, double-click its icon on the desktop."), parent=end)
        buttons = tk.Frame(end, bg="white", pady=8)
        buttons.pack()
        tk.Button(buttons, text=rtl(t("Can I leave now?")), width=20,
                  command=open_check_window).pack(side=side, padx=4)
        tk.Button(buttons, text=t("Close"), width=14, command=root.destroy).pack(side=side, padx=4)

    threading.Thread(target=work, daemon=True).start()
    root.after(100, wait)
    root.focus_force()
    root.mainloop()


# --------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> None:
    if os.name != "nt":
        sys.exit("Agent Babysitter currently supports Windows only.")

    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(errors="replace")  # folder names in any alphabet must not crash us

    p = argparse.ArgumentParser(prog="babysitter", description="Keep Windows awake while AI agents work.")
    p.add_argument("--version", action="version", version=f"Agent Babysitter {VERSION}")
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

    su = sub.add_parser("setup", help="graphical installer")
    su.add_argument("--language", choices=list(LANGUAGES))

    sp = sub.add_parser("setup-phone", help="turn on phone alerts (ntfy app)")
    sp.add_argument("--topic", help="use this ntfy topic instead of a random one")

    sub.add_parser("app", help="open the main window")
    sub.add_parser("stop", help="close the background process")
    sub.add_parser("finish-install", help="(used by the .exe installer)")
    di = sub.add_parser("desktop-icon", help="add or remove the icon on the desktop")
    di.add_argument("value", choices=["on", "off"])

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
    elif args.cmd == "setup":
        setup_window(args.language)
    elif args.cmd == "stop":
        stop_background()
    elif args.cmd == "finish-install":
        finish_install()
    elif args.cmd == "app":
        app_window()
    elif args.cmd == "desktop-icon":
        if args.value == "on" and not installed():
            sys.exit("Run install-hooks first.")
        set_desktop_icon(args.value == "on")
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
        ok = send_test()
        print("Sent! Check your phone." if ok else f"Sending failed - see {LOGFILE}")
    elif args.cmd == "status":
        status()


if __name__ == "__main__":
    main()
