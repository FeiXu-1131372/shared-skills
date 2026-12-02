#!/usr/bin/env python3
"""Cross-platform unit tests for codex-acct (no network or live codex binary needed)."""
import base64
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import codex_acct as ca  # noqa: E402


def make_jwt(email, plan):
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    payload = {
        "email": email,
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan},
    }
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{hdr}.{body}.sig"


def make_auth(account_id, email, plan, refresh="rt-1", access="at-1", last_refresh="2026-12-01T00:00:00Z"):
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": make_jwt(email, plan),
            "access_token": access,
            "refresh_token": refresh,
            "account_id": account_id,
        },
        "last_refresh": last_refresh,
    }


class CodexAcctTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-codex-acct-"))
        self.codex_home = self.tmp / "codex_home"
        self.store = self.tmp / "store"
        self.codex_home.mkdir()
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(self.codex_home),
                "CODEX_ACCOUNTS_HOME": str(self.store),
            },
        )
        self.env_patch.start()
        self.proc_patch = mock.patch.object(ca, "codex_running", return_value=False)
        self.proc_patch.start()

    def tearDown(self):
        self.proc_patch.stop()
        self.env_patch.stop()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_live(self, auth_dict):
        (self.codex_home / "auth.json").write_text(json.dumps(auth_dict), encoding="utf-8")

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = ca.main(argv)
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_save_status_use_syncs_refreshed_token(self):
        a1 = make_auth("acct-plus-1", "me@example.com", "plus", refresh="rt-a1-v1")
        a2 = make_auth("acct-team-2", "me@example.com", "team", refresh="rt-a2-v1")

        self.write_live(a1)
        rc, out, _ = self.run_cli(["save", "plus"])
        self.assertEqual(rc, 0)
        self.assertIn("me@example.com [plus]", out)

        # Save second workspace via src directly (simulating isolated login)
        tmp_src = self.tmp / "a2.json"
        tmp_src.write_text(json.dumps(a2), encoding="utf-8")
        ca.save("team", src=tmp_src)

        # Simulate codex refreshing plus's refresh_token in live auth.json before swap
        a1_refreshed = make_auth("acct-plus-1", "me@example.com", "plus", refresh="rt-a1-v2")
        self.write_live(a1_refreshed)

        rc, out, _ = self.run_cli(["use", "team"])
        self.assertEqual(rc, 0)
        self.assertIn("active: team", out)

        # Live auth.json is now team, AND saved plus snapshot preserved rt-a1-v2
        live = json.loads((self.codex_home / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(live["tokens"]["account_id"], "acct-team-2")
        saved_plus = json.loads((self.store / "plus" / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_plus["tokens"]["refresh_token"], "rt-a1-v2")

        # Next rotates back to plus
        rc, out, _ = self.run_cli(["next"])
        self.assertEqual(rc, 0)
        self.assertIn("active: plus", out)

    def test_running_codex_blocks_use_unless_forced(self):
        self.write_live(make_auth("id-1", "a@example.com", "plus"))
        ca.save("a1")
        with mock.patch.object(ca, "codex_running", return_value=True):
            rc, _, err = self.run_cli(["use", "a1"])
            self.assertEqual(rc, 3)
            self.assertIn("running", err)
            rc, out, _ = self.run_cli(["use", "a1", "--force"])
            self.assertEqual(rc, 0)
            self.assertIn("active: a1", out)

    def test_login_uses_isolated_empty_codex_home(self):
        # Existing live login must NOT be visible to `codex login` (so codex cannot revoke it)
        existing = make_auth("id-existing", "keep@example.com", "plus", refresh="rt-keep")
        self.write_live(existing)
        ca.save("acct1")

        seen_env = {}
        seen_cmd = []

        def fake_run(cmd, env=None):
            seen_cmd.extend(cmd)
            seen_env.update(env or {})
            iso_home = Path(env["CODEX_HOME"])
            self.assertNotEqual(iso_home.resolve(), self.codex_home.resolve())
            self.assertFalse((iso_home / "auth.json").exists(), "isolated CODEX_HOME must start empty")
            # Write newly logged-in workspace auth.json into isolated CODEX_HOME
            (iso_home / "auth.json").write_text(
                json.dumps(make_auth("id-new", "keep@example.com", "team", refresh="rt-team")),
                encoding="utf-8",
            )
            return mock.Mock(returncode=0)

        with mock.patch.object(ca, "codex_cmd", return_value=["codex"]), \
             mock.patch.object(ca.subprocess, "run", side_effect=fake_run):
            rc, out, _ = self.run_cli(["login", "acct2", "--device-auth"])
            self.assertEqual(rc, 0)
            self.assertIn("saved login as 'acct2'", out)

        self.assertIn('cli_auth_credentials_store="file"', seen_cmd)
        self.assertIn("--device-auth", seen_cmd)
        # Live auth.json stayed untouched on acct1
        live = json.loads((self.codex_home / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(live["tokens"]["account_id"], "id-existing")
        # acct2 snapshot exists and temp dir was cleaned up
        saved2 = json.loads((self.store / "acct2" / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(saved2["tokens"]["account_id"], "id-new")
        leftovers = [p for p in self.store.iterdir() if p.name.startswith(".tmp-login-")]
        self.assertEqual(leftovers, [])

    def test_run_rotates_on_limit_and_detects_revoked(self):
        a1 = make_auth("id-1", "u@example.com", "plus")
        a2 = make_auth("id-2", "u@example.com", "team")
        self.write_live(a1)
        ca.save("a1")
        p2 = self.tmp / "a2.json"
        p2.write_text(json.dumps(a2), encoding="utf-8")
        ca.save("a2", src=p2)

        calls = []

        def fake_popen(cmd, **kwargs):
            active = ca.active_name()
            calls.append(active)
            if active == "a1":
                proc = mock.Mock(stdout=io.StringIO("You have hit your usage limit. Try again in 3 hours.\n"))
                proc.wait.return_value = 1
                return proc
            proc = mock.Mock(stdout=io.StringIO("ok\n"))
            proc.wait.return_value = 0
            return proc

        with mock.patch.object(ca, "codex_cmd", return_value=["codex"]), \
             mock.patch.object(ca.subprocess, "Popen", side_effect=fake_popen):
            rc, out, err = self.run_cli(["run", "exec", "hi"])
            self.assertEqual(rc, 0)
            self.assertEqual(calls, ["a1", "a2"])
            self.assertIn("ok", out)
            self.assertIn("switching to 'a2'", err)
            self.assertTrue(ca.cooling("a1"))

        # Revoked token exits 76 without misclassifying as usage limit
        def fake_revoked(cmd, **kwargs):
            proc = mock.Mock(stdout=io.StringIO("ERROR: refresh token was revoked. Please sign in again.\n"))
            proc.wait.return_value = 1
            return proc

        with mock.patch.object(ca, "codex_cmd", return_value=["codex"]), \
             mock.patch.object(ca.subprocess, "Popen", side_effect=fake_revoked):
            rc, _, err = self.run_cli(["run", "exec", "hi"])
            self.assertEqual(rc, 76)
            self.assertIn("revoked", err)

    def test_best_picks_account_with_more_headroom(self):
        self.write_live(make_auth("id-1", "u@example.com", "plus"))
        ca.save("a1")
        p2 = self.tmp / "a2.json"
        p2.write_text(json.dumps(make_auth("id-2", "u@example.com", "team")), encoding="utf-8")
        ca.save("a2", src=p2)

        quotas = {
            "a1": {"plan": "plus", "allowed": True, "limit_reached": False, "used_5h": 88, "reset_5h_s": 3600, "used_7d": 40, "reset_7d_s": 86400},
            "a2": {"plan": "team", "allowed": True, "limit_reached": False, "used_5h": 5, "reset_5h_s": 14400, "used_7d": 10, "reset_7d_s": 500000},
        }
        with mock.patch.object(ca, "fetch_usage", side_effect=lambda n: quotas[n]):
            rc, out, _ = self.run_cli(["best"])
            self.assertEqual(rc, 0)
            self.assertIn("active: a2", out)

    def test_remove_and_rename(self):
        self.write_live(make_auth("id-1", "u@example.com", "plus"))
        ca.save("old")
        rc, _, _ = self.run_cli(["rename", "old", "new"])
        self.assertEqual(rc, 0)
        self.assertEqual(ca.names(), ["new"])
        rc, _, _ = self.run_cli(["remove", "new"])
        self.assertEqual(rc, 0)
        self.assertEqual(ca.names(), [])
        # Live auth.json untouched
        self.assertTrue((self.codex_home / "auth.json").exists())

    def test_doctor_warns_missing_file_store_on_darwin(self):
        self.write_live(make_auth("id-1", "u@example.com", "plus"))
        with mock.patch.object(ca, "codex_cmd", return_value=["codex"]), \
             mock.patch.object(ca.sys, "platform", "darwin"):
            rc, out, _ = self.run_cli(["doctor"])
            self.assertEqual(rc, 1)
            self.assertIn("macOS defaults to Keychain", out)


if __name__ == "__main__":
    unittest.main()
