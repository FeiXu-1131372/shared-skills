"""Tests for agent-relay 2 that need no agent CLI: mailbox, migration, hooks (output formats, fast path, config
merging), CLI basics. Run: python -I -m unittest discover -s agent-relay/tests -v"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

RELAY = Path(__file__).resolve().parent.parent / "scripts" / "relay.py"
CLEAN = {k: v for k, v in os.environ.items()
         if not k.startswith(("CLAUDE", "CODEX_", "FACTORY_", "ANTIGRAVITY_", "OPENCODE_SESSION", "AGENT_RELAY"))}


class RelayCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.user = Path(self.tmp.name) / "user"  # stands in for the user's home in config tests
        self.user.mkdir()
        self.env = dict(CLEAN, AGENT_RELAY_HOME=str(self.home))

    def tearDown(self):
        self.tmp.cleanup()

    def relay(self, *args, stdin=None, env=None, check=True):
        r = subprocess.run([sys.executable, "-I", str(RELAY), *args], input=stdin, capture_output=True, text=True,
                           encoding="utf-8", env=env or self.env, timeout=60)
        if check and r.returncode not in (0, 2):
            self.fail(f"relay {args} exited {r.returncode}: {r.stdout}\n{r.stderr}")
        return r

    def register(self, alias, kind, sid):
        self.relay("register", alias, "--kind", kind, "--session", sid, "--cwd", self.tmp.name)


class Mailbox(RelayCase):
    def test_inspection_does_not_create_a_mailbox(self):
        self.assertIn("no agents registered", self.relay("names").stdout)
        self.assertIn("no messages", self.relay("status").stdout)
        self.assertFalse(self.home.exists())

    def test_inspection_does_not_run_migrations_for_existing_mailbox(self):
        self.register("bob", "droid", "s-bob")
        with closing(sqlite3.connect(self.home / "relay.db")) as conn:
            conn.execute("DELETE FROM meta WHERE key='sessions_synced'")
            conn.commit()
        self.assertIn("bob: droid", self.relay("names").stdout)
        self.assertIn("no messages", self.relay("status").stdout)
        with closing(sqlite3.connect(self.home / "relay.db")) as conn:
            self.assertIsNone(conn.execute("SELECT value FROM meta WHERE key='sessions_synced'").fetchone())

    def test_unusable_mailbox_reports_path_without_traceback(self):
        self.home.write_text("not a directory", encoding="utf-8")
        for args in (("doctor",), ("names",), ("status",), ("send", "bob", "test"), ("tell", "bob", "test"),
                     ("register", "bob", "--kind", "droid", "--session", "s-bob", "--cwd", self.tmp.name)):
            with self.subTest(args=args):
                result = self.relay(*args, check=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn(str(self.home / "relay.db"), result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                if args[0] in ("doctor", "register", "send", "tell"):
                    self.assertIn("--add-dir", result.stderr)
                if args[0] == "doctor":
                    self.assertNotIn("[hooks", result.stdout, "doctor reports mailbox failure before probing harnesses")

    def test_tell_inbox_status(self):
        self.register("bob", "droid", "s-bob")
        r = self.relay("tell", "bob", "--from", "alice", "hello bob")
        self.assertIn("Message #1 to bob", r.stdout)
        self.assertIn("no open window and no hooks", r.stdout)
        self.assertTrue((self.home / "flags" / "droid-s-bob").exists(), "flag file marks waiting mail")
        r = self.relay("inbox", "bob")
        self.assertIn('#1 from "alice"', r.stdout)
        self.assertIn("hello bob", r.stdout)
        self.assertIn("tell alice --from bob --re 1", r.stdout)
        self.assertFalse((self.home / "flags" / "droid-s-bob").exists(), "flag cleared once mail is taken")
        self.assertEqual(self.relay("inbox", "bob").returncode, 2)
        self.assertIn("delivered via inbox", self.relay("status", "#1").stdout)

    def test_unregistered_recipient_keeps_mail(self):
        r = self.relay("tell", "nobody", "--from", "alice", "are you there")
        self.assertIn("not a registered agent", r.stdout)
        self.assertIn("are you there", self.relay("inbox", "nobody").stdout)

    def test_register_moves_mail_of_automatic_name(self):
        self.register("claude-abcdef12", "claude", "abcdef12-0000")
        self.relay("tell", "claude-abcdef12", "--from", "x", "for the auto name")
        self.register("main", "claude", "abcdef12-0000")
        self.assertIn("for the auto name", self.relay("inbox", "main").stdout)
        self.assertNotIn("claude-abcdef12", self.relay("names").stdout)

    def test_migrates_v1(self):
        self.home.mkdir(parents=True)
        (self.home / "sessions.json").write_text(json.dumps(
            {"neon": {"kind": "agy", "session": "c-1", "cwd": "F:/x", "added": "2026-11-01 10:00:00"}}), encoding="utf-8")
        box = self.home / "inbox" / "neon"
        box.mkdir(parents=True)
        (box / "20261128-101010-000-sol.md").write_text("From: sol\nTime: x\n\nold mail\n", encoding="utf-8")
        self.assertIn("neon: agy c-1", self.relay("names").stdout)
        self.assertIn("1 old from relay 1", self.relay("names").stdout)
        self.assertEqual(self.relay("hook", "agy", "PreInvocation", stdin=json.dumps({"conversationId": "c-1"})).stdout,
                         "", "relay 1 mail is never pushed by a hook")
        self.assertFalse((self.home / "flags" / "agy-c-1").exists())
        out = self.relay("inbox", "neon").stdout
        self.assertIn('from "sol"', out)
        self.assertIn("old mail", out)
        self.assertTrue((self.home / "sessions.json").exists(), "v1 registry left in place for relay 1.x")


    def test_register_refuses_a_name_another_session_holds(self):
        self.register("theseus-builder", "claude", "s-one")
        r = self.relay("register", "theseus-builder", "--kind", "claude", "--session", "s-two",
                       "--cwd", self.tmp.name, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("theseus-builder-2", r.stderr)
        self.relay("register", "theseus-builder", "--kind", "claude", "--session", "s-one", "--cwd", self.tmp.name)
        self.relay("register", "theseus-builder", "--kind", "claude", "--session", "s-two", "--cwd", self.tmp.name,
                   "--force")

    def test_names_of_one_session_share_mail_and_window(self):
        self.register("one", "claude", "s-shared")
        self.register("two", "claude", "s-shared")
        self.relay("tell", "one", "--from", "x", "to one", "--no-wake")
        self.relay("tell", "two", "--from", "x", "to two", "--no-wake")
        out = self.relay("hook", "claude", "UserPromptSubmit", stdin=json.dumps({"session_id": "s-shared"})).stdout
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("to one", text)
        self.assertIn("to two", text)
        self.assertFalse((self.home / "flags" / "claude-s-shared").exists())
        self.assertIn("same session as two", self.relay("names").stdout)


class Hooks(RelayCase):
    def hook(self, kind, event, payload):
        return self.relay("hook", kind, event, stdin=json.dumps(payload)).stdout

    def test_formats_per_harness(self):
        cases = [("claude", "UserPromptSubmit", {"session_id": "s1"}),
                 ("codex", "PostToolUse", {"session_id": "s2"}),
                 ("droid", "PostToolUse", {"session_id": "s3"}),
                 ("agy", "PreInvocation", {"conversationId": "s4"})]
        for i, (kind, event, payload) in enumerate(cases):
            self.register(f"a{i}", kind, payload.get("session_id") or payload["conversationId"])
            self.relay("tell", f"a{i}", "--from", "boss", f"note {i}", "--no-wake")
            out = json.loads(self.hook(kind, event, payload))
            if kind == "agy":
                text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            else:
                self.assertEqual(out["hookSpecificOutput"]["hookEventName"], event)
                text = out["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f"note {i}", text)
            self.assertEqual(self.hook(kind, event, payload), "", "mail is handed over once")

    def test_stop_keeps_turn_going(self):
        self.register("c", "codex", "s9")
        self.register("g", "agy", "s10")
        self.relay("tell", "c", "--from", "boss", "late news", "--no-wake")
        self.relay("tell", "g", "--from", "boss", "late news", "--no-wake")
        out = json.loads(self.hook("codex", "Stop", {"session_id": "s9", "stop_hook_active": False}))
        self.assertEqual(out["decision"], "block")
        self.assertIn("late news", out["reason"])
        out = json.loads(self.hook("agy", "Stop", {"conversationId": "s10", "fullyIdle": True}))
        self.assertEqual(out["decision"], "continue")
        self.assertEqual(self.hook("agy", "Stop", {"conversationId": "s10", "fullyIdle": True}), "")
        pres = json.loads((self.home / "presence" / "agy-s10").read_text(encoding="utf-8"))
        self.assertEqual(pres["state"], "idle")

    def test_no_mail_is_fast_and_creates_nothing(self):
        t = time.perf_counter()
        for _ in range(5):
            self.assertEqual(self.hook("droid", "PostToolUse", {"session_id": "nobody"}), "")
        per = (time.perf_counter() - t) / 5 * 1000
        self.assertFalse((self.home / "relay.db").exists(), "a hook must never create the mailbox")
        self.hook("agy", "SessionStart", {"conversationId": "x"})
        self.assertFalse((self.home / "relay.db").exists())
        print(f"\n  hook without mail: {per:.0f} ms per call (process start included)")
        self.assertLess(per, 400)

    def test_bad_input_is_silent(self):
        r = self.relay("hook", "codex", "PostToolUse", stdin="not json")
        self.assertEqual((r.returncode, r.stdout), (0, ""))


FAKE_CLAUDE = r'''
import json, sys
sid = "fake-session-1"
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
for line in sys.stdin:
    text = json.loads(line)["message"]["content"]
    word = text.split("WORD=")[1].split()[0] if "WORD=" in text else "none"
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "echo " + word,
                      "session_id": sid, "num_turns": 1}), flush=True)
'''


class Workers(RelayCase):
    """A warm worker around a stand-in `claude` that speaks the stream-json protocol (named pipe on Windows,
    Unix socket on macOS/Linux)."""

    def setUp(self):
        super().setUp()
        fake = Path(self.tmp.name) / "fake_claude.py"
        fake.write_text(FAKE_CLAUDE, encoding="utf-8")
        if os.name == "nt":
            launcher = Path(self.tmp.name) / "claude.bat"
            launcher.write_text(f'@"{sys.executable}" -I "{fake}" %*\n', encoding="utf-8")
        else:
            launcher = Path(self.tmp.name) / "claude"
            launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{fake}" "$@"\n', encoding="utf-8")
            launcher.chmod(0o755)
        self.env["AGENT_RELAY_CLAUDE_BIN"] = str(launcher)
        self.env["AGENT_RELAY_WORKER_IDLE_MIN"] = "1"

    def tearDown(self):
        self.relay("workers", "stop-all", check=False)
        super().tearDown()

    def test_new_send_and_mail(self):
        r = self.relay("new", "claude", "--cwd", self.tmp.name, "--alias", "w", "WORD=alpha")
        self.assertIn("echo alpha", r.stdout)
        self.assertIn("w: claude fake-ses", self.relay("names").stdout)
        t = time.perf_counter()
        self.assertIn("echo beta", self.relay("send", "w", "WORD=beta").stdout)
        print(f"\n  warm send through the worker: {(time.perf_counter() - t) * 1000:.0f} ms")
        self.assertIn("w: claude", self.relay("workers").stdout)
        self.relay("tell", "w", "--from", "asker", "WORD=gamma")
        for _ in range(100):
            out = self.relay("inbox", "asker", "--peek").stdout
            if "echo gamma" in out:
                break
            time.sleep(0.2)
        self.assertIn("echo gamma", out, "the worker answers mail and the reply comes back as mail")
        self.assertIn("replying to #", out)


class InstallConfigs(RelayCase):
    def test_merge_keeps_foreign_hooks_and_removes_cleanly(self):
        proj = Path(self.tmp.name) / "proj"
        (proj / ".claude").mkdir(parents=True)
        foreign = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "python", "args": ["x.py"]}]}]},
                   "model": "opus"}
        (proj / ".claude" / "settings.json").write_text(json.dumps(foreign), encoding="utf-8")
        self.relay("hooks", "install", "--project", str(proj))
        cfg = json.loads((proj / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["model"], "opus")
        starts = cfg["hooks"]["SessionStart"]
        self.assertEqual(len(starts), 2, "foreign hook kept, ours added")
        self.relay("hooks", "install", "--project", str(proj))  # again: no duplicates
        cfg = json.loads((proj / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(len(cfg["hooks"]["SessionStart"]), 2)
        agy = json.loads((proj / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(set(agy["agent-relay"]), {"SessionStart", "PreInvocation", "Stop"})
        codex = json.loads((proj / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        h = codex["hooks"]["PostToolUse"][0]["hooks"][0]
        self.assertTrue(h["commandWindows"].startswith("& '"))
        droid = json.loads((proj / ".factory" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(droid["PostToolUse"][0]["matcher"], "*")
        self.relay("hooks", "remove", "--project", str(proj))
        cfg = json.loads((proj / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg, foreign)
        self.assertEqual(json.loads((proj / ".agents" / "hooks.json").read_text(encoding="utf-8")), {})


if __name__ == "__main__":
    unittest.main()
