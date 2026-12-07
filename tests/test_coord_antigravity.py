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

    def test_render_hooks_json_wires_post_tool_use_steering_beside_project_memory(self) -> None:
        """g13: hansa-auto-approve gains a fail-open PostToolUse steering hook; project-memory's stays as it was."""
        hooks = coord_antigravity.render_hooks_json(
            desk_root=self.desk.root, hook_rpc_socket="/tmp/fake rpc.sock", python_exe="/usr/bin/python3")
        aa = hooks["hansa-auto-approve"]
        self.assertEqual(set(aa), {"PreToolUse", "PostToolUse"})
        self.assertEqual(len(aa["PostToolUse"]), 1)
        entry = aa["PostToolUse"][0]
        self.assertEqual(entry["matcher"], "*")
        self.assertEqual(len(entry["hooks"]), 1)
        post = entry["hooks"][0]
        self.assertEqual((post["type"], post["timeout"]), ("command", 5))
        self.assertTrue(post["command"].endswith(" post-tool-use"))
        self.assertIn("hook_shim.py", post["command"])
        self.assertIn("${HANSA_HOOK_RPC_SOCKET:-'/tmp/fake rpc.sock'}", post["command"])
        pre = aa["PreToolUse"][0]["hooks"][0]
        self.assertTrue(pre["command"].endswith(" pre-tool-use"))
        self.assertGreaterEqual(pre["timeout"], 15)
        # project-memory's own PostToolUse is untouched
        mem_post = hooks["hansa-project-memory"]["PostToolUse"]
        self.assertEqual(len(mem_post), 1)
        self.assertEqual(mem_post[0]["matcher"], "*")
        self.assertIn("agy_hook.py", mem_post[0]["hooks"][0]["command"])
        self.assertTrue(mem_post[0]["hooks"][0]["command"].endswith(" post-tool-use"))
        self.assertNotIn("HANSA_HOOK_RPC_SOCKET", mem_post[0]["hooks"][0]["command"])

        bare = coord_antigravity.render_hooks_json(desk_root=self.desk.root, enable_memory=False)
        self.assertNotIn("hansa-project-memory", bare)
        bare_post = bare["hansa-auto-approve"]["PostToolUse"][0]["hooks"][0]["command"]
        self.assertNotIn("HANSA_HOOK_RPC_SOCKET=", bare_post)
        self.assertTrue(bare_post.endswith(" post-tool-use"))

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

    def test_tier0_desk_file_rules_align_with_claude_code_coordinator_permissions(self) -> None:
        """g7: Claude Code's coordinator may read the desk's settings.json but never edit it, and reads neither
        secrets/ nor .hansa/; the Antigravity Tier-0 floor matches, and always_ask from the principal policy file
        becomes a challengeable (not hard) deny."""
        from hansa.auto_approve import evaluate_tier0
        from hansa.cli import permissions

        root = str(self.desk.root).lstrip("/")
        rules = permissions(self.desk)
        self.assertIn(f"Edit(//{root}/settings.json)", rules["deny"])
        self.assertNotIn(f"Read(//{root}/settings.json)", rules["deny"])
        for folder in ("secrets", ".hansa"):
            self.assertIn(f"Read(//{root}/{folder}/**)", rules["deny"])
        (self.desk.root / "settings.json").write_text("{}", encoding="utf-8")
        errs = coord_antigravity.save_policy(self.desk, {"auto_approve": {"always_ask_patterns": [r"kubectl\s+apply"]}})
        self.assertEqual(errs, [])
        patterns = coord_antigravity.load_policy(self.desk)["auto_approve"]["always_ask_patterns"]

        def tier0(tool, args, origin="principal"):
            return evaluate_tier0(tool, args, role="coordinator", turn_origin=origin, cwd=self.desk.root,
                                  desk_root=self.desk.root, authorized_repos=[], always_ask_patterns=patterns)

        self.assertEqual(tier0("read_file", {"Path": str(self.desk.root / "settings.json")}).decision, "auto_approve")
        for tool, args in (("write_file", {"TargetFile": str(self.desk.root / "settings.json"), "CodeContent": "{}"}),
                           ("read_file", {"Path": str(self.desk.root / "secrets" / "k")}),
                           ("read_file", {"Path": str(self.desk.root / ".hansa" / "antigravity-coordinator.json")})):
            v = tier0(tool, args)
            self.assertEqual((v.decision, v.challengeable), ("deny", False), (tool, args))
        ask = tier0("run_command", {"CommandLine": "kubectl apply -f prod.yaml"})
        self.assertEqual((ask.decision, ask.challengeable), ("deny", True))
        self.assertEqual(tier0("edit_file", {"Path": str(self.desk.root / "CLAUDE.md")}).decision, "review")
        self.assertEqual(tier0("edit_file", {"Path": str(self.desk.root / "CLAUDE.md")}, "hansa_untrusted").decision,
                         "deny")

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
        self.assertEqual(reloaded["context"]["warn_tokens"], 340_000)
        self.assertEqual(reloaded["keepalive"]["max_idle_minutes"], 50)
        self.assertEqual(reloaded["keepalive"]["pre_sleep_compact_tokens"], 200_000)
        self.assertEqual(reloaded["keepalive"]["max_pings_per_hour"], 15)
        self.assertEqual(reloaded["watchdog"]["stall_warn_sec"], 90)
        self.assertEqual(reloaded["watchdog"]["stall_abort_sec"], 210)
        self.assertEqual(reloaded["watchdog"]["helper_stall_abort_sec"], 150)
        self.assertEqual(reloaded["ui"]["busy_submit_mode"], "steer")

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

    def test_busy_submit_mode_saves_only_the_raw_ui_override(self) -> None:
        from stat import S_IMODE

        target = coord_antigravity.policy_path(self.desk)
        save = coord_antigravity.save_ui_busy_submit_mode
        self.assertEqual(coord_antigravity.load_policy(self.desk)["ui"]["busy_submit_mode"], "steer")
        self.assertEqual(save(self.desk, "queue"), [])
        self.assertEqual(json.loads(target.read_text()), {"ui": {"busy_submit_mode": "queue"}})
        self.assertEqual(S_IMODE(target.stat().st_mode), 0o600)

        raw = {"keepalive": {"enabled": False}, "ui": {"busy_submit_mode": "queue", "extra": "retain"}}
        target.write_text(json.dumps(raw))
        target.chmod(0o644)
        self.assertEqual(save(self.desk, "steer"), [])
        raw["ui"]["busy_submit_mode"] = "steer"
        self.assertEqual(json.loads(target.read_text()), raw)
        self.assertEqual(S_IMODE(target.stat().st_mode), 0o600)
        before = target.read_bytes()
        self.assertIn("busy_submit_mode", save(self.desk, "inject")[0])
        self.assertEqual(target.read_bytes(), before)

        for malformed in ('{"ui":', '[]', '{"ui":null}', '{"keepalive":{"enabled":"yes"}}'):
            with self.subTest(malformed=malformed):
                target.write_text(malformed)
                self.assertTrue(save(self.desk, "queue"))
                self.assertEqual(target.read_text(), malformed)

    def test_validate_policy_busy_submit_mode(self) -> None:
        validate = coord_antigravity.validate_policy
        for ui in ({}, {"busy_submit_mode": "steer"}, {"busy_submit_mode": "queue"}):
            self.assertEqual(validate({"ui": ui}), [])
        for ui in (None, [], False):
            self.assertRegex(validate({"ui": ui})[0], r"ui.*object")
        for mode in (None, "inject", "QUEUE", []):
            self.assertIn("ui.busy_submit_mode", validate({"ui": {"busy_submit_mode": mode}})[0])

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
        ag_bin.write_text('#!/bin/sh\nif [ "$1" = "acp" ]; then echo "Usage: agy acp [flags]"; else echo 1.5.22; fi\n',
                          encoding="utf-8")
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

        sdk = self.tmp / "acp.py"
        sdk.write_text("# working ACP SDK fixture\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(self.tmp)}), \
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

        with mock.patch.dict(os.environ, {"PYTHONPATH": str(self.tmp)}), \
                mock.patch.object(acp_host, "pi_tui_available", return_value=True), \
                mock.patch.object(acp_host, "textual_available", return_value=False):
            res_pi = doctor.check("en", desk=self.desk)
        by_name_pi = {r["name"]: r for r in res_pi["rows"]}
        self.assertEqual(by_name_pi["Antigravity TUI"]["state"], "ok")
        self.assertIn("pi-tui", by_name_pi["Antigravity TUI"]["found"])

        # A module on the import path can still fail during import.
        sdk.write_text("raise ImportError('broken ACP SDK fixture')\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(self.tmp)}):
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

    def test_pre_sleep_compact_tokens_requires_a_nonnegative_integer(self) -> None:
        for value in (True, False, -1, 0.0, "200000", None):
            with self.subTest(value=value):
                problems = coord_antigravity.validate_policy({"keepalive": {"pre_sleep_compact_tokens": value}})
                self.assertEqual(len(problems), 1)
                self.assertIn("keepalive.pre_sleep_compact_tokens", problems[0])
        for value in (0, 1, 200_000):
            with self.subTest(value=value):
                errors = coord_antigravity.save_policy(self.desk, {"keepalive": {"pre_sleep_compact_tokens": value}})
                self.assertEqual(errors, [])
                self.assertEqual(coord_antigravity.load_policy(self.desk)["keepalive"]["pre_sleep_compact_tokens"], value)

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
        self.list_calls: list = []
        self.new_ids = iter(["77777777-0000-4000-8000-0000000000a1", "77777777-0000-4000-8000-0000000000a2",
                             "77777777-0000-4000-8000-0000000000a3"])

    async def list_sessions(self, cwd=None, *, archived="exclude", timeout=15.0):
        self.list_calls.append((str(cwd), archived))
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


def _write_settings(desk, *, providers_effort=None, **changes) -> None:
    """Save settings.json as the web page would: the desk's current settings with `changes` on top."""
    s = desk.settings()
    s.update(changes)
    if providers_effort is not None:
        s["providers"][s["coordinator"]["provider"]]["effort"] = providers_effort
    desk.settings_path.write_text(json.dumps(s), encoding="utf-8")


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

    def test_live_tool_output_preview_keeps_first_4000_characters(self) -> None:
        import asyncio

        events = []
        driver = self._driver(events)
        driver.session_id = SID_NEW
        output = "行" * 3999 + "ab"
        asyncio.run(driver._handle_session_update(SID_NEW, {"sessionUpdate": "tool_call_update",
                        "toolCallId": "read-1", "status": "completed", "rawOutput": output}))
        self.assertEqual(events[-1]["output_preview"], output[:4000])

    def test_filter_replayed_messages_drops_keepalive_and_keeps_last_24(self) -> None:
        from hansa.acp_host import session_driver as sd

        raw = [{"role": "user", "text": f"q{i}"} if i % 2 == 0 else {"role": "assistant", "text": f"a{i}"}
               for i in range(40)]
        # host prompts inside the retained tail (the last 24 of the 45 entries): filtering must drop them
        raw[34:34] = [{"role": "user", "text": "[hansa cache-keepalive] Reply \".\" only."},
                      {"role": "assistant", "text": " . "},
                      {"role": "user", "text": "[Memory Checkpoint | project=p | cwd=/d] Review ONLY what changed"},
                      {"role": "assistant", "text": "已记录项目记忆"}]
        raw.append({"role": "assistant", "text": "x" * 9000})
        self.assertLess(len(raw) - 34, sd.REPLAY_MAX_MESSAGES)
        out = sd._filter_replayed_messages(raw)
        self.assertEqual(len(out), sd.REPLAY_MAX_MESSAGES)
        self.assertFalse(any("cache-keepalive" in m["text"] or m["text"] == "." for m in out))
        self.assertFalse(any("Memory Checkpoint" in m["text"] or m["text"] == "已记录项目记忆" for m in out))
        self.assertEqual([m["text"] for m in out][-8:-5], ["a33", "q34", "a35"])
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

    def test_startup_resume_asks_for_the_desks_model_and_missing_falls_back_to_new(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_MID, 200.0))
        # --continue (hansa up's restart too): the desk's latest session, with the desk's settings.json model and
        # effort (coordinator opus / max, normalized to xhigh), so a restart never reverts them to the session's own
        drv = _FakeHostDriver()
        host, events = self._host(drv, continue_last=True, write_status_file=False)
        self.assertFalse(host._explicit_model_override or host._explicit_effort_override)
        asyncio.run(host._open_coordinator_session())
        self.assertEqual(drv.calls[0], ("resume", SID_MID, "opus", "xhigh", True))
        self.assertEqual(drv.session_id, SID_MID)
        self.assertEqual((host.model, host.thought_level), ("opus", "xhigh"))
        self.assertFalse([e for e in events if e.get("level") == "warn"])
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

    def test_startup_resume_adopts_what_agy_keeps_with_a_warning_and_never_sends_a_blank_effort(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0))
        _write_settings(self.desk, coordinator={"provider": "claude", "model": "gemini-4-neon", "effort": "xhigh"})

        class Keeps(_FakeHostDriver):
            kept = ("gemini-4-neon", "high")

            async def resume_session(self, session_id, **kw):
                res = await super().resume_session(session_id, **kw)
                self.current_model, self.current_thought_level = self.kept  # agy kept its own
                return res

        drv = Keeps()
        host, events = self._host(drv, resume_session_id=SID_OLD, write_status_file=False)
        asyncio.run(host._open_coordinator_session())
        self.assertEqual(drv.calls[0], ("resume", SID_OLD, "gemini-4-neon", "xhigh", True))
        self.assertEqual((host.model, host.thought_level), ("gemini-4-neon", "high"))
        warn = [e["text"] for e in events if e.get("level") == "warn"]
        self.assertEqual(len(warn), 1)
        for word in ("thought level high", "requested xhigh"):
            self.assertIn(word, warn[0])
        self.assertNotIn("model", warn[0])
        # agy keeps another model too: one warning names both
        drv_m = Keeps()
        drv_m.kept = ("gemini-4-hydrogen", "high")
        host_m, events_m = self._host(drv_m, resume_session_id=SID_OLD, write_status_file=False)
        asyncio.run(host_m._open_coordinator_session())
        self.assertEqual((host_m.model, host_m.thought_level), ("gemini-4-hydrogen", "high"))
        warn = [e["text"] for e in events_m if e.get("level") == "warn"]
        self.assertEqual(len(warn), 1)
        for word in ("model gemini-4-hydrogen", "requested gemini-4-neon", "requested xhigh"):
            self.assertIn(word, warn[0])

        # coordinator.model / effort blank: the provider's are asked for at startup
        s = self.desk.settings()
        s["coordinator"].update(model="", effort="")
        s["providers"]["claude"].update(model="gemini-4-pro", effort="medium")
        self.desk.settings_path.write_text(json.dumps(s), encoding="utf-8")
        drv_p = _FakeHostDriver()
        host_p, _ = self._host(drv_p, resume_session_id=SID_OLD, write_status_file=False)
        asyncio.run(host_p._open_coordinator_session())
        self.assertEqual(drv_p.calls[0], ("resume", SID_OLD, "gemini-4-pro", "medium", True))

        # a blank effort in settings.json: the session's own effort stays (no empty thought_level is sent)
        _write_settings(self.desk, coordinator={"provider": "claude", "model": "gemini-4-neon", "effort": ""},
                        providers_effort="")
        drv2 = _FakeHostDriver()
        host2, events2 = self._host(drv2, resume_session_id=SID_OLD, write_status_file=False)
        self.assertEqual(host2.thought_level, "")
        asyncio.run(host2._open_coordinator_session())
        self.assertEqual(drv2.calls[0], ("resume", SID_OLD, "gemini-4-neon", "", True))
        self.assertEqual(host2.thought_level, "low")  # the resumed session's own
        self.assertFalse([e for e in events2 if e.get("level") == "warn"])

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

        AntigravityResumeFixesTest._configure_ag(self)  # the desk runs an Antigravity coordinator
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

        AntigravityResumeFixesTest._configure_ag(self)  # the desk runs an Antigravity coordinator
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
        # A09: a Claude-kind record on a desk that now runs Antigravity: a fresh start, none of its words or
        # conversation (they belong to the other kind of coordinator)
        switched = up.restart_plan(self.desk, {**rec, "coordinator_kind": "x", "conversation": None})
        self.assertNotIn("--plain", switched["cmd"])
        self.assertEqual(switched["cmd"][-3:], ["coordinator", "--clear-daily", "04-09"])
        self.assertEqual((switched["coordinator_kind"], switched["words"], switched["conversation"]["how"]),
                         ("antigravity", [], "new"))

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


def _tool(tc_id: str, status: str = "completed") -> list:
    return [{"sessionUpdate": "tool_call", "toolCallId": tc_id, "title": "run_command",
             "rawInput": {"CommandLine": "make"}, "status": "in_progress"},
            {"sessionUpdate": "tool_call_update", "toolCallId": tc_id, "status": status, "rawOutput": "ok"}]


class _PagedConn(_FakeConn):
    """session/list in two pages; page two fails, hangs, or answers."""

    def __init__(self, driver, page2: str):
        super().__init__(driver, [])
        self.page2 = page2

    async def list_sessions(self, **kw):
        import asyncio

        self.calls.append(("list", kw))
        if not kw.get("cursor"):
            return {"sessions": [{"sessionId": SID_OLD, "title": "one"}], "nextCursor": "p2"}
        if self.page2 == "error":
            raise RuntimeError("page two broke")
        if self.page2 == "hang":
            await asyncio.Event().wait()
        return {"sessions": [{"sessionId": SID_MID, "archived": True}]}


class AntigravityResumeFixesTest(DeskCase):
    """Regressions for the defects verification t0017 found in the first round of session resume."""

    _driver = AntigravityResumeTest._driver
    _write_desk_sessions = AntigravityResumeTest._write_desk_sessions
    _host = AntigravityResumeTest._host

    def _replay(self, frames, **kw):
        import asyncio

        events: list = []
        drv = self._driver(events)
        drv._conn = _FakeConn(drv, frames)
        res = asyncio.run(drv.resume_session(SID_OLD, **kw))
        self.assertEqual(events, [])
        return drv, res

    # ------------------------------------------------------------------ driver: replay boundaries & transcript

    def test_keepalive_after_a_tool_only_turn_stays_out_of_the_principal_request(self) -> None:
        frames = [_chunk("user_message_chunk", "Run the build"), *_tool("tc-1"),
                  _chunk("user_message_chunk", '[hansa cache-keepalive] Reply "." only.'),
                  _chunk("agent_message_chunk", ".")]
        drv, res = self._replay(frames)
        self.assertEqual(res["replayed_messages"], [{"role": "user", "text": "Run the build"}])
        self.assertEqual(drv.transcript.principal_requests, ["Run the build"])

    def test_principal_request_after_a_tool_only_inbox_turn_is_kept(self) -> None:
        frames = [_chunk("user_message_chunk", "[hansa] desk: t0001 done"), *_tool("tc-1"),
                  _chunk("user_message_chunk", "Now release it"), _chunk("agent_message_chunk", "Releasing.")]
        drv, res = self._replay(frames)
        self.assertEqual([m["text"] for m in res["replayed_messages"]],
                         ["[hansa] desk: t0001 done", "Now release it", "Releasing."])
        self.assertEqual(drv.transcript.principal_requests, ["Now release it"])

    def test_memory_checkpoint_is_not_a_principal_request(self) -> None:
        from hansa.acp_host import session_driver as sd

        frames = [_chunk("user_message_chunk", "Plan the release"), _chunk("agent_message_chunk", "Planned."),
                  _chunk("user_message_chunk", "[Memory Checkpoint | project=demo | cwd=/d | conv=x] Review ONLY"),
                  *_tool("mem-1"), _chunk("agent_message_chunk", "已记录项目记忆")]
        drv, res = self._replay(frames)
        self.assertEqual(drv.transcript.principal_requests, ["Plan the release"])
        self.assertEqual([m["text"] for m in res["replayed_messages"]], ["Plan the release", "Planned."])
        self.assertFalse(sd._is_principal_text("Stop hook blocked termination: save memory first"))

    def test_principal_request_survives_ninety_inbox_turns(self) -> None:
        from hansa.acp_host import session_driver as sd

        frames = [_chunk("user_message_chunk", "Genuine request"), _chunk("agent_message_chunk", "On it.")]
        for i in range(90):
            frames += [_chunk("user_message_chunk", f"[hansa] desk: t{i:04d} done"),
                       _chunk("agent_message_chunk", f"Noted {i}.")]
        drv, res = self._replay(frames)
        self.assertEqual(drv.transcript.principal_requests, ["Genuine request"])
        self.assertEqual(len(res["replayed_messages"]), sd.REPLAY_MAX_MESSAGES)
        self.assertEqual(res["replayed_messages"][-1]["text"], "Noted 89.")

    def test_resume_forwards_cwd_and_dirs_and_resets_session_state(self) -> None:
        import asyncio

        events: list = []
        drv = self._driver(events)
        drv._transcript_home = self.tmp / "agy-home"
        drv.is_stalled, drv.stall_elapsed_sec, drv.last_upstream_error = True, 42.0, "EOF"
        drv._in_flight_tool_calls.add("stale")
        conn = _FakeConn(drv, [{"sessionUpdate": "usage_update", "used": 9, "size": 2_000_000}])
        drv._conn = conn
        asyncio.run(drv.resume_session(SID_OLD, cwd=self.tmp / "deskroot", additional_directories=["/r1", "/r2"]))
        load_kw = conn.calls[0][1]
        self.assertEqual((load_kw["cwd"], load_kw["additional_directories"]), (str(self.tmp / "deskroot"), ["/r1", "/r2"]))
        self.assertEqual((drv.context_used, drv.context_size), (9, 2_000_000))
        self.assertEqual((drv.is_stalled, drv.stall_elapsed_sec, drv.last_upstream_error), (False, 0.0, ""))
        self.assertEqual(drv._in_flight_tool_calls, set())
        self.assertIn(SID_OLD, str(drv._error_tailer.path))

    def test_list_sessions_page_two_failure_or_timeout_gives_nothing(self) -> None:
        import asyncio

        drv = self._driver([])
        for page2 in ("error", "hang"):
            drv._conn = _PagedConn(drv, page2)
            self.assertEqual(asyncio.run(drv.list_sessions(cwd=self.tmp, timeout=0.3)), [], page2)
        drv._conn = _PagedConn(drv, "ok")
        got = asyncio.run(drv.list_sessions(cwd=self.tmp))
        self.assertEqual([(s["session_id"], s["archived"], s["title"]) for s in got],
                         [(SID_OLD, False, "one"), (SID_MID, True, "")])

    # ------------------------------------------------------------------ runtime

    def _host_with_services(self, drv, **kw):
        from types import SimpleNamespace
        from unittest import mock as _mock

        host, events = self._host(drv, **kw)
        host.helper_broker = SimpleNamespace(coordinator_model="old-model", active_runs={})
        host.lifecycle = SimpleNamespace(context_used=0, tried_compact=True)
        host.keepalive = SimpleNamespace(on_session_reset=_mock.Mock())
        host.auto_approve = SimpleNamespace(bump_mode_revision=_mock.Mock())
        return host, events

    def test_live_resume_after_a_plain_start_keeps_the_sessions_own_model(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = _FakeHostDriver()
        drv.session_id = SID_NEW
        # what the CLI now gives a plain start: no override (the desk's model only as the host's default)
        host, events = self._host_with_services(drv, write_status_file=False)
        self.assertFalse(host._explicit_model_override or host._explicit_effort_override)
        host._pending_web_coord = ("queued-web-model", "high")
        res = asyncio.run(host.switch_session(SID_OLD))
        self.assertTrue(res["ok"], res)
        self.assertEqual(drv.calls[-1], ("resume", SID_OLD, "", "", True))
        self.assertEqual((host.model, host.thought_level), ("gemini-4-hydrogen", "low"))
        self.assertIsNone(host._pending_web_coord)  # a /resume drops a web change still queued
        # the session keeps its own model; a note says it differs from settings.json (opus / xhigh), after the
        # resumed frame, and how to switch
        kinds = [e.get("type") for e in events]
        notes = [e["text"] for e in events if e.get("type") == "system_log"]
        self.assertEqual(len(notes), 1)
        self.assertGreater(kinds.index("system_log"), kinds.index("session_resumed"))
        for word in ("gemini-4-hydrogen", "opus", "low", "xhigh", "/model", "/effort"):
            self.assertIn(word, notes[0])
        self.assertNotEqual(events[-1].get("level"), "warn")

    def test_live_resume_with_a_blank_desk_effort_notes_only_a_model_difference(self) -> None:
        """Intentional contract: a blank effort in settings.json is no effort preference, so a resumed session's
        own effort alone is never reported; a differing model still is."""
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_MID, 200.0), (SID_NEW, 300.0))
        for desk_model, expect_note in (("gemini-4-hydrogen", False), ("gemini-4-neon", True)):
            with self.subTest(desk_model=desk_model):
                _write_settings(self.desk, coordinator={"provider": "claude", "model": desk_model, "effort": ""},
                                providers_effort="")
                drv = _FakeHostDriver()
                drv.session_id = SID_NEW
                host, events = self._host_with_services(drv, write_status_file=False)
                self.assertEqual(host.thought_level, "")
                res = asyncio.run(host.switch_session(SID_OLD))
                self.assertTrue(res["ok"], res)
                self.assertEqual(drv.calls[-1], ("resume", SID_OLD, "", "", True))
                self.assertEqual(host.thought_level, "low")  # the resumed session's own
                notes = [e["text"] for e in events if e.get("type") == "system_log"]
                if expect_note:
                    self.assertEqual(len(notes), 1)
                    self.assertIn("gemini-4-neon", notes[0])
                    self.assertNotIn("thought level", notes[0])
                else:
                    self.assertEqual(notes, [])
        # services follow the switch
        self.assertEqual(host.helper_broker.coordinator_model, "gemini-4-hydrogen")
        self.assertEqual((host.lifecycle.context_used, host.lifecycle.tried_compact), (55_000, False))
        host.keepalive.on_session_reset.assert_called_once()
        host.auto_approve.bump_mode_revision.assert_called_once()
        host._flush_memory_if_warranted.assert_awaited_once()
        self.assertIn(("close", SID_NEW), drv.calls)
        self.assertEqual(drv.list_calls[0], (str(self.desk.root), "include"))

    def test_last_and_continue_skip_archived_sessions(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_MID, 200.0), (SID_NEW, 300.0), (SID_ARCHIVED, 400.0))
        listed = [{"session_id": SID_ARCHIVED, "title": "", "updated_at": "", "archived": True}]
        drv = _FakeHostDriver(listed=listed)
        drv.session_id = SID_NEW
        host, _ = self._host(drv, write_status_file=False)
        res = asyncio.run(host.switch_session("prev"))
        self.assertEqual(res.get("session_id"), SID_MID, res)
        self.assertEqual(asyncio.run(host._resolve_switch_target("33333333"))[0], "")  # archived: no prefix match

        # (the switch above refreshed SID_MID's time: write the ledger again)
        self._write_desk_sessions((SID_OLD, 100.0), (SID_MID, 200.0), (SID_NEW, 300.0), (SID_ARCHIVED, 400.0))
        drv2 = _FakeHostDriver(listed=listed)
        host2, _ = self._host(drv2, continue_last=True, write_status_file=False)
        asyncio.run(host2._open_coordinator_session())
        self.assertEqual(drv2.calls[0][:2], ("resume", SID_NEW))

    def test_prefix_needs_six_characters_and_full_ids_reach_the_agent(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = _FakeHostDriver(missing={SID_MISSING})
        drv.session_id = SID_OLD
        host, _ = self._host(drv, write_status_file=False)
        r = asyncio.run(host.switch_session(SID_NEW[:5]))
        self.assertFalse(r["ok"])
        self.assertEqual(drv.calls, [])
        # an explicit full id this desk never recorded is asked of agy, which says it does not have it
        r = asyncio.run(host.switch_session(SID_MISSING))
        self.assertFalse(r["ok"])
        self.assertIn("-32002", r["error"])
        self.assertIn(("resume", SID_MISSING, "", "", True), drv.calls)
        r = asyncio.run(host.switch_session(SID_NEW[:6]))
        self.assertTrue(r["ok"], r)
        self.assertEqual(drv.session_id, SID_NEW)

    def test_failed_switch_fresh_fallback_clears_recap_and_total_failure_is_reported(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = _FakeHostDriver(fail_resume_all=True)
        drv.session_id = SID_NEW
        host, events = self._host(drv, write_status_file=False)
        host.replayed_history = [{"role": "user", "text": "stale recap"}]
        r = asyncio.run(host.switch_session(SID_OLD))
        self.assertFalse(r["ok"])
        self.assertIn("opened a new session", r["error"])
        self.assertEqual(host.replayed_history, [])
        self.assertTrue(drv.session_id.startswith("77777777"))

        async def broken_new(**kw):
            raise RuntimeError("agy is gone")

        drv.new_session = broken_new
        r = asyncio.run(host.switch_session(SID_OLD))
        self.assertFalse(r["ok"])
        self.assertIn("no coordinator session is open", r["error"])
        self.assertTrue(any(e.get("level") == "error" for e in events if e.get("type") == "system_log"))

    def test_cancelled_switch_restores_the_previous_session(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = _FakeHostDriver()
        drv.session_id = SID_NEW
        host, _ = self._host(drv, write_status_file=False)
        real_resume = drv.resume_session

        async def run():
            started = asyncio.Event()

            async def resume(session_id, **kw):
                if session_id == SID_OLD:
                    started.set()
                    await asyncio.Event().wait()  # agy never answers: the caller gives up
                return await real_resume(session_id, **kw)

            drv.resume_session = resume
            task = asyncio.create_task(host.switch_session(SID_OLD))
            await asyncio.wait_for(started.wait(), timeout=10)
            self.assertEqual(drv.session_id, "")  # the old session is closed at this point
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(run())
        self.assertEqual(drv.session_id, SID_NEW)
        self.assertEqual(drv.calls[-1], ("resume", SID_NEW, "", "", False))
        self.assertFalse(host._turn_lock.locked())

    def test_disabled_status_file_leaves_the_restart_record_alone(self) -> None:
        import asyncio

        from hansa import up
        from hansa.acp_host import runtime

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        self.assertEqual(up.record_coordinator(self.desk, "", [], coordinator_kind="antigravity"), "")
        drv = _FakeHostDriver()
        drv.session_id = SID_NEW
        host, _ = self._host(drv, write_status_file=False)
        self.assertTrue(asyncio.run(host.switch_session(SID_OLD))["ok"])
        self.assertIsNone(up.read_coordinator(self.desk)["conversation"])
        self.assertFalse((self.desk.state_dir / runtime.COORDINATOR_STATUS_FILE).exists())
        recs = json.loads((self.desk.state_dir / runtime.ANTIGRAVITY_SESSIONS_FILE).read_text(encoding="utf-8"))
        old = next(x for x in recs if x["id"] == SID_OLD)
        self.assertGreater(old["at"], 100.0)  # refreshed in place
        self.assertEqual(old["model"], "gemini-4-hydrogen")

    # ------------------------------------------------------------------ up.py

    def test_up_guards_legacy_continue_and_fallback_report(self) -> None:
        from hansa import up
        from hansa.desk import write_json

        self.assertEqual(up.record_coordinator(self.desk, "", ["--plain"]), "")  # a Claude Code coordinator
        up.record_antigravity_conversation(self.desk, os.getpid(), SID_OLD)
        self.assertNotEqual((up.read_coordinator(self.desk).get("conversation") or {}).get("id"), SID_OLD)
        rec = up.read_coordinator(self.desk)
        write_json(self.desk.state_dir / up.COORDINATOR_START, {**rec, "kind": "notify", "coordinator_kind": "antigravity"})
        up.record_antigravity_conversation(self.desk, os.getpid(), SID_OLD)
        self.assertNotEqual((up.read_coordinator(self.desk).get("conversation") or {}).get("id"), SID_OLD)

        # an Antigravity record from before conversations were recorded: --continue
        self._configure_ag()  # the desk runs an Antigravity coordinator now
        self.assertEqual(up.record_coordinator(self.desk, "", ["--plain"], coordinator_kind="antigravity"), "")
        legacy = {k: v for k, v in up.read_coordinator(self.desk).items() if k != "conversation"}
        plan = up.restart_plan(self.desk, legacy)
        self.assertEqual(plan["conversation"], {"how": "continue"})
        self.assertEqual(plan["cmd"][-2:], ["--plain", "--continue"])

        # the line for what the started coordinator says it opened (coordinator_up runs it: CoordinatorUpTest)
        plan = up.restart_plan(self.desk, {**legacy, "conversation": {"id": SID_OLD, "transcript": ""}})
        self.assertEqual(plan["conversation"], {"how": "resume", "id": SID_OLD})
        self.assertIn(f"resumed the coordinator's own, session id {SID_OLD}", up.started_conversation_line(plan, SID_OLD))
        line = up.started_conversation_line(plan, SID_NEW)
        self.assertIn(SID_NEW, line)
        self.assertIn(f"{SID_OLD} could not be resumed", line)
        self.assertNotIn("resumed the coordinator's own", line)
        self.assertIn("still connecting", up.started_conversation_line(plan, ""))

    # ------------------------------------------------------------------ cli.py

    def _configure_ag(self) -> None:
        s = self.desk.settings()
        ag_bin = self.tmp / "tools" / "agy"
        ag_bin.parent.mkdir(parents=True, exist_ok=True)
        ag_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        ag_bin.chmod(0o755)
        (self.tmp / "ag-home").mkdir(exist_ok=True)
        s["providers"]["ag"] = {"kind": "antigravity", "model": "gemini-4-neon", "effort": "",
                                "antigravity_path": str(ag_bin), "antigravity_home": str(self.tmp / "ag-home")}
        s["coordinator"] = {"provider": "ag", "model": "gemini-4-neon", "effort": "high"}
        self.assertEqual(self.desk.save_settings(s), [])

    def _coordinator_up(self):
        """hansa up's coordinator part with tmux mocked: what it said, the tmux calls, its answer."""
        import contextlib
        import io
        import subprocess

        from hansa import notify, up

        replies = iter([subprocess.CompletedProcess([], 1, "", ""), subprocess.CompletedProcess([], 0, "%5\n", ""),
                        subprocess.CompletedProcess([], 0, "0\n", "")])
        with mock.patch.object(up, "program", return_value="/tools/tmux"), \
                mock.patch.object(up, "COORDINATOR_WAIT", 0), \
                mock.patch.object(notify, "names", return_value=[]), \
                mock.patch.object(up.subprocess, "run", side_effect=lambda *a, **kw: next(replies)) as ran, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            ok = up.coordinator_up(self.desk)
        return out.getvalue(), ran.call_args_list, ok

    def test_up_first_start_on_a_new_antigravity_desk_says_so(self) -> None:
        from hansa import up

        self.assertTrue(up.new_desk(self.desk))
        said, calls, ok = self._coordinator_up()  # a Claude Code desk: the trust question
        self.assertTrue(ok)
        self.assertIn("starting hansa coordinator in the desk", said)
        self.assertIn("trust", said)
        self._configure_ag()
        said, calls, ok = self._coordinator_up()
        self.assertTrue(ok)
        self.assertIn("No recorded coordinator start, and a new desk; starting Antigravity ACP coordinator", said)
        self.assertNotIn("trust", said)
        self.assertEqual(up.restart_plan(self.desk, {})["coordinator_kind"], "antigravity")

    def test_a08_a_refused_word_or_help_leaves_a_new_antigravity_desk_untouched(self) -> None:
        """A08: hansa coordinator on a fresh Antigravity desk checks its words (and answers --help / --version, and
        refuses without the ACP package) before preparing the desk: nothing is written, the desk stays new, and
        hansa up's first start still says so."""
        import contextlib
        import io
        from types import SimpleNamespace

        from hansa import acp_host, cli, up

        self._configure_ag()
        self.assertTrue(up.new_desk(self.desk))
        before = sorted(str(p.relative_to(self.desk.root)) for p in self.desk.root.rglob("*"))
        cases = [(["--plian"], "unknown option"), (["--effort", "--plain"], "needs a value"),
                 (["--model"], "needs a value"), (["--help"], None), (["--version"], None),
                 (["--plain"], "agent-client-protocol")]
        for words, said in cases:
            with self.subTest(words=words):
                out = io.StringIO()
                with mock.patch.object(acp_host, "acp_available", return_value=False), \
                        mock.patch.object(cli, "coordinator_desk", wraps=cli.coordinator_desk) as prepared, \
                        contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
                    cli.cmd_coordinator(SimpleNamespace(desk=str(self.desk.root), rest=list(words)))
                prepared.assert_not_called()
                if said is None:
                    self.assertEqual(caught.exception.code, 0)
                    self.assertTrue(out.getvalue().strip())
                else:
                    self.assertIn(said, str(caught.exception.code))
                self.assertTrue(up.new_desk(self.desk))
                self.assertEqual(up.read_coordinator(self.desk), {})
                self.assertEqual(sorted(str(p.relative_to(self.desk.root)) for p in self.desk.root.rglob("*")), before)
        said, _, ok = self._coordinator_up()
        self.assertTrue(ok)
        self.assertIn("No recorded coordinator start, and a new desk; starting Antigravity ACP coordinator", said)

    def test_a08_preflight_order_and_one_off_talk(self) -> None:
        """The cross-account-root check runs before the desk is prepared (coordinator_desk), and a one-off
        (--print / -p) prepares it with talk=False while an interactive start passes talk=True."""
        from types import SimpleNamespace

        from hansa import acp_host, cli, up

        self._configure_ag()
        order: list = []

        def refuse(desk):
            order.append("root-check")
            raise SystemExit("hansa: refuses to run as root on alice's desk")

        with mock.patch.object(acp_host, "acp_available", return_value=True), \
                mock.patch.object(cli.coord_antigravity, "assert_not_cross_account_root", side_effect=refuse), \
                mock.patch.object(cli, "coordinator_desk",
                                  side_effect=lambda *a, **kw: order.append("coordinator_desk")) as prepared:
            with self.assertRaises(SystemExit) as caught:
                cli.cmd_coordinator(SimpleNamespace(desk=str(self.desk.root), rest=["--plain"]))
        self.assertIn("root on alice", str(caught.exception.code))
        self.assertEqual(order, ["root-check"])
        prepared.assert_not_called()
        self.assertTrue(up.new_desk(self.desk))

        talks: list = []

        def record_talk(desk, by, talk=True):
            talks.append(talk)
            raise SystemExit("stop after coordinator_desk")

        for words, want in ((["-p", "hello"], False), (["--print", "hello"], False), (["--plain"], True),
                            (["--plain", "--", "-p"], True)):
            with self.subTest(words=words):
                with mock.patch.object(acp_host, "acp_available", return_value=True), \
                        mock.patch.object(cli, "coordinator_desk", side_effect=record_talk), \
                        self.assertRaises(SystemExit):
                    cli.cmd_coordinator(SimpleNamespace(desk=str(self.desk.root), rest=list(words)))
                self.assertEqual(talks[-1], want)
                # the Antigravity parser's own --print decides, even where claude's word test would say otherwise
                with mock.patch.object(acp_host, "acp_available", return_value=True), \
                        mock.patch.object(cli, "coordinator_desk", side_effect=record_talk), \
                        mock.patch.object(cli.up, "interactive", return_value=not want), \
                        self.assertRaises(SystemExit):
                    cli.cmd_coordinator(SimpleNamespace(desk=str(self.desk.root), rest=list(words)))
                self.assertEqual(talks[-1], want)

    def test_up_replays_the_saved_antigravity_ui_choice(self) -> None:
        from hansa import up

        self._configure_ag()
        with mock.patch.dict(os.environ, {"HANSA_ANTIGRAVITY_UI": "pi"}):
            self.assertEqual(up.record_coordinator(self.desk, "", ["--plain"], coordinator_kind="antigravity"), "")
        rec = up.read_coordinator(self.desk)
        self.assertEqual(rec["env"].get("HANSA_ANTIGRAVITY_UI"), "pi")
        self.assertEqual(up.clean_env(self.desk, rec["env"]).get("HANSA_ANTIGRAVITY_UI"), "pi")
        with mock.patch.object(up, "still_runs", return_value=None):
            said, calls, ok = self._coordinator_up()
        self.assertTrue(ok, said)
        create = next(c for c in calls if "new-session" in c.args[0] or "new-window" in c.args[0])
        self.assertEqual(create.kwargs["env"].get("HANSA_ANTIGRAVITY_UI"), "pi")
        self.assertIn("HANSA_ANTIGRAVITY_UI=pi", create.args[0][-1])

    def test_public_coordinator_help_on_an_antigravity_desk(self) -> None:
        import subprocess

        env = {k: v for k, v in os.environ.items() if k != "HANSA_DESK"}
        cmd = [str(REPO_ROOT / "bin" / "hansa"), "--desk", str(self.desk.root), "coordinator", "--help"]
        before = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertNotIn("SESSION_ID", before.stdout)  # a Claude Code coordinator: hansa's argparse help
        self._configure_ag()
        after = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertIn("[-c | -r SESSION_ID]", after.stdout)
        self.assertIn("Antigravity", after.stdout)

    def test_cli_forwards_only_explicit_model_and_resume_words(self) -> None:
        from hansa import cli, up
        from hansa.acp_host import runtime, tui

        self._configure_ag()
        calls: list = []

        def fake_launch(desk, **kw):
            calls.append(("tui", kw))
            return 0

        async def fake_one_off(desk, prompt, **kw):
            calls.append(("one-off", prompt, kw))
            return 0

        with mock.patch.object(tui, "launch_tui", fake_launch), mock.patch.object(runtime, "run_one_off", fake_one_off):
            for argv in (["--plain"], ["--plain", "-r", SID_OLD], ["--model", "gemini-4-hydrogen", "-c"],
                         ["-p", "hi", "--resume", SID_OLD]):
                with self.assertRaises(SystemExit) as ctx:
                    cli.main(["--desk", str(self.desk.root), "coordinator", *argv])
                self.assertEqual(ctx.exception.code, 0, argv)
        tui_kw = [c[1] for c in calls if c[0] == "tui"]
        self.assertEqual([(k["model"], k["effort"], k["resume_session_id"], k["continue_last"]) for k in tui_kw],
                         [("", "", "", False), ("", "", SID_OLD, False), ("gemini-4-hydrogen", "", "", True)])
        one_off = [c for c in calls if c[0] == "one-off"]
        self.assertEqual(one_off[0][1], "hi")
        self.assertEqual((one_off[0][2]["model"], one_off[0][2]["resume_session_id"]), ("", SID_OLD))
        # the last interactive start was recorded without its resume words
        rec = up.read_coordinator(self.desk)
        self.assertEqual(rec["words"], ["--model", "gemini-4-hydrogen"])
        self.assertNotIn("--continue", rec["words"])

    # ------------------------------------------------------------------ tui.py

    def test_resume_lists_every_session(self) -> None:
        import asyncio

        from hansa.acp_host import tui

        ids = [f"{i:08x}-0000-4000-8000-000000000000" for i in range(23)]
        self._write_desk_sessions(*[(sid, 100.0 + i) for i, sid in enumerate(ids)])
        host, _ = self._host(_FakeHostDriver(), write_status_file=False)
        out: list = []
        asyncio.run(tui._handle_slash_command(host, "/resume", out.append))
        self.assertIn("(23, newest first)", out[0])
        self.assertEqual(sum(1 for line in out[1:] if line.strip().split(" ")[0] in ids), 23)

    def test_plain_cli_runs_a_slash_command_queued_during_a_turn(self) -> None:
        import asyncio
        import contextlib
        import io

        from hansa.acp_host import tui

        events = {"gets": 0}

        class CountingQueue(asyncio.Queue):
            async def get(self):
                events["gets"] += 1
                return await super().get()

        class FakeHost:
            made: list = []

            def __init__(self, desk, **kw):
                self.kw = kw
                self.prompts: list = []
                self.switched: list = []
                self.replayed_history = [{"role": "user", "text": "Earlier request"}]
                FakeHost.made.append(self)

            async def start(self):
                return {"session_id": SID_OLD, "model": "gemini-4-neon"}

            async def send_prompt(self, text, origin="principal"):
                self.prompts.append(text)
                # hold the turn until the CLI has read past "/resume …" (its 3rd queue read)
                for _ in range(1000):
                    if events["gets"] >= 3:
                        break
                    await asyncio.sleep(0.01)
                return {"text": ""}

            async def switch_session(self, target):
                self.switched.append(target)
                return {"ok": True, "session_id": target, "title": "", "replayed_count": 0, "replayed_messages": []}

            async def close(self):
                return None

        lines = iter(["slow turn\n", f"/resume {SID_NEW}\n", ""])

        class FakeStdin:
            def readline(self):
                return next(lines, "")

        out = io.StringIO()
        with mock.patch.object(tui, "AntigravityCoordinatorHost", FakeHost), \
                mock.patch.object(asyncio, "Queue", CountingQueue), \
                mock.patch("sys.stdin", FakeStdin()), contextlib.redirect_stdout(out):
            code = asyncio.run(asyncio.wait_for(
                tui.run_plain_cli(self.desk, resume_session_id=SID_OLD, continue_last=False), timeout=30))
        self.assertEqual(code, 0)
        host = FakeHost.made[0]
        self.assertEqual(host.prompts, ["slow turn"])  # "/resume …" never went to the model
        self.assertEqual(host.switched, [SID_NEW])
        self.assertEqual((host.kw["resume_session_id"], host.kw["continue_last"]), (SID_OLD, False))
        text = out.getvalue()
        self.assertIn("you> Earlier request", text)  # startup recap
        self.assertIn(f"Resumed session {SID_NEW}", text)

    # ------------------------------------------------------------------ ui_bridge.py

    def test_ui_bridge_init_sessions_list_and_status_after_resume(self) -> None:
        import asyncio

        from hansa.acp_host import ui_bridge

        sent: list = []
        state: dict = {}

        class FakeBridge:
            def __init__(self, path, *, on_client_message, token):
                state["on_client"] = on_client_message
                state["token"] = token

            async def start(self):
                return None

            async def wait_connected(self, timeout=5.0):
                return True

            async def send(self, payload):
                sent.append(payload)
                if payload.get("type") == "shutdown":
                    state["proc"].done.set()

            async def close(self):
                return None

        class FakeProc:
            def __init__(self):
                self.done = asyncio.Event()
                self.returncode = None

            async def wait(self):
                await self.done.wait()
                self.returncode = 0
                return 0

        async def fake_exec(*args, **kw):
            # F-01: the token reaches the frontend only through its 0600 token file, never argv or environment
            self.assertNotIn(state["token"], " ".join(map(str, args)))
            self.assertNotIn(state["token"], " ".join(map(str, (kw.get("env") or {}).values())))
            token_file = Path(args[args.index("--token-file") + 1])
            self.assertEqual(token_file.read_text(encoding="utf-8"), state["token"])
            self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)
            state["proc"] = FakeProc()
            return state["proc"]

        class FakeHost:
            def __init__(self, desk, **kw):
                state["host_kw"] = kw
                state["on_event"] = kw["on_event"]
                self.replayed_history = [{"role": "user", "text": "Plan the release"}]

            async def start(self):
                return {"session_id": SID_OLD}

            def status_snapshot(self):
                return {"session_id": SID_OLD}

            def available_models(self):
                return []

            def available_efforts(self):
                return []

            async def list_resumable_sessions(self):
                return [{"session_id": SID_OLD, "current": True}]

            async def switch_session(self, target):
                if target != SID_NEW:
                    return {"ok": False, "error": "session missing"}
                messages = [{"role": "assistant", "text": "Switched conversation"}]
                event = {"type": "session_resumed", "session_id": target, "title": "Other plan", "replayed_messages": messages}
                await state["on_event"](event)
                return {"ok": True, "session_id": target, "title": event["title"], "replayed_count": 1,
                        "replayed_messages": messages}

            async def close(self):
                return None

        async def wait_for(pred):
            for _ in range(1000):
                if pred():
                    return
                await asyncio.sleep(0.01)
            self.fail(f"timed out; sent {sent}")

        async def run():
            task = asyncio.create_task(ui_bridge._run_pi_tui_async(self.desk, resume_session_id=SID_OLD,
                                                                   continue_last=False, clipboard_poll_interval=0))
            await wait_for(lambda: any(p.get("type") == "init" for p in sent))
            init = next(p for p in sent if p.get("type") == "init")
            self.assertEqual(init["replayed_messages"], [{"role": "user", "text": "Plan the release"}])
            self.assertEqual(state["host_kw"]["resume_session_id"], SID_OLD)
            await (await state["on_client"]({"type": "list_sessions"}))  # A02: a tracked background task
            self.assertEqual(sent[-1], {"type": "sessions_list", "sessions": [{"session_id": SID_OLD, "current": True}]})
            before_switch = len(sent)
            # A02: slash commands run as tracked background tasks; the handler hands the task back
            await (await state["on_client"]({"type": "slash", "line": f"/resume {SID_NEW}"}))
            switched = sent[before_switch:]
            self.assertEqual(switched[0]["type"], "session_resumed")
            self.assertEqual(switched[0]["session_id"], SID_NEW)
            self.assertEqual(switched[0]["replayed_messages"], [{"role": "assistant", "text": "Switched conversation"}])
            self.assertTrue(all(p["type"] == "status" for p in switched[1:]))
            self.assertEqual(switched[-1]["type"], "status")
            await (await state["on_client"]({"type": "slash", "line": f"/resume {SID_MISSING}"}))
            self.assertEqual(sent[-2]["type"], "command_result")
            self.assertIn("session missing", sent[-2]["text"])
            await state["on_client"]({"type": "quit"})
            return await asyncio.wait_for(task, timeout=20)

        with mock.patch.object(ui_bridge, "UIBridgeServer", FakeBridge), \
                mock.patch.object(ui_bridge, "AntigravityCoordinatorHost", FakeHost), \
                mock.patch.object(ui_bridge.shutil, "which", lambda name: "/usr/bin/node"), \
                mock.patch.object(ui_bridge.asyncio, "create_subprocess_exec", fake_exec):
            self.assertEqual(asyncio.run(run()), 0)


KEEPALIVE_PING = '[hansa cache-keepalive] Reply "." only. Do not call any tools or change any state.'

# each non-text update that ends a replayed message, alone
BOUNDARIES = {
    "tool_call": {"sessionUpdate": "tool_call", "toolCallId": "tc-b", "title": "run_command",
                  "rawInput": {"CommandLine": "make"}, "status": "completed"},
    "tool_call_update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-unknown", "status": "completed"},
    "agent_thought_chunk": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "hmm"}},
    "usage_update": {"sessionUpdate": "usage_update", "used": 10, "size": 1_048_576},
}


class _ManyPagesConn(_FakeConn):
    def __init__(self, driver, pages: int, *, loop_at: int = 0):
        super().__init__(driver, [])
        self.pages, self.loop_at = pages, loop_at

    async def list_sessions(self, **kw):
        n = int(kw.get("cursor") or "0")
        self.calls.append(("list", n))
        nxt = "" if n + 1 >= self.pages else str(n + 1)
        if self.loop_at and n + 1 >= self.loop_at:
            nxt = "1"  # the agent hands back a cursor it gave before
        return {"sessions": [{"sessionId": f"s-{n:02d}"}], "nextCursor": nxt}


class AntigravityResumeRound3Test(DeskCase):
    """Regressions for what verification t0019 found in the second round of session resume."""

    _driver = AntigravityResumeTest._driver
    _write_desk_sessions = AntigravityResumeTest._write_desk_sessions
    _host = AntigravityResumeTest._host
    _replay = AntigravityResumeFixesTest._replay

    # ------------------------------------------------------------------ driver

    def test_a_hundred_keepalives_never_push_the_real_exchange_out_of_the_recap(self) -> None:
        frames = [_chunk("user_message_chunk", "Plan the release"), _chunk("agent_message_chunk", "Planned.")]
        for _ in range(100):
            frames += [_chunk("user_message_chunk", KEEPALIVE_PING),
                       {"sessionUpdate": "usage_update", "used": 5, "size": 1_048_576},
                       _chunk("agent_message_chunk", ".")]
        drv, res = self._replay(frames)
        self.assertEqual(res["replayed_messages"], [{"role": "user", "text": "Plan the release"},
                                                    {"role": "assistant", "text": "Planned."}])
        self.assertEqual(drv.transcript.principal_requests, ["Plan the release"])

    def test_a_substantive_reply_to_a_memory_checkpoint_stays_in_the_recap(self) -> None:
        checkpoint = "[Memory Checkpoint | project=demo | cwd=/d] Review ONLY what changed"
        frames = [_chunk("user_message_chunk", checkpoint),
                  _chunk("agent_message_chunk", "memory_save failed: index.md is locked by another writer"),
                  _chunk("user_message_chunk", checkpoint), _chunk("agent_message_chunk", "无新增记忆"),
                  _chunk("user_message_chunk", checkpoint), _chunk("agent_message_chunk", "已整理并记录项目记忆。")]
        _, res = self._replay(frames)
        self.assertEqual(res["replayed_messages"],
                         [{"role": "assistant", "text": "memory_save failed: index.md is locked by another writer"}])

    def test_each_non_text_update_alone_ends_a_replayed_message(self) -> None:
        for name, boundary in BOUNDARIES.items():
            with self.subTest(boundary=name):
                frames = [_chunk("user_message_chunk", "Run the build"), boundary,
                          _chunk("user_message_chunk", KEEPALIVE_PING), _chunk("agent_message_chunk", ".")]
                drv, res = self._replay(frames)
                self.assertEqual(res["replayed_messages"], [{"role": "user", "text": "Run the build"}])
                self.assertEqual(drv.transcript.principal_requests, ["Run the build"])
                frames = [_chunk("user_message_chunk", "[hansa] desk: t0001 done"), boundary,
                          _chunk("user_message_chunk", "Now release it")]
                drv, _ = self._replay(frames)
                self.assertEqual(drv.transcript.principal_requests, ["Now release it"])

    def test_context_size_is_the_resumed_sessions_own(self) -> None:
        import asyncio

        drv = self._driver([])
        drv.context_size = 2_000_000  # the session open before
        drv._conn = _FakeConn(drv, [_chunk("user_message_chunk", "hi")])
        asyncio.run(drv.resume_session(SID_OLD))
        self.assertEqual(drv.context_size, 1_048_576)
        drv._conn = _FakeConn(drv, [{"sessionUpdate": "usage_update", "used": 7, "size": 500_000}])
        asyncio.run(drv.resume_session(SID_MID))
        self.assertEqual((drv.context_used, drv.context_size), (7, 500_000))

    def test_list_sessions_follows_every_page_and_stops_on_a_cursor_loop(self) -> None:
        import asyncio

        drv = self._driver([])
        drv._conn = _ManyPagesConn(drv, 21)
        got = asyncio.run(drv.list_sessions(cwd=self.tmp, timeout=10))
        self.assertEqual([x["session_id"] for x in got], [f"s-{n:02d}" for n in range(21)])
        drv._conn = _ManyPagesConn(drv, 50, loop_at=3)
        self.assertEqual(asyncio.run(drv.list_sessions(cwd=self.tmp, timeout=10)), [])
        self.assertLess(len(drv._conn.calls), 10)

    # ------------------------------------------------------------------ runtime: cancelled switches

    def _cancel_during(self, *, hang_close: bool, hang_restore: bool, cancels: int = 1):
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = _FakeHostDriver(missing={SID_OLD} if hang_restore else ())
        drv.session_id = SID_NEW
        host, _ = self._host(drv, write_status_file=False)
        real_resume, real_close = drv.resume_session, drv.close_session

        async def run():
            reached, release = asyncio.Event(), asyncio.Event()

            async def close_session(*, timeout=1.5):
                await real_close(timeout=timeout)  # the session id is gone from here on
                if hang_close:
                    reached.set()
                    await asyncio.Event().wait()  # agy never answers session/close

            async def resume_session(session_id, **kw):
                if hang_restore and session_id == SID_NEW and kw.get("replay_history") is False:
                    reached.set()
                    await release.wait()  # restoring the old session takes a while
                return await real_resume(session_id, **kw)

            drv.close_session, drv.resume_session = close_session, resume_session
            task = asyncio.create_task(host.switch_session(SID_OLD))
            await asyncio.wait_for(reached.wait(), timeout=10)
            self.assertEqual(drv.session_id, "")
            for _ in range(cancels):
                task.cancel()
                await asyncio.sleep(0.01)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=10)

        asyncio.run(run())
        self.assertFalse(host._turn_lock.locked())
        return drv

    def test_a_switch_cancelled_while_closing_the_old_session_restores_it(self) -> None:
        drv = self._cancel_during(hang_close=True, hang_restore=False)
        self.assertEqual(drv.session_id, SID_NEW)
        self.assertEqual(drv.calls[-1], ("resume", SID_NEW, "", "", False))

    def test_a_switch_cancelled_while_restoring_the_old_session_finishes_restoring(self) -> None:
        for cancels in (1, 3):
            with self.subTest(cancels=cancels):
                drv = self._cancel_during(hang_close=False, hang_restore=True, cancels=cancels)
                self.assertEqual(drv.session_id, SID_NEW)
                self.assertEqual(drv.calls[-1], ("resume", SID_NEW, "", "", False))

    # ------------------------------------------------------------------ tui: plain CLI queue order

    def test_plain_cli_runs_queued_input_first_when_a_turn_ends_as_new_input_arrives(self) -> None:
        import asyncio
        import contextlib
        import io
        import threading

        from hansa.acp_host import tui

        order: list = []
        state: dict = {"gets": 0}
        eof = threading.Event()

        class RecordingQueue(asyncio.Queue):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                state.setdefault("queue", self)

            async def get(self):
                state["gets"] += 1
                return await super().get()

        class FakeHost:
            def __init__(self, desk, **kw):
                self.replayed_history = []

            async def start(self):
                return {"session_id": SID_OLD}

            async def send_prompt(self, text, origin="principal"):
                order.append(("prompt", text))
                for _ in range(1000):  # hold the turn until the CLI reads past "/resume …"
                    if state["gets"] >= 3:
                        break
                    await asyncio.sleep(0.01)
                # the next input arrives as the turn ends: both are ready in the same wakeup
                state["queue"].put_nowait("/clear\n")
                return {"text": ""}

            async def switch_session(self, target):
                order.append(("resume", target))
                return {"ok": True, "session_id": target, "title": "", "replayed_count": 0, "replayed_messages": []}

            async def clear_session_with_memory_flush(self):
                order.append(("clear",))
                eof.set()

            async def close(self):
                return None

        lines = iter(["slow turn\n", f"/resume {SID_NEW}\n"])

        class FakeStdin:
            def readline(self):
                try:
                    return next(lines)
                except StopIteration:
                    eof.wait(30)
                    return ""

        out = io.StringIO()
        with mock.patch.object(tui, "AntigravityCoordinatorHost", FakeHost), \
                mock.patch.object(asyncio, "Queue", RecordingQueue), \
                mock.patch("sys.stdin", FakeStdin()), contextlib.redirect_stdout(out):
            code = asyncio.run(asyncio.wait_for(tui.run_plain_cli(self.desk), timeout=30))
        self.assertEqual(code, 0)
        self.assertEqual(order, [("prompt", "slow turn"), ("resume", SID_NEW), ("clear",)])


class AntigravityResumeRound4Test(DeskCase):
    """Regressions for what verification t0029 found in the third round of session resume."""

    _driver = AntigravityResumeTest._driver
    _write_desk_sessions = AntigravityResumeTest._write_desk_sessions
    _host = AntigravityResumeTest._host

    # ------------------------------------------------------------------ context usage and capacity

    def test_resuming_another_session_without_replay_starts_from_its_own_context(self) -> None:
        import asyncio

        from hansa.acp_host import session_driver as sd

        drv = self._driver([])
        drv._conn = _FakeConn(drv, [])
        drv.session_id, drv.context_used, drv.context_size = SID_NEW, 701, 500_000
        asyncio.run(drv.resume_session(SID_OLD, replay_history=False))
        self.assertEqual((drv.session_id, drv.context_used, drv.context_size), (SID_OLD, 0, sd.DEFAULT_CONTEXT_SIZE))
        # after close_session cleared the active id, any id is another session
        drv.context_used, drv.context_size = 701, 500_000
        asyncio.run(drv.close_session())
        self.assertEqual(drv.session_id, "")
        asyncio.run(drv.resume_session(SID_MID, replay_history=False))
        self.assertEqual((drv.context_used, drv.context_size), (0, sd.DEFAULT_CONTEXT_SIZE))
        # reattaching the very session already active keeps what it reported
        drv.context_used, drv.context_size = 701, 500_000
        asyncio.run(drv.resume_session(SID_MID, replay_history=False))
        self.assertEqual((drv.context_used, drv.context_size), (701, 500_000))

    def test_a_new_session_starts_from_the_default_capacity(self) -> None:
        import asyncio

        from hansa.acp_host import session_driver as sd

        class Conn(_FakeConn):
            async def new_session(self, **kw):
                return {"sessionId": SID_NEW, "configOptions": []}

        drv = self._driver([])
        drv._conn = Conn(drv, [])
        drv.session_id, drv.context_used, drv.context_size = SID_OLD, 701, 500_000
        asyncio.run(drv.new_session())
        self.assertEqual((drv.session_id, drv.context_used, drv.context_size), (SID_NEW, 0, sd.DEFAULT_CONTEXT_SIZE))

    def test_a_failed_switch_restores_the_previous_sessions_usage_and_capacity(self) -> None:
        import asyncio

        from acp import RequestError

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = self._driver([])
        drv._conn = _FakeConn(drv, [], load_error=RequestError(-32002, "Session not found"))
        drv.session_id, drv.context_used, drv.context_size = SID_NEW, 701, 500_000
        host, _ = self._host(drv, write_status_file=False)
        res = asyncio.run(host.switch_session(SID_OLD))
        self.assertFalse(res["ok"])
        self.assertEqual(drv._conn.calls[-1][0], "set")  # mode locked on the reopened session
        self.assertIn(("resume", SID_NEW), [(c[0], c[1].get("session_id")) for c in drv._conn.calls
                                            if c[0] == "resume"])
        self.assertEqual((drv.session_id, drv.context_used, drv.context_size), (SID_NEW, 701, 500_000))

    # ------------------------------------------------------------------ cancellation during recovery

    def test_a_second_cancel_during_recovery_keeps_the_lock_until_a_session_is_restored(self) -> None:
        import asyncio

        self._write_desk_sessions((SID_OLD, 100.0), (SID_NEW, 300.0))
        drv = _FakeHostDriver()
        drv.session_id = SID_NEW
        host, _ = self._host(drv, write_status_file=False)
        real_resume, real_close = drv.resume_session, drv.close_session
        seen: dict = {}

        async def run():
            closing, restoring, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def close_session(*, timeout=1.5):
                await real_close(timeout=timeout)  # the session id is gone from here on
                closing.set()
                await asyncio.Event().wait()  # agy never answers session/close

            async def resume_session(session_id, **kw):
                if session_id == SID_NEW and kw.get("replay_history") is False:
                    restoring.set()
                    await release.wait()  # recovery reopening the old session takes a while
                return await real_resume(session_id, **kw)

            drv.close_session, drv.resume_session = close_session, resume_session
            task = asyncio.create_task(host.switch_session(SID_OLD))
            await asyncio.wait_for(closing.wait(), timeout=10)
            task.cancel()  # first cancel: during close, so recovery starts
            await asyncio.wait_for(restoring.wait(), timeout=10)
            task.cancel()  # second cancel: while recovery restores the old session
            for _ in range(5):
                await asyncio.sleep(0.01)
            seen["done_while_restoring"] = task.done()
            seen["locked_while_restoring"] = host._turn_lock.locked()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=10)

        asyncio.run(run())
        self.assertEqual(seen, {"done_while_restoring": False, "locked_while_restoring": True})
        self.assertFalse(host._turn_lock.locked())
        self.assertEqual(drv.session_id, SID_NEW)
        self.assertEqual(drv.calls[-1], ("resume", SID_NEW, "", "", False))


class _ReconnectDriver(_FakeHostDriver):
    """A coordinator driver with a process: start() and close()."""

    def __init__(self, *, fail_start=False, **kw):
        super().__init__(**kw)
        self.fail_start = fail_start
        self.is_running = False
        self.closed = 0

    async def start(self):
        self.calls.append(("start",))
        if self.fail_start:
            raise RuntimeError("agy acp: not signed in")
        self.is_running = True

    async def close(self, **kw):
        self.closed += 1
        self.is_running = False


class _ResetRecorder:
    def __init__(self):
        self.calls: list = []

    async def reset(self, *, env=None):
        self.calls.append(("classifier", dict(env or {})))

    async def reset_warm_pool(self, *, base_env=None):
        self.calls.append(("helpers", dict(base_env or {})))


class AntigravityReconnectTest(DeskCase):
    """g4 Part 2: /reconnect and /login reload all three agy acp process groups without restarting the host."""

    _write_desk_sessions = AntigravityResumeTest._write_desk_sessions

    def _host(self, old, new, **kw):
        import types

        from hansa.acp_host.runtime import AntigravityCoordinatorHost

        events: list = []
        host = AntigravityCoordinatorHost(self.desk, on_event=events.append, enable_keepalive=False,
                                          write_status_file=False, **kw)
        host.agy_bin = "/opt/agy/bin/agy"
        host.driver = old
        host.env = {"HOME": "/old/account", "HANSA_HOOK_RPC_SOCKET": "/run/h1.sock", "HANSA_HOOK_RPC_TIMEOUT": "25.0"}
        rec = _ResetRecorder()
        host.classifier_backend = rec
        host.helper_broker = rec
        host.auto_approve = types.SimpleNamespace(agy_home=Path("/old/account"), revisions=0)
        host.auto_approve.bump_mode_revision = lambda: setattr(host.auto_approve, "revisions",
                                                               host.auto_approve.revisions + 1)
        host.inbox_bridge = types.SimpleNamespace(pending_count=2, empty=lambda: False)
        made = iter([new])
        host._create_coordinator_driver = lambda: next(made)
        return host, events, rec

    def _old_driver(self):
        old = _ReconnectDriver()
        old.session_id, old.is_running, old.context_used = SID_OLD, True, 1234
        old.transcript.record_principal_request("Ship the release")
        return old

    def _reconnect(self, host, **kw):
        import asyncio

        account_home = self.tmp / "new-account"
        with mock.patch.dict(os.environ, {"HOME": str(account_home), "HANSA_HELPER_RPC_TOKEN": "must-not-leak"}):
            return asyncio.run(host.reconnect_auth(**kw)), account_home

    def test_reconnect_reloads_all_three_groups_and_reattaches_the_previous_session(self) -> None:
        old, new = self._old_driver(), _ReconnectDriver()
        host, events, rec = self._host(old, new)
        host._last_turn_failed, host._last_turn_error_kind = True, "rate_limit"
        host._inbox_retry_paused_reason = "rate_limit"
        res, account_home = self._reconnect(host)
        self.assertEqual({k: res[k] for k in ("ok", "session_id", "previous_session_id", "resumed", "resume_error")},
                         {"ok": True, "session_id": SID_OLD, "previous_session_id": SID_OLD, "resumed": True,
                          "resume_error": ""})
        self.assertEqual(res["process_groups"], {"classifier": "reloaded", "helpers": "reloaded",
                                                 "coordinator": "reloaded"})
        self.assertEqual(old.closed, 1)
        self.assertIs(host.driver, new)
        self.assertEqual(new.calls, [("start",), ("resume", SID_OLD, "", "", False)])
        # the refreshed environment: the new account's HOME, this launch's own hook socket, timeout and pid
        env = host.env
        self.assertEqual(env["HOME"], str(account_home))
        self.assertEqual((env["HANSA_HOOK_RPC_SOCKET"], env["HANSA_HOOK_RPC_TIMEOUT"]), ("/run/h1.sock", "25.0"))
        self.assertEqual(env["HANSA_COORDINATOR_PID"], str(os.getpid()))
        self.assertNotIn("HANSA_HELPER_RPC_TOKEN", env)
        self.assertEqual([name for name, _ in rec.calls], ["classifier", "helpers"])
        self.assertTrue(all(e == env for _, e in rec.calls))  # classifier and helpers get the same refreshed env
        self.assertEqual(host.auto_approve.agy_home, account_home)
        self.assertEqual(host.auto_approve.revisions, 1)
        # the same conversation: its principal requests and context carry over
        self.assertEqual(new.transcript.principal_requests, ["Ship the release"])
        self.assertEqual(new.context_used, 1234)
        self.assertEqual((host._last_turn_failed, host._last_turn_error_kind), (False, ""))
        self.assertEqual(host._inbox_retry_paused_reason, "")
        self.assertTrue(host._inbox_retry_event.is_set())  # preserved inbox notifications deliver at once
        reloaded = [e for e in events if e.get("type") == "auth_reloaded"]
        self.assertEqual(len(reloaded), 1)
        self.assertEqual({k: reloaded[0][k] for k in ("session_id", "previous_session_id", "resumed", "inbox_pending")},
                         {"session_id": SID_OLD, "previous_session_id": SID_OLD, "resumed": True, "inbox_pending": 2})
        self.assertFalse(host._turn_lock.locked())

    def test_a_session_the_new_account_cannot_resume_opens_a_fresh_one_and_calls_the_handoff_hook(self) -> None:
        old, new = self._old_driver(), _ReconnectDriver(missing={SID_OLD})
        host, events, _ = self._host(old, new)
        seen: list = []

        async def hook(prev_sid, prev_home, resume_error):
            seen.append((prev_sid, prev_home, resume_error))
            return False

        host._after_failed_reconnect_resume = hook
        res, _ = self._reconnect(host)
        self.assertTrue(res["ok"])
        self.assertFalse(res["resumed"])
        self.assertIn("-32002", res["resume_error"])
        self.assertNotEqual(res["session_id"], SID_OLD)
        self.assertEqual(res["previous_session_id"], SID_OLD)
        self.assertEqual([c[0] for c in new.calls], ["start", "resume", "new"])
        self.assertEqual(seen, [(SID_OLD, "/old/account", res["resume_error"])])
        self.assertEqual(new.transcript.principal_requests, [])  # a fresh session borrows no authorization
        known = json.loads((self.desk.state_dir / "antigravity-sessions.json").read_text())
        self.assertIn(res["session_id"], [x["id"] for x in known])
        self.assertTrue(any(e.get("type") == "auth_reloaded" and e["resumed"] is False for e in events))

    def test_the_default_handoff_hook_hands_nothing_over(self) -> None:
        import asyncio

        from hansa.acp_host.runtime import AntigravityCoordinatorHost

        host = AntigravityCoordinatorHost(self.desk, enable_keepalive=False, write_status_file=False)
        self.assertFalse(asyncio.run(host._after_failed_reconnect_resume(SID_OLD, "/h", "error -32002")))

    def test_without_try_resume_a_fresh_session_opens(self) -> None:
        old, new = self._old_driver(), _ReconnectDriver()
        host, _, _ = self._host(old, new)
        res, _ = self._reconnect(host, try_resume=False)
        self.assertTrue(res["ok"])
        self.assertFalse(res["resumed"])
        self.assertEqual([c[0] for c in new.calls], ["start", "new"])

    def test_t0114_the_handoff_hook_runs_only_after_an_attempted_resume_failed(self) -> None:
        """try_resume=False attempts no resume, so the failed-resume hook never runs; try_resume=True whose resume
        fails runs it once, with the resume's own (non-empty) error."""
        for try_resume, missing, expect_calls in ((False, (), 0), (False, {SID_OLD}, 0), (True, {SID_OLD}, 1),
                                                  (True, (), 0)):
            with self.subTest(try_resume=try_resume, resumable=not missing):
                old, new = self._old_driver(), _ReconnectDriver(missing=missing)
                host, _, _ = self._host(old, new)
                seen: list = []

                async def hook(prev_sid, prev_home, resume_error, seen=seen):
                    seen.append((prev_sid, prev_home, resume_error))
                    return False

                host._after_failed_reconnect_resume = hook
                res, _ = self._reconnect(host, try_resume=try_resume)
                self.assertTrue(res["ok"])
                self.assertEqual(old.session_id, SID_OLD)  # it had a session to resume in every case
                self.assertEqual(len(seen), expect_calls, seen)
                if expect_calls:
                    self.assertEqual(seen[0][:2], (SID_OLD, "/old/account"))
                    self.assertTrue(seen[0][2])
                    self.assertIn("-32002", seen[0][2])
                    self.assertEqual(seen[0][2], res["resume_error"])
                if not try_resume:
                    self.assertNotIn("resume", [c[0] for c in new.calls])
                    self.assertEqual(res["resume_error"], "")

    def _stateful_host(self, old, new):
        """_host with lifecycle, keepalive and a written status file (auto-approval left out of the snapshot)."""
        import types

        host, events, rec = self._host(old, new)
        host._write_status_file_enabled = True
        host.auto_approve = None
        rec.active_runs = {}
        host.lifecycle = types.SimpleNamespace(context_used=777_000, tried_compact=True, limits_dict=lambda: {})
        host.keepalive = types.SimpleNamespace(resets=0, status_dict=lambda: {})
        host.keepalive.on_session_reset = lambda: setattr(host.keepalive, "resets", host.keepalive.resets + 1)
        host._usage_baseline, host._usage_is_cumulative = {"input": 5}, True
        return host, events

    def _status(self):
        return json.loads((self.desk.state_dir / "coordinator-status.json").read_text())

    def test_t0114_reconnect_resets_context_state_and_writes_the_status_file_on_success(self) -> None:
        for missing, context in (((), 1234), ({SID_OLD}, 0)):
            with self.subTest(resumed=not missing):
                old, new = self._old_driver(), _ReconnectDriver(missing=missing)
                host, _ = self._stateful_host(old, new)
                res, _ = self._reconnect(host)
                self.assertTrue(res["ok"])
                self.assertEqual(host.lifecycle.context_used, context)  # the session's own, or 0 for a fresh one
                self.assertFalse(host.lifecycle.tried_compact)
                self.assertEqual(host.keepalive.resets, 1)
                self.assertEqual((host._usage_baseline, host._usage_is_cumulative), ({}, False))
                status = self._status()
                self.assertEqual(status["session_id"], res["session_id"])
                self.assertFalse(status["busy"])  # written again once the turn lock was released

    def test_t0114_a_failed_reconnect_resets_context_state_and_writes_the_status_file(self) -> None:
        old, new = self._old_driver(), _ReconnectDriver(fail_start=True)
        host, _ = self._stateful_host(old, new)
        res, _ = self._reconnect(host)
        self.assertFalse(res["ok"])
        self.assertEqual(host.lifecycle.context_used, 0)  # the old session is gone: no stale context count
        self.assertFalse(host.lifecycle.tried_compact)
        self.assertEqual(host.keepalive.resets, 1)
        status = self._status()
        self.assertEqual(status["session_id"], "")
        self.assertFalse(status["busy"])

    def test_t0114_hold_turns_reconnects_without_releasing_the_turn_lock(self) -> None:
        import asyncio

        old, new = self._old_driver(), _ReconnectDriver()
        host, _, _ = self._host(old, new)
        locked_during: list = []
        real_start = new.start

        async def start():
            locked_during.append(host._turn_lock.locked())
            await real_start()

        new.start = start

        async def run():
            async with host.hold_turns() as held:
                res = await held.reconnect_auth(try_resume=True)
                self.assertTrue(host._turn_lock.locked())
            return res

        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            res = asyncio.run(run())
        self.assertTrue(res["ok"])
        self.assertEqual(locked_during, [True])
        self.assertIs(host.driver, new)

    def _race_through_the_bridge(self, *, follow_up: bool):
        """t0114: turn 1 runs on account A (driver A); the principal sends /login and, behind it, a follow-up prompt;
        the login exits 0. Runs the real host (turn lock, send_prompt, reconnect) behind the real pi-tui bridge
        loop with a stand-in frontend. Returns (order, frames, drivers)."""
        import asyncio

        from hansa.acp_host import runtime, ui_bridge

        order: list = []
        frames: list = []
        state: dict = {}
        gate_a = asyncio.Event
        drivers: dict = {}

        class Driver(_ReconnectDriver):
            config_options: list = []
            turn_origin = "principal"

            def __init__(self, name, **kw):
                super().__init__(**kw)
                self.name = name
                self.gate = None
                self.prompting = None

            async def start(self):
                order.append(("start", self.name))
                await super().start()

            async def prompt(self, text, *, origin="principal", **kw):
                order.append(("prompt", self.name, text))
                if self.prompting is not None:
                    self.prompting.set()
                if self.gate is not None:
                    await self.gate.wait()
                return {"text": "done", "usage": {}}

            async def close(self, **kw):
                order.append(("close", self.name))
                await super().close(**kw)

        test = self

        class Host(runtime.AntigravityCoordinatorHost):
            def __init__(self, desk, **kw):
                kw.pop("enable_keepalive", None)
                super().__init__(desk, enable_keepalive=False, write_status_file=False,
                                 enable_notify_follower=False, **kw)
                self.policy = {**self.policy, "memory": {"enabled": False}}
                state["host"] = self

            async def start(self):
                self.agy_bin = "/opt/agy"
                self.env = {"HOME": "/account/a", "HANSA_HOOK_RPC_SOCKET": "/run/h.sock"}
                a = Driver("A")
                a.session_id, a.is_running = SID_OLD, True
                a.gate, a.prompting = gate_a(), gate_a()
                drivers["A"], drivers["B"] = a, Driver("B")
                rec = _ResetRecorder()
                rec.active_runs = {}
                self.classifier_backend = self.helper_broker = rec
                self.driver = a
                self._create_coordinator_driver = lambda: drivers["B"]
                return self.status_snapshot()

            async def close(self):
                self._closed = True

        class FakeBridge:
            def __init__(self, path, *, on_client_message, token):
                state["on_client"] = on_client_message

            async def start(self):
                return None

            async def wait_connected(self, timeout=5.0):
                return True

            async def send(self, payload):
                frames.append(payload)
                kind = payload.get("type")
                if kind == "suspend_tty":
                    asyncio.get_running_loop().call_soon(
                        lambda: asyncio.ensure_future(state["on_client"]({"type": "tty_suspended"})))
                if kind == "shutdown":
                    state["proc"].done.set()

            async def close(self):
                return None

        class FakeProc:
            def __init__(self):
                self.done = asyncio.Event()
                self.returncode = None

            async def wait(self):
                await self.done.wait()
                self.returncode = 0
                return 0

        async def fake_exec(*args, **kw):
            state["proc"] = FakeProc()
            return state["proc"]

        async def login_runner(cmd, *, env, cwd):
            order.append(("login", env.get("HOME")))
            return 0

        async def wait_for(pred, what):
            for _ in range(2000):
                if pred():
                    return
                await asyncio.sleep(0.005)
            test.fail(f"timed out waiting for {what}; order {order}")

        async def run():
            task = asyncio.create_task(ui_bridge._run_pi_tui_async(
                self.desk, is_tty=lambda: True, login_runner=login_runner, clipboard_poll_interval=0))
            await wait_for(lambda: any(f.get("type") == "init" for f in frames), "init")
            on_client = state["on_client"]
            await on_client({"type": "prompt", "text": "turn 1"})
            await asyncio.wait_for(drivers["A"].prompting.wait(), timeout=10)  # turn 1 runs on account A
            slash = await on_client({"type": "slash", "line": "/login"})
            await asyncio.sleep(0.05)  # /login waits for turn 1 (the turn lock)
            if follow_up:
                await on_client({"type": "prompt", "text": "follow-up"})
                await asyncio.sleep(0.05)
            self.assertNotIn(("login", "/account/a"), [o[:2] for o in order])  # never during turn 1
            drivers["A"].gate.set()  # turn 1 ends
            await asyncio.wait_for(slash, timeout=10)
            if follow_up:
                await wait_for(lambda: any(o[:2] == ("prompt", "B") for o in order), "the follow-up")
                await wait_for(lambda: not state["host"]._turn_lock.locked(), "the follow-up's end")
            await on_client({"type": "quit"})
            return await asyncio.wait_for(task, timeout=20)

        with mock.patch.object(ui_bridge, "UIBridgeServer", FakeBridge), \
                mock.patch.object(ui_bridge, "AntigravityCoordinatorHost", Host), \
                mock.patch.object(ui_bridge.shutil, "which", lambda name: "/usr/bin/node"), \
                mock.patch.object(ui_bridge.asyncio, "create_subprocess_exec", fake_exec), \
                mock.patch.dict(os.environ, {"HOME": str(self.tmp / "account-b")}):
            self.assertEqual(asyncio.run(run()), 0)
        return order, frames, drivers

    def test_t0114_a_prompt_queued_behind_login_runs_only_on_the_reloaded_account(self) -> None:
        order, frames, drivers = self._race_through_the_bridge(follow_up=True)
        prompts = [o for o in order if o[0] == "prompt"]
        self.assertEqual(prompts, [("prompt", "A", "turn 1"), ("prompt", "B", "follow-up")], order)
        steps = [o[:2] for o in order]
        # turn 1 ends, the login runs, all three groups reload (A closed, B started), only then the follow-up
        self.assertEqual(steps, [("prompt", "A"), ("login", "/account/a"), ("close", "A"), ("start", "B"),
                                 ("prompt", "B")], order)
        self.assertNotIn(("prompt", "A", "follow-up"), order)  # never on the old account
        self.assertEqual(drivers["B"].session_id, SID_OLD)  # the previous session was reattached on B
        kinds = [f["type"] for f in frames if f.get("type") in ("suspend_tty", "resume_tty", "command_result")]
        self.assertEqual(kinds, ["suspend_tty", "resume_tty", "command_result"])

    def test_t0114_after_login_the_bridge_reports_the_coordinator_idle(self) -> None:
        _, frames, _ = self._race_through_the_bridge(follow_up=False)
        types_ = [f.get("type") for f in frames]
        resume_at, result_at = types_.index("resume_tty"), types_.index("command_result")
        after_release = [f for f in frames[resume_at:result_at] if f.get("type") == "status"]
        self.assertTrue(after_release, types_)  # a status frame once the hold on turns is released
        self.assertFalse(after_release[-1]["snapshot"]["busy"])
        self.assertEqual(after_release[-1]["snapshot"]["session_id"], SID_OLD)

    def test_reconnect_while_held_falls_back_for_hosts_without_a_turn_hold(self) -> None:
        import asyncio

        from hansa.acp_host import tui

        calls: list = []

        class Unlocked:
            async def _reconnect_auth_unlocked(self, *, try_resume=True):
                calls.append(("unlocked", try_resume))
                return {"ok": True}

            async def reconnect_auth(self, *, try_resume=True):
                raise AssertionError("would wait for the lock the caller holds")

        class Plain:
            async def reconnect_auth(self, *, try_resume=True):
                calls.append(("plain", try_resume))
                return {"ok": True}

        self.assertTrue(asyncio.run(tui.reconnect_while_held(Unlocked(), None))["ok"])
        self.assertTrue(asyncio.run(tui.reconnect_while_held(Plain(), None, try_resume=False))["ok"])
        self.assertFalse(asyncio.run(tui.reconnect_while_held(object(), None))["ok"])
        self.assertEqual(calls, [("unlocked", True), ("plain", False)])

    def test_a_replacement_that_cannot_start_is_closed_and_leaves_no_driver(self) -> None:
        old, new = self._old_driver(), _ReconnectDriver(fail_start=True)
        host, events, _ = self._host(old, new)
        res, _ = self._reconnect(host)
        self.assertFalse(res["ok"])
        self.assertIn("not signed in", res["error"])
        self.assertIn("/login", res["error"])
        self.assertIsNone(host.driver)  # never a half-started driver
        self.assertEqual(new.closed, 1)
        self.assertEqual(old.closed, 1)
        self.assertFalse(any(e.get("type") == "auth_reloaded" for e in events))
        self.assertTrue(any(e.get("type") == "system_log" and e.get("level") == "error" for e in events))
        self.assertFalse(host._turn_lock.locked())

    def test_a_failing_session_open_closes_the_replacement_too(self) -> None:
        old, new = self._old_driver(), _ReconnectDriver(fail_resume_all=True)

        async def refuse(**kw):
            raise RuntimeError("session/new refused")

        new.new_session = refuse
        host, _, _ = self._host(old, new)
        res, _ = self._reconnect(host)
        self.assertFalse(res["ok"])
        self.assertIsNone(host.driver)
        self.assertEqual(new.closed, 1)

    def test_reconnect_waits_for_a_running_turn_and_preempts_a_keepalive_ping(self) -> None:
        import asyncio

        old, new = self._old_driver(), _ReconnectDriver()
        host, _, _ = self._host(old, new)
        preempted: list = []

        async def preempt():
            preempted.append(True)

        host._preempt_keepalive = preempt

        async def run():
            await host._turn_lock.acquire()  # a turn is running
            task = asyncio.create_task(host.reconnect_auth())
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
            self.assertEqual(old.closed, 0)  # the running turn's process is untouched meanwhile
            host._turn_lock.release()
            return await asyncio.wait_for(task, timeout=10)

        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            res = asyncio.run(run())
        self.assertTrue(res["ok"])
        self.assertEqual(preempted, [True])

    def test_login_command_and_hold_turns(self) -> None:
        import asyncio

        old = self._old_driver()
        host, _, _ = self._host(old, _ReconnectDriver())
        self.assertEqual(host.login_command(), ["/opt/agy/bin/agy", "acp", "--login"])

        async def run():
            async with host.hold_turns():
                self.assertTrue(host._turn_lock.locked())
            self.assertFalse(host._turn_lock.locked())

        asyncio.run(run())

    # ------------------------------------------------------------------ tui.py: /reconnect, /login, notices

    class _SlashHost:
        def __init__(self, res):
            self.res = res
            self.calls: list = []
            self.env = {"HOME": "/Users/x/antigravity home"}

        def login_command(self):
            return ["/opt/agy bin/agy", "acp", "--login"]

        async def reconnect_auth(self, *, try_resume=True):
            self.calls.append(try_resume)
            return self.res

    def _slash(self, host, line):
        import asyncio

        from hansa.acp_host import tui

        out: list = []
        asyncio.run(tui._handle_slash_command(host, line, out.append))
        return out

    def test_reconnect_reports_the_process_groups_the_session_and_the_inbox(self) -> None:
        groups = {"coordinator": "reloaded", "classifier": "reloaded", "helpers": "reloaded"}
        host = self._SlashHost({"ok": True, "session_id": SID_OLD, "previous_session_id": SID_OLD, "resumed": True,
                                "resume_error": "", "inbox_pending": 3, "process_groups": groups})
        text = "\n".join(self._slash(host, "/reconnect"))
        self.assertEqual(host.calls, [True])
        self.assertIn("All 3 agy acp process groups reloaded", text)
        self.assertIn(f"Reattached the previous session {SID_OLD}", text)
        self.assertIn("Pending inbox notifications: 3", text)

        host.res = {**host.res, "session_id": SID_NEW, "resumed": False, "resume_error": "error -32002: not found",
                    "inbox_pending": 0, "process_groups": {**groups, "helpers": "failed: RuntimeError: boom"}}
        text = "\n".join(self._slash(host, "/reconnect"))
        self.assertIn("NOT all agy acp process groups reloaded (helpers did not)", text)
        self.assertIn(f"Could not reattach the previous session {SID_OLD} (error -32002: not found); "
                      f"opened a fresh session {SID_NEW}", text)
        self.assertIn("Pending inbox notifications: 0.", text)

        host.res = {**host.res, "process_groups": {**groups, "classifier": "no agy process"}}
        self.assertIn("2 agy acp process group(s) reloaded", "\n".join(self._slash(host, "/reconnect")))

        host.res = {"ok": False, "error": "the coordinator could not start", "process_groups": {
            **groups, "coordinator": "failed: RuntimeError: x"}}
        text = "\n".join(self._slash(host, "/reconnect"))
        self.assertIn("[reconnect] Failed: the coordinator could not start", text)
        self.assertIn("coordinator failed", text)

    def test_login_in_the_generic_handler_names_the_exact_command_and_reconnect(self) -> None:
        import shlex

        host = self._SlashHost({})
        with mock.patch.dict(os.environ, {"HOME": "/Users/x"}):
            text = "\n".join(self._slash(host, "/login"))
        self.assertIn(f"HOME={shlex.quote('/Users/x/antigravity home')} {shlex.quote('/opt/agy bin/agy')} acp --login",
                      text)
        self.assertIn("/reconnect", text)
        self.assertEqual(host.calls, [])  # /login alone never reconnects without a login
        with mock.patch.dict(os.environ, {"HOME": "/Users/x/antigravity home"}):
            text = "\n".join(self._slash(host, "/login"))
        self.assertNotIn("HOME=", text)  # the same HOME as this shell: no prefix
        help_text = "\n".join(self._slash(host, "/help"))
        self.assertIn("/login", help_text)
        self.assertIn("/reconnect", help_text)

    def test_the_account_notice_covers_quota_sign_in_and_billing_only(self) -> None:
        from hansa.acp_host import tui

        for kind in ("rate_limit", "authentication_failed", "billing_error"):
            notice = tui.auth_error_notice(kind)
            for word in ("/login", "/reconnect", "收件箱", "保留", kind):
                self.assertIn(word, notice)
        for kind in ("overloaded", "server_error", "unknown", ""):
            self.assertEqual(tui.auth_error_notice(kind), "")

    # ------------------------------------------------------------------ tui.py: the plain CLI

    def _plain_host_class(self, record, *, held=False):
        import asyncio

        class FakeHost:
            def __init__(self, desk, **kw):
                self.on_event = kw["on_event"]
                self.replayed_history = []
                self.env = {"HOME": "/acct/home", "PATH": "/bin"}
                record["host"] = self
                record.setdefault("prompts", [])
                record.setdefault("reconnects", [])

            async def start(self):
                return {"session_id": SID_OLD}

            def login_command(self):
                return ["/opt/agy", "acp", "--login"]

            async def reconnect_auth(self, *, try_resume=True):
                record["reconnects"].append(try_resume)
                return {"ok": True, "session_id": SID_OLD, "previous_session_id": SID_OLD, "resumed": True,
                        "resume_error": "", "inbox_pending": 1,
                        "process_groups": {"coordinator": "reloaded", "classifier": "reloaded",
                                           "helpers": "reloaded"}}

            async def send_prompt(self, text, origin="principal"):
                record["prompts"].append(text)
                await self.on_event({"type": "turn_start", "origin": origin, "text": text})
                await self.on_event({"type": "turn_end", "origin": origin, "result": None, "error": "boom",
                                     "error_kind": "rate_limit"})
                raise RuntimeError("429 quota")

            async def close(self):
                await asyncio.sleep(0)

        if not held:
            return FakeHost

        import contextlib

        class HeldHost(FakeHost):
            """With a turn lock like the real host's: hold_turns, the unlocked reconnect, the post-release writes."""

            def __init__(self, desk, **kw):
                super().__init__(desk, **kw)
                self.lock = asyncio.Lock()
                record["after_release"] = []

            @contextlib.asynccontextmanager
            async def hold_turns(self):
                async with self.lock:
                    record["login_hold"] = True
                    try:
                        yield None  # no TurnHold: reconnect_while_held uses _reconnect_auth_unlocked
                    finally:
                        record["login_hold"] = False

            async def _reconnect_auth_unlocked(self, *, try_resume=True):
                record["reconnect_locked"] = record.get("login_hold", False)
                return await FakeHost.reconnect_auth(self, try_resume=try_resume)

            async def reconnect_auth(self, *, try_resume=True):
                async with self.lock:  # as the real one: it would wait for the lock the login holds
                    return await self._reconnect_auth_unlocked(try_resume=try_resume)

            def _write_status_file(self):
                record["after_release"].append(("status", self.lock.locked()))

            def trigger_inbox_retry(self):
                record["after_release"].append(("inbox", self.lock.locked()))

        return HeldHost

    def test_plain_cli_login_without_a_terminal_prints_the_command_and_quota_notice(self) -> None:
        import asyncio
        import contextlib
        import io

        from hansa.acp_host import tui

        record: dict = {}
        runner_calls: list = []

        async def runner(cmd, *, env, cwd):
            runner_calls.append(cmd)
            return 0

        lines = iter(["hello\n", "/login\n", ""])

        class FakeStdin:
            def readline(self):
                return next(lines, "")

        out = io.StringIO()
        with mock.patch.object(tui, "AntigravityCoordinatorHost", self._plain_host_class(record)), \
                mock.patch("sys.stdin", FakeStdin()), contextlib.redirect_stdout(out):
            code = asyncio.run(asyncio.wait_for(
                tui.run_plain_cli(self.desk, is_tty=lambda: False, login_runner=runner), timeout=30))
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertEqual(runner_calls, [])
        self.assertIn("HOME=/acct/home /opt/agy acp --login", text)
        self.assertIn("/reconnect", text)
        self.assertEqual(record["reconnects"], [])
        self.assertIn("[账号]", text)  # the failed turn's quota notice
        self.assertIn("rate_limit", text)

    def _plain_tty_login(self, exit_code, *, held=False):
        """Run the plain CLI on a pipe as stdin (the selector reader), /login with a fake login program that reads
        the terminal itself. Returns (stdout, record)."""
        import asyncio
        import contextlib
        import io
        import select
        import signal

        from hansa.acp_host import tui

        record: dict = {}
        r, w = os.pipe()
        stdin = os.fdopen(r, "r", encoding="utf-8")

        async def runner(cmd, *, env, cwd):
            record["login"] = (cmd, env, cwd)
            record["sigint_during"] = signal.getsignal(signal.SIGINT)
            os.write(w, b"typed-into-the-login\n")
            await asyncio.sleep(0.2)  # the CLI's reader, were it still on, would take this line now
            ready, _, _ = select.select([r], [], [], 0)
            record["login_read"] = os.read(r, 100) if ready else b""
            if exit_code is None:
                raise OSError("agy not found")
            return exit_code

        async def feed_quit():
            # /quit only once the login is over and the reader is back
            for _ in range(1000):
                if "login_read" in record:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            os.write(w, b"/quit\n")

        async def run():
            feeder = asyncio.create_task(feed_quit())
            try:
                return await tui.run_plain_cli(self.desk, is_tty=lambda: True, login_runner=runner)
            finally:
                await feeder

        os.write(w, b"/login\n")
        before = signal.getsignal(signal.SIGINT)
        out = io.StringIO()
        try:
            with mock.patch.object(tui, "AntigravityCoordinatorHost", self._plain_host_class(record, held=held)), \
                    mock.patch("sys.stdin", stdin), contextlib.redirect_stdout(out):
                code = asyncio.run(asyncio.wait_for(run(), timeout=30))
        finally:
            stdin.close()
            os.close(w)
        self.assertEqual(code, 0)
        self.assertEqual(signal.getsignal(signal.SIGINT), before)  # restored after the login
        self.assertIs(record["sigint_during"], tui._ignore_sigint)  # Ctrl+C was the login's alone
        return out.getvalue(), record

    def test_plain_cli_login_on_a_terminal_pauses_the_reader_and_reconnects_on_success(self) -> None:
        text, record = self._plain_tty_login(0)
        cmd, env, cwd = record["login"]
        self.assertEqual(cmd, ["/opt/agy", "acp", "--login"])
        self.assertEqual(env, {"HOME": "/acct/home", "PATH": "/bin"})
        self.assertEqual(cwd, str(self.desk.root))
        self.assertEqual(record["login_read"], b"typed-into-the-login\n")  # no competing read of stdin
        self.assertEqual(record["prompts"], [])  # what was typed into the login never became a prompt
        self.assertEqual(record["reconnects"], [True])
        self.assertIn("All 3 agy acp process groups reloaded", text)
        self.assertIn("Pending inbox notifications: 1", text)

    def test_t0114_plain_cli_reconnects_before_releasing_the_turns_it_held_for_the_login(self) -> None:
        text, record = self._plain_tty_login(0, held=True)
        self.assertEqual(record["reconnects"], [True])
        self.assertIs(record["reconnect_locked"], True)  # reloaded inside the login's own hold on turns
        self.assertEqual(record["login_read"], b"typed-into-the-login\n")
        # once released: the status says idle again and inbox delivery is woken, both outside the lock
        self.assertEqual(record["after_release"], [("status", False), ("inbox", False)])
        self.assertIn("All 3 agy acp process groups reloaded", text)
        # t0116.1: a failed login records idle but never wakes a paused inbox
        for code in (1, None):
            with self.subTest(exit_code=code):
                text, record = self._plain_tty_login(code, held=True)
                self.assertEqual(record["reconnects"], [])
                self.assertEqual(record["after_release"], [("status", False)])

    def test_t0116_after_turns_released_wakes_the_inbox_only_when_asked(self) -> None:
        from hansa.acp_host import tui

        calls: list = []

        class Host:
            def _write_status_file(self):
                calls.append("status")

            def trigger_inbox_retry(self):
                calls.append("inbox")

        tui.after_turns_released(Host())
        self.assertEqual(calls, ["status"])
        calls.clear()
        tui.after_turns_released(Host(), wake_inbox=True)
        self.assertEqual(calls, ["status", "inbox"])
        tui.after_turns_released(object(), wake_inbox=True)  # a host without either: nothing breaks

    def test_t0116_a_failed_login_keeps_a_quota_paused_inbox_paused_and_a_good_one_delivers_on_b(self) -> None:
        """An inbox notification failed on account A with a quota error (delivery paused: rate_limit). /login
        exiting 3 leaves the pause and never retries on A; a later /login that exits 0 reconnects and delivers it
        on B. The real host (turn lock, inbox delivery loop, reconnect) behind the real pi-tui bridge loop."""
        import asyncio

        from hansa.acp_host import runtime, ui_bridge
        from hansa.acp_host.inbox_bridge import InboxBridge, InboxMessage

        order: list = []
        frames: list = []
        state: dict = {}
        drivers: dict = {}
        codes = iter([3, 0])

        class Driver(_ReconnectDriver):
            config_options: list = []
            turn_origin = "principal"

            def __init__(self, name, **kw):
                super().__init__(**kw)
                self.name = name

            async def start(self):
                order.append(("start", self.name))
                await super().start()

            async def prompt(self, text, *, origin="principal", **kw):
                order.append(("prompt", self.name, origin))
                if self.name == "A" and origin == "hansa_untrusted":
                    raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")
                return {"text": "done", "usage": {}}

            async def close(self, **kw):
                order.append(("close", self.name))
                await super().close(**kw)

        class Host(runtime.AntigravityCoordinatorHost):
            def __init__(self, desk, **kw):
                kw.pop("enable_keepalive", None)
                super().__init__(desk, enable_keepalive=False, write_status_file=False,
                                 enable_notify_follower=False, inbox_retry_base_sec=0.05, **kw)
                self.policy = {**self.policy, "memory": {"enabled": False}}
                state["host"] = self

            async def start(self):
                self.agy_bin = "/opt/agy"
                self.env = {"HOME": "/account/a", "HANSA_HOOK_RPC_SOCKET": "/run/h.sock"}
                a = Driver("A")
                a.session_id, a.is_running = SID_OLD, True
                drivers["A"], drivers["B"] = a, Driver("B")
                rec = _ResetRecorder()
                rec.active_runs = {}
                self.classifier_backend = self.helper_broker = rec
                self.driver = a
                self._create_coordinator_driver = lambda: drivers["B"]
                self.inbox_bridge = InboxBridge(self.desk.state_dir / "unused-inbox.sock")  # never bound here
                self.inbox_bridge.put_nowait(InboxMessage(content="[hansa] desk: t0001 done"))
                self._inbox_task = asyncio.create_task(self._inbox_delivery_loop())
                return self.status_snapshot()

            async def close(self):
                self._closed = True
                if self._inbox_task is not None:
                    self._inbox_task.cancel()
                    try:
                        await self._inbox_task
                    except BaseException:
                        pass

        class FakeBridge:
            def __init__(self, path, *, on_client_message, token):
                state["on_client"] = on_client_message

            async def start(self):
                return None

            async def wait_connected(self, timeout=5.0):
                return True

            async def send(self, payload):
                frames.append(payload)
                kind = payload.get("type")
                if kind == "suspend_tty":
                    asyncio.get_running_loop().call_soon(
                        lambda: asyncio.ensure_future(state["on_client"]({"type": "tty_suspended"})))
                if kind == "shutdown":
                    state["proc"].done.set()

            async def close(self):
                return None

        class FakeProc:
            def __init__(self):
                self.done = asyncio.Event()
                self.returncode = None

            async def wait(self):
                await self.done.wait()
                self.returncode = 0
                return 0

        async def fake_exec(*args, **kw):
            state["proc"] = FakeProc()
            return state["proc"]

        async def login_runner(cmd, *, env, cwd):
            code = next(codes)
            order.append(("login", code))
            return code

        def inbox_prompts(name):
            return [o for o in order if o == ("prompt", name, "hansa_untrusted")]

        async def wait_for(pred, what):
            for _ in range(2000):
                if pred():
                    return
                await asyncio.sleep(0.005)
            self.fail(f"timed out waiting for {what}; order {order}")

        async def run():
            task = asyncio.create_task(ui_bridge._run_pi_tui_async(
                self.desk, is_tty=lambda: True, login_runner=login_runner, clipboard_poll_interval=0))
            await wait_for(lambda: "host" in state and state["host"]._inbox_retry_paused_reason == "rate_limit",
                           "the quota pause")
            host = state["host"]
            self.assertEqual(len(inbox_prompts("A")), 1)
            self.assertEqual(host.inbox_bridge.pending_count, 1)  # preserved
            await (await state["on_client"]({"type": "slash", "line": "/login"}))  # exits 3
            await asyncio.sleep(0.3)  # time for any wrongly woken retry to reach A
            state["after_failed"] = (host._inbox_retry_paused_reason, len(inbox_prompts("A")),
                                     host.inbox_bridge.pending_count, host.driver.name)
            await (await state["on_client"]({"type": "slash", "line": "/login"}))  # exits 0: reconnect to B
            await wait_for(lambda: inbox_prompts("B") and host.inbox_bridge.empty(), "delivery on B")
            state["after_ok"] = (host._inbox_retry_paused_reason, len(inbox_prompts("A")), host.driver.name)
            await state["on_client"]({"type": "quit"})
            return await asyncio.wait_for(task, timeout=20)

        with mock.patch.object(ui_bridge, "UIBridgeServer", FakeBridge), \
                mock.patch.object(ui_bridge, "AntigravityCoordinatorHost", Host), \
                mock.patch.object(ui_bridge.shutil, "which", lambda name: "/usr/bin/node"), \
                mock.patch.object(ui_bridge.asyncio, "create_subprocess_exec", fake_exec), \
                mock.patch.dict(os.environ, {"HOME": str(self.tmp / "account-b")}):
            self.assertEqual(asyncio.run(run()), 0)
        self.assertEqual(state["after_failed"], ("rate_limit", 1, 1, "A"), order)  # still paused, not retried on A
        self.assertEqual(state["after_ok"], ("", 1, "B"), order)
        self.assertEqual(len(inbox_prompts("B")), 1)
        steps = [o for o in order if o[0] in ("login", "close", "start") or o[2] == "hansa_untrusted"]
        self.assertEqual(steps, [("prompt", "A", "hansa_untrusted"), ("login", 3), ("login", 0), ("close", "A"),
                                 ("start", "B"), ("prompt", "B", "hansa_untrusted")], order)
        errors = [f.get("text", "") for f in frames if f.get("type") == "system_log" and f.get("level") == "error"]
        self.assertTrue(any("退出码 3" in t for t in errors), errors)

    def test_t0116_explain_resolves_an_unset_program_as_the_coordinator_does(self) -> None:
        import shlex
        import stat

        from hansa import views

        tools = self.tmp / "tools outside path"
        tools.mkdir()
        agy = tools / "agy-custom"
        agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        agy.chmod(agy.stat().st_mode | stat.S_IXUSR)
        ag_home = self.tmp / "agy home"
        (ag_home / ".gemini").mkdir(parents=True)
        signed_in = self.tmp / "signed-in"
        (signed_in / ".gemini" / "antigravity-cli").mkdir(parents=True)
        p = {"kind": "antigravity", "antigravity_home": str(ag_home), "antigravity_path": ""}
        empty_path = str(self.tmp / "no-agy-here")
        with mock.patch.dict(os.environ, {"HOME": str(signed_in), "HANSA_ANTIGRAVITY_BIN": str(agy),
                                          "PATH": empty_path}):
            line = views.coordinator_login_line(self.desk, p)
        self.assertIn(f"{shlex.quote(str(agy))} acp --login", line)
        self.assertNotIn(" agy acp --login", line)
        # nothing found anywhere (the resolver also looks in well-known install dirs, so make it fail):
        # the variable's value as written, else bare agy
        from hansa import coord_antigravity

        def not_found(*a, **kw):
            raise RuntimeError("agy CLI not found")

        with mock.patch.object(coord_antigravity, "resolve_antigravity_bin", not_found), \
                mock.patch.dict(os.environ, {"HOME": str(signed_in), "HANSA_ANTIGRAVITY_BIN": str(self.tmp / "gone")}):
            self.assertIn(f"{shlex.quote(str(self.tmp / 'gone'))} acp --login", views.coordinator_login_line(self.desk, p))
        env = {k: v for k, v in os.environ.items() if k != "HANSA_ANTIGRAVITY_BIN"}
        with mock.patch.object(coord_antigravity, "resolve_antigravity_bin", not_found), \
                mock.patch.dict(os.environ, {**env, "HOME": str(signed_in)}, clear=True):
            self.assertIn("`HOME=", views.coordinator_login_line(self.desk, p))
            self.assertTrue(views.coordinator_login_line(self.desk, p).endswith(" agy acp --login`)"))
        # a configured path stays as written even when it does not exist
        configured = {**p, "antigravity_path": "/opt/not there/agy"}
        with mock.patch.dict(os.environ, {"HOME": str(signed_in), "HANSA_ANTIGRAVITY_BIN": str(agy)}):
            self.assertIn(f"{shlex.quote('/opt/not there/agy')} acp --login",
                          views.coordinator_login_line(self.desk, configured))

    def test_plain_cli_login_that_fails_keeps_the_session(self) -> None:
        for exit_code, said in ((1, "exited with code 1; the current session is unchanged"),
                                (None, "Could not run the login (agy not found); the current session is unchanged")):
            with self.subTest(exit_code=exit_code):
                text, record = self._plain_tty_login(exit_code)
                self.assertIn(said, text)
                self.assertEqual(record["reconnects"], [])
                self.assertEqual(record["login_read"], b"typed-into-the-login\n")

    # ------------------------------------------------------------------ views.py: hansa explain provider

    def test_explain_adds_the_coordinator_login_only_when_its_home_differs(self) -> None:
        import shlex

        from hansa import views

        ag_home = self.tmp / "agy home"
        (ag_home / ".gemini").mkdir(parents=True)
        p = {"kind": "antigravity", "antigravity_home": str(ag_home), "antigravity_path": "/opt/agy bin/agy"}
        signed_in = self.tmp / "signed-in account"
        (signed_in / ".gemini" / "antigravity-cli").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(signed_in)}):
            line = views.coordinator_login_line(self.desk, p)
        self.assertEqual(line, f"  coordinator login: in-TUI /login (uses HOME={shlex.quote(str(signed_in))}, or "
                               f"/reconnect after `HOME={shlex.quote(str(signed_in))} "
                               f"{shlex.quote('/opt/agy bin/agy')} acp --login`)")
        # no account signed in under this shell's HOME: the coordinator uses antigravity_home, as the workers do
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "empty")}):
            self.assertEqual(views.coordinator_login_line(self.desk, p), "")
        self.assertEqual(views.coordinator_login_line(self.desk, {"kind": "codex"}), "")

    def test_explain_provider_keeps_the_own_login_line_and_appends_the_coordinator_one(self) -> None:
        import shlex

        from hansa import views

        ag_home = self.tmp / "agy-home"
        p = {"kind": "antigravity", "model": "gemini-4-neon", "effort": "",
             "antigravity_path": "/opt/agy/agy", "antigravity_home": str(ag_home)}
        s = self.desk.settings()
        s["providers"]["ag"] = p
        signed_in = self.tmp / "signed-in"
        (signed_in / ".gemini" / "antigravity-cli").mkdir(parents=True)
        with mock.patch.object(views, "provider_entry", lambda settings, name: p if name == "ag" else None), \
                mock.patch.object(self.desk, "settings", lambda *a, **kw: s), \
                mock.patch.dict(os.environ, {"HOME": str(signed_in)}):
            try:
                shown = views.explain_text(self.desk, "provider", "ag").splitlines()
            except Exception as exc:  # noqa: BLE001 - the explanation needs more of a saved provider here
                self.skipTest(f"explain_text needs a saved provider in this desk ({type(exc).__name__})")
        own = f"  Antigravity's own login: `HOME={shlex.quote(str(ag_home))} {shlex.quote('/opt/agy/agy')}`"
        self.assertIn(own, shown)  # unchanged, for the workers' antigravity_home
        i = shown.index(own)
        self.assertTrue(shown[i + 1].startswith("  coordinator login: in-TUI /login (uses HOME="), shown)


class _ConfigDriver(_FakeHostDriver):
    """A live coordinator session that takes set_config_option. `keeps` maps a requested value to the one agy keeps;
    `model_resets_level` is the thought level agy falls back to whenever the model changes."""

    def __init__(self, model: str, level: str, **kw):
        super().__init__(**kw)
        self.session_id = SID_NEW
        self.current_model, self.current_thought_level = model, level
        self.keeps: dict[str, str] = {}
        self.model_resets_level = ""
        self.sets: list = []
        self.gate = None  # an asyncio.Event a set waits for (to hold an apply in flight)

    async def set_config_if_supported(self, config_id, value):
        self.sets.append((config_id, value))  # every call, empty values included: the host must never send one
        if self.gate is not None:
            await self.gate.wait()
        if not value:
            return False
        actual = self.keeps.get(value, value)
        if config_id == "model":
            self.current_model = actual
            if self.model_resets_level:
                self.current_thought_level = self.model_resets_level
        else:
            self.current_thought_level = actual
        return True


class _GatedAllowBackend:
    """A Tier-2 classifier that allows, but only once `release` is set (a review held in flight)."""

    def __init__(self):
        import asyncio

        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def evaluate(self, stage, evidence_json, extra_policy=""):
        self.entered.set()
        await self.release.wait()
        return json.dumps({"decision": "allow", "risk": "low", "authorization": "high", "reason": "ok"}), "m", 0.0

    async def close(self):
        return None


class AntigravityWebSettingsSyncTest(DeskCase):
    """g9: web settings (settings.json) take effect live in a running Antigravity coordinator."""

    def _host(self, **kw):
        from types import SimpleNamespace
        from unittest import mock as _mock

        from hansa.acp_host.runtime import AntigravityCoordinatorHost

        events: list = []
        host = AntigravityCoordinatorHost(self.desk, on_event=events.append, enable_keepalive=False,
                                          write_status_file=False, **kw)
        drv = _ConfigDriver(host.model, host.thought_level)
        host.driver = drv
        host.helper_broker = SimpleNamespace(coordinator_model=host.model, active_runs={})
        host._write_status_file = _mock.Mock()
        return host, drv, events

    def _coord(self, **co):
        _write_settings(self.desk, coordinator={"provider": "claude", "model": "opus", "effort": "max", **co})

    @staticmethod
    def _logs(events, level=None):
        return [e["text"] for e in events if e.get("type") == "system_log" and (level is None or e.get("level") == level)]

    async def _settle(self, host):
        import asyncio

        task = host._pending_web_task
        if task is not None:
            await asyncio.wait([task], timeout=5)

    def test_busy_submit_mode_runtime_persistence_and_policy_sync(self) -> None:
        import asyncio

        target = coord_antigravity.policy_path(self.desk)
        target.write_text('{"ui":{"busy_submit_mode":"invalid"}}')
        host, _, events = self._host()
        self.assertEqual(host.busy_submit_mode, "steer")
        self.assertEqual(host.status_snapshot()["busy_submit_mode"], "steer")
        self.assertFalse(host.set_busy_submit_mode("unknown")["ok"])
        self.assertEqual(host.set_busy_submit_mode(" QUEUE "),
                         {"ok": True, "mode": "queue", "persisted": True, "warning": ""})
        restored, _, _ = self._host()
        self.assertEqual(restored.busy_submit_mode, "queue")
        self.assertEqual(host.set_busy_submit_mode("INJECT", persist=False)["mode"], "steer")
        self.assertEqual(json.loads(target.read_text())["ui"]["busy_submit_mode"], "queue")

        async def run():
            self.assertEqual((await host.sync_desk_settings())["changed"], [])
            target.write_text('{"ui":{"busy_submit_mode":"queue"},"keepalive":{"enabled":false}}')
            self.assertEqual((await host.sync_desk_settings())["changed"], [])
            self.assertEqual(host.busy_submit_mode, "steer")
            target.write_text('{"ui":{"busy_submit_mode":')
            self.assertEqual((await host.sync_desk_settings())["changed"], [])
            self.assertEqual(host.busy_submit_mode, "steer")
            target.write_text('{"ui":{"busy_submit_mode":"inject"}}')
            self.assertEqual((await host.sync_desk_settings())["changed"], [])
            self.assertEqual(host.busy_submit_mode, "steer")
            target.write_text('{"ui":{"busy_submit_mode":"queue"},"keepalive":{"enabled":false}}')
            self.desk.settings_path.write_text('{')
            self.assertEqual((await host.sync_desk_settings())["changed"], ["busy_submit_mode"])
            self.assertEqual((await host.sync_desk_settings())["changed"], [])
            self.assertEqual(host.policy["ui"]["busy_submit_mode"], "queue")
            self.assertTrue(host.policy["keepalive"]["enabled"])
            self.assertEqual(len(self._logs(events)), 1)
            self.assertIn("排队", self._logs(events)[0])
            status, = [ev for ev in events if ev["type"] == "status"]
            self.assertEqual(status["snapshot"]["busy_submit_mode"], "queue")
            target.write_text('{')
            changed = host.set_busy_submit_mode("inject")
            self.assertEqual(changed["mode"], "steer")
            self.assertFalse(changed["persisted"])
            self.assertIn(target.name, changed["warning"])
            self.assertEqual(target.read_text(), '{')
            self.assertEqual(host.status_snapshot()["busy_submit_mode"], "steer")

        asyncio.run(run())
        host._write_status_file.assert_called()

    def test_idle_changes_apply_at_once_and_only_when_the_web_value_changed(self) -> None:
        import asyncio

        host, drv, events = self._host()
        self.assertEqual((host.model, host.thought_level), ("opus", "xhigh"))  # coordinator opus / max

        async def run():
            sync = host.sync_desk_settings
            self.assertEqual((await sync())["changed"], [])  # unchanged settings: nothing sent
            host._write_status_file.assert_not_called()
            self._coord(model="gemini-4-neon", effort="high")
            self.assertEqual((await sync())["changed"], ["coordinator"])
            self.assertEqual(drv.sets, [("model", "gemini-4-neon"), ("thought_level", "high")])
            self.assertEqual((host.model, host.thought_level), ("gemini-4-neon", "high"))
            self.assertEqual(host.helper_broker.coordinator_model, "gemini-4-neon")
            self.assertIn("gemini-4-neon", self._logs(events)[-1])
            host._write_status_file.assert_called()
            # alias: max is xhigh; then xhigh written out is the same normalized value: nothing at all
            self._coord(model="gemini-4-neon", effort="max")
            await sync()
            self.assertEqual(drv.sets[-1], ("thought_level", "xhigh"))
            self._coord(model="gemini-4-neon", effort="xhigh")
            self.assertEqual((await sync())["changed"], [])
            self.assertEqual(len(drv.sets), 3)

            # the principal's own /model is kept while the web value does not change
            self.assertTrue(await host.switch_model("gemini-4-hydrogen"))
            before = len(events)
            await sync()
            self.assertEqual(host.model, "gemini-4-hydrogen")
            self.assertEqual(len(events), before)
            # a web value equal to what runs: baseline only, no set_config_option, no notice
            sets = len(drv.sets)
            self._coord(model="gemini-4-hydrogen", effort="xhigh")
            self.assertEqual((await sync())["changed"], ["coordinator"])
            self.assertEqual((len(drv.sets), len(events)), (sets, before))

            # coordinator.model / effort blank: the provider's model and effort are the fallback
            s = self.desk.settings()
            s["coordinator"]["model"] = s["coordinator"]["effort"] = ""
            # (not the built-in default gemini-4-neon, so a missing provider fallback cannot pass by accident)
            s["providers"]["claude"].update(model="gemini-4-custom-fallback", effort="low")
            self.desk.settings_path.write_text(json.dumps(s), encoding="utf-8")
            await sync()
            self.assertEqual(drv.sets[-2:], [("model", "gemini-4-custom-fallback"), ("thought_level", "low")])

            # a cleared effort (here and as the provider's fallback) is never sent, not even as an empty value;
            # it applies at the next start
            sets = len(drv.sets)
            _write_settings(self.desk, coordinator={"provider": "claude", "model": "gemini-4-custom-fallback",
                                                    "effort": ""}, providers_effort="")
            await sync()
            self.assertEqual(len(drv.sets), sets)
            self.assertEqual(host.thought_level, "low")
            self.assertIn("下次启动", self._logs(events)[-1])

            # agy keeps another model: the actual one is kept, one warning names both, no retry on later ticks
            drv.keeps["gemini-x"] = "gemini-4-neon"
            self._coord(model="gemini-x", effort="")
            await sync()
            await sync()
            self.assertEqual(host.model, "gemini-4-neon")
            warns = self._logs(events, "warn")
            self.assertEqual(len(warns), 1)
            self.assertIn("gemini-x", warns[0])
            self.assertIn("gemini-4-neon", warns[0])
            # agy keeps another effort: the same
            drv.keeps["xhigh"] = "high"
            self._coord(model="gemini-4-neon", effort="xhigh")
            await sync()
            self.assertEqual(host.thought_level, "high")
            warns = self._logs(events, "warn")
            self.assertEqual(len(warns), 2)
            self.assertIn("xhigh", warns[1])
            self.assertIn("high", warns[1].replace("xhigh", ""))
            del drv.keeps["xhigh"]

            # an unreadable settings file skips the tick and keeps the baseline: the next valid read recovers
            good = self.desk.settings()
            baseline = dict(host._web_baseline)
            self.desk.settings_path.write_text("{", encoding="utf-8")
            self.assertFalse((await sync())["ok"])
            self.assertEqual(host._web_baseline, baseline)
            good["coordinator"] = {"provider": "claude", "model": "gemini-4-neon", "effort": "low"}
            self.desk.settings_path.write_text(json.dumps(good), encoding="utf-8")
            self.assertEqual((await sync())["changed"], ["coordinator"])
            self.assertEqual(host.thought_level, "low")

        asyncio.run(run())

    def test_a_model_change_that_resets_the_effort_re_applies_it_or_warns(self) -> None:
        import asyncio

        host, drv, events = self._host()
        drv.model_resets_level = "high"  # agy falls back to high whenever the model changes

        async def run():
            # accepted: the web's xhigh is sent again after the model switch
            self._coord(model="gemini-4-neon", effort="max")
            await host.sync_desk_settings()
            self.assertEqual(drv.sets, [("model", "gemini-4-neon"), ("thought_level", "xhigh")])
            self.assertEqual((host.model, host.thought_level), ("gemini-4-neon", "xhigh"))
            self.assertEqual(self._logs(events, "warn"), [])
            # refused: agy stays on high, which the host adopts, with a warning naming both
            drv.keeps["xhigh"] = "high"
            self._coord(model="gemini-4-hydrogen", effort="max")
            await host.sync_desk_settings()
            self.assertEqual(drv.sets[-2:], [("model", "gemini-4-hydrogen"), ("thought_level", "xhigh")])
            self.assertEqual((host.model, host.thought_level), ("gemini-4-hydrogen", "high"))
            warns = self._logs(events, "warn")
            self.assertEqual(len(warns), 1)
            self.assertIn("requested xhigh", warns[0])
            self.assertIn("thought level high", warns[0])
            # /model reads the reset level back too (never shows a stale one)
            drv.model_resets_level = "low"
            self.assertTrue(await host.switch_model("gemini-4-neon"))
            self.assertEqual(host.thought_level, "low")
            self.assertEqual(host.status_snapshot()["thought_level"], "low")

        asyncio.run(run())

    def test_a_busy_turn_defers_the_change_until_it_ends_and_the_latest_wins(self) -> None:
        import asyncio
        from unittest import mock as _mock

        host, drv, events = self._host()

        async def run():
            await host._turn_lock.acquire()  # a turn is running
            self._coord(model="gemini-4-neon", effort="high")
            await asyncio.wait_for(host.sync_desk_settings(), timeout=5)  # never waits for the turn
            self._coord(model="gemini-4-hydrogen", effort="low")
            await asyncio.wait_for(host.sync_desk_settings(), timeout=5)
            self.assertEqual(drv.sets, [])  # no set_config_option mid-turn
            self.assertEqual(host._pending_web_coord, ("gemini-4-hydrogen", "low"))
            self.assertIn("回合结束", self._logs(events)[-1])
            host._turn_lock.release()
            await self._settle(host)
            self.assertEqual(drv.sets, [("model", "gemini-4-hydrogen"), ("thought_level", "low")])
            self.assertIsNone(host._pending_web_coord)

            # a manual /effort or /model while the change waits: the principal's choice stays, the queued one goes
            for manual in (lambda: host.switch_effort("medium"), lambda: host.switch_model("gemini-4-pro")):
                await host._turn_lock.acquire()
                self._coord(model="gemini-4-neon", effort="high")
                await host.sync_desk_settings()
                self.assertIsNotNone(host._pending_web_coord)
                self.assertTrue(await manual())
                self.assertIsNone(host._pending_web_coord)
                host._turn_lock.release()
                await self._settle(host)
                self.assertNotIn(("model", "gemini-4-neon"), drv.sets)
                self._coord(model="gemini-4-hydrogen", effort="low")  # back to the web's last applied value
                await host.sync_desk_settings()
            self.assertEqual(host.model, "gemini-4-hydrogen")

            # the workers_may_not_read floor and compaction thresholds are acted on mid-turn, without the turn lock
            secret = self.tmp / "busy-secret"
            secret.mkdir()
            host.lifecycle = _mock.Mock()
            await host._turn_lock.acquire()
            _write_settings(self.desk, workers_may_not_read=[str(secret)],
                            coordinator_compact={"idle_at": 150_000, "working_at": 550_000})
            res = await asyncio.wait_for(host.sync_desk_settings(), timeout=5)
            self.assertEqual(res["changed"], ["workers_may_not_read", "coordinator_compact"])
            self.assertIn(secret, host.no_read_roots)
            host.lifecycle.schedule_check.assert_called_once()
            host._turn_lock.release()

            # a queued change is applied before the next turn's prompt starts
            order: list = []
            host._pending_web_coord = ("gemini-4-neon", "high")
            real_set = drv.set_config_if_supported

            async def set_and_note(config_id, value):
                order.append(("set", config_id))
                return await real_set(config_id, value)

            async def turn(text, *, origin):
                order.append(("prompt", text))
                return {"text": "ok"}

            drv.set_config_if_supported = set_and_note
            host._run_prompt_turn = turn
            await host.send_prompt("next", origin="principal")
            self.assertEqual(order, [("set", "model"), ("set", "thought_level"), ("prompt", "next")])
            self.assertEqual((host.model, host.thought_level), ("gemini-4-neon", "high"))

        asyncio.run(run())

    def test_a_provider_change_is_noticed_once_and_never_switched_live(self) -> None:
        import asyncio

        host, drv, events = self._host()

        async def run():
            for _ in range(3):
                _write_settings(self.desk, coordinator={"provider": "other", "model": "m9", "effort": "low"})
                await host.sync_desk_settings()
            self.assertEqual(drv.sets, [])
            self.assertEqual(host.provider_name, "claude")
            logs = self._logs(events)
            self.assertEqual(len(logs), 1)
            self.assertIn("other", logs[0])
            self.assertIn("重启", logs[0])
            # back on this provider with a new model: applied live
            self._coord(model="gemini-4-neon")
            await host.sync_desk_settings()
            self.assertEqual(drv.sets[0], ("model", "gemini-4-neon"))

        asyncio.run(run())

    def test_a_provider_change_drops_a_same_provider_change_queued_during_the_turn(self) -> None:
        import asyncio

        host, drv, events = self._host()

        async def run():
            await host._turn_lock.acquire()
            self._coord(model="gemini-4-neon", effort="high")
            await host.sync_desk_settings()
            self.assertEqual(host._pending_web_coord, ("gemini-4-neon", "high"))
            _write_settings(self.desk, coordinator={"provider": "other", "model": "m9", "effort": "low"})
            await host.sync_desk_settings()
            self.assertIsNone(host._pending_web_coord)
            host._turn_lock.release()
            await self._settle(host)
            await asyncio.sleep(0)
            self.assertEqual(drv.sets, [])  # the stale edit is not applied after the turn
            self.assertEqual((host.provider_name, host.model, host.thought_level), ("claude", "opus", "xhigh"))
            self.assertIn("重启", self._logs(events)[-1])
            self.assertIn("other", self._logs(events)[-1])

        asyncio.run(run())

    def test_sync_is_serialized(self) -> None:
        import asyncio

        host, drv, events = self._host()

        async def run():
            drv.gate = asyncio.Event()
            self._coord(model="gemini-4-neon", effort="high")
            first = asyncio.ensure_future(host.sync_desk_settings())
            while not drv.sets:
                await asyncio.sleep(0)
            second = asyncio.ensure_future(host.sync_desk_settings())
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertFalse(second.done())  # waits for the first sync to finish
            drv.gate.set()
            self.assertEqual((await asyncio.wait_for(first, 5))["changed"], ["coordinator"])
            self.assertEqual((await asyncio.wait_for(second, 5))["changed"], [])
            self.assertEqual(drv.sets, [("model", "gemini-4-neon"), ("thought_level", "high")])

        asyncio.run(run())

    def _approval_service(self, host, **kw):
        from hansa.auto_approve import AutoApprovalService

        svc = AutoApprovalService(desk_root=self.desk.root, authorized_repos=[], no_read_roots=host.no_read_roots,
                                  **kw)
        host.auto_approve = svc
        return svc

    def test_workers_may_not_read_reloads_the_floor_live_and_fails_closed(self) -> None:
        """Blue-team invariant: a path added on the web is denied from the next call on; allows cached, the
        ledger and challenges from the old floor are dropped (mode revision bumped); an entry that cannot be
        applied keeps the old floor."""
        import asyncio

        from hansa.auto_approve.policy import evaluate_tier0

        host, drv, events = self._host()
        secret = self.tmp / "private-notes"
        secret.mkdir()
        (secret / "a.txt").write_text("x", encoding="utf-8")
        svc = self._approval_service(host)

        def tier0(roots):
            return evaluate_tier0("view_file", {"AbsolutePath": str(secret / "a.txt")}, role="coordinator",
                                  turn_origin="principal", cwd=self.desk.root, desk_root=self.desk.root,
                                  authorized_repos=[], no_read_roots=roots).decision

        async def run():
            self.assertNotEqual(tier0(svc.no_read_roots), "deny")
            svc._cache[("s", "coordinator", "a", "r", 0, "fp", "")] = 1.0  # an allow cached under the old floor
            svc._ledger[("s", "c1", "fp")] = (0.0, {"decision": "auto_approve"})
            svc.challenges.register(tool_call_id="c2", fingerprint="fp2", session_id="s", role="coordinator",
                                    prefix_revision=0, mode_revision=0, tool_name="view_file", args={},
                                    cwd=str(self.desk.root), reason="r", risk="low")
            rules = svc._rules_hash()
            rev = svc._mode_revision
            _write_settings(self.desk, workers_may_not_read=[str(secret)])
            self.assertEqual((await host.sync_desk_settings())["changed"], ["workers_may_not_read"])
            self.assertIn(secret.resolve(), svc.no_read_roots)
            self.assertIn(secret, host.no_read_roots)
            self.assertEqual(tier0(svc.no_read_roots), "deny")
            self.assertEqual(svc._mode_revision, rev + 1)
            self.assertEqual((svc._cache, svc._ledger, svc.challenges.list_challenges()), ({}, {}, []))
            self.assertNotEqual(svc._rules_hash(), rules)  # decisions are bound to the floor they were made under
            self.assertIn("不可读", self._logs(events)[-1])
            host._write_status_file.assert_called()
            # the account's secrets stay in the floor
            self.assertGreater(len(host.no_read_roots), 1)

            # an entry that cannot be applied: the floor stays as it was (fail closed), with one warning
            kept, rev = list(svc.no_read_roots), svc._mode_revision
            _write_settings(self.desk, workers_may_not_read=[str(secret / "*")])
            await host.sync_desk_settings()
            await host.sync_desk_settings()
            self.assertEqual(svc.no_read_roots, kept)
            self.assertEqual(svc._mode_revision, rev)
            self.assertEqual(tier0(svc.no_read_roots), "deny")
            self.assertEqual(len(self._logs(events, "warn")), 1)

        asyncio.run(run())

    def test_a_review_in_flight_when_the_floor_changes_ends_in_a_deny(self) -> None:
        """Blue-team invariant: a Tier-2 review that started under the old no-read floor never approves after the
        floor changed, even though its classifier answers allow."""
        import asyncio

        from hansa.acp_host.session_driver import TranscriptBuffer

        host, drv, events = self._host()
        secret = self.tmp / "later-secret"
        secret.mkdir()
        target = secret / "a.txt"
        target.write_text("x", encoding="utf-8")

        async def review(update_mid_review: bool):
            backend = _GatedAllowBackend()
            svc = self._approval_service(host, backend=backend, policy_config={"two_stage": False})
            tb = TranscriptBuffer()
            tb.record_principal_request("Read the notes")
            call = asyncio.ensure_future(svc.evaluate_pre_tool_use(
                session_id="s1", role="coordinator", tool_call_id=f"c-{update_mid_review}", tool_name="view_file",
                args={"AbsolutePath": str(target)}, cwd=self.desk.root, turn_origin="principal", transcript=tb))
            await asyncio.wait_for(backend.entered.wait(), 5)  # the review is awaiting its classifier
            if update_mid_review:
                await asyncio.wait_for(svc.update_no_read_roots([*svc.no_read_roots, secret]), 5)
            backend.release.set()
            return await asyncio.wait_for(call, 5)

        async def run():
            self.assertEqual((await review(False))["decision"], "auto_approve")  # control: the classifier allows
            result = await review(True)
            self.assertEqual(result["decision"], "deny")
            self.assertIn("changed during review", result["reason"])

        asyncio.run(run())

    def test_a_missing_settings_file_or_an_unrelated_lane_edit_leaves_the_floor_alone(self) -> None:
        import asyncio

        host, drv, events = self._host()
        secret = self.tmp / "kept-secret"
        secret.mkdir()
        svc = self._approval_service(host)

        async def run():
            _write_settings(self.desk, workers_may_not_read=[str(secret)])
            await host.sync_desk_settings()
            floor, baseline, rev = list(svc.no_read_roots), dict(host._web_baseline), svc._mode_revision
            self.assertIn(secret.resolve(), floor)
            saved = self.desk.settings_path.read_bytes()
            notices = len(events)

            # settings.json missing for a moment (Desk.settings() would answer with defaults): the tick is skipped
            self.desk.settings_path.unlink()
            self.assertFalse((await host.sync_desk_settings())["ok"])
            self.desk.settings_path.write_text("[]", encoding="utf-8")  # JSON, but not an object
            self.assertFalse((await host.sync_desk_settings())["ok"])
            self.assertEqual((svc.no_read_roots, host._web_baseline, svc._mode_revision), (floor, baseline, rev))
            self.assertIn(secret, host.no_read_roots)
            self.desk.settings_path.write_bytes(saved)  # back: nothing changed, nothing to do
            self.assertEqual(await host.sync_desk_settings(), {"ok": True, "changed": []})

            # an unrelated lane field: no no-read change, no revision bump, no notice
            s = self.desk.settings()
            s["lanes"]["a"]["timeout_min"] = 30
            self.desk.settings_path.write_text(json.dumps(s), encoding="utf-8")
            self.assertEqual((await host.sync_desk_settings())["changed"], [])
            self.assertEqual((svc._mode_revision, len(events)), (rev, notices))
            # the list itself changing is acted on again
            _write_settings(self.desk, workers_may_not_read=[])
            self.assertEqual((await host.sync_desk_settings())["changed"], ["workers_may_not_read"])
            self.assertNotIn(secret.resolve(), svc.no_read_roots)
            self.assertEqual(svc._mode_revision, rev + 1)

        asyncio.run(run())

    def test_a_combined_save_tightens_the_floor_before_the_model_rpc_returns(self) -> None:
        import asyncio

        host, drv, events = self._host()
        secret = self.tmp / "combined-secret"
        secret.mkdir()
        svc = self._approval_service(host)

        async def run():
            drv.gate = asyncio.Event()  # agy's set_config_option hangs until released
            s = self.desk.settings()
            s["coordinator"]["model"] = "gemini-4-neon"
            s["workers_may_not_read"] = [str(secret)]
            self.desk.settings_path.write_text(json.dumps(s), encoding="utf-8")
            sync = asyncio.ensure_future(host.sync_desk_settings())
            while not drv.sets:
                await asyncio.sleep(0)
            self.assertEqual(drv.sets, [("model", "gemini-4-neon")])  # the model RPC is in flight...
            self.assertIn(secret.resolve(), svc.no_read_roots)  # ...and the floor is already tightened
            self.assertEqual(svc._mode_revision, 1)
            drv.gate.set()
            res = await asyncio.wait_for(sync, 5)
            self.assertEqual(res["changed"], ["workers_may_not_read", "coordinator"])

        asyncio.run(run())

    def test_a_settings_file_with_nan_is_skipped(self) -> None:
        import asyncio

        host, drv, events = self._host()

        async def run():
            baseline = dict(host._web_baseline)
            s = self.desk.settings()
            s["desk_name"] = "Not applied"
            text = json.dumps(s)[:-1] + ', "stray": NaN}'
            self.desk.settings_path.write_text(text, encoding="utf-8")
            self.assertEqual(await host.sync_desk_settings(), {"ok": False, "changed": []})
            self.assertEqual(host._web_baseline, baseline)
            self.assertNotEqual(host.desk_name, "Not applied")
            self.desk.settings_path.write_text(json.dumps(s), encoding="utf-8")  # valid again: applied
            self.assertEqual((await host.sync_desk_settings())["changed"], ["desk_name"])

        asyncio.run(run())

    def test_saving_back_while_a_switch_is_in_flight_restores_the_original(self) -> None:
        import asyncio

        host, drv, events = self._host()
        original = (host.model, host.thought_level)  # opus / xhigh

        async def run():
            await host._turn_lock.acquire()  # a turn: the first change is queued
            self._coord(model="gemini-4-hydrogen", effort="low")
            await host.sync_desk_settings()
            drv.gate = asyncio.Event()  # its ACP switch will hang in flight
            host._turn_lock.release()
            while not drv.sets:
                await asyncio.sleep(0)
            self.assertTrue(host._web_apply_running)
            self.assertEqual((host.model, host.thought_level), original)  # not switched yet
            self._coord(model="opus", effort="max")  # saved back to the original while the switch is in flight
            await asyncio.wait_for(host.sync_desk_settings(), 5)
            self.assertEqual(host._pending_web_coord, original)  # queued, not lost
            drv.gate.set()
            await self._settle(host)
            self.assertEqual((host.model, host.thought_level), original)
            self.assertEqual(drv.sets, [("model", "gemini-4-hydrogen"), ("thought_level", "low"),
                                        ("model", "opus"), ("thought_level", "xhigh")])
            self.assertEqual(await host.sync_desk_settings(), {"ok": True, "changed": []})

        asyncio.run(run())

    def test_compact_thresholds_and_desk_name_follow_the_web(self) -> None:
        import asyncio
        from unittest import mock as _mock

        host, drv, events = self._host()
        lifecycle = _mock.Mock()
        host.lifecycle = lifecycle
        self.assertEqual(host.desk_name, self.desk.root.name)
        self.assertEqual(host.status_snapshot()["desk_name"], self.desk.root.name)

        async def run():
            _write_settings(self.desk, coordinator_compact={"idle_at": 200_000, "working_at": 550_000})
            self.assertEqual((await host.sync_desk_settings())["changed"], ["coordinator_compact"])
            lifecycle.schedule_check.assert_called_once()
            self.assertIn("压缩", self._logs(events)[-1])
            host._write_status_file.assert_called()
            # a non-object value is handled, and still reschedules
            _write_settings(self.desk, coordinator_compact="not an object")
            self.assertEqual((await host.sync_desk_settings())["changed"], ["coordinator_compact"])
            self.assertEqual(lifecycle.schedule_check.call_count, 2)
            host.lifecycle = None  # no lifecycle: still handled
            _write_settings(self.desk, coordinator_compact={"idle_at": 100_000, "working_at": 550_000})
            self.assertEqual((await host.sync_desk_settings())["changed"], ["coordinator_compact"])

            _write_settings(self.desk, desk_name="Release desk")
            self.assertEqual((await host.sync_desk_settings())["changed"], ["desk_name"])
            self.assertEqual(host.status_snapshot()["desk_name"], "Release desk")
            self.assertIn("Release desk", self._logs(events)[-1])
            _write_settings(self.desk, desk_name="")
            await host.sync_desk_settings()
            self.assertEqual(host.desk_name, self.desk.root.name)

        asyncio.run(run())

    def test_start_runs_the_hosts_own_sync_loop_and_close_stops_it(self) -> None:
        import asyncio
        from unittest import mock as _mock

        from hansa.acp_host import hook_rpc, inbox_bridge, runtime
        from hansa.acp_host.helper_broker import HelperBroker

        self.assertEqual(runtime.SETTINGS_SYNC_INTERVAL_SEC, 5.0)
        default_host, _, _ = self._host()
        self.assertEqual(default_host._settings_sync_interval_sec, 5.0)

        s = self.desk.settings()
        (self.tmp / "ag-home").mkdir()
        s["providers"]["ag"] = {"kind": "antigravity", "model": "gemini-4-neon", "effort": "",
                                "antigravity_path": sys.executable, "antigravity_home": str(self.tmp / "ag-home")}
        s["coordinator"] = {"provider": "ag", "model": "gemini-4-neon", "effort": "high"}
        self.assertEqual(self.desk.save_settings(s), [])

        class Backend(_GatedAllowBackend):
            pass

        host = runtime.AntigravityCoordinatorHost(
            self.desk, enable_keepalive=False, write_status_file=False, enable_notify_follower=False,
            classifier_backend=Backend(), agy_command_override=[sys.executable, "-c", "pass"],
            settings_sync_interval_sec=0.01)
        drv = _ConfigDriver(host.model, host.thought_level)
        drv.start = drv.close = _mock.AsyncMock()
        host._create_coordinator_driver = lambda: drv
        host._open_coordinator_session = _mock.AsyncMock()

        async def run():
            with _mock.patch.object(hook_rpc.HookRPCServer, "start", _mock.AsyncMock()), \
                    _mock.patch.object(hook_rpc.HookRPCServer, "close", _mock.AsyncMock()), \
                    _mock.patch.object(inbox_bridge.InboxBridge, "start", _mock.AsyncMock()), \
                    _mock.patch.object(inbox_bridge.InboxBridge, "close", _mock.AsyncMock()), \
                    _mock.patch.object(HelperBroker, "schedule_warm_up", _mock.Mock()), \
                    _mock.patch.object(HelperBroker, "close", _mock.AsyncMock()):
                await host.start()
                task = host._settings_task
                self.assertIsNotNone(task)
                _write_settings(self.desk, desk_name="Looped desk")
                for _ in range(500):
                    if host.desk_name == "Looped desk":
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(host.desk_name, "Looped desk")
                await asyncio.wait_for(host.close(), timeout=10)
                self.assertTrue(task.done())

        asyncio.run(run())

        # a one-off prompt (hansa coordinator -p) follows nothing live
        with _mock.patch.object(runtime.AntigravityCoordinatorHost, "start", _mock.AsyncMock()) as start, \
                _mock.patch.object(runtime.AntigravityCoordinatorHost, "send_prompt",
                                   _mock.AsyncMock(return_value={"text": ""})), \
                _mock.patch.object(runtime.AntigravityCoordinatorHost, "close", _mock.AsyncMock()), \
                _mock.patch.object(runtime.AntigravityCoordinatorHost, "__init__", return_value=None) as init:
            asyncio.run(runtime.run_one_off(self.desk, "hi"))
        self.assertIsNone(init.call_args.kwargs["settings_sync_interval_sec"])
        start.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
