# Agent Babysitter

**English** | [فارسی](README.fa.md)

Give Claude Code a long task, then walk away. Agent Babysitter:

- **keeps your Windows PC awake** only while an agent is working, then lets it sleep normally again
- **sends alerts to your phone** when the task finishes, Claude needs permission, gets stuck, crashes, the internet drops, or the laptop is unplugged or low on battery
- **answers "Status" from your phone** with what the agent is doing
- **can restart Claude** if it closes in the middle of a task (optional)
- has a **desktop icon** that opens its window, with the status and settings
- shows a **tray icon** while it works: green = keeping awake, grey = idle, orange = paused

> **Early test version.** Please read "Before you install".

## What you need

- Windows 10 or 11 (64-bit)
- [Claude Code](https://claude.com/claude-code)
- Optional: the free **ntfy** app on your phone, for alerts

## Before you install

- It changes your Claude Code settings (`~\.claude\settings.json`) and runs in **all** your projects. Your settings are backed up first.
- Phone alerts are optional and off until you turn them on. They go through the public ntfy.sh service and include your project folder name and short step descriptions. See the [privacy policy](PRIVACY.md).
- You can uninstall it at any time, see [Uninstall](#uninstall).

## Install

1. Download **[AgentBabysitter-Setup.exe](https://github.com/RoyaVosoughi/agent-babysitter/releases/latest/download/AgentBabysitter-Setup.exe)**.
2. Double-click it, choose English or Persian, and follow the steps. You don't need Python or an administrator password.
3. In the window that opens, connect your phone (optional).
4. Open a **new** Claude Code session.

**If Windows shows a blue "Windows protected your PC" window:** the installer is not signed with a paid certificate, so Windows doesn't know it. If you downloaded it from this page and trust it, click **More info**, then **Run anyway**.

From then on, double-click the **Agent Babysitter** icon on your desktop to see the status and change the settings.

### Install with Python instead

For people who already have [Python](https://www.python.org/downloads/) 3.10 or newer:

1. On this GitHub page, click **Code**, then **Download ZIP**.
2. Unzip it.
3. Double-click **`install.bat`**. It:
   - installs the tray icon libraries
   - connects to Claude Code
   - adds an **Agent Babysitter** icon to your desktop
   - asks if you want phone alerts
   - runs the checklist
4. If you turned on phone alerts: on your phone, open **ntfy**, tap **+**, and subscribe to the topic name the installer shows.
5. Open a **new** Claude Code session.

For the Persian version, double-click **`install-fa.bat`** instead. It opens an installer window in Persian.

### Uninstall

- Installed with the `.exe`: Windows **Settings > Apps > Installed apps > Agent Babysitter > Uninstall**.
- Installed with Python: double-click **`uninstall.bat`**.

Your settings and log stay in `~\.agent-babysitter`. Delete that folder to remove them.

### Commands

The commands on this page start with `python babysitter.py`. With the `.exe` version, use this instead:

```powershell
& "$env:LOCALAPPDATA\Programs\AgentBabysitter\babysitter-cli.exe" status
```

## Control Claude from your phone

This uses Claude Code's own **Remote Control** feature (a paid Claude plan is needed). It is not part of Babysitter.

1. In your Claude Code session, type `/remote-control`.
2. On your phone, open the **Claude** app, go to **Code**, and choose the session.
3. Send jobs and answer permission questions from there.

Type `/remote-control` again to disconnect. Keep the computer on and your editor or terminal open.

Babysitter covers **every** Claude Code project on the PC. With the Python version, Claude Code runs an installed copy in `~\.agent-babysitter\app\`, so you can rename or move this folder. After changing `babysitter.py`, run `python babysitter.py install-hooks` again to update that copy.

## Antigravity

- **Claude Code inside Antigravity** is covered by the Claude Code connection.
- **Antigravity's own agent** is connected by `install-hooks` (in `~\.gemini\config\hooks.json`). Restart Antigravity afterwards. It has no "needs your permission" alert.

## Everything else on your computer

```powershell
python babysitter.py autostart on               # always in the tray
python babysitter.py set watch_activity on      # awake while CPU or network is busy
python babysitter.py set watch_programs ffmpeg.exe,blender.exe
python babysitter.py keep-awake --hours 2       # or tick "Keep awake now" in the tray
python babysitter.py allow-sleep
```

Activity detection waits for 1 minute of steady CPU (30%+) or network (500+ KB/s) use, and lets the PC sleep after 5 quiet minutes. A very light or paused job can be missed, so use the manual switch when it matters.

## I'm away: work from your phone

Right-click the tray icon, choose **I'm away - choose a project...** and pick one project. It:

- keeps the PC awake until you choose **Turn OFF away mode**
- opens one Claude Remote Control window for that project, so you can work in it from the Claude app (**Code** tab)
- reopens that window if it closes after working for a while (for example after a long internet outage)

The first time for each project, the window asks two questions. Answer `y` to both.

To choose which folders the list offers: `python babysitter.py set away_projects "C:\path\one;C:\path\two"`. This works with Claude only, not Antigravity's own agent.

### Continue your open chats

While away mode is on, Babysitter turns on Claude Code's **Enable Remote Control for all sessions**, so the Claude chats you have open (for example in VS Code or Antigravity) appear in the phone app. Leave them open. Turning away mode off puts the setting back. These chats are then [stored on Anthropic's servers](https://code.claude.com/docs/en/remote-control). To switch this off: `python babysitter.py set away_share_chats off`

### See your screen from the phone

Set up [Chrome Remote Desktop](https://remotedesktop.google.com/access) once, and turn on phone alerts. While away mode is on, each alert has an **Open my screen** button. **Can I leave now?** turns red if Chrome Remote Desktop is installed but not running.

## Can I leave now?

Start your task, then right-click the tray icon and choose **Can I leave now?** A window gives one answer:

- **Green:** no problems found, you can go
- **Red:** something could stop the work, with the reason and how to fix it

It checks the charger, the laptop lid, the internet, a waiting Windows restart, the connection to Claude Code, and whether Claude has asked for your permission.

It can't know the future: Claude may still stop later to ask you a question. With phone alerts on, you get a message when that happens.

The same check in the terminal:

```powershell
python babysitter.py check
```

## Phone alerts

| Alert | When |
|---|---|
| Claude finished | a task that took 5+ minutes is done |
| Claude needs you | Claude is waiting for your permission |
| Claude may be stuck | no activity for 20 minutes |
| Claude stopped unexpectedly / crashed - resumed | Claude closed in the middle of a task |
| Internet was down | the connection dropped for 1+ minute while an agent worked |
| Laptop unplugged / Battery low | power problem while an agent works |

Every alert has a **Status** button. Tap it and within about 10 seconds you get a reply like:

> my_agent: working 25 min, 34 steps. Last step 1 min ago: Bash (Delete temp files)
> Power: plugged in, 100%

You can also ask anytime while an agent works: open `https://ntfy.sh/<your-topic>-cmd` in your phone's browser and send `status`.

Alerts go through the public ntfy.sh service and include the project folder name and short step descriptions. Keep your topic name private.

## Auto-resume (off by default)

```powershell
python babysitter.py set auto_resume on
```

If Claude Code closes in the middle of a task, the babysitter restarts that session once in the background and asks it to continue. The restarted Claude runs without a window and can only use tools you've already allowed. It can't ask you for new permissions. Its output goes to `~\.agent-babysitter\resume-<session>.log`.

Auto-resume is off by default because it would also restart a task you closed on purpose mid-way.

## Language

The tray menu, the windows and the phone alerts are available in English and Persian (فارسی). Choose the language in the main window (desktop icon) or in the tray menu, or run:

```powershell
python babysitter.py set language fa   # or: en
```

Text in the terminal is always in English, because Windows terminals don't show right-to-left text properly.

## Settings

Double-click the **Agent Babysitter** icon on your desktop for the main settings. To remove or restore the icon: `python babysitter.py desktop-icon off` (or `on`).

All settings are also available in the terminal:

```powershell
python babysitter.py set notify_after_minutes 10
python babysitter.py set stuck_minutes 30
python babysitter.py set battery_warn_percent 25
python babysitter.py set tray off
python babysitter.py check --fix-lid   # closing the lid while plugged in does nothing
python babysitter.py status            # what's happening right now
```

Files are in `~\.agent-babysitter\`: `config.json`, `babysitter.log`.

## Limits

- **It can't wake a PC that's already asleep or turned off.** Keep it plugged in and the lid open, or use `check --fix-lid`.
- **Approving Claude's actions from your phone isn't included.** Your topic name is the only protection, so anyone who guessed it could approve commands on your PC. Use Claude Code's built-in Remote Control for that.
- **If the internet drops,** Claude Code retries by itself. If it gives up, you get the "Internet was down" alert, but the babysitter can't type into an open session to continue it.
- Windows only.

## Code signing policy

Releases are not signed yet. The project is preparing to use free code signing provided by [SignPath.io](https://signpath.io), with a certificate by [SignPath Foundation](https://signpath.org). This is not approved yet.

- **Source and build:** the installer is built from this repository on GitHub's own computers, see [release.yml](.github/workflows/release.yml).
- **Author and reviewer:** [Roya Vosoughi](https://github.com/RoyaVosoughi). Changes proposed by other people are reviewed before they are added.
- **Approver:** [Roya Vosoughi](https://github.com/RoyaVosoughi). Every release is approved by hand before it is signed.
- **Privacy policy:** [PRIVACY.md](PRIVACY.md)

## Build the installer

Releases are built by GitHub: a new tag such as `v0.5.0` builds the installer, tests it on clean Windows computers and prepares a draft release.

To build it on your own PC, install [Inno Setup 6](https://jrsoftware.org/isinfo.php), then:

```powershell
pip install -r installer\requirements.txt
powershell -ExecutionPolicy Bypass -File installer\build.ps1
```

The result is `dist\AgentBabysitter-Setup.exe`. It contains Python, [pystray](https://github.com/moses-palmer/pystray) (LGPL-3.0) and [Pillow](https://github.com/python-pillow/Pillow).

## Roadmap

- [x] Keep awake while Claude Code works
- [x] Phone alerts: finished, permission, stuck, power
- [x] Status button on phone
- [x] Crash detection + optional auto-resume, internet-drop alert
- [x] Tray icon, installer, pre-departure check
- [x] Persian version
- [x] Desktop icon and main window
- [x] Installer (`.exe`), no Python needed
- [ ] Ideas: support for other agents (Cursor, Codex), Mac version
