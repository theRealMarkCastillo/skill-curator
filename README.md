# Skill Curator

A Claude Code plugin that learns from your finished sessions. It drafts new skills, edits, merges and archives for you to review.

**It only drafts.** A skill changes when you approve it, and you can undo every change.

The review rules are adapted from the background review and curator in [Hermes Agent](https://github.com/NousResearch/hermes-agent).

## Requirements

- Claude Code, signed in
- Python 3.9 or later, available as `python3`
- For a scheduled run, either the Claude desktop app or macOS. See [Run it on a schedule](#3-run-it-on-a-schedule).

## Install

From GitHub (you need access to this repo while it's private):

```
claude plugin marketplace add theRealMarkCastillo/skill-curator
claude plugin install skill-curator@skill-curator-local
```

Or from a local copy, which is better if you plan to edit it. Claude Code runs the plugin from this folder, so keep it in place:

```
cd ~/git/skill-curator
claude plugin marketplace add "$PWD"
claude plugin install skill-curator@skill-curator-local
```

Use one or the other, not both. Restart Claude Code afterwards.

## Use it

**1. Review recent sessions**

```
/skill-curator:run 7
```

This looks back 7 days and reviews up to 10 sessions. Later, `/skill-curator:run` without a number reviews only the sessions queued since the last run.

**2. Go through the drafts**

```
/skill-curator:drafts
```

For each draft, Claude shows what would change and why, then asks you to approve or reject it.

| Draft | Suggested when | If you approve |
|---|---|---|
| Create | A session shows a procedure you're likely to repeat, and no skill covers it | The new skill is added |
| Update | You corrected Claude, or a skill was wrong or incomplete | Only the lines shown change |
| Merge | Two or more skills do the same job | One skill is rewritten to cover them; the others are archived |
| Archive | A skill hasn't been used or changed for 30 days | It moves to a backup folder |

Rejected suggestions are remembered, and the reviewer is told not to repeat them.

<a id="3-run-it-on-a-schedule"></a>
**3. Run it on a schedule**

Nothing is scheduled until you set it up. There are two ways to do it. Both run the same review on the same queue, so pick the one that suits how you work.

| | Claude desktop app | macOS launchd |
|---|---|---|
| Runs when | The app is open and the Mac is awake. A missed run starts the next time you open the app. | At the set time, whether or not a Claude app is open. |
| Results | A session in the app that lists the drafts | A Mac notification when drafts are waiting |
| Sign-in | Uses the app's sign-in | May need a token in your Keychain; see [Signing in](#signing-in) |
| Schedule | Any day and time, as often as you like | Once a week |

*Option A: Claude desktop app*

In a Code session in the desktop app, ask Claude to schedule it, for example:

```
Create a scheduled task for Fridays at 3 PM. Each run should:
1. Read ~/.claude/plugins/installed_plugins.json and take the installPath of the skill-curator entry.
2. Run: python3 "<installPath>/scripts/curator.py" run
   Wait for it to finish. It can take a minute or more per session.
3. Run the same script with: list
4. Tell me how many drafts are waiting and what each one would change.
Never approve, reject or edit a draft or a skill.
```

The task appears under **Scheduled** in the sidebar, where you can edit, pause or delete it. If a run stops to ask permission for the command, allow it. When a run reports drafts, go through them with `/skill-curator:drafts`.

*Option B: macOS launchd*

```
/skill-curator:setup
```

This turns on a weekly background job. The suggested time is Fridays at 3:12 PM. Your Mac shows a notification when drafts are waiting. The same command turns the job off and shows its status.

You don't need both. If both are on, only one review runs at a time: the second stops with "Another Skill Curator run is in progress" or finds nothing left in the queue.

`/skill-curator:setup` also pins skills that must never be changed, whichever option you use.

**Undo a change:** run `/skill-curator:drafts` and ask to undo the last change or a specific one.

## How it works

1. When a session ends, a hook adds its transcript to a queue. Another hook logs which skills you use.
2. A run sends a shortened copy of each queued session to Claude, along with your personal skills. This reviewer has no tools, so it can only return text.
3. A script checks each suggestion and saves the valid ones as drafts.
4. The run then looks for skills to merge or archive.

The 30-day archive clock starts when the plugin first sees a skill, so expect no archive drafts in the first month.

## What it can change

- Only skills stored directly in `~/.claude/skills`. Plugin skills, project skills and linked folders are left alone.
- A draft can't add commands that run when a skill loads, change a skill's permissions, or include anything that looks like a secret.
- If a skill changes after its draft was made, the draft is refused rather than overwriting your edit.

## Privacy and usage

- Session text goes to Claude through your own Claude Code sign-in. Common secret formats are removed first, but this can't catch everything.
- Reviews count toward your Claude plan or API credit.
- Drafts, backups, history and logs stay on your computer in `~/.skill-curator`, outside this repo.

## Settings

Create or edit `~/.skill-curator/config.json`. Defaults:

```json
{
  "model": "sonnet",
  "max_sessions_per_run": 10,
  "max_budget_usd_per_call": 1.0,
  "min_user_messages": 2,
  "archive_after_days": 30,
  "pinned": []
}
```

The review rules are in `plugins/skill-curator/prompts/`.

## Troubleshooting

<a id="signing-in"></a>
**Signing in: the launchd run says Claude Code isn't signed in.** This can happen when macOS starts Claude Code in the background. A scheduled task in the desktop app doesn't have this problem. If `~/.skill-curator/log.txt` shows it, run these yourself in Terminal:

```
claude setup-token
security add-generic-password -a "$USER" -s skill-curator-token -w
```

The first prints a long-lived token. The second asks for it and stores it in your Keychain, where the launchd run reads it. Never put the token in this repo.

**No drafts appeared.** That's normal for sessions without corrections or reusable techniques. `~/.skill-curator/log.txt` shows what was reviewed and why any suggestion was dropped.

**The launchd run failed without a log entry.** Check `~/.skill-curator/weekly-errors.txt`.

## Uninstall

1. Turn off the schedule: delete the task under **Scheduled** in the desktop app, or turn off the launchd job with `/skill-curator:setup`.
2. Run `claude plugin uninstall skill-curator`.
3. Delete `~/.skill-curator` if you no longer want the drafts, backups and history.

## Development

```
python3 -m unittest discover tests
claude plugin validate plugins/skill-curator
```

The tests use temporary folders and a fake `claude` command, so they don't touch your skills or use your plan. If you install from GitHub, increase `version` in `plugins/skill-curator/.claude-plugin/plugin.json` with each release, or existing installs won't update.
