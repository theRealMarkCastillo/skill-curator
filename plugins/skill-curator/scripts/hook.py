"""Hook entry point. Must stay tiny and silent: SessionEnd hooks get about 1.5 seconds,
and a hook must never disturb the session, so every failure exits 0."""
import json
import os
import re
import sys
import time

HOME = os.path.expanduser(os.environ.get("SKILL_CURATOR_HOME", "~/.skill-curator"))


def main():
    if os.environ.get("SKILL_CURATOR_RUN"):  # our own reviewer: never review the reviewer
        return
    data = json.load(sys.stdin)
    os.makedirs(os.path.join(HOME, "queue"), mode=0o700, exist_ok=True)
    now = time.time()
    if sys.argv[1] == "session-end":
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(HOME, "plugin-root"), "w") as f:  # lets the weekly job survive plugin updates
            f.write(root)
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
