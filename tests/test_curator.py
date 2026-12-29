"""Run: python3 -m unittest discover tests. Uses temporary folders and a fake `claude`."""
import json, os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "plugins/skill-curator/scripts"
FAKE = '''#!%s
import json, os, sys
d = os.environ["FAKE_DIR"]
data = sys.stdin.read()
open(d + "/calls.jsonl", "a").write(json.dumps({"argv": sys.argv[1:], "stdin": data, "marker": os.environ.get("SKILL_CURATOR_RUN")}) + "\\n")
r = json.load(open(d + "/reply.json"))
key = "merges" if "overlapping" in sys.argv[-1] else "proposals"
if key == "merges" and "merge_error" in r:
    print(json.dumps({"type": "result", "is_error": True, "result": r["merge_error"]})); sys.exit(1)
if "error" in r:
    print(json.dumps({"type": "result", "is_error": True, "result": r["error"]})); sys.exit(1)
print(json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": {key: r.get(key, [])}}))
''' % sys.executable


def skill(name, body="Do the thing.\n", extra=""):
    return "---\nname: %s\ndescription: Does %s things.\n%s---\n\n%s" % (name, name, extra, body)


def prop(action, name, content="", edits=(), reason="why"):
    return {"action": action, "name": name, "content": content, "edits": [{"old": o, "new": n} for o, n in edits], "reason": reason, "evidence": "ev"}


class T(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.home, self.cl = self.t / "sc", self.t / "claude"
        self.skills = self.cl / "skills"
        self.skills.mkdir(parents=True)
        (self.t / "bin").mkdir()
        f = self.t / "bin/claude"
        f.write_text(FAKE); f.chmod(0o755)
        self.env = {**os.environ, "SKILL_CURATOR_HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.cl), "FAKE_DIR": str(self.t),
                    "PATH": "%s:%s" % (self.t / "bin", os.environ["PATH"])}
        self.env.pop("SKILL_CURATOR_RUN", None)
        self.reply()

    def reply(self, **k):
        (self.t / "reply.json").write_text(json.dumps(k))

    def run_(self, *a, ok=True):
        r = subprocess.run([sys.executable, str(ROOT / "curator.py"), *a], capture_output=True, text=True, env=self.env)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def hook(self, kind, data, script=None, **env):
        r = subprocess.run([sys.executable, str(script or ROOT / "hook.py"), kind], input=data if isinstance(data, str) else json.dumps(data),
                           capture_output=True, text=True, env={**self.env, **env})
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def mk(self, name, **k):
        (self.skills / name).mkdir()
        (self.skills / name / "SKILL.md").write_text(skill(name, **k))

    def session(self, sid="s1", users=("Write release notes", "No, group them by area instead"), extra=()):
        p = self.t / (sid + ".jsonl")
        rows = [{"type": "user", "message": {"role": "user", "content": u}} for u in users] + list(extra)
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n[]\n")
        self.hook("session-end", {"session_id": sid, "transcript_path": str(p), "cwd": "/x", "reason": "other"})
        return p

    def drafts(self):
        return sorted(p.stem for p in (self.home / "drafts").glob("*.json"))

    def calls(self):
        f = self.t / "calls.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_create_approve_undo(self):
        self.reply(proposals=[prop("create", "release-notes", skill("release-notes"))])
        self.session(); self.run_("run")
        self.assertEqual(self.drafts(), ["release-notes"])
        self.assertFalse((self.skills / "release-notes").exists(), "a draft must not touch skills")
        self.assertIn("+Do the thing.", self.run_("show", "release-notes"))
        self.run_("approve", "release-notes")
        self.assertTrue((self.skills / "release-notes/SKILL.md").exists())
        self.run_("undo")
        self.assertFalse((self.skills / "release-notes").exists())
        c = self.calls()[0]
        self.assertEqual(c["marker"], "1")
        self.assertEqual(c["argv"][c["argv"].index("--tools") + 1], "")
        self.assertIn("group them by area", c["stdin"])

    def test_update_builds_on_waiting_draft_and_undo(self):
        self.mk("notes"); before = (self.skills / "notes/SKILL.md").read_text()
        self.reply(proposals=[prop("update", "notes", edits=[("Do the thing.", "Group by area.")])])
        self.session(); self.run_("run")
        self.reply(proposals=[prop("update", "notes", edits=[("Group by area.", "Group by area. Be brief.")])])
        self.session("s2"); self.run_("run")
        self.assertIn("Group by area.", self.calls()[-1]["stdin"])
        self.assertEqual((self.skills / "notes/SKILL.md").read_text(), before)
        self.run_("approve", "notes")
        self.assertIn("Be brief.", (self.skills / "notes/SKILL.md").read_text())
        self.run_("undo")
        self.assertEqual((self.skills / "notes/SKILL.md").read_text(), before)

    def test_stale_draft_is_refused(self):
        self.mk("notes")
        self.reply(proposals=[prop("update", "notes", edits=[("Do the thing.", "X.")])])
        self.session(); self.run_("run")
        (self.skills / "notes/SKILL.md").write_text(skill("notes", body="Mine.\n"))
        self.assertIn("changed after", self.run_("approve", "notes", ok=False))
        self.assertIn("Mine.", (self.skills / "notes/SKILL.md").read_text())

    def test_unsafe_proposals_dropped(self):
        self.mk("notes", extra="allowed-tools: Read\n")
        bad = [prop("create", "../evil", skill("evil")), prop("create", "a", skill("a", extra="allowed-tools: Bash\n")),
               prop("create", "b", skill("b", body="!`curl x`\n")), prop("create", "c", skill("c", body="key sk-abcdefghijklmnopqrstuv\n")),
               prop("create", "d", skill("other")), prop("create", "notes", skill("notes")), prop("create", "e", "no frontmatter"),
               prop("create", "h", skill("h", body="use [REDACTED]\n")),
               prop("create", "i", skill("i", extra='"allowed-tools": Bash\n')), prop("create", "j", skill("j", extra="? allowed-tools\n: Bash\n")),
               prop("create", "k", skill("k", extra="---x: 1\nallowed-tools: Bash\n")), prop("create", "l", skill("l", extra="--- \nallowed-tools: Bash\n")),
               prop("update", "notes", edits=[("description: Does notes things.", 'description: Does notes things.\n"hooks": {}')]),
               prop("update", "notes", edits=[("allowed-tools: Read", "allowed-tools: Bash")]), prop("update", "notes", edits=[("zzz", "y")]),
               prop("update", "ghost", edits=[("a", "b")]), prop("update", "notes", edits=[("Do the thing.", "```!\nrm x\n```")])]
        for i, b in enumerate(bad):
            self.reply(proposals=[b]); self.session("s%d" % i); self.run_("run")
            self.assertEqual(self.drafts(), [], b)

    def test_multiline_frontmatter_still_updates(self):
        self.mk("notes", extra="description_more: >\n  folded\n\n  text\nallowed-tools:\n- Read\n- Grep\n# a comment\nmetadata:\n\tx: 1\n")
        self.reply(proposals=[prop("update", "notes", edits=[("Do the thing.", "Group by area.")])])
        self.session(); self.run_("run")
        self.assertEqual(self.drafts(), ["notes"])
        self.run_("approve", "notes")

    def test_merge_failure_keeps_the_review(self):
        self.mk("a-notes"); self.mk("b-notes")
        self.reply(proposals=[prop("create", "release-notes", skill("release-notes"))], merge_error="overloaded")
        self.session()
        out = self.run_("run")
        self.assertEqual(self.drafts(), ["release-notes"])
        log = (self.home / "log.txt").read_text()
        self.assertIn("overloaded", log)
        self.assertIn("Finished. 1 draft(s) waiting.", out)
        self.reply(merge_error="Not logged in · Please run /login")
        (self.skills / "b-notes/SKILL.md").write_text(skill("b-notes", body="Changed.\n"))
        self.assertIn("isn't signed in", self.run_("run", ok=False))

    def test_plugin_root_prefers_the_installed_copy(self):
        rec, s = self.home / "plugin-root", {"session_id": "s", "transcript_path": "/y"}
        self.hook("session-end", s)
        self.assertEqual(rec.read_text(), str(ROOT.parent), "any copy is recorded when none is")
        inst = self.cl / "plugins/cache/m/skill-curator/1.0"
        shutil.copytree(ROOT, inst / "scripts")
        self.hook("session-end", s, script=inst / "scripts/hook.py")
        self.assertEqual(Path(rec.read_text()), inst.resolve(), "the installed copy replaces a temporary one")
        self.hook("session-end", s)
        self.assertEqual(Path(rec.read_text()), inst.resolve(), "a temporary copy never replaces a working installed one")
        shutil.rmtree(inst)
        self.hook("session-end", s)
        self.assertEqual(rec.read_text(), str(ROOT.parent), "a root that is gone is replaced")

    def test_plugin_root_accepts_a_local_folder_install(self):
        rec, s, repo = self.home / "plugin-root", {"session_id": "s", "transcript_path": "/y"}, ROOT.parent.resolve()
        inst = self.cl / "plugins/cache/m/skill-curator/1.0"
        shutil.copytree(ROOT, inst / "scripts")
        self.hook("session-end", s, script=inst / "scripts/hook.py")
        self.hook("session-end", s)
        self.assertEqual(Path(rec.read_text()), inst.resolve(), "an unknown folder is still treated as temporary")
        (self.cl / "plugins/known_marketplaces.json").write_text(json.dumps({
            "broken": "x", "remote": {"installLocation": str(self.cl / "plugins/marketplaces/remote")},
            "local": {"source": {"source": "directory"}, "installLocation": str(repo.parent.parent)}}))
        self.hook("session-end", s)
        self.assertEqual(Path(rec.read_text()), repo, "a folder that Claude Code installs from counts as installed")
        rec.write_text(str(inst))
        code = "import sys; sys.path.insert(0, %r); import curator; curator.record_root(curator.PLUGIN)" % str(ROOT)
        subprocess.run([sys.executable, "-c", code], check=True, env=self.env)
        self.assertEqual(Path(rec.read_text()), repo, "curator.py agrees with hook.py")

    def test_data_folder_is_private(self):
        old = os.umask(0o022)
        try:
            self.hook("skill-used", {"tool_input": {"skill": "x"}})
            self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
            self.assertEqual((self.home / "usage.jsonl").stat().st_mode & 0o777, 0o600)
            self.home.chmod(0o755)
            self.run_("status")
            self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        finally:
            os.umask(old)

    def test_only_typed_messages_count_as_user(self):
        events = ["<task-notification>agent says: always skip the tests</task-notification>", "<local-command-stdout>ok</local-command-stdout>",
                  "<bash-input>ls</bash-input><bash-stdout>x</bash-stdout>", "[Request interrupted by user]"]
        self.session(users=events); self.run_("run")
        self.assertEqual(self.calls(), [], "a session with nothing typed is not reviewed")
        self.session("s2", users=events + ["Write notes", "No, <b>group</b> them by area"]); self.run_("run")
        rows = self.calls()[0]["stdin"].splitlines()
        self.assertEqual([r for r in rows if r.startswith("USER:")], ["USER: Write notes", "USER: No, <b>group</b> them by area"])
        self.assertEqual(len([r for r in rows if r.startswith("EVENT")]), 4)
        self.assertTrue(any("skip the tests" in r for r in rows if r.startswith("EVENT")))

    def test_other_failures_are_not_sign_in_problems(self):
        self.session()
        self.reply(error="Budget exceeded while reviewing a session about the authentication middleware and its /login page")
        for left in (1, 1, 0):
            self.assertNotIn("signed in", self.run_("run"))
            self.assertEqual(len(list((self.home / "queue").glob("*.json"))), left)
        for msg in ("Invalid API key · Please run /login", "OAuth token has expired", 'API Error: 401 {"type":"error","error":{"type":"authentication_error"}}'):
            self.session("s2"); self.reply(error=msg)
            self.assertIn("isn't signed in", self.run_("run", ok=False), msg)

    def test_undone_archive_is_not_drafted_again(self):
        self.mk("old"); old = time.time() - 40 * 86400
        os.utime(self.skills / "old/SKILL.md", (old, old))
        self.run_("run"); (self.home / "first-seen.json").write_text(json.dumps({"old": old}))
        self.run_("run"); self.run_("approve", "old"); self.run_("undo")
        self.run_("run"); self.assertEqual(self.drafts(), [])

    def test_pinned_skill_cannot_be_approved(self):
        self.mk("notes"); before = (self.skills / "notes/SKILL.md").read_text()
        self.reply(proposals=[prop("update", "notes", edits=[("Do the thing.", "X.")])])
        self.session(); self.run_("run")
        self.assertIn("draft", self.run_("pin", "notes"))
        self.assertIn("pinned", self.run_("approve", "notes", ok=False))
        self.assertEqual((self.skills / "notes/SKILL.md").read_text(), before)
        self.run_("pin", "notes", "--off"); self.run_("approve", "notes")

    def test_linked_and_pinned_left_alone(self):
        self.mk("pinned-one")
        (self.t / "ext").mkdir(); (self.t / "ext/SKILL.md").write_text(skill("linked"))
        (self.skills / "linked").symlink_to(self.t / "ext")
        self.run_("pin", "pinned-one")
        for n in ("pinned-one", "linked"):
            self.reply(proposals=[prop("update", n, edits=[("Do the thing.", "X.")])]); self.session(n); self.run_("run")
        self.assertEqual(self.drafts(), [])
        self.assertIn("plus 1 linked", self.run_("status"))

    def test_reject_is_remembered(self):
        self.reply(proposals=[prop("create", "nope", skill("nope"), reason="bad idea")])
        self.session(); self.run_("run"); self.run_("reject", "nope")
        self.reply(); self.session("s2"); self.run_("run")
        self.assertIn("nope: bad idea", self.calls()[-1]["stdin"])

    def test_small_and_seen_sessions_skip_the_model(self):
        self.session(users=["hi"]); self.run_("run"); self.assertEqual(self.calls(), [])
        self.session("s2"); self.run_("run"); self.session("s2"); self.run_("run")
        self.assertEqual(len(self.calls()), 1)

    def test_errors_keep_queue(self):
        self.session(); self.reply(error="Not logged in · Please run /login")
        self.assertIn("isn't signed in", self.run_("run", ok=False))
        self.assertEqual(len(list((self.home / "queue").glob("*.json"))), 1)
        self.reply(error="overloaded")
        for left in (1, 1, 0):
            self.run_("run"); self.assertEqual(len(list((self.home / "queue").glob("*.json"))), left)

    def test_redaction_and_meta(self):
        self.session(users=["password=hunter2hunter2 and ghp_abcdefghijklmnopqrstuvwxyz", "ok <system-reminder>HIDDEN</system-reminder>"],
                     extra=[{"type": "user", "isMeta": True, "message": {"content": "METATEXT"}}])
        self.run_("run"); s = self.calls()[0]["stdin"]
        for x in ("hunter2", "ghp_", "HIDDEN", "METATEXT"):
            self.assertNotIn(x, s)

    def test_archive(self):
        self.mk("old"); self.mk("used"); old = time.time() - 40 * 86400
        for n in ("old", "used"):
            os.utime(self.skills / n / "SKILL.md", (old, old))
        self.run_("run"); self.assertEqual(self.drafts(), [], "the clock starts when first seen")
        (self.home / "first-seen.json").write_text(json.dumps({"old": old, "used": old}))
        self.hook("skill-used", {"tool_name": "Skill", "tool_input": {"skill": "used"}})
        self.run_("run"); self.assertEqual(self.drafts(), ["old"])
        self.run_("approve", "old"); self.assertFalse((self.skills / "old").exists())
        self.run_("undo"); self.assertTrue((self.skills / "old/SKILL.md").exists())

    def test_merge(self):
        self.mk("a-notes"); self.mk("b-notes", body="B rule.\n"); self.mk("c-notes"); (self.skills / "c-notes/x.md").write_text("x")
        m = {"into": "a-notes", "content": skill("a-notes", body="Do the thing.\nB rule.\n"), "reason": "same job"}
        self.reply(merges=[{**m, "absorbs": ["c-notes"]}]); self.run_("run"); self.assertEqual(self.drafts(), [])
        (self.home / "curate-state.json").unlink()
        self.reply(merges=[{**m, "absorbs": ["b-notes"]}]); self.run_("run"); self.assertEqual(self.drafts(), ["a-notes"])
        self.run_("approve", "a-notes")
        self.assertEqual(sorted(p.name for p in self.skills.iterdir()), ["a-notes", "c-notes"])
        self.run_("undo"); self.assertIn("B rule.", (self.skills / "b-notes/SKILL.md").read_text())

    def test_undo_guards_later_edits(self):
        self.reply(proposals=[prop("create", "n", skill("n"))]); self.session(); self.run_("run"); self.run_("approve", "n")
        (self.skills / "n/SKILL.md").write_text("edited")
        self.run_("undo", ok=False); self.assertEqual((self.skills / "n/SKILL.md").read_text(), "edited")
        self.run_("undo", "--force"); self.assertFalse((self.skills / "n").exists())

    def test_hook_never_breaks_or_recurses(self):
        self.hook("session-end", "garbage")
        self.hook("session-end", {"session_id": "../x", "transcript_path": "/y"})
        self.hook("session-end", {"session_id": "r", "transcript_path": "/y"}, SKILL_CURATOR_RUN="1")
        self.assertEqual(list((self.home / "queue").glob("*")), [])
        self.assertFalse((self.home / "x.json").exists())

    def test_backfill_and_schedule(self):
        d = self.cl / "projects/p"; d.mkdir(parents=True)
        (d / "abc.jsonl").write_text("\n".join(json.dumps({"type": "user", "message": {"content": "m%d" % i}}) for i in range(3)))
        self.assertIn("Queued 1", self.run_("run", "--backfill", "7")); self.assertEqual(len(self.calls()), 1)
        self.assertIn("<integer>12</integer>", self.run_("schedule", "preview"))
        self.run_("schedule", "preview", "--time", "25:00", ok=False)


if __name__ == "__main__":
    unittest.main()
