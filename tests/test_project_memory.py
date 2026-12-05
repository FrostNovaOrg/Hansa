"""Tests for vendored hansa.memory (project-memory + Hansa readonly/untrusted/pre-compact extensions)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hansa.project_memory import (  # noqa: E402
    apply_checkpoint,
    build_pre_compact_prompt,
    evaluate_stop,
    read_index,
    record_tool_use,
    resolve_project,
    search_memory,
    set_turn_origin,
)
from hansa.project_memory import agy_hook  # noqa: E402


class VendoredMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.data_root = self.tmp / "mem-home"
        self.data_root.mkdir()
        (self.data_root / "config.json").write_text(json.dumps({"excluded_paths": []}), encoding="utf-8")
        self.desk_dir = self.tmp / "my-desk"
        self.desk_dir.mkdir()
        (self.desk_dir / ".agents" / "memory").mkdir(parents=True)
        self._env = mock.patch.dict(os.environ, {"PROJECT_MEMORY_HOME": str(self.data_root)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_in_repo_memory_save_search_and_redact(self) -> None:
        proj = resolve_project(str(self.desk_dir), data_root=self.data_root)
        self.assertEqual(proj.storage_mode, "in_repo")
        res = apply_checkpoint(
            proj,
            ops=[
                {"action": "add", "section": "decisions", "text": "Use ACP host for agy coordinator."},
                {"action": "add", "section": "gotchas", "text": "Never store token sk-ant-1234567890123456789012345"},
            ],
            episode_summary="Initial ACP architecture decision.",
            files=["hansa/coord_antigravity.py"],
            conversation_id="conv-1",
        )
        self.assertEqual(res["status"], "saved")
        idx = read_index(proj)
        self.assertIn("Use ACP host", idx)
        self.assertNotIn("sk-ant-1234567890", idx)
        found = search_memory(proj, "ACP", limit=5)
        self.assertTrue(found["index_matches"] or found["episode_matches"])

    def test_hansa_helper_delegation_scoring_and_pre_compact_flush(self) -> None:
        record_tool_use("conv-2", "mcp_hansa_helper_hansa_helper", {"role": "scout"}, data_root=self.data_root)
        prompt = build_pre_compact_prompt(str(self.desk_dir), "conv-2", min_score=1.0, data_root=self.data_root)
        self.assertIsNotNone(prompt)
        self.assertIn("memory_save", prompt or "")
        # Score cleared after pre-compact flush
        prompt2 = build_pre_compact_prompt(str(self.desk_dir), "conv-2", min_score=1.0, data_root=self.data_root)
        self.assertIsNone(prompt2)

    def test_untrusted_hansa_turn_skips_stop_without_write(self) -> None:
        proj = resolve_project(str(self.desk_dir), data_root=self.data_root)
        for _ in range(4):
            record_tool_use("conv-3", "run_command", {"CommandLine": "hansa status"}, data_root=self.data_root)
        set_turn_origin("conv-3", "hansa_untrusted", data_root=self.data_root)
        # Score >= 4.0 + another command -> >= 5.0, but untrusted turn with no write signal must skip
        record_tool_use("conv-3", "run_command", {"CommandLine": "hansa diff t1"}, data_root=self.data_root)
        should, why, _ = evaluate_stop(proj, conversation_id="conv-3", data_root=self.data_root)
        self.assertFalse(should)
        self.assertEqual(why, "untrusted_turn")

    def test_readonly_mode_injects_session_start_but_blocks_stop_and_mcp_save(self) -> None:
        proj = resolve_project(str(self.desk_dir), data_root=self.data_root)
        apply_checkpoint(
            proj,
            ops=[{"action": "add", "section": "decisions", "text": "Keep Web UI lean."}],
            episode_summary="UI decision.",
            conversation_id="conv-init",
        )
        with mock.patch.dict(os.environ, {"PROJECT_MEMORY_MODE": "readonly"}):
            start_out = agy_hook.handle_session_start({"cwd": str(self.desk_dir), "conversationId": "helper-1"})
            self.assertIn("injectSteps", start_out)
            self.assertIn("Keep Web UI lean.", json.dumps(start_out))
            # PostToolUse and Stop must be no-ops in readonly helper mode
            self.assertEqual(
                agy_hook.handle_post_tool_use(
                    {"cwd": str(self.desk_dir), "conversationId": "helper-1", "toolCall": {"name": "write_file"}}
                ),
                {},
            )
            self.assertEqual(
                agy_hook.handle_stop({"cwd": str(self.desk_dir), "conversationId": "helper-1"}),
                {},
            )
        # Verify subprocess MCP server refuses memory_save in readonly mode
        env = {**os.environ, "PROJECT_MEMORY_MODE": "readonly", "PROJECT_MEMORY_HOME": str(self.data_root)}
        req = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "memory_save", "arguments": {"cwd": str(self.desk_dir), "ops": []}},
        }) + "\n"
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hansa" / "project_memory" / "mcp_server.py")],
            input=req,
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
            check=True,
        )
        resp = json.loads(proc.stdout.strip())
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("readonly", resp["result"]["content"][0]["text"])

    def test_pre_compact_deferred_reset_and_untrusted_clears_awaiting_flag(self) -> None:
        """P2-8: Deferred reset preserves score on flush failure; untrusted turn clears stale awaiting_checkpoint_reply."""
        from hansa.project_memory import load_runtime_state, mark_pre_compact_flushed
        from hansa.project_memory.trigger import save_runtime_state

        proj = resolve_project(str(self.desk_dir), data_root=self.data_root)
        record_tool_use("conv-p28", "write_file", {"Path": "notes/plan.md"}, data_root=self.data_root)
        prompt = build_pre_compact_prompt(
            str(self.desk_dir), "conv-p28", min_score=1.0, reset_state=False, data_root=self.data_root
        )
        self.assertIsNotNone(prompt)
        # Score is preserved if flush hasn't completed yet
        self.assertGreaterEqual(load_runtime_state("conv-p28", self.data_root)["score"], 1.0)
        mark_pre_compact_flushed("conv-p28", data_root=self.data_root)
        self.assertEqual(load_runtime_state("conv-p28", self.data_root)["score"], 0.0)

        # Untrusted turn clears stale awaiting_checkpoint_reply so next principal turn is not swallowed
        st = load_runtime_state("conv-p28b", self.data_root)
        st["awaiting_checkpoint_reply"] = True
        st["turn_origin"] = "hansa_untrusted"
        save_runtime_state(st, self.data_root)
        should, why, after = evaluate_stop(proj, conversation_id="conv-p28b", data_root=self.data_root)
        self.assertFalse(should)
        self.assertEqual(why, "untrusted_turn")
        self.assertFalse(after["awaiting_checkpoint_reply"])

    def test_evaluate_stop_skips_hansa_keepalive_without_mutating_state(self) -> None:
        """Silent cache-keepalive pings must bypass Stop checkpoints without altering score or turn counters."""
        from hansa.project_memory import load_runtime_state
        from hansa.project_memory.trigger import save_runtime_state

        proj = resolve_project(str(self.desk_dir), data_root=self.data_root)
        st = load_runtime_state("conv-ka", self.data_root)
        st["score"] = 9.0
        st["turns_since_checkpoint"] = 2
        st["awaiting_checkpoint_reply"] = False
        st["turn_origin"] = "hansa_keepalive"
        save_runtime_state(st, self.data_root)

        should, why, after = evaluate_stop(proj, conversation_id="conv-ka", data_root=self.data_root)
        self.assertFalse(should)
        self.assertEqual(why, "keepalive_turn")
        self.assertEqual(after["score"], 9.0)
        self.assertEqual(after["turns_since_checkpoint"], 2)


if __name__ == "__main__":
    unittest.main()
