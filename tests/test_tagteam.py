"""Tests: `python -m unittest discover -s tests`. A scripted fake claude (fake_claude.py) stands in for Claude Code;
everything happens in a temporary folder, never in your real ~/.claude."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import tagteam as cr  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_claude.py"
SID = "11111111-2222-3333-4444-555555555555"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tagteam-test-"))
        self.base = self.tmp / "base"
        (self.base / "skills" / "demo").mkdir(parents=True)
        (self.base / "skills" / "demo" / "SKILL.md").write_text("skill", encoding="utf-8")
        (self.base / "settings.json").write_text('{"model": "opus"}', encoding="utf-8")
        (self.base / "CLAUDE.md").write_text("memory", encoding="utf-8")
        (self.base / ".credentials.json").write_text('{"claudeAiOauth": {"accessToken": "BASE"}}', encoding="utf-8")
        (self.base / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True, "mcpServers": {"docs": {"command": "docs"}},
            "projects": {"/old": {"hasTrustDialogAccepted": True}},
            "oauthAccount": {"accountUuid": "base-user"}, "cachedGrowthBookFeatures": {"x": 1}}), encoding="utf-8")
        self.log = self.tmp / "calls.jsonl"
        self.saved = dict(os.environ)
        for k in list(os.environ):
            if k.startswith(("TAGTEAM_", "FAKE_")) or k == "CLAUDE_CONFIG_DIR":
                del os.environ[k]
        os.environ.update(TAGTEAM_HOME=str(self.tmp / "vault"), CLAUDE_CONFIG_DIR=str(self.base),
                          TAGTEAM_CLAUDE=json.dumps([sys.executable, str(FAKE)]), TAGTEAM_POLL="0.05",
                          FAKE_LOG=str(self.log))
        cr.setup()
        cr.claude_spec.cache_clear()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        cr.setup()
        for _ in range(20):  # Windows may hold a file of a just-killed process for a moment
            try:
                shutil.rmtree(self.tmp)
                break
            except OSError:
                time.sleep(0.2)

    def add(self, *names, uid=None):
        for n in names:
            if uid:
                os.environ["FAKE_UUID"] = uid
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cr.main(["add", n]), 0)
            os.environ.pop("FAKE_UUID", None)

    def calls(self):
        return [json.loads(l) for l in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def session_calls(self):
        return [c for c in self.calls() if c["args"][:1] not in (["auth"], ["--help"])]

    def run_cli(self, *args, plan=None, timeout=60, **env):
        e = dict(os.environ, FAKE_PLAN=json.dumps(plan or {}), **env)
        return subprocess.run([sys.executable, str(ROOT / "tagteam.py"), *args], env=e, capture_output=True,
                              timeout=timeout, cwd=str(self.tmp))


class TestAccounts(Base):
    def test_add_shares_content_but_not_the_login(self):
        self.add("a")
        d = cr.account_dir("a")
        self.assertTrue(cr.same_file(d / "settings.json", self.base / "settings.json"))
        self.assertEqual((d / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8"), "skill")
        self.assertTrue((self.base / "projects").is_dir() and cr.same_file(d / "projects", self.base / "projects"))
        self.assertNotIn("BASE", (d / ".credentials.json").read_text(encoding="utf-8"))
        cfg = json.loads((d / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["mcpServers"], {"docs": {"command": "docs"}})
        self.assertTrue(cfg["hasCompletedOnboarding"])
        self.assertNotIn("cachedGrowthBookFeatures", cfg)
        self.assertEqual(cr.identity("a")["accountUuid"], "uuid-a")

    def test_login_options_reach_claude(self):
        with redirect_stdout(io.StringIO()):
            cr.main(["add", "a", "--email", "me@example.com"])
        self.assertEqual(self.calls()[-1]["args"], ["auth", "login", "--email", "me@example.com"])

    def test_remove_never_touches_shared_content(self):
        self.add("a")
        with redirect_stdout(io.StringIO()):
            cr.main(["remove", "a"])
        self.assertFalse(cr.account_dir("a").exists())
        self.assertEqual((self.base / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8"), "skill")
        self.assertEqual((self.base / "settings.json").read_text(encoding="utf-8"), '{"model": "opus"}')
        self.assertIn("BASE", (self.base / ".credentials.json").read_text(encoding="utf-8"))

    def test_same_login_twice_shares_one_limit(self):
        self.add("a")
        self.add("b", uid="uuid-a")
        cr.block("a", time.time() + 100, "five_hour")
        self.assertGreater(cr.pick()[1], 0)  # b is the same account: nothing free

    def test_replaced_file_is_synced_back(self):
        self.add("a")
        f = cr.account_dir("a") / "settings.json"
        os.unlink(f)  # what an atomic save inside the account dir does to a link
        f.write_text('{"model": "sonnet"}', encoding="utf-8")
        later = time.time() + 5
        os.utime(f, (later, later))
        with cr.locked():
            cr.sync_links(cr.account_dir("a"))
        self.assertEqual((self.base / "settings.json").read_text(encoding="utf-8"), '{"model": "sonnet"}')
        self.assertTrue(cr.same_file(f, self.base / "settings.json"))
        self.assertTrue(list(cr.BACKUPS.glob("settings.json.*")))


class TestConfigMerge(Base):
    def test_merge3(self):
        M = cr.MISSING
        self.assertEqual(cr.merge3(1, 2, 1), 2)
        self.assertEqual(cr.merge3(1, 1, 3), 3)
        self.assertEqual(cr.merge3(1, 2, 3), 3)  # both changed: the base keeps its value
        self.assertIs(cr.merge3(1, M, 1), M)  # deleted in the session
        self.assertEqual(cr.merge3({"a": 1, "b": 1}, {"a": 2, "b": 1}, {"a": 1, "b": 5}), {"a": 2, "b": 5})

    def test_session_changes_reach_the_base_and_account_keys_do_not(self):
        self.add("a")
        with cr.locked():
            cr.build_config("a")
        cfg_p = cr.account_dir("a") / ".claude.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["mcpServers"]["new"] = {"command": "new"}
        cfg["projects"]["/work"] = {"hasTrustDialogAccepted": True}
        cfg["cachedGrowthBookFeatures"] = {"account": "a"}
        cfg["s1mAccessCache"] = {"org": "a"}  # an account key your config does not have
        cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
        base = json.loads((self.base / ".claude.json").read_text(encoding="utf-8"))
        base["theme"] = "dark"  # edited meanwhile by a plain claude
        (self.base / ".claude.json").write_text(json.dumps(base), encoding="utf-8")
        with cr.locked():
            cr.merge_back("a")
        out = json.loads((self.base / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(set(out["mcpServers"]), {"docs", "new"})
        self.assertTrue(out["projects"]["/work"]["hasTrustDialogAccepted"])
        self.assertEqual(out["theme"], "dark")
        self.assertEqual(out["oauthAccount"], {"accountUuid": "base-user"})
        self.assertEqual(out["cachedGrowthBookFeatures"], {"x": 1})
        self.assertNotIn("s1mAccessCache", out)
        self.assertFalse((cr.account_dir("a") / "base-snapshot.json").exists())

    def test_unreadable_base_config_is_never_overwritten(self):
        self.add("a")
        with cr.locked():
            cr.build_config("a")
        (self.base / ".claude.json").write_text("{half written", encoding="utf-8")
        with cr.locked():
            cr.merge_back("a")
        self.assertEqual((self.base / ".claude.json").read_text(encoding="utf-8"), "{half written")


class TestParsing(Base):
    def test_help_spec(self):
        opts, cmds = cr.help_spec(subprocess.run(cr.claude_cmd() + ["--help"], capture_output=True, text=True).stdout)
        self.assertEqual((opts["--add-dir"], opts["-r"], opts["--newflag"], opts["-p"]), ("many", "opt", "one", "flag"))
        self.assertTrue({"auth", "mcp", "plugin", "plugins"} <= cmds)

    def test_parse_args(self):
        opts = cr.claude_spec()[0]
        keep, first, sid, resuming, settings, seen = cr.parse_args(
            ["--newflag", "v", "--add-dir", "x", "y", "-r", SID, "--settings", "{}", "fix it", "--fork-session",
             "--model=opus"], opts)
        self.assertEqual(keep, ["--newflag", "v", "--add-dir", "x", "y", "--model=opus"])
        self.assertEqual((sid, resuming, settings), (SID, True, "{}"))
        self.assertNotIn("--settings", first)
        self.assertIn("fix it", first)
        self.assertEqual(cr.parse_args(["-c", "-p", "q"], opts)[2:4], (None, True))
        keep, first = cr.parse_args(["--model", "x", "--", "-p looks like a flag"], opts)[:2]
        self.assertEqual((keep, first[-2:]), (["--model", "x"], ["--", "-p looks like a flag"]))

    def test_with_opt(self):
        self.assertEqual(cr.with_opt(["--effort", "low", "--x"], "--effort", "high"), ["--x", "--effort", "high"])
        self.assertEqual(cr.with_opt(["--effort=low"], "--effort", "max"), ["--effort", "max"])

    def test_classify(self):
        def line(**kw):
            return json.dumps(dict({"type": "assistant", "isApiErrorMessage": True, "message": {"content": [
                {"type": "text", "text": "You've hit your session limit · resets 2:20am (Europe/Berlin)"}]}}, **kw)).encode()
        ev = cr.classify(line(error="rate_limit", quotaLimits={"status": "rejected", "resetsAt": 123, "rateLimitType": "seven_day"}))
        self.assertEqual((ev.kind, ev.what, ev.reset), ("limit", "seven_day", 123))
        self.assertIsNone(cr.classify(line(error="rate_limit", quotaLimits={"status": "allowed_warning"})))
        self.assertIsNone(cr.classify(line(error="rate_limit", isSidechain=True, quotaLimits={"status": "rejected"})))
        self.assertEqual(cr.classify(line(error="authentication_failed")).kind, "account")
        self.assertIsNotNone(cr.classify(line(error="rate_limit", timestamp="2026-09-13T19:41:13Z")).reset)
        self.assertIsNone(cr.classify(line(error="overloaded")))
        self.assertIsNone(cr.classify(b'{"type": "user", "message": {"content": "isApiErrorMessage"}}'))

    def test_parse_reset(self):
        ts = cr.parse_reset("resets 2:20am (Europe/Berlin)", "2026-09-13T19:41:13Z")
        self.assertEqual(time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)), "2026-09-14 00:20")
        ts = cr.parse_reset("resets Dec 8, 9am (UTC)", "2026-12-06T10:00:00Z")
        self.assertEqual(time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)), "2026-12-08 09:00")
        self.assertIsNone(cr.parse_reset("no time here"))


class TestPick(Base):
    def test_round_robin_and_wait(self):
        self.add("a", "b", "c")
        self.assertEqual(cr.pick(prefer="b"), ("b", 0))
        cr.block("b", time.time() + 100, "five_hour")
        self.assertEqual(cr.pick(after="b"), ("c", 0))
        cr.block("a", time.time() + 50, "five_hour")
        cr.block("c", time.time() + 1, "five_hour")
        t = time.time()
        self.assertEqual(cr.wait_for(after="b"), "c")
        self.assertGreater(time.time() - t, 0.5)


class TestSessions(Base):
    def test_limit_switches_and_resumes_the_same_conversation(self):
        self.add("a", "b")
        r = self.run_cli("--newflag", "v", "do the work", plan={"a": "limit", "b": "ok"})
        self.assertEqual(r.returncode, 0, r.stderr)
        first, second = self.session_calls()
        self.assertEqual((first["account"], second["account"]), ("a", "b"))
        sid = first["args"][first["args"].index("--session-id") + 1]
        args = second["args"]
        self.assertEqual(args[args.index("--resume") + 1:args.index("--resume") + 3], [sid, cr.RESUME_PROMPT])
        self.assertNotIn("do the work", args)
        self.assertEqual(args[args.index("--newflag") + 1], "v")
        self.assertEqual(args[args.index("--effort") + 1], "high")
        self.assertEqual(args[args.index("--permission-mode") + 1], "plan")
        self.assertGreater(cr.until(cr.load_state(), "a"), time.time() + 3000)
        self.assertIn(b"hit its 5-hour limit", r.stderr)

    def test_print_mode_keeps_only_the_final_answer(self):
        self.add("a", "b")
        r = self.run_cli("-p", "question", plan={"a": "limit", "b": "ok"})
        self.assertEqual((r.returncode, r.stdout.decode().strip()), (0, "answer from b"), r.stderr)

    def test_old_error_lines_without_quota_data(self):
        self.add("a", "b")
        r = self.run_cli("-p", "q", plan={"a": "limit_text", "b": "ok"})
        self.assertEqual(r.stdout.decode().strip(), "answer from b", r.stderr)

    def test_clear_is_followed(self):
        self.add("a", "b")
        r = self.run_cli(plan={"a": "clear_limit", "b": "ok"})
        self.assertEqual(r.returncode, 0, r.stderr)
        first, second = self.session_calls()
        old = first["args"][first["args"].index("--session-id") + 1]
        resumed = second["args"][second["args"].index("--resume") + 1]
        self.assertNotEqual(resumed, old)
        self.assertEqual(len(resumed), 36)

    def test_subagent_limit_is_ignored(self):
        self.add("a", "b")
        r = self.run_cli("-p", "q", plan={"a": "sidechain"})
        self.assertEqual((r.returncode, len(self.session_calls())), (0, 1), r.stderr)

    def test_expired_login_switches_when_another_account_is_free(self):
        self.add("a", "b")
        r = self.run_cli(plan={"a": "auth", "b": "ok"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c["account"] for c in self.session_calls()], ["a", "b"])
        self.assertEqual(cr.load_state()["accounts"]["a"]["why"], "authentication_failed")

    def test_expired_login_alone_leaves_the_session_open(self):
        self.add("a")
        r = self.run_cli(plan={"a": "auth"}, FAKE_AUTH_WAIT="1")
        self.assertEqual(r.returncode, 3, r.stderr)  # claude ended by itself, it was not killed
        self.assertIn(b"run /login in this session", r.stderr)

    def test_subcommands_run_as_plain_claude(self):
        self.add("a")
        r = self.run_cli("mcp", "list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[-1], {"account": "base", "args": ["mcp", "list"]})

    def test_without_accounts_it_is_plain_claude(self):
        r = self.run_cli("-p", "q")
        self.assertEqual((r.returncode, r.stdout.decode().strip()), (0, "answer from base"), r.stderr)


if __name__ == "__main__":
    unittest.main()
