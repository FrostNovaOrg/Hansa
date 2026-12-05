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
        pre_cmd = hooks["hansa-auto-approve"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn("/tmp/fake-rpc.sock", pre_cmd)
        # Fallback expansion must never override an existing HANSA_HOOK_RPC_SOCKET in the env (P0-4)
        self.assertIn("${HANSA_HOOK_RPC_SOCKET:-", pre_cmd)
        # Concise delta prompt replaces duplicate 32 KB card.md injection (P0-6)
        self.assertLess(len(info["card_append_prompt"].encode("utf-8")), 4000)
        self.assertIn("hansa_helper", info["card_append_prompt"])
        self.assertIn("hansa_memory", info["card_append_prompt"])

        # Without hook_rpc_socket, command inherits HANSA_HOOK_RPC_SOCKET purely from subprocess env
        info_env = coord_antigravity.prepare_antigravity_desk(self.desk, hook_rpc_socket="", enable_memory=True)
        hooks_env = json.loads(Path(info_env["hooks_path"]).read_text(encoding="utf-8"))
        pre_cmd_env = hooks_env["hansa-auto-approve"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertNotIn("HANSA_HOOK_RPC_SOCKET=", pre_cmd_env)

    def test_bin_hansa_prefers_local_venv_and_hansa_python(self) -> None:
        """P0-1: bin/hansa prefers HANSA_PYTHON, then $HERE/.venv/bin/python3, before system python3."""
        import shutil
        import subprocess

        fake_repo = self.tmp / "fake-repo"
        (fake_repo / "bin").mkdir(parents=True)
        (fake_repo / ".venv" / "bin").mkdir(parents=True)
        launcher = fake_repo / "bin" / "hansa"
        shutil.copy2(REPO_ROOT / "bin" / "hansa", launcher)
        launcher.chmod(0o755)
        fake_venv_py = fake_repo / ".venv" / "bin" / "python3"
        fake_venv_py.write_text("#!/bin/sh\necho VENV_PY\n", encoding="utf-8")
        fake_venv_py.chmod(0o755)
        fake_override_py = self.tmp / "override-py"
        fake_override_py.write_text("#!/bin/sh\necho OVERRIDE_PY\n", encoding="utf-8")
        fake_override_py.chmod(0o755)

        env_clean = {k: v for k, v in os.environ.items() if k != "HANSA_PYTHON"}
        r1 = subprocess.run([str(launcher), "--version"], capture_output=True, text=True, env=env_clean, timeout=10)
        self.assertEqual(r1.returncode, 0)
        self.assertEqual(r1.stdout.strip(), "VENV_PY")

        r2 = subprocess.run(
            [str(launcher), "--version"],
            capture_output=True,
            text=True,
            env={**env_clean, "HANSA_PYTHON": str(fake_override_py)},
            timeout=10,
        )
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(r2.stdout.strip(), "OVERRIDE_PY")

    def test_worker_shims_oom_killed_by_and_home_scope_problem(self) -> None:
        """P1-2: Antigravity shim matches Codex killed_by & home_scope_problem; both track Run.dog."""
        import importlib.util
        import signal

        def load_mod(name: str, path: Path):
            spec = importlib.util.spec_from_file_location(name, str(path))
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        ag_shim = load_mod("hansa_antigravity_shim_test", REPO_ROOT / "contrib" / "antigravity" / "shim" / "hansa_antigravity_shim.py")
        cx_shim = load_mod("hansa_codex_shim_test", REPO_ROOT / "contrib" / "codex" / "shim" / "hansa_codex_shim.py")

        self.assertEqual(ag_shim.killed_by(-signal.SIGKILL), signal.SIGKILL)
        self.assertEqual(ag_shim.killed_by(128 + signal.SIGKILL), signal.SIGKILL)
        self.assertIsNone(ag_shim.killed_by(1))
        self.assertIsNone(ag_shim.killed_by(0))

        acct = str(self.tmp / "acct-home")
        wt = str(self.tmp / "wt")
        dedicated = str(self.tmp / "acct-home" / "ag-home")
        self.assertIn("filesystem root", ag_shim.home_scope_problem("/", acct, wt))
        self.assertIn("account's home", ag_shim.home_scope_problem(acct, acct, wt))
        self.assertIn("worktree", ag_shim.home_scope_problem(wt, acct, wt))
        self.assertEqual(ag_shim.home_scope_problem(dedicated, acct, wt), "")

        self.assertTrue(hasattr(ag_shim.Run, "dog"))
        self.assertTrue(hasattr(cx_shim.Run, "dog"))

    def test_coordinator_env_prefers_signed_in_host_home(self) -> None:
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        ag_home = self.tmp / "isolated-ag-home"
        (ag_home / ".gemini").mkdir(parents=True)

        env = coord_antigravity.coordinator_antigravity_env(
            self.desk,
            {"antigravity_home": str(ag_home)},
            base_env={"HOME": str(host_home)},
        )
        self.assertEqual(env["HOME"], str(host_home))

    def test_coordinator_env_pins_project_memory_home_when_ag_home_overrides_home(self) -> None:
        """P1-8: Even when antigravity_home/.gemini overrides HOME, PROJECT_MEMORY_HOME stays pinned to host home."""
        ag_home = self.tmp / "isolated-ag-home"
        (ag_home / ".gemini").mkdir(parents=True)
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini").mkdir(parents=True)
        env = coord_antigravity.coordinator_antigravity_env(
            self.desk,
            {"antigravity_home": str(ag_home)},
            base_env={"HOME": str(host_home), "PATH": "/usr/bin"},
        )
        self.assertEqual(env["HOME"], str(ag_home))
        self.assertEqual(env["PROJECT_MEMORY_HOME"], str((host_home / ".agent-memory").resolve()))

    def test_coordinator_env_honors_provider_home_policy(self) -> None:
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        ag_home = self.tmp / "isolated-ag-home"
        (ag_home / ".gemini").mkdir(parents=True)
        provider = {"antigravity_home": str(ag_home)}
        base_env = {"HOME": str(host_home)}
        self.assertEqual(coord_antigravity.save_policy(self.desk, {"use_provider_home": True}), [])

        env = coord_antigravity.coordinator_antigravity_env(self.desk, provider, base_env=base_env)
        self.assertEqual(env["HOME"], str(ag_home))
        self.assertEqual(env["PROJECT_MEMORY_HOME"], str((host_home / ".agent-memory").resolve()))

        env = coord_antigravity.coordinator_antigravity_env(
            self.desk, provider, base_env=base_env, policy={"use_provider_home": False},
        )
        self.assertEqual(env["HOME"], str(host_home))

    def test_coordinator_env_keeps_host_home_without_provider_gemini(self) -> None:
        host_home = self.tmp / "real-host-home"
        host_home.mkdir()
        ag_home = self.tmp / "isolated-ag-home"
        ag_home.mkdir()

        for provider in ({}, {"antigravity_home": str(ag_home)}):
            with self.subTest(provider=provider):
                env = coord_antigravity.coordinator_antigravity_env(
                    self.desk, provider, base_env={"HOME": str(host_home)}, policy={"use_provider_home": True},
                )
                self.assertEqual(env["HOME"], str(host_home))

    def test_coordinator_env_uses_account_home_when_base_home_is_missing_or_empty(self) -> None:
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        ag_home = self.tmp / "isolated-ag-home"
        (ag_home / ".gemini").mkdir(parents=True)

        with mock.patch.dict(os.environ, {"HOME": str(host_home)}):
            for base_env in ({}, {"HOME": ""}):
                with self.subTest(base_env=base_env):
                    env = coord_antigravity.coordinator_antigravity_env(
                        self.desk, {"antigravity_home": str(ag_home)}, base_env=base_env,
                    )
                    self.assertEqual(env["HOME"], str(host_home))
                    self.assertEqual(env["PROJECT_MEMORY_HOME"], str((host_home / ".agent-memory").resolve()))

    def test_doctor_fails_on_corrupt_policy_json_and_handles_null_thresholds(self) -> None:
        """P2-7: Corrupt policy JSON must fail doctor; null context thresholds must not raise TypeError."""
        from hansa import acp_host, doctor

        ag_bin = self.tmp / "fake-agy-p27"
        ag_bin.write_text("#!/bin/sh\necho 1.5.24\n", encoding="utf-8")
        ag_bin.chmod(0o755)
        ag_home = self.tmp / "ag-home-p27"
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
        self.assertEqual(self.desk.save_settings(s), [])

        # Corrupt JSON must fail doctor
        coord_antigravity.policy_path(self.desk).write_text("{bad json", encoding="utf-8")
        with mock.patch.object(acp_host, "acp_available", return_value=True):
            res_bad = doctor.check("en", desk=self.desk)
        by_name = {r["name"]: r for r in res_bad["rows"]}
        self.assertEqual(by_name["Antigravity policy"]["state"], "fails")
        self.assertFalse(res_bad["ok"])

        # Explicit null context thresholds must not crash doctor
        coord_antigravity.policy_path(self.desk).write_text(
            json.dumps({"context": {"idle_compact_tokens": None, "working_compact_tokens": None, "hard_rotate_tokens": None}}),
            encoding="utf-8",
        )
        with mock.patch.object(acp_host, "acp_available", return_value=True):
            res_null = doctor.check("zh", desk=self.desk)
        by_name2 = {r["name"]: r for r in res_null["rows"]}
        self.assertEqual(by_name2["Antigravity policy"]["state"], "ok")
        self.assertIn("上下文阈值=", by_name2["Antigravity policy"]["found"])

    def test_sandbox_desk_fence_reallows_git_dir_under_tmp_hansa_prefix(self) -> None:
        """P2-9: A desk/repo under /tmp/hansa-* must re-allow its git common dir in allowRead."""
        import subprocess
        from hansa import run_sandbox

        base = Path(tempfile.mkdtemp(prefix="hansa-fence-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
        repo = base / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        (repo / "f.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        wt = base / "wt"
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(wt), "HEAD"], cwd=repo, check=True)
        deny_r, allow_r = run_sandbox.desk_fence(self.desk, wt, [], [])
        self.assertTrue(any(p.endswith("hansa-*") for p in deny_r))
        common, _ = run_sandbox.git_folders(wt)
        self.assertTrue(any(os.path.realpath(a) == os.path.realpath(str(common)) for a in allow_r))

    def test_cross_account_root_refused(self) -> None:
        with mock.patch.object(coord_antigravity.account, "desk_account", return_value="alice"):
            with self.assertRaises(SystemExit) as ctx:
                coord_antigravity.assert_not_cross_account_root(self.desk)
            self.assertIn("refuses to run as root on alice's desk", str(ctx.exception))

    def test_policy_defaults_save_and_validation(self) -> None:
        pol = coord_antigravity.load_policy(self.desk)
        self.assertIs(pol["use_provider_home"], False)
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

    def test_validate_policy_provider_home(self) -> None:
        for value in (True, False, None):
            with self.subTest(value=value):
                self.assertEqual(coord_antigravity.validate_policy({"use_provider_home": value}), [])
        for value in ("yes", 1):
            with self.subTest(value=value):
                problems = coord_antigravity.validate_policy({"use_provider_home": value})
                self.assertEqual(len(problems), 1)
                self.assertRegex(problems[0], r"use_provider_home.*boolean")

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
                mock.patch.object(acp_host, "pi_tui_available", return_value=False), \
                mock.patch.object(acp_host, "textual_available", return_value=False):
            res = doctor.check("en", desk=self.desk)
        by_name = {r["name"]: r for r in res["rows"]}
        self.assertEqual(by_name["Antigravity (agy)"]["state"], "ok")
        self.assertIn("1.5.22", by_name["Antigravity (agy)"]["found"])
        self.assertEqual(by_name["Antigravity ACP SDK"]["state"], "ok")
        self.assertEqual(by_name["Antigravity TUI"]["state"], "note")
        self.assertEqual(by_name["Antigravity policy"]["state"], "ok")
        self.assertIn("320k/380k/440k", by_name["Antigravity policy"]["found"])

        with mock.patch.object(acp_host, "acp_available", return_value=True), \
                mock.patch.object(acp_host, "pi_tui_available", return_value=True), \
                mock.patch.object(acp_host, "textual_available", return_value=False):
            res_pi = doctor.check("en", desk=self.desk)
        by_name_pi = {r["name"]: r for r in res_pi["rows"]}
        self.assertEqual(by_name_pi["Antigravity TUI"]["state"], "ok")
        self.assertIn("pi-tui", by_name_pi["Antigravity TUI"]["found"])

        # Missing ACP SDK fails doctor cleanly
        with mock.patch.object(acp_host, "acp_available", return_value=False):
            res_no_acp = doctor.check("zh", antigravity=True)
        by_name2 = {r["name"]: r for r in res_no_acp["rows"]}
        self.assertEqual(by_name2["Antigravity ACP SDK"]["state"], "fails")
        self.assertFalse(res_no_acp["ok"])

    def test_validate_policy_keepalive_bounds(self):
        """Policy validator enforces keepalive TTL/interval ordering, rate limits, and types."""
        bad = coord_antigravity._deep_merge(
            coord_antigravity.DEFAULT_POLICY,
            {
                "keepalive": {
                    "enabled": "yes",
                    "ttl_sec": 300,
                    "interval_sec": 300,
                    "max_pings_per_hour": 100,
                    "min_context_tokens": -5,
                }
            },
        )
        probs = coord_antigravity.validate_policy(bad)
        self.assertTrue(any("keepalive.enabled" in p for p in probs), probs)
        self.assertTrue(any("keepalive.interval_sec" in p for p in probs), probs)
        self.assertTrue(any("keepalive.max_pings_per_hour" in p for p in probs), probs)
        self.assertTrue(any("keepalive.min_context_tokens" in p for p in probs), probs)

    def test_host_gives_the_active_conversation_only_to_its_own_calls(self):
        """Decision #6 through the host: the read carve-out for the active conversation's truncated tool output
        opens only for a call whose conversationId is the coordinator driver's own session, never from a
        helper's or an unknown session, and never for another conversation's output."""
        import asyncio
        from types import SimpleNamespace

        from hansa.acp_host.runtime import AntigravityCoordinatorHost
        from hansa.acp_host.session_driver import TranscriptBuffer
        from hansa.auto_approve import AutoApprovalService

        agy_home = self.tmp / "agy-home"
        brain = agy_home / ".gemini" / "antigravity-cli" / "brain"
        outs = {}
        for cid in ("conv-1", "conv-2"):
            out = brain / cid / ".system_generated" / "steps" / "120" / "output.txt"
            out.parent.mkdir(parents=True)
            out.write_text("truncated", encoding="utf-8")
            outs[cid] = out

        host = AntigravityCoordinatorHost(self.desk, write_status_file=False)
        host.auto_approve = AutoApprovalService(
            desk_root=self.desk.root, authorized_repos=[], policy_config={"enabled": False}, agy_home=agy_home,
        )
        host.driver = SimpleNamespace(session_id="conv-1", transcript=TranscriptBuffer(), turn_origin="principal")
        host.helper_broker = None

        def call(conversation_id: str, path: Path, tool: str = "read_file") -> str:
            req = {"payload": {"conversationId": conversation_id, "cwd": str(self.desk.root),
                               "toolCall": {"name": tool, "id": "c", "args": {"AbsolutePath": str(path)}}},
                   "meta": {"role": "coordinator"}}
            return asyncio.run(host._handle_pre_tool_use_rpc(req))["decision"]

        self.assertEqual(host._active_conversation_id("conv-1", "coordinator"), "conv-1")
        self.assertEqual(host._active_conversation_id("conv-1", "operator"), "")
        self.assertEqual(host._active_conversation_id("conv-2", "coordinator"), "")
        self.assertEqual(host._active_conversation_id("", "coordinator"), "")
        self.assertEqual(call("conv-1", outs["conv-1"]), "auto_approve")
        self.assertEqual(call("conv-1", outs["conv-2"]), "deny")
        self.assertEqual(call("conv-2", outs["conv-2"]), "deny")  # unknown session claiming its own id
        self.assertEqual(call("", outs["conv-1"]), "deny")
        self.assertEqual(call("conv-1", outs["conv-1"], tool="write_file"), "deny")


# Coordinator session ids of this desk (agy acp gives UUIDs) and ones agy lists that are not the desk's.
SID_OLD = "11111111-aaaa-4aaa-8aaa-000000000001"
SID_MID = "11111111-aaaa-4aaa-8aaa-000000000002"
SID_NEW = "22222222-bbbb-4bbb-8bbb-000000000003"
SID_ARCHIVED = "33333333-cccc-4ccc-8ccc-000000000004"
SID_CLASSIFIER = "44444444-dddd-4ddd-8ddd-000000000005"
SID_OTHER_DESK = "55555555-eeee-4eee-8eee-000000000006"
SID_MISSING = "66666666-ffff-4fff-8fff-000000000007"


class _FakeConn:
    """Stands in for the ACP connection: session/load replays frames through the driver, as agy acp does."""

    def __init__(self, driver, frames, *, load_error=None, resume_error=None, listed=None, list_error=None):
        self.driver, self.frames = driver, frames
        self.load_error, self.resume_error = load_error, resume_error
        self.listed, self.list_error = listed or [], list_error
        self.calls: list = []

    async def load_session(self, **kw):
        self.calls.append(("load", kw))
        if self.load_error is not None:
            raise self.load_error
        for frame in self.frames:
            await self.driver._handle_session_update(kw["session_id"], frame)
        return {"configOptions": [{"id": "model", "currentValue": "gemini-4-hydrogen",
                                   "options": [{"value": "gemini-4-hydrogen"}, {"value": "gemini-4-neon"}]},
                                  {"id": "thought_level", "currentValue": "low",
                                   "options": [{"value": "low"}, {"value": "high"}]}]}

    async def resume_session(self, **kw):
        self.calls.append(("resume", kw))
        if self.resume_error is not None:
            raise self.resume_error
        return {"configOptions": [{"id": "model", "currentValue": "gemini-4-neon", "options": []}]}

    async def set_config_option(self, **kw):
        self.calls.append(("set", kw["config_id"], kw["value"]))
        return {"configOptions": [{"id": kw["config_id"], "currentValue": kw["value"], "options": []}]}

    async def list_sessions(self, **kw):
        self.calls.append(("list", kw))
        if self.list_error is not None:
            raise self.list_error
        return {"sessions": self.listed}


def _chunk(kind: str, text: str) -> dict:
    return {"sessionUpdate": kind, "content": {"type": "text", "text": text}}


REPLAY_FRAMES = [
    _chunk("user_message_chunk", "Plan the "),
    _chunk("user_message_chunk", "release"),
    {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "hidden reasoning"}},
    _chunk("agent_message_chunk", "Sure, "),
    _chunk("agent_message_chunk", "planning."),
    {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "read_file", "rawInput": {"AbsolutePath": "/x"},
     "status": "in_progress"},
    {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "status": "completed", "rawOutput": "file body"},
    _chunk("user_message_chunk", '[hansa cache-keepalive] Reply "." only.'),
    _chunk("agent_message_chunk", "."),
    _chunk("user_message_chunk", "[hansa] desk: t0001 done"),
    _chunk("agent_message_chunk", "Noted t0001."),
    {"sessionUpdate": "usage_update", "used": 55_000, "size": 1_048_576},
]


class _FakeHostDriver:
    """The coordinator driver as the host uses it, without agy acp."""

    def __init__(self, *, listed=(), missing=(), fail_resume_all=False):
        from hansa.acp_host.session_driver import TranscriptBuffer

        self.session_id = ""
        self.transcript = TranscriptBuffer()
        self.context_used = 0
        self.current_model = ""
        self.current_thought_level = ""
        self.current_mode = "default"
        self.context_size = 1_048_576
        self.is_stalled = False
        self.stall_elapsed_sec = 0.0
        self.last_upstream_error = ""
        self.listed = list(listed)
        self.missing = set(missing)
        self.fail_resume_all = fail_resume_all
        self.calls: list = []
        self.new_ids = iter(["77777777-0000-4000-8000-0000000000a1", "77777777-0000-4000-8000-0000000000a2",
                             "77777777-0000-4000-8000-0000000000a3"])

    async def list_sessions(self, cwd=None, *, archived="exclude", timeout=15.0):
        self.calls.append(("list", archived))
        return list(self.listed)

    async def new_session(self, **kw):
        from hansa.acp_host.session_driver import TranscriptBuffer

        self.calls.append(("new", kw.get("model"), kw.get("thought_level")))
        self.session_id = next(self.new_ids)
        self.transcript = TranscriptBuffer()
        self.context_used = 0
        self.current_model = kw.get("model") or "gemini-4-neon"
        return {"sessionId": self.session_id}

    async def resume_session(self, session_id, **kw):
        from acp import RequestError

        self.calls.append(("resume", session_id, kw.get("model"), kw.get("thought_level"), kw.get("replay_history")))
        if self.fail_resume_all or session_id in self.missing:
            raise RequestError(-32002, f"Session not found: {session_id}")
        self.session_id = session_id
        self.context_used = 55_000
        self.current_model = kw.get("model") or "gemini-4-hydrogen"
        self.current_thought_level = kw.get("thought_level") or "low"
        return {"session_id": session_id, "configOptions": [], "resumed": True,
                "replayed_messages": [{"role": "user", "text": "Plan the release"},
                                      {"role": "assistant", "text": "Sure, planning."}]}

    async def close_session(self, *, timeout=1.5):
        self.calls.append(("close", self.session_id))
        self.session_id = ""


class AntigravityResumeTest(DeskCase):
    """Phase 1 of coordinator session resume: driver replay, host allowlist & switching, up/cli/tui wiring."""

    def _driver(self, events):
        from hansa.acp_host.session_driver import ACPProcessDriver

        return ACPProcessDriver(command=["agy"], cwd=self.tmp, on_event=lambda ev: events.append(ev))

    def _write_desk_sessions(self, *ids_at):
        from hansa.acp_host import runtime
        from hansa.desk import write_json

        self.desk.state_dir.mkdir(mode=0o700, exist_ok=True)
        write_json(self.desk.state_dir / runtime.ANTIGRAVITY_SESSIONS_FILE,
                   [{"id": sid, "provider": "x", "model": "gemini-4-neon", "home": str(self.tmp), "at": at}
                    for sid, at in ids_at])

    def _host(self, driver, **kw):
        from unittest import mock as _mock

        from hansa.acp_host.runtime import AntigravityCoordinatorHost

        events: list = []
        host = AntigravityCoordinatorHost(self.desk, on_event=events.append, enable_keepalive=False, **kw)
        host.driver = driver
        host._flush_memory_if_warranted = _mock.AsyncMock(return_value=False)
        return host, events

    # ------------------------------------------------------------------ session driver

    def test_filter_replayed_messages_drops_keepalive_and_keeps_last_24(self) -> None:
        from hansa.acp_host import session_driver as sd

        raw = [{"role": "user", "text": f"q{i}"} if i % 2 == 0 else {"role": "assistant", "text": f"a{i}"}
               for i in range(40)]
        raw[10:10] = [{"role": "user", "text": "[hansa cache-keepalive] Reply \".\" only."},
                      {"role": "assistant", "text": " . "}]
        raw.append({"role": "assistant", "text": "x" * 9000})
        out = sd._filter_replayed_messages(raw)
        self.assertEqual(len(out), sd.REPLAY_MAX_MESSAGES)
        self.assertFalse(any("cache-keepalive" in m["text"] or m["text"] == "." for m in out))
        self.assertLessEqual(len(out[-1]["text"]), sd.REPLAY_MAX_CHARS)
        self.assertTrue(out[-1]["text"].endswith("…"))
        # a real "." answer to the principal stays
        self.assertEqual(sd._filter_replayed_messages([{"role": "user", "text": "ok?"},
                                                       {"role": "assistant", "text": "."}])[-1]["text"], ".")

    def test_driver_load_replays_history_without_live_events(self) -> None:
        import asyncio

        events: list = []
        drv = self._driver(events)
        drv.transcript.record_principal_request("from the previous session")
        conn = _FakeConn(drv, REPLAY_FRAMES)
        drv._conn = conn

        res = asyncio.run(drv.resume_session(SID_OLD, mcp_servers=[{"name": "m", "command": "c", "args": []}],
                                             system_prompt_append="bridge"))
        self.assertEqual(events, [])  # no text/thought/tool/usage events from history
        self.assertTrue(res["resumed"])
        self.assertEqual(res["session_id"], SID_OLD)
        self.assertEqual(drv.session_id, SID_OLD)
        self.assertEqual(res["replayed_messages"], [
            {"role": "user", "text": "Plan the release"},
            {"role": "assistant", "text": "Sure, planning."},
            {"role": "user", "text": "[hansa] desk: t0001 done"},
            {"role": "assistant", "text": "Noted t0001."},
        ])
        # principal requests: only the principal's own words (not keepalive, not [hansa] posts)
        self.assertEqual(drv.transcript.principal_requests, ["Plan the release"])
        self.assertEqual([(t.tool_call_id, t.name, t.status, t.output_text) for t in drv.transcript.tool_calls],
                         [("tc-1", "read_file", "completed", "file body")])
        self.assertEqual(drv.context_used, 55_000)
        # replay never counted as a live turn
        self.assertEqual(drv._tool_calls_this_turn, 0)
        self.assertEqual(drv._in_flight_tool_calls, set())
        self.assertIsNone(drv._model_wait_since_mono)
        self.assertFalse(drv._replaying_history)
        # the resumed session keeps its own model & thought level: only mode is set
        self.assertEqual([c for c in conn.calls if c[0] == "set"], [("set", "mode", "default")])
        self.assertEqual((drv.current_model, drv.current_thought_level), ("gemini-4-hydrogen", "low"))
        load_kw = conn.calls[0][1]
        self.assertEqual(load_kw["session_id"], SID_OLD)
        self.assertEqual(load_kw["antigravity"], {"systemPrompt": {"append": "bridge"}})
        self.assertEqual([m.name for m in load_kw["mcp_servers"]], ["m"])

        # live updates after the replay stream again
        asyncio.run(drv._handle_session_update(SID_OLD, _chunk("agent_message_chunk", "live")))
        self.assertEqual([e["type"] for e in events], ["text_chunk"])

    def test_driver_resume_applies_explicit_model_and_falls_back_from_unsupported_load(self) -> None:
        import asyncio

        from acp import RequestError

        events: list = []
        drv = self._driver(events)
        conn = _FakeConn(drv, REPLAY_FRAMES, load_error=RequestError(-32601, "session/load"))
        drv._conn = conn
        res = asyncio.run(drv.resume_session(SID_OLD, model="gemini-4-neon", thought_level="high"))
        self.assertEqual([c[0] for c in conn.calls], ["load", "resume", "set", "set", "set"])
        self.assertEqual(res["replayed_messages"], [])
        self.assertEqual((drv.current_model, drv.current_thought_level), ("gemini-4-neon", "high"))

        # session not found: the agent's error propagates and the driver adopts nothing
        drv2 = self._driver(events)
        drv2._conn = _FakeConn(drv2, [], load_error=RequestError(-32002, "Session not found"))
        with self.assertRaises(RequestError) as ctx:
            asyncio.run(drv2.resume_session(SID_MISSING))
        self.assertEqual(ctx.exception.code, -32002)
        self.assertEqual(drv2.session_id, "")
        self.assertFalse(drv2._replaying_history)

        # replay_history=False: session/resume only, no replay, transcript starts empty
        drv3 = self._driver(events)
        conn3 = _FakeConn(drv3, REPLAY_FRAMES)
        drv3._conn = conn3
        res3 = asyncio.run(drv3.resume_session(SID_OLD, replay_history=False))
        self.assertEqual([c[0] for c in conn3.calls], ["resume", "set"])
        self.assertEqual(res3["replayed_messages"], [])
        self.assertEqual(drv3.session_id, SID_OLD)

    def test_driver_list_sessions_normalizes_and_degrades(self) -> None:
        import asyncio

        from acp import RequestError

        drv = self._driver([])
        drv._conn = _FakeConn(drv, [], listed=[
            {"sessionId": SID_OLD, "cwd": str(self.desk.root), "title": "Release plan",
             "updatedAt": "2026-12-01T10:00:00Z", "archived": False, "additionalDirectories": []},
            {"sessionId": "", "title": "no id"},
        ])
        self.assertEqual(asyncio.run(drv.list_sessions(cwd=self.desk.root)), [
            {"session_id": SID_OLD, "cwd": str(self.desk.root), "title": "Release plan",
             "updated_at": "2026-12-01T10:00:00Z", "archived": False}])
        drv._conn = _FakeConn(drv, [], list_error=RequestError(-32601, "session/list"))
        self.assertEqual(asyncio.run(drv.list_sessions(cwd=self.desk.root)), [])
        drv._conn = None
        self.assertEqual(asyncio.run(drv.list_sessions()), [])

    # ------------------------------------------------------------------ host

    def test_list_resumable_sessions_is_strictly_the_desks_own(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_MID, 200.0), (SID_NEW, 300.0), (SID_ARCHIVED, 400.0),
                                  (SID_MID, 250.0))
        drv = _FakeHostDriver(listed=[
            {"session_id": SID_OLD, "title": "Old plan", "updated_at": "2026-12-04T10:00:00Z", "archived": False},
            {"session_id": SID_ARCHIVED, "title": "Archived", "updated_at": "", "archived": True},
            {"session_id": SID_CLASSIFIER, "title": "classifier", "updated_at": "2026-12-05T10:00:00Z", "archived": False},
            {"session_id": SID_OTHER_DESK, "title": "elsewhere", "updated_at": "2026-12-05T11:00:00Z", "archived": False},
        ])
        drv.session_id = SID_NEW
        host, _ = self._host(drv, write_status_file=False)
        got = asyncio.run(host.list_resumable_sessions())
        ids = [s["session_id"] for s in got]
        self.assertEqual(ids, [SID_OLD, SID_NEW, SID_MID])  # newest first (agent's updatedAt, else recorded at)
        self.assertNotIn(SID_CLASSIFIER, ids)
        self.assertNotIn(SID_OTHER_DESK, ids)
        self.assertNotIn(SID_ARCHIVED, ids)
        by = {s["session_id"]: s for s in got}
        self.assertTrue(by[SID_NEW]["current"])
        self.assertFalse(by[SID_OLD]["current"])
        self.assertEqual(by[SID_OLD]["title"], "Old plan")
        self.assertTrue(by[SID_OLD]["exists_on_agent"])
        self.assertFalse(by[SID_MID]["exists_on_agent"])

        drv.listed = []  # session/list unsupported: still the desk's own, existence unknown
        got2 = asyncio.run(host.list_resumable_sessions())
        self.assertEqual([s["session_id"] for s in got2], [SID_ARCHIVED, SID_NEW, SID_MID, SID_OLD])
        self.assertIsNone(got2[0]["exists_on_agent"])

    def test_startup_resume_keeps_session_model_and_missing_falls_back_to_new(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_MID, 200.0))
        # --continue: the desk's latest, its own model & effort (no explicit override)
        drv = _FakeHostDriver()
        host, events = self._host(drv, continue_last=True, write_status_file=False)
        asyncio.run(host._open_coordinator_session())
        self.assertEqual(drv.calls[0], ("resume", SID_MID, "", "", True))
        self.assertEqual(drv.session_id, SID_MID)
        self.assertEqual((host.model, host.thought_level), ("gemini-4-hydrogen", "low"))
        self.assertEqual(len(host.replayed_history), 2)
        self.assertFalse(host.continue_last)
        self.assertEqual(host.resume_session_id, "")
        # a later open (/clear, rotation, respawn) is a fresh session, not the old id again
        asyncio.run(host._open_coordinator_session())
        self.assertEqual(drv.calls[-1][0], "new")
        self.assertEqual(host.replayed_history, [])

        # explicit --model/--effort win on resume
        drv2 = _FakeHostDriver()
        host2, _ = self._host(drv2, resume_session_id=SID_OLD, model_override="gemini-4-neon",
                              effort_override="high", write_status_file=False)
        asyncio.run(host2._open_coordinator_session())
        self.assertEqual(drv2.calls[0], ("resume", SID_OLD, "gemini-4-neon", "high", True))

        # --resume of a session agy no longer has: warning, then a new session (no crash)
        drv3 = _FakeHostDriver(missing={SID_MISSING})
        host3, events3 = self._host(drv3, resume_session_id=SID_MISSING, write_status_file=False)
        asyncio.run(host3._open_coordinator_session())
        self.assertEqual([c[0] for c in drv3.calls], ["resume", "new"])
        self.assertTrue(drv3.session_id.startswith("77777777"))
        warn = [e for e in events3 if e.get("type") == "system_log" and e.get("level") == "warn"]
        self.assertTrue(warn and SID_MISSING in warn[0]["text"] and "-32002" in warn[0]["text"])

    def test_switch_session_refuses_restores_and_switches(self) -> None:
        import asyncio

        from hansa.acp_host import runtime

        self._write_desk_sessions((SID_OLD, 100.0), (SID_MID, 200.0), (SID_NEW, 300.0), (SID_MISSING, 50.0))
        drv = _FakeHostDriver(missing={SID_MISSING})
        drv.session_id = SID_NEW
        drv.context_used = 1234
        drv.transcript.record_principal_request("current work")
        host, events = self._host(drv, write_status_file=False)

        def switch(target):
            return asyncio.run(host.switch_session(target))

        r = switch(SID_NEW)
        self.assertFalse(r["ok"])
        self.assertIn("already", r["error"])
        r = switch("11111111-aaaa")  # prefix of SID_OLD and SID_MID
        self.assertFalse(r["ok"])
        self.assertEqual(sorted(r["candidates"]), sorted([SID_OLD, SID_MID]))
        r = switch("nonsense")
        self.assertFalse(r["ok"])
        self.assertIn("no coordinator session", r["error"])
        self.assertEqual(drv.calls, [])  # nothing closed for a refused target

        # missing on the agent: error, previous session restored without replay, its transcript kept
        r = switch(SID_MISSING)
        self.assertFalse(r["ok"])
        self.assertIn("-32002", r["error"])
        self.assertIn(f"kept session {SID_NEW}", r["error"])
        self.assertEqual(drv.session_id, SID_NEW)
        self.assertEqual(drv.calls[-1], ("resume", SID_NEW, "", "", False))
        self.assertEqual(drv.transcript.principal_requests, ["current work"])
        self.assertEqual(drv.context_used, 1234)

        # last: the newest session that is not the current one
        r = switch("last")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["session_id"], SID_MID)
        self.assertEqual(r["replayed_count"], 2)
        self.assertEqual(drv.session_id, SID_MID)
        ev = [e for e in events if e.get("type") == "session_resumed"]
        self.assertEqual(ev[-1]["session_id"], SID_MID)
        self.assertEqual(len(ev[-1]["replayed_messages"]), 2)

        # a unique prefix (>= 6 characters)
        r = switch(SID_NEW[:8])
        self.assertTrue(r["ok"], r)
        self.assertEqual(drv.session_id, SID_NEW)
        # the session record is refreshed in place, never duplicated
        recs = json.loads((self.desk.state_dir / runtime.ANTIGRAVITY_SESSIONS_FILE).read_text(encoding="utf-8"))
        self.assertEqual(sorted(x["id"] for x in recs), sorted({SID_OLD, SID_MID, SID_NEW, SID_MISSING}))

        # neither target nor previous session can be resumed: a fresh session, never none
        drv.fail_resume_all = True
        r = switch(SID_OLD)
        self.assertFalse(r["ok"])
        self.assertIn("opened a new session", r["error"])
        self.assertTrue(drv.session_id.startswith("77777777"))

    def test_switch_session_waits_for_the_running_turn(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = _FakeHostDriver()
        drv.session_id = SID_NEW
        host, _ = self._host(drv, write_status_file=False)
        order: list = []

        async def run():
            await host._turn_lock.acquire()  # a turn is running
            task = asyncio.create_task(host.switch_session(SID_OLD))
            await asyncio.sleep(0.05)
            order.append(("during-turn", drv.session_id, list(drv.calls)))
            host._turn_lock.release()
            return await asyncio.wait_for(task, timeout=5)

        res = asyncio.run(run())
        self.assertEqual(order[0], ("during-turn", SID_NEW, []))
        self.assertTrue(res["ok"])
        self.assertEqual(drv.session_id, SID_OLD)

    def test_resumed_and_cleared_sessions_update_the_restart_record(self) -> None:
        import asyncio

        from hansa import up

        self._write_desk_sessions((SID_OLD, 100.0))
        self.assertEqual(up.record_coordinator(self.desk, "", ["--plain", "--resume", SID_OLD],
                                               coordinator_kind="antigravity"), "")
        rec = up.read_coordinator(self.desk)
        self.assertEqual(rec["words"], ["--plain"])
        self.assertEqual(rec["conversation"], {"id": SID_OLD, "transcript": ""})

        drv = _FakeHostDriver()
        host, _ = self._host(drv, resume_session_id=SID_OLD, write_status_file=True)
        host._hansa_status_snippet = lambda: asyncio.sleep(0, result="")
        try:
            asyncio.run(host._open_coordinator_session())
            self.assertEqual(up.read_coordinator(self.desk)["conversation"]["id"], SID_OLD)
            # /clear after a resume: a new session, and the restart record follows it
            asyncio.run(host.clear_session_with_memory_flush())
            new_sid = drv.session_id
            self.assertEqual(drv.calls[-1][0], "new")
            self.assertNotEqual(new_sid, SID_OLD)
            self.assertEqual(up.read_coordinator(self.desk)["conversation"]["id"], new_sid)
            self.assertEqual(up.restart_plan(self.desk, up.read_coordinator(self.desk))["cmd"][-2:],
                             ["--resume", new_sid])
        finally:
            host._closed = True

    # ------------------------------------------------------------------ up.py

    def test_up_records_and_restarts_the_antigravity_conversation(self) -> None:
        from hansa import up

        # no session yet: no conversation, a new one on restart
        self.assertEqual(up.record_coordinator(self.desk, "04-09", ["--plain", "--continue"],
                                               coordinator_kind="antigravity"), "")
        rec = up.read_coordinator(self.desk)
        self.assertEqual(rec["words"], ["--plain"])
        self.assertIsNone(rec["conversation"])
        plan = up.restart_plan(self.desk, rec)
        self.assertNotIn("--resume", plan["cmd"])
        self.assertNotIn("--continue", plan["cmd"])
        self.assertEqual(plan["conversation"], {"how": "new", "why": "none"})

        home = self.tmp / "agy-home"
        self.assertEqual(up.antigravity_transcript_of(str(home), SID_OLD), "")
        tr = home / ".gemini" / "antigravity-cli" / "brain" / SID_OLD / ".system_generated" / "logs" / "transcript.jsonl"
        tr.parent.mkdir(parents=True)
        tr.write_text("{}\n", encoding="utf-8")
        self.assertEqual(up.antigravity_transcript_of(str(home), SID_OLD), str(tr))
        self.assertEqual(up.antigravity_transcript_of(str(home), "../../etc"), "")

        # only the recorded, running Antigravity session, and only a conversation id
        up.record_antigravity_conversation(self.desk, os.getpid() + 999_999, SID_OLD, home=str(home))
        self.assertIsNone(up.read_coordinator(self.desk)["conversation"])
        up.record_antigravity_conversation(self.desk, os.getpid(), "coord-sess-1", home=str(home))
        self.assertIsNone(up.read_coordinator(self.desk)["conversation"])
        up.record_antigravity_conversation(self.desk, os.getpid(), SID_OLD, home=str(home))
        rec = up.read_coordinator(self.desk)
        self.assertEqual(rec["conversation"], {"id": SID_OLD, "transcript": str(tr)})
        plan = up.restart_plan(self.desk, rec)
        self.assertEqual(plan["conversation"], {"how": "resume", "id": SID_OLD})
        self.assertIn("--clear-daily", plan["cmd"])
        self.assertEqual(plan["cmd"][-3:], ["--plain", "--resume", SID_OLD])
        # its transcript gone: a new conversation
        tr.unlink()
        self.assertEqual(up.restart_plan(self.desk, rec)["conversation"]["how"], "new")
        self.assertNotIn("--resume", up.restart_plan(self.desk, rec)["cmd"])
        # an older Claude-kind record keeps its own behaviour
        self.assertEqual(up.restart_plan(self.desk, {**rec, "coordinator_kind": "x", "conversation": None})["cmd"][-1],
                         "--plain")

    # ------------------------------------------------------------------ cli.py

    def test_cli_parses_continue_and_resume(self) -> None:
        from hansa import cli

        p = cli._parse_antigravity_coordinator_args
        for words in (["-c"], ["--continue"], ["-r"], ["--resume"], ["--resume", "--plain"], ["-r", "-p", "hi"]):
            got = p(words)
            self.assertTrue(got["continue_last"], words)
            self.assertEqual(got["resume"], "", words)
        for words in (["-r", SID_OLD], ["--resume", SID_OLD], [f"--resume={SID_OLD}"], ["-c", "--resume", SID_OLD],
                      ["--resume", SID_OLD, "--continue"]):
            got = p(words)
            self.assertEqual(got["resume"], SID_OLD, words)
            self.assertFalse(got["continue_last"], words)
        with self.assertRaises(SystemExit) as ctx:
            p(["--resume="])
        self.assertIn("--resume", str(ctx.exception))
        got = p(["-p", "hi", "--resume", SID_OLD])
        self.assertTrue(got["print"])
        self.assertEqual((got["prompt"], got["resume"]), ("hi", SID_OLD))
        got = p(["--plain", "--model", "gemini-4-neon"])
        self.assertEqual((got["resume"], got["continue_last"], got["plain"]), ("", False, True))

    # ------------------------------------------------------------------ tui.py

    def test_tui_resume_slash_command(self) -> None:
        import asyncio

        from hansa.acp_host import tui

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = _FakeHostDriver(listed=[{"session_id": SID_OLD, "title": "Release plan", "updated_at": "", "archived": False}])
        drv.session_id = SID_NEW
        host, _ = self._host(drv, write_status_file=False)

        def run(line):
            out: list = []
            self.assertFalse(asyncio.run(tui._handle_slash_command(host, line, out.append)))
            return "\n".join(out)

        listing = run("/resume")
        self.assertIn(SID_OLD, listing)
        self.assertIn("Release plan", listing)
        self.assertIn(f"{SID_NEW}", listing)
        self.assertIn("[current]", listing)
        self.assertIn("Not switched", run(f"/resume {SID_NEW}"))
        resumed = run("/resume last")
        self.assertIn(f"Resumed session {SID_OLD}", resumed)
        self.assertIn("you> Plan the release", resumed)
        self.assertEqual(drv.session_id, SID_OLD)
        self.assertIn("/resume", run("/help"))


if __name__ == "__main__":
    unittest.main()
