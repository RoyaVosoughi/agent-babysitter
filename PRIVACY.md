# Privacy policy

Agent Babysitter has no account, no advertising, no usage tracking and no server of its own. The author receives no data from it.

## What stays on your PC

Settings, the log and the list of working sessions are in the `.agent-babysitter` folder in your user folder. They include project folder names and paths, tool names and short step descriptions. Delete that folder to remove them.

## What is sent over the internet

**Phone alerts: only if you turn them on.** They are off after installation.

- Alerts go to your phone through [ntfy.sh](https://ntfy.sh), a public service run by someone else ([its privacy policy](https://docs.ntfy.sh/privacy/)). As with any website, it can see your IP address.
- An alert can include the project folder name, how long the agent has worked, the number of steps, the last tool and its short description, error messages, the battery level, and the time of an internet outage.
- While the app is running, it also asks ntfy.sh every few seconds if you requested the status from your phone.
- The topic name works like a password. Anyone who knows it can read your alerts.
- To stop this, open Agent Babysitter from the desktop icon and click **Turn off** under **Phone alerts**. You can also use your own ntfy server: `set ntfy_server https://your-server`.

**"Can I leave now?"** checks if the internet works. If phone alerts are off, it does this by opening a connection to api.anthropic.com. No information about you or your projects is sent with it.

**"I'm away"** and **auto-resume** start Claude Code, which is made by Anthropic and has [its own privacy policy](https://www.anthropic.com/legal/privacy). Both are used only if you turn them on.

## Changes to your PC

The installer shows what it changes before it installs. Uninstalling removes the program, its icons and its connection to Claude Code and Antigravity.

## Questions

[Open an issue](https://github.com/RoyaVosoughi/agent-babysitter/issues). Issues are public, so don't include private information.
