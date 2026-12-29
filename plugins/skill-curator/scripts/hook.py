"""Hook entry point. Must stay tiny and silent: SessionEnd hooks get about 1.5 seconds,
and a hook must never disturb the session, so every failure exits 0."""
import json
import os
import re
import sys
import time

HOME = os.path.expanduser(os.environ.get("SKILL_CURATOR_HOME", "~/.skill-curator"))


def record_root():
    """Lets the launchd job survive plugin updates. Keep in step with record_root in curator.py.

    The desktop app runs the plugin from a per-session copy that can vanish, so only an installed
    copy may replace a recorded root that still works. Installed means inside Claude Code's plugins
    folder, or inside a folder it installs from (a marketplace added from a local path)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    real = os.path.realpath(root)
    plugins = os.path.join(os.path.realpath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))), "plugins")
    homes = [plugins]
    try:
        with open(os.path.join(plugins, "known_marketplaces.json")) as f:
            homes += [m["installLocation"] for m in json.load(f).values() if isinstance(m, dict) and m.get("installLocation")]
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    installed = any(real.startswith(os.path.join(os.path.realpath(str(h)), "")) for h in homes)
    rec = os.path.join(HOME, "plugin-root")
    try:
        with open(rec) as f:
            old = f.read().strip() or "/nonexistent"
    except OSError:
        old = "/nonexistent"
    if installed or not os.path.isfile(os.path.join(old, "scripts", "curator.py")):
        with open(rec + ".tmp", "w") as f:
            f.write(real if installed else root)
        os.replace(rec + ".tmp", rec)


def main():
    if os.environ.get("SKILL_CURATOR_RUN"):  # our own reviewer: never review the reviewer
        return
    data = json.load(sys.stdin)
    os.umask(0o077)  # the data folder and everything in it stay private to the user
    os.makedirs(os.path.join(HOME, "queue"), exist_ok=True)
    now = time.time()
    if sys.argv[1] == "session-end":
        record_root()
        sid, path = data.get("session_id", ""), data.get("transcript_path", "")
        if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", sid) and path:
            item = {"session_id": sid, "transcript": path, "cwd": data.get("cwd", ""), "queued_at": now}
            tmp = os.path.join(HOME, "queue", sid + ".tmp")
            with open(tmp, "w") as f:
                json.dump(item, f)
            os.replace(tmp, os.path.join(HOME, "queue", sid + ".json"))
    else:
        tool = data.get("tool_input")
        name = data.get("command_name") or (tool.get("skill") or tool.get("name") if isinstance(tool, dict) else "")
        if name:
            with open(os.path.join(HOME, "usage.jsonl"), "a") as f:
                f.write(json.dumps({"skill": str(name).lstrip("/"), "at": now}) + "\n")


try:
    main()
except Exception:
    pass
