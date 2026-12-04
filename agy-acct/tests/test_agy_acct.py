#!/usr/bin/env python3
"""Cross-platform unit tests for agy-acct (no network, OS keyring, or live agy binary needed)."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import agy_acct as aa  # noqa: E402


def make_auth(email, refresh="rt-1", access="at-1", method="consumer", expires_in_s=3600):
    exp = (datetime.now(timezone.utc) + timedelta(seconds=expires_in_s)).isoformat()
    return {
        "token": {
            "access_token": access,
            "token_type": "Bearer",
            "refresh_token": refresh,
            "expiry": exp,
            "expires_in": expires_in_s,
        },
        "auth_method": method,
        "id_token_email": email,
    }


class AgyAcctTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-agy-acct-"))
        self.gemini_home = self.tmp / "gemini"
        self.store = self.tmp / "store"
        (self.gemini_home / "antigravity-cli").mkdir(parents=True)
        self.keyring = {}  # simulated OS keyring store: (service, account) -> raw string

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "AGY_GEMINI_HOME": str(self.gemini_home),
                "AGY_ACCOUNTS_HOME": str(self.store),
            },
        )
        self.env_patch.start()
        self.proc_patch = mock.patch.object(aa, "agy_running", return_value=False)
        self.proc_patch.start()

        def fake_read_raw():
            return self.keyring.get((aa.KEYRING_SERVICE, aa.KEYRING_ACCOUNT))

        def fake_write_raw(val):
            self.keyring[(aa.KEYRING_SERVICE, aa.KEYRING_ACCOUNT)] = val

        def fake_delete_raw():
            self.keyring.pop((aa.KEYRING_SERVICE, aa.KEYRING_ACCOUNT), None)

        self.kr_patches = [
            mock.patch.object(aa, "read_live_raw", side_effect=fake_read_raw),
            mock.patch.object(aa, "write_live_raw", side_effect=fake_write_raw),
            mock.patch.object(aa, "delete_live_raw", side_effect=fake_delete_raw),
            mock.patch.object(aa, "keyring_available", return_value=True),
        ]
        for p in self.kr_patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.kr_patches):
            p.stop()
        self.proc_patch.stop()
        self.env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_live(self, auth_dict):
        aa.write_live_auth(auth_dict)

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = aa.main(argv)
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_keyring_roundtrip_go_keyring_base64(self):
        a = make_auth("user1@gmail.com", refresh="rt-abc", access="at-xyz")
        with mock.patch.object(aa.sys, "platform", "darwin"):
            encoded = aa.encode_keyring_secret(a)
        self.assertTrue(encoded.startswith(aa.KEYRING_B64_PREFIX))
        decoded = aa.decode_keyring_secret(encoded)
        self.assertEqual(decoded["id_token_email"], "user1@gmail.com")
        self.assertEqual(decoded["token"]["access_token"], "at-xyz")

    def test_keyring_encode_is_plain_json_on_windows_and_linux(self):
        # go-keyring stores the string as-is on wincred and Secret Service; agy rejects the prefix there.
        a = make_auth("user1@gmail.com", refresh="rt-abc", access="at-xyz")
        for plat in ("win32", "linux"):
            with self.subTest(platform=plat), mock.patch.object(aa.sys, "platform", plat):
                encoded = aa.encode_keyring_secret(a)
                self.assertFalse(encoded.startswith(aa.KEYRING_B64_PREFIX))
                self.assertEqual(encoded, json.dumps(a, separators=(",", ":")))
                self.assertEqual(json.loads(encoded), a)
                self.assertEqual(aa.decode_keyring_secret(encoded), a)

    def test_keyring_encode_platform_argument_overrides_sys_platform(self):
        a = make_auth("user1@gmail.com")
        with mock.patch.object(aa.sys, "platform", "win32"):
            self.assertTrue(aa.encode_keyring_secret(a, platform="darwin").startswith(aa.KEYRING_B64_PREFIX))
        with mock.patch.object(aa.sys, "platform", "darwin"):
            self.assertEqual(aa.encode_keyring_secret(a, platform="win32"), json.dumps(a, separators=(",", ":")))

    def test_keyring_decode_accepts_both_forms_on_every_platform(self):
        # Entries written by the old version (prefixed everywhere) must still read on Windows/Linux.
        a = make_auth("user1@gmail.com", refresh="rt-abc", access="at-xyz")
        prefixed = aa.encode_keyring_secret(a, platform="darwin")
        plain = aa.encode_keyring_secret(a, platform="win32")
        for plat in ("darwin", "win32", "linux"):
            with self.subTest(platform=plat), mock.patch.object(aa.sys, "platform", plat):
                self.assertEqual(aa.decode_keyring_secret(prefixed), a)
                self.assertEqual(aa.decode_keyring_secret(plain), a)
                self.assertEqual(aa.decode_keyring_secret("  " + plain + "\n"), a)
        self.assertIsNone(aa.decode_keyring_secret(aa.KEYRING_B64_PREFIX + "!!not-base64!!"))
        self.assertIsNone(aa.decode_keyring_secret("[]"))
        self.assertIsNone(aa.decode_keyring_secret(""))

    def test_write_live_auth_uses_platform_encoding(self):
        a = make_auth("user1@gmail.com", refresh="rt-abc", access="at-xyz")
        key = (aa.KEYRING_SERVICE, aa.KEYRING_ACCOUNT)
        with mock.patch.object(aa.sys, "platform", "win32"):
            aa.write_live_auth(a)
            self.assertEqual(self.keyring[key], json.dumps(a, separators=(",", ":")))
            self.assertEqual(aa.read_live_auth(), a)
        with mock.patch.object(aa.sys, "platform", "darwin"):
            aa.write_live_auth(a)
            self.assertTrue(self.keyring[key].startswith(aa.KEYRING_B64_PREFIX))
            self.assertEqual(aa.read_live_auth(), a)

    def test_save_use_sync_and_next(self):
        a1 = make_auth("one@gmail.com", refresh="rt-1", access="at-1-v1")
        a2 = make_auth("two@gmail.com", refresh="rt-2", access="at-2-v1")

        self.set_live(a1)
        rc, out, _ = self.run_cli(["save", "acct1"])
        self.assertEqual(rc, 0)
        self.assertIn("one@gmail.com", out)

        aa.save("acct2", src_auth=a2)

        # Simulate agy refreshing acct1's access_token in keyring before swap
        a1_refreshed = make_auth("one@gmail.com", refresh="rt-1", access="at-1-v2")
        self.set_live(a1_refreshed)

        rc, out, _ = self.run_cli(["use", "acct2"])
        self.assertEqual(rc, 0)
        self.assertIn("active: acct2", out)

        # Live keyring is now acct2, AND saved acct1 kept refreshed access_token
        self.assertEqual(aa.read_live_auth()["id_token_email"], "two@gmail.com")
        saved1 = json.loads((self.store / "acct1" / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(saved1["token"]["access_token"], "at-1-v2")

        # Next rotates back to acct1
        rc, out, _ = self.run_cli(["next"])
        self.assertEqual(rc, 0)
        self.assertIn("active: acct1", out)

    def test_running_agy_blocks_use_unless_forced(self):
        self.set_live(make_auth("a@gmail.com"))
        aa.save("a1")
        with mock.patch.object(aa, "agy_running", return_value=True):
            rc, _, err = self.run_cli(["use", "a1"])
            self.assertEqual(rc, 3)
            self.assertIn("running", err)
            rc, out, _ = self.run_cli(["use", "a1", "--force"])
            self.assertEqual(rc, 0)
            self.assertIn("active: a1", out)

    def test_login_backs_up_existing_and_stashes_legacy_token(self):
        existing = make_auth("keep@gmail.com", refresh="rt-keep")
        self.set_live(existing)
        aa.save("acct1")

        legacy = self.gemini_home / "jetski-standalone-oauth-token"
        legacy.write_text(json.dumps(existing), encoding="utf-8")

        def fake_run(cmd):
            # Keyring and legacy file token must be cleared before agy launches
            self.assertIsNone(aa.read_live_raw())
            self.assertFalse(legacy.exists())
            # User signs in with second Google account inside agy
            aa.write_live_auth(make_auth("second@gmail.com", refresh="rt-2"))
            return mock.Mock(returncode=0)

        with mock.patch.object(aa, "agy_cmd", return_value=["agy"]), \
             mock.patch.object(aa.subprocess, "run", side_effect=fake_run):
            rc, out, _ = self.run_cli(["login", "acct2"])
            self.assertEqual(rc, 0)
            self.assertIn("saved login as 'acct2'", out)

        # Previous active keyring login and legacy file are restored
        self.assertEqual(aa.read_live_auth()["id_token_email"], "keep@gmail.com")
        self.assertTrue(legacy.exists())
        saved2 = json.loads((self.store / "acct2" / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(saved2["id_token_email"], "second@gmail.com")

    def test_login_cancel_restores_original(self):
        existing = make_auth("keep@gmail.com", refresh="rt-keep")
        self.set_live(existing)

        with mock.patch.object(aa, "agy_cmd", return_value=["agy"]), \
             mock.patch.object(aa.subprocess, "run", return_value=mock.Mock(returncode=1)):
            rc, _, err = self.run_cli(["login", "acct2"])
            self.assertNotEqual(rc, 0)
            self.assertIn("restoring previous keyring", err)
        self.assertEqual(aa.read_live_auth()["id_token_email"], "keep@gmail.com")
        self.assertEqual(aa.names(), [])

    def test_run_rotates_on_limit_and_detects_revoked(self):
        self.set_live(make_auth("one@gmail.com", refresh="rt-1"))
        aa.save("a1")
        aa.save("a2", src_auth=make_auth("two@gmail.com", refresh="rt-2"))

        calls = []

        def fake_popen(cmd, **kwargs):
            active = aa.active_name()
            calls.append(active)
            if active == "a1":
                proc = mock.Mock(stdout=io.StringIO("Error: RESOURCE_EXHAUSTED: quota exceeded (429)\n"))
                proc.wait.return_value = 1
                return proc
            proc = mock.Mock(stdout=io.StringIO("ok\n"))
            proc.wait.return_value = 0
            return proc

        with mock.patch.object(aa, "agy_cmd", return_value=["agy"]), \
             mock.patch.object(aa.subprocess, "Popen", side_effect=fake_popen):
            rc, out, err = self.run_cli(["run", "-p", "hi"])
            self.assertEqual(rc, 0)
            self.assertEqual(calls, ["a1", "a2"])
            self.assertIn("ok", out)
            self.assertIn("switching to 'a2'", err)
            self.assertTrue(aa.cooling("a1"))

        def fake_revoked(cmd, **kwargs):
            proc = mock.Mock(stdout=io.StringIO("authentication expired; please sign in again\n"))
            proc.wait.return_value = 1
            return proc

        with mock.patch.object(aa, "agy_cmd", return_value=["agy"]), \
             mock.patch.object(aa.subprocess, "Popen", side_effect=fake_revoked):
            rc, _, err = self.run_cli(["run", "-p", "hi"])
            self.assertEqual(rc, 76)
            self.assertIn("expired/revoked", err)

    def test_best_picks_headroom_and_supports_group_filter(self):
        self.set_live(make_auth("one@gmail.com", refresh="rt-1"))
        aa.save("a1")
        aa.save("a2", src_auth=make_auth("two@gmail.com", refresh="rt-2"))

        quotas = {
            "a1": {
                "buckets": {
                    "gemini-5h": {"remaining_fraction": 0.90, "reset_in_s": 3600},
                    "gemini-weekly": {"remaining_fraction": 0.80, "reset_in_s": 86400},
                    "3p-5h": {"remaining_fraction": 0.0, "reset_in_s": 3600},
                    "3p-weekly": {"remaining_fraction": 0.0, "reset_in_s": 86400},
                }
            },
            "a2": {
                "buckets": {
                    "gemini-5h": {"remaining_fraction": 0.40, "reset_in_s": 3600},
                    "gemini-weekly": {"remaining_fraction": 0.50, "reset_in_s": 86400},
                    "3p-5h": {"remaining_fraction": 1.0, "reset_in_s": 0},
                    "3p-weekly": {"remaining_fraction": 0.70, "reset_in_s": 86400},
                }
            },
        }
        with mock.patch.object(aa, "fetch_usage", side_effect=lambda n, **kw: quotas[n]):
            # Overall best is a2 (a1 is exhausted on 3p)
            rc, out, _ = self.run_cli(["best"])
            self.assertEqual(rc, 0)
            self.assertIn("active: a2", out)

            # Gemini-specific best is a1 (0.80 min > 0.40 min)
            rc, out, _ = self.run_cli(["best", "--group", "gemini"])
            self.assertEqual(rc, 0)
            self.assertIn("active: a1", out)

    def test_parse_agy_usage_json_and_probe_restores_keyring(self):
        sample = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.27, "reset_time": "2026-12-08T06:55:35Z"},
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.91, "reset_time": "2026-12-03T01:00:00Z"},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.50, "reset_time": "2026-12-05T00:00:00Z"},
                                {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
                            ],
                        },
                    ]
                },
            },
        })
        parsed = aa._parse_agy_usage_json(sample)
        self.assertEqual(parsed["buckets"]["gemini-weekly"]["remaining_fraction"], 0.27)
        self.assertEqual(parsed["buckets"]["3p-5h"]["remaining_fraction"], 1.0)

        self.set_live(make_auth("one@gmail.com", refresh="rt-1"))
        aa.save("a1")
        aa.save("a2", src_auth=make_auth("two@gmail.com", refresh="rt-2", expires_in_s=-100))

        def fake_usage_call(timeout=30):
            # Probe should have swapped a2 into keyring, then refreshed it
            cur_live = aa.read_live_auth()
            self.assertEqual(cur_live["id_token_email"], "two@gmail.com")
            aa.write_live_auth(make_auth("two@gmail.com", refresh="rt-2", access="at-2-fresh"))
            return parsed

        with mock.patch.object(aa, "_call_agy_usage", side_effect=fake_usage_call), \
             mock.patch.object(aa, "_cloudcode_post", side_effect=RuntimeError("offline")):
            q = aa.fetch_usage("a2", probe=True)
            self.assertEqual(q["buckets"]["gemini-weekly"]["remaining_fraction"], 0.27)

        # Original active account a1 was restored in keyring, and a2's snapshot got at-2-fresh
        self.assertEqual(aa.read_live_auth()["id_token_email"], "one@gmail.com")
        saved2 = json.loads((self.store / "a2" / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(saved2["token"]["access_token"], "at-2-fresh")

    def test_order_model_remove_rename_doctor(self):
        self.set_live(make_auth("one@gmail.com", refresh="rt-1"))
        aa.save("a1")
        aa.save("a2", src_auth=make_auth("two@gmail.com", refresh="rt-2"))
        aa.save("a3", src_auth=make_auth("three@gmail.com", refresh="rt-3"))

        rc, out, _ = self.run_cli(["order", "a3", "a1"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.split(), ["1.", "a3", "2.", "a1", "3.", "a2"])

        with mock.patch.object(aa, "catalog", return_value=[("gemini-4-neon-high", "Gemini 4 Neon (High)")]):
            # Unconfigured account defaults to gemini-4-hydrogen-xhigh
            self.assertEqual(aa.model_overrides("a2", ["-p", "hi"]), ["--model", "gemini-4-hydrogen-xhigh"])
            self.assertEqual(aa.model_overrides("a2", ["--model", "other", "-p", "hi"]), [])

            rc, out, err = self.run_cli(["model", "a1", "gemini-4-neon-high", "high"])
            self.assertEqual(rc, 0)
            self.assertIn("a1: model gemini-4-neon-high, effort high", out)
            self.assertEqual(err, "")
            self.assertEqual(aa.model_overrides("a1", ["-p", "hi"]), ["--model", "gemini-4-neon-high", "--effort", "high"])
            self.assertEqual(aa.model_overrides("a1", ["--model", "other", "-p", "hi"]), ["--effort", "high"])

            rc, out, _ = self.run_cli(["model", "a1", "--clear"])
            self.assertEqual(rc, 0)
            self.assertIn("gemini-4-hydrogen-xhigh", out)
            self.assertEqual(aa.model_overrides("a1", ["-p", "hi"]), ["--model", "gemini-4-hydrogen-xhigh"])

            rc, out, _ = self.run_cli(["model", "--default"])
            self.assertEqual(rc, 0)
            self.assertIn("gemini-4-hydrogen-xhigh", out)

        rc, _, _ = self.run_cli(["rename", "a1", "first"])
        self.assertEqual(rc, 0)
        self.assertEqual(aa.ordered_names(), ["a3", "first", "a2"])

        rc, _, _ = self.run_cli(["remove", "a3"])
        self.assertEqual(rc, 0)
        self.assertEqual(aa.ordered_names(), ["first", "a2"])
        self.assertIsNotNone(aa.read_live_auth())

        with mock.patch.object(aa, "agy_cmd", return_value=["agy"]):
            rc, out, _ = self.run_cli(["doctor"])
            self.assertEqual(rc, 0)
            self.assertIn("one@gmail.com", out)

        with mock.patch.object(aa, "agy_cmd", return_value=["agy"]), \
             mock.patch.object(
                 aa.subprocess,
                 "run",
                 return_value=mock.Mock(returncode=0, stdout="gemini-4-neon-high\tGemini 4 Neon (High)\n"),
             ):
            cat = aa.catalog()
            self.assertEqual(cat, [("gemini-4-neon-high", "Gemini 4 Neon (High)")])


if __name__ == "__main__":
    unittest.main()
