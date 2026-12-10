# Agent Babysitter

Give Claude Code a long task, then walk away. Agent Babysitter:

- **keeps your Windows PC awake** only while an agent is working, then lets it sleep normally again
- **sends alerts to your phone** when the task finishes, Claude needs permission, gets stuck, crashes, the internet drops, or the laptop is unplugged or low on battery
- **answers "Status" from your phone** with what the agent is doing
- **can restart Claude** if it closes in the middle of a task (optional)
- shows a **tray icon** while it works: green = keeping awake, grey = idle, orange = paused

> **Early test version.** Please read "Before you install".

## What you need

- Windows
- [Python](https://www.python.org/downloads/) 3.10 or newer (tick "Add python.exe to PATH" while installing)
- [Claude Code](https://claude.com/claude-code)
- Optional: the free **ntfy** app on your phone, for alerts

## Before you install

- It changes your Claude Code settings (`~\.claude\settings.json`) and runs in **all** your projects. Your settings are backed up first.
- Alerts are sent through the public ntfy.sh service. They include your project folder name and short step descriptions.
- `uninstall.bat` disconnects it again.

## Install

1. On this GitHub page, click **Code**, then **Download ZIP**.
2. Unzip it.
3. Double-click **`install.bat`**. It:
   - installs the tray icon libraries
   - connects to Claude Code
   - turns on phone alerts and sends a test alert
   - runs the checklist
4. On your phone, open **ntfy**, tap **+**, and subscribe to the topic name the installer shows.
5. Open a **new** Claude Code session.

To remove it, double-click **`uninstall.bat`**.

## Control Claude from your phone

This uses Claude Code's own **Remote Control** feature (a paid Claude plan is needed). It is not part of Babysitter.

1. In your Claude Code session, type `/remote-control`.
2. On your phone, open the **Claude** app, go to **Code**, and choose the session.
3. Send jobs and answer permission questions from there.

Type `/remote-control` again to disconnect. Keep the computer on and your editor or terminal open.

Babysitter covers **every** Claude Code project on the PC. Claude Code runs an installed copy in `~\.agent-babysitter\app\`, so you can rename or move this folder. After changing `babysitter.py`, run `python babysitter.py install-hooks` again to update that copy.

To remove it, double-click **`uninstall.bat`**.

## Before you leave the computer

```powershell
python babysitter.py check
```

```
[ OK ] Connected to Claude Code
[ OK ] Phone alerts on, internet OK
[FIX ] Charger NOT plugged in            -> plug in the charger
[FIX ] Closing the lid will make the laptop sleep
[ OK ] Tray icon available
```

Fix anything marked `[FIX ]`, start your task in Claude Code, check the tray icon is **green**, then go.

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

## Settings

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

## Roadmap

- [x] Keep awake while Claude Code works
- [x] Phone alerts: finished, permission, stuck, power
- [x] Status button on phone
- [x] Crash detection + optional auto-resume, internet-drop alert
- [x] Tray icon, installer, pre-departure check
- [ ] Ideas: single `.exe` (no Python needed), support for other agents (Cursor, Codex), Mac version
