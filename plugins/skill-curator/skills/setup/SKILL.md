---
name: setup
description: Turn Skill Curator's weekly run on or off, check its status, or pin skills it must not change.
disable-model-invocation: true
---

The tool is:

`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/curator.py" <command>`

- `status` shows what is queued, waiting and scheduled. Start here.
- `schedule on --day 5 --time 15:12` turns on the weekly run. Day 0 is Sunday; the time is the Mac's local time. Confirm the day and time with the user first.
- `schedule off` turns it off.
- `pin <skill>` protects a skill from any draft; `pin <skill> --off` removes the protection.

After turning the schedule on, offer to test it with the `launchctl kickstart` command that the tool prints, then check the end of `~/.skill-curator/log.txt`. If the log says Claude Code isn't signed in, point the user to "Signing in" in the README. Never ask them to paste a token into this chat.
