# Skill Curator

Reviews your finished Claude Code sessions and drafts new or improved skills. **It only drafts.** A skill changes when you approve it, and every change can be undone. The review rules are adapted from Hermes Agent's background review and curator.

## Install

Requires macOS, Python 3.9 or later, and a current Claude Code. Keep this folder somewhere permanent, then run these from inside it:

```
claude plugin marketplace add "$PWD"
claude plugin install skill-curator@skill-curator-local
```

Restart Claude Code, then try it on last week's sessions:

```
/skill-curator:run 7
/skill-curator:drafts
```

When you're happy with the drafts, turn on the weekly run with `/skill-curator:setup`.

## How it works

1. When a session ends, a hook adds its transcript to a queue.
2. The weekly run sends a shortened copy of each queued session to Claude, with your personal skills. This reviewer has no tools, so it can only return text.
3. A script checks each suggestion and saves it as a draft.
4. It also drafts merges for overlapping skills, and archives for skills not used or changed in 30 days.
5. You approve or reject each draft with `/skill-curator:drafts`.

## What it can touch

- Only skills stored directly in `~/.claude/skills`. Plugin skills, project skills and linked folders are left alone.
- A draft can't add commands that run when a skill loads, change a skill's permissions, or include anything that looks like a secret.
- Skills you pin are never drafted against.

## Privacy and usage

- Session text goes to Claude through your own Claude Code sign-in. Common secret formats are removed first, but this can't catch everything.
- Reviews count toward your Claude plan or API credit. Limits are in `~/.skill-curator/config.json`: `model` (default `sonnet`), `max_sessions_per_run` (10) and `max_budget_usd_per_call` (1.0).

## Signing in

On some Macs, Claude Code reports "Not logged in" when macOS starts it in the background. If `~/.skill-curator/log.txt` shows that, run these yourself in Terminal:

```
claude setup-token
security add-generic-password -a "$USER" -s skill-curator-token -w
```

The first prints a long-lived token. The second asks for it and stores it in your Keychain, where the weekly run reads it.

## Undo and uninstall

- `/skill-curator:drafts` can undo any approved change.
- Before uninstalling, turn off the weekly run with `/skill-curator:setup`, then run `claude plugin uninstall skill-curator`.
- Drafts, backups and history stay in `~/.skill-curator` until you delete that folder.
