"""Tests for hansa.coord_antigravity (rule splitting, desk prep, root guard, env stripping, policy)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import hansa  # noqa: E402
from hansa import coord_antigravity  # noqa: E402
from hansa.desk import Desk, default_settings  # noqa: E402
from tests.desk_case import DeskCase  # noqa: E402
from tests.kit import setUpModule  # noqa: E402,F401


class CoordAntigravityTest(DeskCase):

    def test_antigravity_session_prefix_is_stripped(self) -> None:
        self.assertTrue(hansa.session_var("ANTIGRAVITY_CSRF_TOKEN"))
        self.assertTrue(hansa.session_var("ANTIGRAVITY_LS_ADDRESS"))
        self.assertTrue(hansa.session_var("ANTIGRAVITY_CONVERSATION_ID"))
        cleaned = hansa.without_session({
            "PATH": "/usr/bin",
            "ANTIGRAVITY_CSRF_TOKEN": "secret-token",
            "CLAUDE_CODE_SESSION_ID": "abc",
        })
        self.assertEqual(cleaned, {"PATH": "/usr/bin"})

    def test_split_card_rules_stays_under_24kb_cap(self) -> None:
        card_text = (REPO_ROOT / "hansa" / "card.md").read_text(encoding="utf-8")
        self.assertGreater(len(card_text.encode("utf-8")), 24_000)
        parts = coord_antigravity.split_card_rules(card_text)
        self.assertGreaterEqual(len(parts), 2)
        for fname, content in parts:
            self.assertTrue(fname.startswith("hansa-card-part"))
            self.assertTrue(content.startswith("---\ntrigger: always_on\n---"))
            self.assertLessEqual(len(content.encode("utf-8")), 24_000, fname)
            self.assertNotIn("@notes/PROJECT.md", content)

    def test_prepare_antigravity_desk_writes_rules_memory_and_hooks(self) -> None:
        info = coord_antigravity.prepare_antigravity_desk(
            self.desk,
            hook_rpc_socket="/tmp/fake-rpc.sock",
            enable_memory=True,
        )
        rules_dir = self.desk.root / ".agents" / "rules"
        self.assertTrue((rules_dir / "hansa-project.md").is_file())
        self.assertIn("@[Project Rules](../../notes/PROJECT.md)", (rules_dir / "hansa-project.md").read_text())
        self.assertTrue((self.desk.root / ".agents" / "memory").is_dir())
        hooks = json.loads(Path(info["hooks_path"]).read_text(encoding="utf-8"))
        self.assertIn("hansa-auto-approve", hooks)
        self.assertIn("hansa-project-memory", hooks)
        self.assertIn("/tmp/fake-rpc.sock", hooks["hansa-auto-approve"]["PreToolUse"][0]["hooks"][0]["command"])

    def test_cross_account_root_refused(self) -> None:
        with mock.patch.object(coord_antigravity.account, "desk_account", return_value="alice"):
            with self.assertRaises(SystemExit) as ctx:
                coord_antigravity.assert_not_cross_account_root(self.desk)
            self.assertIn("refuses to run as root on alice's desk", str(ctx.exception))

    def test_policy_defaults_save_and_validation(self) -> None:
        pol = coord_antigravity.load_policy(self.desk)
        self.assertEqual(pol["auto_approve"]["backend"], "agy_acp")
        self.assertTrue(pol["auto_approve"]["two_stage"])
        self.assertEqual(coord_antigravity.validate_policy(pol), [])
        pol["auto_approve"]["backend"] = "invalid"
        self.assertTrue(coord_antigravity.validate_policy(pol))
        errs = coord_antigravity.save_policy(self.desk, {"auto_approve": {"backend": "agy_acp", "max_usd_per_day": 1.0}})
        self.assertEqual(errs, [])
        reloaded = coord_antigravity.load_policy(self.desk)
        self.assertEqual(reloaded["auto_approve"]["max_usd_per_day"], 1.0)
        self.assertEqual(reloaded["context"]["idle_compact_tokens"], 320_000)
        self.assertEqual(reloaded["context"]["working_compact_tokens"], 380_000)
        self.assertEqual(reloaded["context"]["hard_rotate_tokens"], 440_000)
        self.assertEqual(reloaded["watchdog"]["stall_warn_sec"], 90)
        self.assertEqual(reloaded["watchdog"]["stall_abort_sec"], 210)
        self.assertEqual(reloaded["watchdog"]["helper_stall_abort_sec"], 150)

        # Validation rejects inverted context thresholds and invalid watchdog settings
        bad_ctx = coord_antigravity.load_policy(self.desk)
        bad_ctx["context"]["idle_compact_tokens"] = 400_000
        bad_ctx["context"]["working_compact_tokens"] = 380_000
        self.assertTrue(coord_antigravity.validate_policy(bad_ctx))
        bad_rot = coord_antigravity.load_policy(self.desk)
        bad_rot["context"]["hard_rotate_tokens"] = 300_000
        self.assertTrue(coord_antigravity.validate_policy(bad_rot))
        # 0 disables hard_rotate_tokens and stall_abort_sec cleanly
        ok_disabled = coord_antigravity.load_policy(self.desk)
        ok_disabled["context"]["hard_rotate_tokens"] = 0
        ok_disabled["watchdog"]["stall_abort_sec"] = 0
        self.assertEqual(coord_antigravity.validate_policy(ok_disabled), [])

    def test_split_antigravity_model_spec(self) -> None:
        self.assertEqual(coord_antigravity.split_antigravity_model_spec("gemini-4-neon-high"), ("gemini-4-neon", "high"))
        self.assertEqual(
            coord_antigravity.split_antigravity_model_spec("gemini-4-neon-high", "low"),
            ("gemini-4-neon", "low"),
        )
        self.assertEqual(coord_antigravity.split_antigravity_model_spec("gemini-4-hydrogen", "max"), ("gemini-4-hydrogen", "xhigh"))

    def test_doctor_antigravity_mode_checks_sdk_policy_and_optional_claude(self) -> None:
        from hansa import acp_host, doctor

        # Configure an Antigravity-only desk (coordinator + lane both use antigravity)
        ag_bin = self.tmp / "fake-agy"
        ag_bin.write_text("#!/bin/sh\necho 1.5.22\n", encoding="utf-8")
        ag_bin.chmod(0o755)
        ag_home = self.tmp / "ag-home"
        ag_home.mkdir()
        s = self.desk.settings()
        s["providers"]["ag"] = {
            "kind": "antigravity",
            "model": "gemini-4-neon",
            "effort": "high",
            "antigravity_path": str(ag_bin),
            "antigravity_home": str(ag_home),
        }
        s["coordinator"] = {"provider": "ag", "model": "gemini-4-neon", "effort": "high"}
        s["lanes"]["a"]["providers"] = ["ag"]
        self.assertEqual(self.desk.save_settings(s), [])

        with mock.patch.object(acp_host, "acp_available", return_value=True), \
                mock.patch.object(acp_host, "textual_available", return_value=False):
            res = doctor.check("en", desk=self.desk)
        by_name = {r["name"]: r for r in res["rows"]}
        self.assertEqual(by_name["Antigravity (agy)"]["state"], "ok")
        self.assertIn("1.5.22", by_name["Antigravity (agy)"]["found"])
        self.assertEqual(by_name["Antigravity ACP SDK"]["state"], "ok")
        self.assertEqual(by_name["Antigravity TUI"]["state"], "note")
        self.assertEqual(by_name["Antigravity policy"]["state"], "ok")
        self.assertIn("320k/380k/440k", by_name["Antigravity policy"]["found"])

        # Missing ACP SDK fails doctor cleanly
        with mock.patch.object(acp_host, "acp_available", return_value=False):
            res_no_acp = doctor.check("zh", antigravity=True)
        by_name2 = {r["name"]: r for r in res_no_acp["rows"]}
        self.assertEqual(by_name2["Antigravity ACP SDK"]["state"], "fails")
        self.assertFalse(res_no_acp["ok"])


if __name__ == "__main__":
    unittest.main()
