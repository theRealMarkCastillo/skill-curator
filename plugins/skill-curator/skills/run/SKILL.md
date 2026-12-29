---
name: run
description: Run the Skill Curator review now on finished Claude Code sessions.
disable-model-invocation: true
argument-hint: "[days to look back]"
---

Run the review now. The tool is:

`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/curator.py" <command>`

1. If the user gave a number of days ($ARGUMENTS), use `run --backfill <days>` to include sessions from before the plugin was installed. Otherwise use `run`.
2. Start it in the background, since each session can take a minute or more. It reviews up to 10 sessions per run and uses the user's Claude plan or API credit.
3. When it finishes, run `list` and summarize the drafts. Suggest `/skill-curator:drafts` to go through them. Do not approve anything here.
4. If it fails, report the error as printed.
