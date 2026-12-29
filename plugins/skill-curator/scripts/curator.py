"""Skill Curator engine. Standard library only; works on Python 3.9+.

The model never touches files: it runs with no tools and returns JSON. This script checks that
JSON and stores it as a draft. A skill changes only through `approve`, which backs it up first."""
import argparse
import contextlib
import difflib
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.path.expanduser(os.environ.get("SKILL_CURATOR_HOME", "~/.skill-curator")))
CLAUDE_DIR = Path(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")))
SKILLS = CLAUDE_DIR / "skills"
PLUGIN = Path(__file__).resolve().parent.parent
LABEL = "local.skill-curator.weekly"
AGENT_PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
DAY = 86400
MAX_SKILL = 24000
DEFAULTS = {"model": "sonnet", "max_sessions_per_run": 10, "max_budget_usd_per_call": 1.0,
            "min_user_messages": 2, "archive_after_days": 30, "pinned": [], "claude_path": ""}

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SECRET = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}|AKIA[0-9A-Z]{16}"
    r"|AIza[\w-]{30,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,}|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|(?i:bearer\s+)[A-Za-z0-9._~+/-]{20,})")
SECRET_KV = re.compile(r"(?i)\b([\w-]*(?:password|passwd|secret|api[_-]?key|access[_-]?key|token))(\"?\s*[:=]\s*[\"']?)([^\s\"',]{8,})")
RISKY = re.compile(r"https?://\S+|\bsudo\b|\brm\s+-\w*[rf]|\bcurl\b|\bwget\b|\beval\b|--dangerously\S*|--no-verify|chmod\s+777")


# Text that Claude Code puts in a user turn but the user did not type as a message: subagent reports,
# command output, scheduled-task prompts and the like. They all open with a hyphenated tag.
EVENT = re.compile(r"<[a-z]+(?:-[a-z]+)+[\s>]|\[Request interrupted")
# Claude Code's own one-line sign-in errors. Kept narrow: a failed review of a session that merely
# talks about authentication must not look like one.
AUTH = re.compile(r"not logged in|run /login|invalid api key|authentication_error|oauth token (?:has )?(?:expired|been revoked|revoked)", re.I)


class Problem(Exception):
    """An expected failure whose message is meant for the user."""


# ---------- small helpers ----------

def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def read_line(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip() or "/nonexistent"
    except OSError:
        return "/nonexistent"


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_json(path, data):
    write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


def config():
    return {**DEFAULTS, **read_json(HOME / "config.json", {})}


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line)
    with open(HOME / "log.txt", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def redact(text):
    return SECRET_KV.sub(r"\1\2[REDACTED]", SECRET.sub("[REDACTED]", text))


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tree_hash(folder):
    if not folder.exists():
        return ""
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*")):
        rel = str(p.relative_to(folder))
        if p.name == ".DS_Store" or p.is_dir() and not p.is_symlink():
            continue
        h.update(rel.encode() + b"\0" + (os.readlink(p).encode() if p.is_symlink() else p.read_bytes()) + b"\0")
    return h.hexdigest()


@contextlib.contextmanager
def lock():
    with open(HOME / "lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Problem("Another Skill Curator run is in progress. Try again when it finishes.")
        yield


def record_root(root):
    """Remember where the plugin lives, for the launchd job. Keep in step with hook.py.

    The desktop app runs the plugin from a per-session copy that can vanish, so only an installed
    copy may replace a recorded root that still works. Installed means inside Claude Code's plugins
    folder, or inside a folder it installs from (a marketplace added from a local path)."""
    real, plugins = Path(root).resolve(), CLAUDE_DIR / "plugins"
    markets = read_json(plugins / "known_marketplaces.json", {})
    homes = [plugins] + [m["installLocation"] for m in (markets.values() if isinstance(markets, dict) else [])
                         if isinstance(m, dict) and m.get("installLocation")]
    installed = any(Path(str(h)).resolve() in real.parents for h in homes)
    old = Path(read_line(HOME / "plugin-root"))
    if installed or not (old / "scripts" / "curator.py").is_file():
        write_text(HOME / "plugin-root", str(real if installed else root))


# ---------- skills ----------

def own_skills():
    """Personal skills only. Linked folders belong to another tool, so they are left alone."""
    out = {}
    for d in sorted(SKILLS.iterdir()) if SKILLS.is_dir() else []:
        f = d / "SKILL.md"
        if d.is_symlink() or not d.is_dir() or f.is_symlink() or not f.is_file() or not NAME.fullmatch(d.name):
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        extra = any(p.name not in ("SKILL.md", ".DS_Store") for p in d.iterdir())
        out[d.name] = {"text": text, "has_files": extra, "mtime": f.stat().st_mtime}
    return out


def split_front(text):
    # The closing --- must be exactly that, alone on its line. Parsers differ on anything looser
    # ("--- ", "---x"), and a line we took for the end could hide keys from this check.
    m = re.match(r"---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|\Z)([\s\S]*)\Z", text)
    if not m:
        raise Problem("SKILL.md has no frontmatter")
    blocks, key = {}, None  # raw text per top-level key; enough to compare without a YAML parser
    for line in m.group(1).splitlines():
        k = re.match(r"([A-Za-z_][\w-]*)\s*:", line)
        if k:
            key = k.group(1)
            if key in blocks:
                raise Problem("frontmatter repeats the key " + key)
            blocks[key] = line
        elif not line.strip() or line.startswith("#"):
            if key:
                blocks[key] += "\n" + line
        # Only indented lines and list items can continue a value. Anything else at the left margin
        # could be a key in a form we don't read ("quoted": x, ? explicit), so it is refused.
        elif key and (line[0] in " \t" or line == "-" or line.startswith("- ")):
            blocks[key] += "\n" + line
        else:
            raise Problem("frontmatter could not be read")
    return blocks, m.group(2)


def check_content(name, text, before=None):
    """Raise Problem unless `text` is a safe SKILL.md for `name`."""
    if len(text) > MAX_SKILL and (before is None or len(text) > len(before)):
        raise Problem("SKILL.md is too long")
    front, body = split_front(text)
    if not re.sub(r"^description\s*:\s*[>|]?[+-]?", "", front.get("description", "")).strip(" \n\"'"):
        raise Problem("description is missing")
    if len(front["description"]) > 1100:
        raise Problem("description is too long")
    if not body.strip():
        raise Problem("the skill has no instructions")
    if before is None:
        if set(front) != {"name", "description"}:
            raise Problem("a new skill may only set name and description")
        if front["name"].split(":", 1)[1].strip().strip("\"'") != name:
            raise Problem("frontmatter name does not match")
    else:
        old, _ = split_front(before)
        if {k: v for k, v in old.items() if k != "description"} != {k: v for k, v in front.items() if k != "description"}:
            raise Problem("only the description may change in frontmatter")
    # !`cmd` and ```! run shell commands when a skill loads, so a draft may never add them.
    for mark in ("!`", "```!", "~~~!"):
        if text.count(mark) > (before or "").count(mark):
            raise Problem("the draft adds a command that runs when the skill loads")
    if text.count("[REDACTED]") > (before or "").count("[REDACTED]"):  # the model saw a masked value; never save the mask
        raise Problem("the draft would overwrite a masked value")
    if SECRET.search(text) and not (before and SECRET.search(before)):
        raise Problem("the draft contains something that looks like a secret")


# ---------- transcripts ----------

def clean(text):
    text = re.sub(r"<(system-reminder|local-command-caveat)>[\s\S]*?</\1>", "", text)
    return redact(text).strip()


def clip(text, n):
    return text if len(text) <= n else text[:n * 2 // 3] + " […] " + text[-n // 3:]


def digest(path, cap=110000):
    """Return (digest text, count of real user messages, names of skills used)."""
    rows, users, used = [], 0, set()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("type") not in ("user", "assistant") or e.get("isMeta") or e.get("isSidechain"):
                continue
            msg = e.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                kind = b.get("type")
                if kind == "text":
                    t = clean(str(b.get("text", "")))
                    if not t:
                        continue
                    if e["type"] == "user":
                        cmd = re.search(r"<command-name>/?([\w:-]+)</command-name>", t)
                        if cmd:
                            used.add(cmd.group(1))
                        elif e.get("isCompactSummary"):
                            rows.append((1, "SUMMARY OF EARLIER TURNS: " + clip(t, 4000)))
                            continue
                        elif EVENT.match(t):
                            rows.append((1, "EVENT (not typed by the user): " + clip(t, 600)))
                            continue
                        else:
                            users += 1
                        rows.append((0, "USER: " + clip(t, 2500)))
                    else:
                        rows.append((1, "CLAUDE: " + clip(t, 1000)))
                elif kind == "tool_use":
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    if b.get("name") == "Skill":
                        used.add(str(inp.get("skill") or inp.get("name") or "").lstrip("/"))
                    rows.append((2, "TOOL %s: %s" % (b.get("name"), clip(redact(json.dumps(inp, ensure_ascii=False)), 300))))
                elif kind == "tool_result" and b.get("is_error"):
                    rows.append((2, "TOOL ERROR: " + clip(redact(json.dumps(b.get("content"), ensure_ascii=False)), 400)))
    for drop in (2, 1):  # keep the user's words longest; they carry the signal
        if sum(len(t) + 1 for _, t in rows) > cap:
            rows = [r for r in rows if r[0] < drop]
    return clip("\n".join(t for _, t in rows), cap), users, used - {""}


# ---------- model ----------

STR = {"type": "string"}
REVIEW_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["proposals"], "properties": {"proposals": {
    "type": "array", "items": {"type": "object", "additionalProperties": False,
    "required": ["action", "name", "content", "edits", "reason", "evidence"], "properties": {
        "action": {"type": "string", "enum": ["create", "update"]}, "name": STR, "content": STR, "reason": STR, "evidence": STR,
        "edits": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["old", "new"],
                                              "properties": {"old": STR, "new": STR}}}}}}}}
CURATE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["merges"], "properties": {"merges": {
    "type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["into", "absorbs", "content", "reason"],
    "properties": {"into": STR, "absorbs": {"type": "array", "items": STR}, "content": STR, "reason": STR}}}}}


class AuthProblem(Problem):
    pass


def claude_bin():
    path = config()["claude_path"]
    path = path if path and os.access(path, os.X_OK) else shutil.which("claude")
    if not path:
        raise Problem("The claude command was not found. Set claude_path in %s." % (HOME / "config.json"))
    return path


def ask(prompt_file, data, schema):
    cfg = config()
    cmd = [claude_bin(), "-p", "--safe-mode", "--strict-mcp-config", "--tools", "", "--no-session-persistence",
           "--permission-mode", "dontAsk", "--model", str(cfg["model"]), "--max-budget-usd", str(cfg["max_budget_usd_per_call"]),
           "--output-format", "json", "--json-schema", json.dumps(schema),
           "--system-prompt", (PLUGIN / "prompts" / prompt_file).read_text(encoding="utf-8")]
    env = {k: v for k, v in os.environ.items() if k not in
           ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SSE_PORT")}
    env["SKILL_CURATOR_RUN"] = "1"
    work = HOME / "work"  # an empty folder, so no project settings or CLAUDE.md apply
    work.mkdir(exist_ok=True)
    try:
        r = subprocess.run(cmd, input=data, capture_output=True, text=True, env=env, cwd=work, timeout=900)
    except subprocess.TimeoutExpired:
        raise Problem("the reviewer timed out")
    try:
        out = json.loads(r.stdout)
    except ValueError:
        out = {}
    if isinstance(out, list):
        out = next((x for x in reversed(out) if isinstance(x, dict) and x.get("type") == "result"), {})
    said = str(out.get("result") or "") + r.stderr + ("" if out else r.stdout)
    if r.returncode or out.get("is_error") or not isinstance(out.get("structured_output"), dict):
        if len(said.strip()) < 500 and AUTH.search(said):
            raise AuthProblem("Claude Code isn't signed in for this run. See 'Signing in' in the README.")
        raise Problem("the reviewer failed: " + clip(redact(said.strip()) or "no output", 300))
    return out["structured_output"]


# ---------- drafts ----------

def drafts():
    return {p.stem: d for p in sorted((HOME / "drafts").glob("*.json")) for d in [read_json(p, None)] if d}


def save_draft(d):
    write_json(HOME / "drafts" / (d["id"] + ".json"), d)


def touches(d):
    return {d["name"], *d.get("absorbs", [])}


def add_proposal(p, skills, source):
    """Validate one reviewer proposal and store it. Returns the draft id."""
    name, action = p["name"], p["action"]
    if not NAME.fullmatch(name):
        raise Problem("invalid skill name")
    if name in config()["pinned"]:
        raise Problem("the skill is pinned")
    pending = drafts()
    prev = pending.get(name)
    if prev and prev["action"] not in ("create", "update"):
        raise Problem("a different draft for this skill is waiting")
    if any(name in d.get("absorbs", []) for d in pending.values()):
        raise Problem("a merge draft for this skill is waiting")
    on_disk = skills.get(name, {}).get("text")
    if action == "create":
        if on_disk is not None or prev or (SKILLS / name).exists() or (SKILLS / name).is_symlink():
            raise Problem("a skill or draft with this name already exists")
        text = p["content"].strip() + "\n"
    else:
        base = prev["content"] if prev else on_disk
        if base is None:
            raise Problem("the skill to update was not found")
        if not p["edits"]:
            raise Problem("the update has no edits")
        text = base
        for e in p["edits"]:
            if not e["old"] or text.count(e["old"]) != 1:
                raise Problem("an edit does not match the skill exactly once")
            text = text.replace(e["old"], e["new"], 1)
        if text == base:
            raise Problem("the update changes nothing")
    check_content(name, text, on_disk)
    # One draft per skill: a later session builds on the waiting draft instead of competing with it.
    d = prev or {"id": name, "name": name, "action": action, "base_sha": sha(on_disk) if on_disk is not None else "",
                 "created_at": time.time(), "notes": []}
    d["content"] = text
    d["notes"].append({"reason": redact(p["reason"]), "evidence": redact(p["evidence"]), "from": source})
    save_draft(d)
    return d["id"]


def queue_backfill(days):
    n, seen = 0, read_json(HOME / "reviewed.json", {})
    for p in (CLAUDE_DIR / "projects").glob("*/*.jsonl"):
        st = p.stat()
        q = HOME / "queue" / (p.stem + ".json")
        if st.st_mtime > time.time() - days * DAY and seen.get(p.stem) != st.st_size and not q.exists():
            write_json(q, {"session_id": p.stem, "transcript": str(p), "cwd": "", "queued_at": st.st_mtime})
            n += 1
    return n


def review():
    cfg, seen = config(), read_json(HOME / "reviewed.json", {})
    items = sorted(((read_json(p, {}), p) for p in (HOME / "queue").glob("*.json")), key=lambda x: x[0].get("queued_at", 0))
    calls = 0
    for item, qfile in items:
        sid, path = item.get("session_id", ""), Path(item.get("transcript", ""))
        if not sid or not path.is_file():
            qfile.unlink()
            continue
        size = path.stat().st_size
        text, users, used = digest(path)
        if seen.get(sid) == size or users < cfg["min_user_messages"]:
            seen[sid] = size
            write_json(HOME / "reviewed.json", seen)
            qfile.unlink()
            continue
        if calls >= cfg["max_sessions_per_run"]:
            log("Reached the limit of %d sessions; the rest stay queued." % calls)
            break
        calls += 1
        skills, pending = own_skills(), drafts()
        shown, room = [], 90000
        names = sorted(set(skills) | {k for k, d in pending.items() if d["action"] == "create"}, key=lambda n: (n not in used, n))
        for n in names:
            if n in cfg["pinned"]:
                continue
            body = pending[n]["content"] if n in pending and "content" in pending[n] else skills[n]["text"]
            if len(body) < room:
                room -= len(body)
                shown.append("<skill name=%s>\n%s\n</skill>" % (json.dumps(n), redact(body)))
            else:
                shown.append("<skill name=%s>(too long to show; do not update it)</skill>" % json.dumps(n))
        rejected = read_json(HOME / "rejected.json", [])[-40:]
        data = "\n\n".join([
            "SKILLS USED IN THIS SESSION: " + (", ".join(sorted(used)) or "none"),
            "SKILLS YOU MAY UPDATE:\n" + ("\n".join(shown) or "none"),
            "REJECTED BEFORE:\n" + ("\n".join("- %s: %s" % (r["name"], r["reason"]) for r in rejected) or "none"),
            "SESSION:\n<session>\n" + text + "\n</session>"])
        try:
            result = ask("review.md", data, REVIEW_SCHEMA)
        except AuthProblem:
            raise
        except Problem as e:
            item["attempts"] = item.get("attempts", 0) + 1
            log("Session %s: %s (attempt %d of 3)" % (sid[:8], e, item["attempts"]))
            if item["attempts"] >= 3:
                qfile.unlink()
            else:
                write_json(qfile, item)
            continue
        got = 0
        for p in result.get("proposals", [])[:2]:
            try:
                add_proposal(p, skills, {"session": sid, "folder": item.get("cwd", ""), "at": item.get("queued_at")})
                got += 1
            except Problem as e:
                log("Session %s: dropped a proposal for %s: %s" % (sid[:8], clip(str(p.get("name")), 64), e))
        log("Session %s: %d draft change(s)" % (sid[:8], got))
        seen[sid] = size
        write_json(HOME / "reviewed.json", seen)
        qfile.unlink()


# ---------- curation ----------

def last_used(skills):
    """Last activity per skill. A skill's clock starts the first time we see it, never earlier."""
    first, now = read_json(HOME / "first-seen.json", {}), time.time()
    for n in skills:
        first.setdefault(n, now)
    write_json(HOME / "first-seen.json", first)
    out = {n: max(first[n], skills[n]["mtime"]) for n in skills}
    with contextlib.suppress(OSError):
        for line in open(HOME / "usage.jsonl", encoding="utf-8"):
            with contextlib.suppress(ValueError, KeyError, TypeError):
                u = json.loads(line)
                if u["skill"] in out:
                    out[u["skill"]] = max(out[u["skill"]], u["at"])
    return out


def curate(use_model=True):
    cfg, skills = config(), own_skills()
    busy = set().union(*(touches(d) for d in drafts().values())) if drafts() else set()
    rejected = read_json(HOME / "rejected.json", [])
    recent_no = {r["name"] for r in rejected if r.get("action") == "archive" and r["at"] > time.time() - 60 * DAY}
    active = last_used(skills)
    for n in skills:
        idle = (time.time() - active[n]) / DAY
        if idle >= cfg["archive_after_days"] and n not in busy and n not in cfg["pinned"] and n not in recent_no:
            save_draft({"id": n, "name": n, "action": "archive", "tree": tree_hash(SKILLS / n), "created_at": time.time(),
                        "notes": [{"reason": "Not used or changed for %d days." % idle, "evidence": "", "from": {}}]})
            busy.add(n)
            log("Drafted an archive for %s" % n)
    free = {n: s for n, s in skills.items() if n not in busy and n not in cfg["pinned"]}
    fingerprint = sha(json.dumps({n: s["text"] for n, s in free.items()}, sort_keys=True))
    state = read_json(HOME / "curate-state.json", {})
    if not use_model or len(free) < 2 or state.get("fingerprint") == fingerprint:
        return
    data, room = [], 200000
    for n, s in free.items():
        if len(s["text"]) < room:
            room -= len(s["text"])
            data.append("<skill name=%s has_files=%s>\n%s\n</skill>" % (json.dumps(n), str(s["has_files"]).lower(), redact(s["text"])))
    try:
        result = ask("curate.md", "SKILLS:\n" + "\n".join(data), CURATE_SCHEMA)
    except AuthProblem:
        raise
    except Problem as e:  # the session reviews are already saved; don't let this hide them
        log("The merge check was skipped: %s" % e)
        return
    for m in result.get("merges", [])[:2]:
        try:
            into, absorbs = m["into"], sorted(set(m["absorbs"]))
            if not absorbs or into in absorbs or not {into, *absorbs} <= set(free) or {into, *absorbs} & busy:
                raise Problem("it names skills that can't be merged")
            if any(free[a]["has_files"] for a in absorbs):
                raise Problem("an absorbed skill has extra files")
            if any(r.get("action") == "merge" and set(r.get("absorbs", [])) == set(absorbs) and r["name"] == into for r in rejected):
                raise Problem("you rejected this merge before")
            text = m["content"].strip() + "\n"
            check_content(into, text, free[into]["text"])
            save_draft({"id": into, "name": into, "action": "merge", "absorbs": absorbs, "content": text,
                        "base_sha": sha(free[into]["text"]), "trees": {a: tree_hash(SKILLS / a) for a in absorbs},
                        "created_at": time.time(), "notes": [{"reason": redact(m["reason"]), "evidence": "", "from": {}}]})
            busy |= {into, *absorbs}
            log("Drafted a merge into %s" % into)
        except Problem as e:
            log("Dropped a merge: %s" % e)
    write_json(HOME / "curate-state.json", {"fingerprint": fingerprint})


# ---------- user commands ----------

def get_draft(did):
    d = drafts().get(did)
    if not d:
        raise Problem("There is no draft called %s." % did)
    return d


def current_text(name):
    f = SKILLS / name / "SKILL.md"
    return f.read_text(encoding="utf-8") if f.is_file() else ""


def cmd_list(_):
    ds = drafts()
    print("%d draft(s) waiting" % len(ds))
    for d in ds.values():
        extra = " (absorbs %s)" % ", ".join(d["absorbs"]) if d.get("absorbs") else ""
        print("- %s: %s%s — %s" % (d["id"], d["action"], extra, d["notes"][-1]["reason"]))


def cmd_show(a):
    d = get_draft(a.id)
    print("%s: %s" % (d["action"].upper(), d["name"]))
    for n in d["notes"]:
        print("Why: " + n["reason"])
        if n["evidence"]:
            print("Seen in session %s: %s" % (n["from"].get("session", "?")[:8], n["evidence"]))
    if d["action"] == "archive":
        print("Approving moves the skill out of your library into backups. `undo` brings it back.")
        return
    old = current_text(d["name"])
    if d.get("absorbs"):
        print("Approving also archives: " + ", ".join(d["absorbs"]))
    new_risk = sorted(set(RISKY.findall(d["content"])) - set(RISKY.findall(old)))
    if new_risk:
        print("CHECK THESE, new in this draft: " + ", ".join(new_risk))
    print("".join(difflib.unified_diff(old.splitlines(True), d["content"].splitlines(True), "current", "draft")))


def cmd_approve(a):
    d = get_draft(a.id)
    names = [d["name"], *d.get("absorbs", [])]
    for n in names:
        if n in config()["pinned"]:
            raise Problem("%s is pinned, so nothing was applied. Reject the draft, or unpin the skill first: pin %s --off" % (n, n))
        if (SKILLS / n).is_symlink():
            raise Problem("%s is a linked folder that another tool manages, so it was left alone." % n)
    target = SKILLS / d["name"]
    stale = Problem("The skill changed after this draft was made, so nothing was applied. Reject the draft; a later review can redo it.")
    if d["action"] == "archive":
        if tree_hash(target) != d["tree"]:
            raise stale
    else:
        if d["action"] == "create" and target.exists():
            raise stale
        if d["action"] != "create" and sha(current_text(d["name"])) != d["base_sha"]:
            raise stale
        if any(tree_hash(SKILLS / n) != h for n, h in d.get("trees", {}).items()):
            raise stale
        check_content(d["name"], d["content"], None if d["action"] == "create" else current_text(d["name"]))
    hid = time.strftime("%Y%m%d-%H%M%S-") + d["id"]
    back = HOME / "backups" / hid
    back.mkdir(parents=True)
    existed = [n for n in names if (SKILLS / n).exists()]
    for n in existed:
        shutil.copytree(SKILLS / n, back / n, symlinks=True)
    hist = {"id": hid, "action": d["action"], "names": names, "existed": existed, "after": {}, "undone": False, "at": time.time(), "draft": d}
    write_json(HOME / "history" / (hid + ".json"), hist)  # recorded before the change, so a crash can still be undone
    if d["action"] == "archive":
        shutil.rmtree(target)
    else:
        write_text(target / "SKILL.md", d["content"])
        for n in d.get("absorbs", []):
            shutil.rmtree(SKILLS / n)
    hist["after"] = {n: tree_hash(SKILLS / n) for n in names}
    write_json(HOME / "history" / (hid + ".json"), hist)
    (HOME / "drafts" / (d["id"] + ".json")).unlink()
    print("Applied: %s %s. To reverse it: undo %s" % (d["action"], d["name"], hid))


def cmd_reject(a):
    d = get_draft(a.id)
    rej = read_json(HOME / "rejected.json", [])
    rej += [{"name": d["name"], "action": d["action"], "absorbs": d.get("absorbs", []), "reason": n["reason"], "at": time.time()} for n in d["notes"]]
    write_json(HOME / "rejected.json", rej)
    (HOME / "drafts" / (d["id"] + ".json")).unlink()
    print("Rejected %s. The reviewer will be told not to suggest it again." % d["id"])


def cmd_undo(a):
    hs = [h for h in (read_json(p, None) for p in sorted((HOME / "history").glob("*.json"))) if h and not h["undone"]]
    h = next((x for x in hs if x["id"] == a.id), None) if a.id else (max(hs, key=lambda x: x["at"]) if hs else None)
    if not h:
        raise Problem("There is nothing to undo.")
    if h["after"] and not a.force and any(tree_hash(SKILLS / n) != h["after"][n] for n in h["names"]):
        raise Problem("The skill was edited after this change. Use --force to restore the backup anyway; the edited copy is kept in backups.")
    aside = HOME / "backups" / (h["id"] + "-undone-" + str(int(time.time())))
    for n in h["names"]:
        if (SKILLS / n).exists():
            aside.mkdir(parents=True, exist_ok=True)
            shutil.move(str(SKILLS / n), str(aside / n))
        if n in h["existed"]:
            shutil.copytree(HOME / "backups" / h["id"] / n, SKILLS / n, symlinks=True)
    first = read_json(HOME / "first-seen.json", {})  # restart the archive clock, or the next run drafts it again
    first.update({n: time.time() for n in h["existed"]})
    write_json(HOME / "first-seen.json", first)
    h["undone"] = True
    write_json(HOME / "history" / (h["id"] + ".json"), h)
    print("Reversed: %s %s" % (h["action"], h["names"][0]))


def notify(msg):
    if sys.platform == "darwin":
        subprocess.run(["osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "Skill Curator"',
                        "-e", "end run", msg], capture_output=True, check=False)


def cmd_run(a):
    try:
        with lock():
            if a.backfill:
                log("Queued %d recent session(s)" % queue_backfill(a.backfill))
            review()
            curate()
    except AuthProblem as e:
        log(str(e))
        if a.notify:
            notify("Couldn't sign in to Claude Code. See the README.")
        raise
    n = len(drafts())
    log("Finished. %d draft(s) waiting." % n)
    if a.notify and n:
        notify("%d skill draft(s) to review. In Claude Code, run /skill-curator:drafts" % n)


def cmd_pin(a):
    c = read_json(HOME / "config.json", {})
    pins = set(c.get("pinned", []))
    (pins.discard if a.off else pins.add)(a.name)
    c["pinned"] = sorted(pins)
    write_json(HOME / "config.json", c)
    print("Pinned: " + (", ".join(c["pinned"]) or "none"))
    waiting = sorted(i for i, d in drafts().items() if a.name in touches(d))
    if waiting and not a.off:
        print("A draft that changes %s is waiting (%s). It can't be approved while the skill is pinned; reject it to clear it." % (a.name, ", ".join(waiting)))


def cmd_status(_):
    linked = sum(1 for d in SKILLS.iterdir() if d.is_symlink()) if SKILLS.is_dir() else 0
    print("Personal skills: %d (plus %d linked from elsewhere, left alone)" % (len(own_skills()), linked))
    print("Sessions queued: %d" % len(list((HOME / "queue").glob("*.json"))))
    print("Drafts waiting: %d" % len(drafts()))
    print("Weekly run: " + ("on" if AGENT_PLIST.exists() else "off"))
    print("Data folder: %s" % HOME)


RUNNER = """#!/bin/sh
# Started weekly by launchd. Finds the current plugin version, then runs the review.
H="${SKILL_CURATOR_HOME:-$HOME/.skill-curator}"
# Optional sign-in token from the macOS Keychain; see 'Signing in' in the README.
T=$(/usr/bin/security find-generic-password -s skill-curator-token -w 2>/dev/null) && [ -n "$T" ] && export CLAUDE_CODE_OAUTH_TOKEN="$T"
R=$(cat "$H/plugin-root" 2>/dev/null)
if [ ! -f "$R/scripts/curator.py" ]; then
  echo "Skill Curator: the plugin was not found at '$R'. Run /skill-curator:setup again to turn the weekly run back on." >&2
  exit 1
fi
exec "$SKILL_CURATOR_PYTHON" "$R/scripts/curator.py" run --notify
"""


def cmd_schedule(a):
    if a.what == "off":
        if AGENT_PLIST.exists():
            subprocess.run(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LABEL)], capture_output=True, check=False)
            AGENT_PLIST.unlink()
        print("The weekly run is off.")
        return
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", a.time)
    if not m or not 0 <= a.day <= 6:
        raise Problem("Use --day 0-6 (0 is Sunday) and --time HH:MM.")
    claude = claude_bin()
    path = os.pathsep.join(dict.fromkeys([os.path.dirname(claude), *os.environ.get("PATH", "").split(os.pathsep), "/usr/bin", "/bin"]))
    env = {"PATH": path, "SKILL_CURATOR_PYTHON": sys.executable, "SKILL_CURATOR_HOME": str(HOME)}
    if "CLAUDE_CONFIG_DIR" in os.environ:
        env["CLAUDE_CONFIG_DIR"] = str(CLAUDE_DIR)
    plist = plistlib.dumps({
        "Label": LABEL, "ProgramArguments": ["/bin/sh", str(HOME / "weekly.sh")], "EnvironmentVariables": env,
        "StartCalendarInterval": {"Weekday": a.day, "Hour": int(m.group(1)), "Minute": int(m.group(2))},
        "WorkingDirectory": str(HOME), "StandardOutPath": "/dev/null", "StandardErrorPath": str(HOME / "weekly-errors.txt")}).decode()
    if a.what == "preview":
        print(plist)
        return
    if sys.platform != "darwin":
        raise Problem("The weekly run uses launchd, which is macOS only.")
    c = read_json(HOME / "config.json", {})
    c["claude_path"] = claude
    write_json(HOME / "config.json", c)
    record_root(PLUGIN)
    write_text(HOME / "weekly.sh", RUNNER)
    write_text(AGENT_PLIST, plist)
    dom = "gui/%d" % os.getuid()
    subprocess.run(["launchctl", "bootout", dom + "/" + LABEL], capture_output=True, check=False)
    r = subprocess.run(["launchctl", "bootstrap", dom, str(AGENT_PLIST)], capture_output=True, text=True, check=False)
    if r.returncode:
        raise Problem("macOS did not accept the schedule: " + r.stderr.strip())
    print("The weekly run is on. To test it now: launchctl kickstart %s/%s" % (dom, LABEL))


def main():
    os.umask(0o077)
    for d in ("queue", "drafts", "history", "backups"):
        (HOME / d).mkdir(parents=True, exist_ok=True)
    os.chmod(HOME, 0o700)  # older versions, and launchd, could leave it readable by other users
    ap = argparse.ArgumentParser(prog="curator.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    for c, fn in (("show", cmd_show), ("approve", cmd_approve), ("reject", cmd_reject)):
        p = sub.add_parser(c)
        p.add_argument("id")
        p.set_defaults(fn=fn)
    p = sub.add_parser("undo")
    p.add_argument("id", nargs="?")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_undo)
    p = sub.add_parser("run")
    p.add_argument("--backfill", type=int, metavar="DAYS")
    p.add_argument("--notify", action="store_true")
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("pin")
    p.add_argument("name")
    p.add_argument("--off", action="store_true")
    p.set_defaults(fn=cmd_pin)
    p = sub.add_parser("schedule")
    p.add_argument("what", choices=["on", "off", "preview"])
    p.add_argument("--day", type=int, default=5)
    p.add_argument("--time", default="15:12")
    p.set_defaults(fn=cmd_schedule)
    a = ap.parse_args()
    try:
        if a.cmd in ("approve", "reject", "undo"):
            with lock():
                a.fn(a)
        else:
            a.fn(a)
    except Problem as e:
        print("Error: %s" % e, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
