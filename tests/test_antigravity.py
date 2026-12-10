"""The tests of the Antigravity provider (kind antigravity: its settings, the fences it shares with Codex, and what a run
of it gets), with the adapter (contrib/antigravity) replaced by a stub."""
import asyncio
import copy
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import alert, cli, notify, plugin, shipped, up, views, web  # noqa: E402
from hansa.desk import Desk, provider_entry, public_settings, validate, write_json  # noqa: E402
from hansa.run import Dispatcher, provider_problem, waiting_reason  # noqa: E402
from tests.kit import setUpModule, as_home  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class AntigravitySettingsTest(DeskCase):
    """Settings of kind antigravity: antigravity_path and antigravity_home, and the fences they share with Codex's
    codex_path and codex_home (desk._AdapterFences). For each shared fence, Codex's sentence is held as it was."""

    def ag_settings(self, **fields):
        s = self.desk.settings()
        s["providers"]["ag"] = {"kind": "antigravity", "model": "gemini-4-neon-high", "effort": "",
                                "antigravity_path": str(self.tmp / "tools" / "agy"),
                                "antigravity_home": str(self.tmp / "agy-home"), **fields}
        return s

    def codex_settings(self, **fields):
        s = self.desk.settings()
        s["providers"]["codex"] = {"kind": "codex", "model": "gpt-example", "effort": "high",
                                   "codex_path": str(self.tmp / "tools" / "codex"),
                                   "codex_home": str(self.tmp / "codex-login"), **fields}
        return s

    def refused(self, s, name):
        return [p for p in validate(s, self.desk.root) if str(p).startswith(f"provider {name}:")]

    def said(self, s, name):
        return [str(p) for p in self.refused(s, name)]

    def test_dependency_free_suite_loads_without_acp_and_counts_vendored_memory_once(self):
        check = """
import importlib.util
import unittest
from tests import run_parallel
from tests.test_project_memory import VendoredMemoryTest

assert importlib.util.find_spec('acp') is None
acp_suites = {'tests.test_acp_host', 'tests.test_helper_broker', 'tests.test_antigravity_e2e',
              'tests.test_coord_antigravity_acp'}
cases = run_parallel.load_tests(list(run_parallel.SUITES))
skips = [case for case in cases if case.id() in acp_suites or type(case).__module__ in acp_suites]
assert sorted(case.id() for case in skips) == sorted(acp_suites)
result = unittest.TestResult()
unittest.TestSuite(skips).run(result)
assert len(result.skipped) == len(skips) and all("ACP SDK is not installed" in why for _, why in result.skipped)
loader = unittest.TestLoader()
memory = [test.id() for test in cases if type(test) is VendoredMemoryTest]
assert sorted(memory) == sorted(test.id() for test in loader.loadTestsFromTestCase(VendoredMemoryTest)), memory
"""
        result = subprocess.run([sys.executable, "-E", "-S", "-c", check], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pi_tui_includes_only_its_tracked_assets_in_shipped_code(self):
        prefix = Path("acp_host/pi_tui")
        for asset in ("main.mjs", "package.json", "package-lock.json"):
            self.assertTrue(shipped(prefix / asset), asset)
        for extra in ("main.mjs~", "node_modules/package.json", "._package.json"):
            self.assertFalse(shipped(prefix / extra), extra)

    def test_antigravity_next_start_compaction_combines_page_and_policy_limits(self):
        from hansa import coord_antigravity

        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag", "model": "gemini-4-neon", "effort": "low"}
        s["coordinator_compact"] = {"idle_at": 200_000, "working_at": 300_000}
        self.assertEqual(self.desk.save_settings(s, by="page"), [])
        started_at = time.time()
        write_json(self.desk.state_dir / "coordinator.json", {"kind": "antigravity", "at": started_at})
        self.desk.mod_dir.mkdir(parents=True, exist_ok=True)
        write_json(self.desk.mod_dir / "start.json", {"start": started_at, "kind": "antigravity", "provider": "ag",
                   "model": "gemini-4-neon", "effort": "low", "page_provider": "ag", "page_model": "gemini-4-neon",
                   "page_effort": "low"})
        path = coord_antigravity.policy_path(self.desk)
        write_json(path, {"context": {"idle_compact_tokens": 0, "working_compact_tokens": 350_000,
                                      "hard_rotate_tokens": 0}})
        st = plugin.status(self.desk)
        line = plugin.settings_line(s, st)
        for words in ("idle disabled", "working at 300,000", "hard rotate disabled"):
            self.assertIn(words, line)
        write_json(path, {"context": {"idle_compact_tokens": 180_000, "working_compact_tokens": 0,
                                      "hard_rotate_tokens": None}})
        line = plugin.settings_line(s, plugin.status(self.desk))
        for words in ("idle at 180,000", "working disabled", "hard rotate at 440,000"):
            self.assertIn(words, line)

    def test_live_snapshot_rejects_stale_timestamps_and_checks_process_start(self):
        path = self.desk.state_dir / "coordinator-status.json"
        fixture = {"pid": os.getpid(), "busy": True}
        for extra in ({}, {"updated_at": False}, {"updated_at": time.time() - 180}, {"updated_at": time.time() + 180},
                      *({"updated_at": x} for x in (float("nan"), float("inf"), float("-inf")))):
            with self.subTest(extra=extra):
                write_json(path, {**fixture, **extra})
                self.assertFalse(web._antigravity_status(self.desk)["running"])
                self.assertIsNone(notify._antigravity_status_row(self.desk, os.getpid()))
        write_json(path, {**fixture, "updated_at": time.time(), "pid_start": "seen-start"})
        with unittest.mock.patch.object(notify, "alive", side_effect=lambda pid, start: start == "seen-start") as alive:
            self.assertTrue(web._antigravity_status(self.desk)["running"])
            alive.assert_called_with(os.getpid(), "seen-start")
            self.assertIsNone(notify._antigravity_status_row(self.desk, os.getpid(), "another-start"))
        write_json(path, {**fixture, "updated_at": time.time()})
        write_json(self.desk.state_dir / up.COORDINATOR_START, {"kind": "coordinator", "coordinator_kind": "antigravity",
                   "session": {"pid": os.getpid(), "start": "old-start"}})
        with unittest.mock.patch.object(notify, "alive", return_value=False) as alive:
            self.assertFalse(web._antigravity_status(self.desk)["running"])
            alive.assert_called_once_with(os.getpid(), "old-start")

    def test_status_reports_running_compaction_limits_and_labels_next_start_limits(self):
        from hansa import coord_antigravity

        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        s["coordinator_compact"] = {"idle_at": 200_000, "working_at": 300_000}
        self.assertEqual(self.desk.save_settings(s, by="page"), [])
        write_json(coord_antigravity.policy_path(self.desk), {"context": {
            "idle_compact_tokens": 180_000, "working_compact_tokens": 390_000, "hard_rotate_tokens": 440_000,
        }})

        session = {"pid": os.getpid(), "start": up.proc_start(os.getpid())}
        write_json(self.desk.state_dir / "coordinator.json", {"kind": "antigravity", "at": time.time()})
        write_json(self.desk.state_dir / up.COORDINATOR_START, {
            "kind": "coordinator", "coordinator_kind": "antigravity", "session": session,
        })
        snapshot = {**session, "updated_at": time.time(), "context_limits": {
            "idle_compact_tokens": 0, "working_compact_tokens": 320_000, "hard_rotate_tokens": 410_000,
        }}
        path = self.desk.state_dir / up.COORDINATOR_STATUS
        write_json(path, snapshot)

        running = self.compaction_line()
        for words in ("running", "idle disabled", "working at 320,000", "hard rotate at 410,000"):
            self.assertIn(words, running)
        write_json(path, {**snapshot, "start": "different-process"})
        unavailable = self.compaction_line()
        for words in ("limits are not known", "next start", "idle at 180,000", "working at 300,000"):
            self.assertIn(words, unavailable)
        self.assertNotIn("320,000", unavailable)
        write_json(path, snapshot)
        with unittest.mock.patch.object(up, "alive", return_value=False), \
             unittest.mock.patch.object(notify, "alive", return_value=False):
            stopped = self.compaction_line()
        for words in ("next start", "idle at 180,000", "working at 300,000", "hard rotate at 440,000"):
            self.assertIn(words, stopped)
        for name in ("coordinator.json", up.COORDINATOR_START, up.COORDINATOR_STATUS):
            (self.desk.state_dir / name).unlink()
        self.assertEqual(self.compaction_line(), stopped)

    def test_status_reports_antigravity_policy_after_a_stopped_claude_coordinator_switch(self):
        from hansa import coord_antigravity

        cli.coordinator_desk(self.desk, os.getuid())
        self.assertEqual(up.record_coordinator(self.desk, "", []), "")
        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        self.assertTrue(web._save_settings(self.desk, {"settings": s})["ok"])
        write_json(coord_antigravity.policy_path(self.desk), {"context": {
            "idle_compact_tokens": 180_000, "working_compact_tokens": 390_000,
        }})

        self.assertEqual(up.restart_plan(self.desk, up.read_coordinator(self.desk))["coordinator_kind"], "antigravity")
        with unittest.mock.patch.object(up, "alive", return_value=False):
            line = self.compaction_line()
        for words in ("Antigravity", "next start", "idle at 180,000", "working at 390,000"):
            self.assertIn(words, line)
        self.coordinator_status_record("busy")
        self.assertIn("at work since", self.hansa("status"))
        self.assertEqual(self.compaction_line(), line)  # the recorded live session is still Claude Code

    def compaction_line(self):
        return next((line for line in self.hansa("status").splitlines() if "coordinator's compaction" in line), "")

    def test_status_keeps_a_running_host_distinct_from_an_unusable_snapshot(self):
        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(up.record_coordinator(self.desk, "", [], coordinator_kind="antigravity"), "")
        # coordinator-start.json identifies the current host even without coordinator.json.
        session = up.read_coordinator(self.desk)["session"]
        status = self.desk.state_dir / up.COORDINATOR_STATUS
        snapshot = {**session, "updated_at": time.time(), "context_limits": {
            "idle_compact_tokens": 190_000, "working_compact_tokens": 285_000, "hard_rotate_tokens": 400_000,
        }}
        for invalid in ({"pid": session["pid"] + 1}, {"start": "previous-host"}, {"start": ""},
                        {"updated_at": time.time() - 180}):
            with self.subTest(invalid=invalid):
                write_json(status, {**snapshot, **invalid})
                line = self.compaction_line()
                self.assertIn("running Antigravity", line)
                self.assertIn("limits are not known", line)
                self.assertIn("next start", line)
                self.assertNotIn("285,000", line)
        status.unlink()
        self.assertIn("limits are not known", self.compaction_line())

    def test_status_rejects_invalid_live_limit_fields(self):
        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(s), [])
        session = {"pid": os.getpid(), "start": up.proc_start(os.getpid())}
        path = self.desk.state_dir / up.COORDINATOR_STATUS
        limits = {"idle_compact_tokens": 180_000, "working_compact_tokens": 285_000, "hard_rotate_tokens": 400_000}
        for invalid in (None, [], {}, {**limits, "idle_compact_tokens": -1},
                        {**limits, "working_compact_tokens": True}, {**limits, "hard_rotate_tokens": "400000"}):
            with self.subTest(limits=invalid):
                write_json(path, {**session, "updated_at": time.time(), "context_limits": invalid})
                line = self.compaction_line()
                for words in ("limits are not known", "next start", "working at 380,000"):
                    self.assertIn(words, line)

    def test_status_falls_back_to_the_live_snapshot_without_the_restart_record(self):
        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(s), [])
        name = self.desk.state_dir / "coordinator.json"
        write_json(name, {"kind": "antigravity", "at": time.time()})
        path = self.desk.state_dir / up.COORDINATOR_STATUS
        snapshot = {"pid": os.getpid(), "start": up.proc_start(os.getpid()), "updated_at": time.time(),
                    "context_limits": {"idle_compact_tokens": 180_000, "working_compact_tokens": 285_000,
                                       "hard_rotate_tokens": 400_000}}
        write_json(path, snapshot)
        for have_marker in (True, False):
            with self.subTest(have_marker=have_marker):
                line = self.compaction_line()
                self.assertIn("running Antigravity", line)
                self.assertIn("working at 285,000", line)
            name.unlink(missing_ok=True)
        write_json(path, {**snapshot, "updated_at": time.time() - 180})
        self.assertIn("limits are not known", self.compaction_line())

    def test_status_reports_unknown_running_limits_with_only_a_live_follower(self):
        from hansa import coord_antigravity
        from hansa.acp_host.runtime import AntigravityCoordinatorHost

        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(s), [])
        write_json(coord_antigravity.policy_path(self.desk), {"context": {"working_compact_tokens": 390_000}})
        _, follower = self.coordinator_status_record("busy")
        session = follower["session"]
        socket = f"coord-acp-{session['pid']}.sock"
        path = self.desk.state_dir / up.COORDINATOR_STATUS
        for name in (socket, AntigravityCoordinatorHost._compact_socket_name(self.desk.state_dir, socket), None):
            record = {**follower, "socket": str(self.tmp / name)} if name else follower
            notify._write_record(self.desk, follower["key"], record)
            for snapshot in ({"start": "previous-host"}, None):
                with self.subTest(socket=name, snapshot=snapshot):
                    if snapshot is None:
                        path.unlink()
                    else:
                        write_json(path, {**session, **snapshot, "updated_at": time.time(), "context_limits": {
                            "idle_compact_tokens": 180_000, "working_compact_tokens": 285_000,
                            "hard_rotate_tokens": 400_000,
                        }})
                    self.assertIn("at work since", self.hansa("status"))
                    line = self.compaction_line()
                    for words in ("running Antigravity", "limits are not known", "next start", "working at 390,000"):
                        self.assertIn(words, line)
                    self.assertNotIn("285,000", line)

        # A recent heartbeat without a fresh session observation is insufficient when the socket is absent.
        notify._write_record(self.desk, follower["key"], {**follower, "coordinator_session": None})
        line = self.compaction_line()
        self.assertIn("next start", line)
        self.assertNotIn("limits are not known", line)

    def test_status_uses_selected_antigravity_provider_even_without_start_records(self):
        from hansa import coord_antigravity

        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(s), [])
        write_json(coord_antigravity.policy_path(self.desk), {"context": {"working_compact_tokens": 390_000}})
        line = self.compaction_line()
        for words in ("Antigravity", "next start", "working at 390,000"):
            self.assertIn(words, line)
        self.assertNotIn("running", line)

    def test_status_uses_running_antigravity_start_record_after_switch_to_claude(self):
        from hansa import coord_antigravity

        session = {"pid": os.getpid(), "start": up.proc_start(os.getpid())}
        write_json(self.desk.state_dir / up.COORDINATOR_START, {
            "kind": "coordinator", "coordinator_kind": "antigravity", "session": session,
        })
        self.assertEqual(up.restart_plan(self.desk, up.read_coordinator(self.desk))["coordinator_kind"], "claude")
        policy = coord_antigravity.policy_path(self.desk)
        for broken in (b"{", b"\xff"):
            with self.subTest(policy=broken):
                policy.write_bytes(broken)
                unknown = self.compaction_line()
                for words in ("running Antigravity", "limits are not known"):
                    self.assertIn(words, unknown)
                for words in ("next start", "refused", policy.name, "380,000"):
                    self.assertNotIn(words, unknown)

        write_json(self.desk.state_dir / up.COORDINATOR_STATUS, {**session, "updated_at": time.time(), "context_limits": {
            "idle_compact_tokens": 0, "working_compact_tokens": 320_000, "hard_rotate_tokens": 410_000,
        }})
        live = self.compaction_line()
        self.assertIn("working at 320,000", live)
        self.assertNotIn("refused", live)

    def test_status_reports_refused_antigravity_start_with_unknown_running_limits(self):
        from hansa import coord_antigravity

        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(s), [])
        _, follower = self.coordinator_status_record("busy")
        notify._write_record(self.desk, follower["key"], {**follower, "socket": str(self.tmp / "coord-acp-live.sock")})
        policy = coord_antigravity.policy_path(self.desk)
        policy.write_text("{", encoding="utf-8")
        unknown = self.compaction_line()
        for words in ("running Antigravity", "limits are not known", "next start will be refused", policy.name):
            self.assertIn(words, unknown)
        self.assertNotIn("380,000", unknown)

    def test_follower_on_compact_antigravity_socket_observes_the_host_at_start(self):
        from hansa.acp_host.runtime import AntigravityCoordinatorHost

        session = {"pid": os.getpid(), "start": up.proc_start(os.getpid())}
        key = notify.key_of(session)
        socket = AntigravityCoordinatorHost._compact_socket_name(self.desk.state_dir, f"coord-acp-{session['pid']}.sock")
        write_json(self.desk.state_dir / up.COORDINATOR_STATUS, {
            **session, "updated_at": time.time(), "busy": True, "provider": "ag", "model": "gemini-live",
        })
        seen = {}
        server = {"state": "idle", "quiet": 0}

        def ask(req):
            if req["op"] == "feed" and req["me"].get("coordinator_session"):
                seen.update(req["me"])
            return {"pos": 0, "items": [], "server": server, "server_up": True}

        deadline = time.monotonic() + 8
        with unittest.mock.patch.object(notify, "source", return_value=ask), \
             unittest.mock.patch.object(notify, "gone", side_effect=lambda _: bool(seen) or time.monotonic() >= deadline), \
             unittest.mock.patch.object(notify, "session_row", return_value=None) as claude_lookup, \
             unittest.mock.patch.object(notify, "remove_inbox"), \
             unittest.mock.patch.object(notify, "_say"), \
             unittest.mock.patch.object(notify.signal, "signal"), \
             unittest.mock.patch.dict(os.environ, {"HANSA_NOTIFY_POLL": "0.01"}):
            self.assertEqual(notify.follow(self.desk, key, session, str(self.tmp / socket), "test"), 0)
        claude_lookup.assert_not_called()
        self.assertEqual(seen.get("coordinator_session", {}).get("status"), "busy")
        self.assertEqual(seen.get("name"), "ag:gemini-live")

    def test_status_reports_the_policy_problem_that_refuses_the_next_start(self):
        from hansa import coord_antigravity
        from hansa.acp_host.runtime import checked_coordinator_policy

        s = self.ag_settings()
        s["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(s), [])
        path = coord_antigravity.policy_path(self.desk)
        for content, problem in (("{", "not valid JSON"),
                                 ('{"context":{"working_compact_tokens":-1}}', "context.working_compact_tokens")):
            with self.subTest(problem=problem):
                path.write_text(content, encoding="utf-8")
                with self.assertRaises(SystemExit) as start:
                    checked_coordinator_policy(self.desk)
                self.assertIn(problem, str(start.exception))
                line = self.compaction_line()
                for words in ("next start", "refused", path.name, problem):
                    self.assertIn(words, line)
                self.assertNotIn("380,000", line)

    def assert_antigravity_effort_guidance(self, command):
        s = self.ag_settings(effort="max")
        s["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(s), [])
        write_json(self.desk.state_dir / "coordinator.json", {"kind": "antigravity", "at": time.time()})
        line = self.hansa(command)
        for words in ("same provider", "next turn", "no default", "next start", "resolved model and effort",
                      "stay the same", "keeps its current effort", "/effort"):
            self.assertIn(words, line)

    def test_status_explains_when_a_manual_antigravity_effort_stays(self):
        self.assert_antigravity_effort_guidance("status")

    def test_explain_says_when_a_manual_antigravity_effort_stays(self):
        self.assert_antigravity_effort_guidance("explain")

    def assert_web_settings_sync(self, *, initial, edit, current, calls, provider_effort="", manual=None,
                                 model_effort="high"):
        from hansa.acp_host.runtime import AntigravityCoordinatorHost

        settings = self.ag_settings(model="gemini-first", effort=provider_effort)
        other = settings["coordinator"]["provider"]
        settings["coordinator"] = {"provider": "ag", **initial}
        self.assertEqual(self.desk.save_settings(settings), [])

        class Driver:
            session_id = "coordinator-session"

            def __init__(self, model, effort):
                self.current_model = model
                self.current_thought_level = effort
                self.requests = []

            async def set_config_if_supported(self, key, value):
                self.requests.append((key, value))
                if key == "model":
                    self.current_model = value
                    self.current_thought_level = model_effort  # agy's response to a model switch
                elif key == "thought_level":
                    self.current_thought_level = value
                else:
                    raise AssertionError(key)
                return True

            async def close(self):
                pass

        async def run():
            host = AntigravityCoordinatorHost(self.desk, write_status_file=False, settings_sync_interval_sec=None)
            driver = host.driver = Driver(host.model, host.thought_level)
            try:
                if manual:
                    self.assertTrue(await host.switch_model(manual[0]))
                    self.assertTrue(await host.switch_effort(manual[1]))
                    self.assertEqual(driver.requests, [("model", manual[0]), ("thought_level", manual[1])])
                    self.assertEqual((host.model, host.thought_level), manual)
                    driver.requests.clear()
                before = host.model, host.thought_level
                async with host._turn_lock:
                    edit(settings, other)
                    self.assertEqual(self.desk.save_settings(settings, by="page"), [])
                    self.assertTrue((await host.sync_desk_settings())["ok"])
                    self.assertEqual((host.model, host.thought_level), before)
                    self.assertEqual(driver.requests, [])
                if host._pending_web_task is not None:
                    await asyncio.wait_for(host._pending_web_task, timeout=10)
                self.assertEqual(driver.requests, calls)
                self.assertEqual((host.model, host.thought_level), current)
                self.assertEqual(driver.current_model, current[0])
                if driver.current_thought_level:
                    self.assertEqual(driver.current_thought_level, current[1])
                self.assertEqual(host.provider_name, "ag")
            finally:
                await host.close()

        asyncio.run(run())

    def test_host_sync_applies_a_web_model_change_between_turns(self):
        self.assert_web_settings_sync(initial={"effort": "max"},
                                      edit=lambda s, _: s["coordinator"].update(model="gemini-next"),
                                      current=("gemini-next", "xhigh"),
                                      calls=[("model", "gemini-next"), ("thought_level", "xhigh")])

    def test_host_sync_applies_a_web_effort_change_between_turns(self):
        self.assert_web_settings_sync(initial={"effort": "high"},
                                      edit=lambda s, _: s["coordinator"].update(effort="max"),
                                      current=("gemini-first", "xhigh"), calls=[("thought_level", "xhigh")])

    def test_host_sync_clears_effort_to_the_provider_default(self):
        self.assert_web_settings_sync(initial={"effort": "max"}, provider_effort="medium",
                                      edit=lambda s, _: s["coordinator"].pop("effort"),
                                      current=("gemini-first", "medium"), calls=[("thought_level", "medium")])

    def test_host_sync_clears_effort_to_the_legacy_model_suffix(self):
        self.assert_web_settings_sync(initial={"model": "gemini-first-high", "effort": "max"},
                                      edit=lambda s, _: s["coordinator"].pop("effort"),
                                      current=("gemini-first", "high"), calls=[("thought_level", "high")])

    def test_host_sync_leaves_effort_when_cleared_without_a_default_or_model_change(self):
        self.assert_web_settings_sync(initial={"effort": "max"},
                                      edit=lambda s, _: s["coordinator"].pop("effort"),
                                      current=("gemini-first", "xhigh"), calls=[])

    def test_host_sync_reads_agy_effort_when_the_model_changes_and_effort_is_cleared(self):
        for reported, expected in (("high", "high"), ("", "xhigh")):
            with self.subTest(reported=reported):
                self.assert_web_settings_sync(initial={"effort": "max"}, model_effort=reported,
                                              edit=lambda s, _: s["coordinator"].update(model="gemini-next", effort=""),
                                              current=("gemini-next", expected), calls=[("model", "gemini-next")])

    def test_host_sync_preserves_terminal_choices_when_the_resolved_settings_are_unchanged(self):
        self.assert_web_settings_sync(initial={"effort": "high"}, provider_effort="high",
                                      edit=lambda s, _: s["coordinator"].pop("effort"),
                                      manual=("gemini-manual", "low"), current=("gemini-manual", "low"), calls=[])

    def test_host_sync_applies_a_provider_effort_change_when_inherited(self):
        self.assert_web_settings_sync(initial={}, provider_effort="high",
                                      edit=lambda s, _: s["providers"]["ag"].update(effort="medium"),
                                      current=("gemini-first", "medium"), calls=[("thought_level", "medium")])

    def test_host_sync_applies_a_provider_model_change_when_inherited(self):
        self.assert_web_settings_sync(initial={}, provider_effort="high",
                                      edit=lambda s, _: s["providers"]["ag"].update(model="gemini-next"),
                                      current=("gemini-next", "high"), calls=[("model", "gemini-next")])

    def test_host_sync_leaves_a_provider_switch_for_the_next_start(self):
        self.assert_web_settings_sync(initial={"effort": "high"},
                                      edit=lambda s, other: s["coordinator"].update(provider=other, model="claude-next",
                                                                                   effort="low"),
                                      current=("gemini-first", "high"), calls=[])
        self.assertEqual(up.desk_coordinator_kind(self.desk), "claude")

    def test_page_polls_for_the_antigravity_coordinator_and_localizes_its_status(self):
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        s = self.ag_settings()
        s["lanes"]["a"]["providers"] = ["ag"]
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertFalse(web._antigravity_coordinator(s))
        worker_status = {**views.status(self.desk), "antigravity_coordinator": False}
        s["coordinator"]["provider"] = "ag"
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertTrue(web._antigravity_coordinator(s))
        snapshot = {"running": True, "status": {"model": "gemini-4-neon", "active_helpers": [{"role": "scout"}],
                    "context_limits": {"idle_compact_tokens": 500, "working_compact_tokens": 0},
                    "keepalive": {"state": "paused", "paused_reason": "cache_misses"}}}
        scenario = '''
    } else if (ask === "settings-fix-acp-status") {
      const path = "/api/antigravity-status", zh = process.argv[4] === "zh";
      await run("renderStatus(true)");
      check(!apiGets.includes(path), "an Antigravity worker triggered coordinator polling");
      given["/api/status"].antigravity_coordinator = true;
      await run("renderStatus(true)");
      await run("agStatusFlight");
      check(apiGets.filter(p => p === path).length === 1, "the coordinator poll did not run");
      const card = ids["#status-antigravity"].textContent;
      for (const part of zh ? ["调研助手", "连续未命中缓存", "500 / 停用"] : ["scout", "consecutive cache misses", "500 / disabled"])
        check(card.includes(part), "missing status text: " + part);
'''
        marker = '    } else throw new Error("unknown regression scenario: " + ask);'
        script = self.tmp / "acp-status-page.js"
        script.write_text(self.PAGE_HARNESS.replace(marker, scenario + marker), encoding="utf-8")
        replies = {"/api/status": worker_status, "/api/settings": public_settings(self.desk),
                   "/api/antigravity-status": snapshot}
        page = Path(__file__).resolve().parents[1] / "hansa" / "ui.html"
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                result = subprocess.run(["node", str(script), str(page), "settings-fix-acp-status", lang],
                                        input=json.dumps(replies), text=True, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(json.loads(result.stdout)["ok"])

    def test_good_fields_load_and_save_with_no_key_and_not_for_the_coordinator(self):
        s = self.ag_settings()
        self.assertEqual(validate(s, self.desk.root), [])
        self.assertEqual(self.desk.save_settings(s), [])
        loaded = Desk(self.desk.root).settings()["providers"]["ag"]
        self.assertEqual(set(loaded) - {"kind", "model", "effort"}, {"antigravity_path", "antigravity_home"})
        with self.assertRaises(ValueError) as e:
            self.desk.write_key("ag", "sk-fixture-ag-key")
        self.assertEqual(str(e.exception), "provider ag: antigravity has no key")
        self.assertFalse(self.desk.has_key("ag"))
        bad = self.ag_settings(base_url="https://example.test")
        self.assertEqual(self.said(bad, "ag"), ["provider ag: unknown field(s): base_url"])
        s["coordinator"]["provider"] = "ag"
        self.assertEqual(validate(s, self.desk.root), [])
        sc = self.codex_settings()
        sc["coordinator"]["provider"] = "codex"
        self.assertEqual([str(p) for p in validate(sc, self.desk.root)],
                         ["coordinator: provider codex is codex; the coordinator's session is Claude Code"])

    def test_a_missing_field_is_refused_by_its_name(self):
        for field in ("antigravity_path", "antigravity_home"):
            with self.subTest(field=field):
                s = self.ag_settings()
                del s["providers"]["ag"][field]
                self.assertEqual(self.said(s, "ag"),
                                 [f"provider ag: {field} must be a full path starting with /, without control characters"])

    def test_row_either_field_must_be_a_full_path_without_control_characters(self):
        for kind, fields in (("antigravity", ("antigravity_path", "antigravity_home")), ("codex", ("codex_path", "codex_home"))):
            name = "ag" if kind == "antigravity" else "codex"
            for field in fields:
                for value in ("relative/x", str(self.tmp / "a\nb"), 7):
                    with self.subTest(field=field, value=value):
                        s = self.ag_settings(**{field: value}) if kind == "antigravity" else self.codex_settings(**{field: value})
                        [p] = self.refused(s, name)
                        self.assertEqual(str(p), f"provider {name}: {field} must be a full path starting with /, "
                                                 "without control characters")
                        self.assertEqual({k: p.detail["values"][k] for k in ("field", "reason", "rule")},
                                         {"field": field, "reason": kind, "rule": "path"})

    def test_row_home_cannot_be_the_accounts_home_or_above(self):
        own = self.tmp / "account"
        own.mkdir()
        with as_home(own):
            for at in (own, own.parent):
                with self.subTest(at=at):
                    [p] = [p for p in self.refused(self.ag_settings(antigravity_home=str(at)), "ag")
                           if p.detail["values"]["rule"] == "account_home"]
                    self.assertEqual(str(p), f"provider ag: antigravity_home cannot be {at}: it is {own}, the account's "
                                             "home folder, or above it")
                    self.assertEqual(p.detail["values"]["reason"], "antigravity")
                    [p] = [p for p in self.refused(self.codex_settings(codex_home=str(at)), "codex")
                           if p.detail["values"]["rule"] == "account_home"]
                    self.assertEqual(str(p), f"provider codex: codex_home cannot be {at}: it is {own}, the account's "
                                             "home folder, or above it")
                    self.assertEqual(p.detail["values"]["reason"], "codex")

    def test_row_home_cannot_be_in_the_accounts_gemini_folder(self):
        own = self.tmp / "account"
        (own / ".gemini").mkdir(parents=True)
        with as_home(own):
            for at in (own / ".gemini", own / ".gemini" / "x"):
                with self.subTest(at=at):
                    [p] = self.refused(self.ag_settings(antigravity_home=str(at)), "ag")
                    self.assertEqual(str(p), f"provider ag: antigravity_home cannot be {at}: it is inside or equals "
                                             f"{own}/.gemini, the account's Gemini folder, where agy keeps its own sign-in")
                    self.assertEqual((p.detail["values"]["rule"], p.detail["values"]["path"]),
                                     ("account_gemini", str(own / ".gemini")))
            # Codex's own folder rule, as it was; ~/.gemini means nothing to codex_home, nor ~/.codex to antigravity_home
            at = own / ".codex" / "x"
            [p] = self.refused(self.codex_settings(codex_home=str(at)), "codex")
            self.assertEqual(str(p), f"provider codex: codex_home cannot be {at}: it is inside or equals {own}/.codex, "
                                     "the account's Codex folder")
            self.assertEqual(p.detail["values"]["rule"], "account_codex")
            self.assertEqual(self.refused(self.ag_settings(antigravity_home=str(at)), "ag"), [])
            self.assertEqual(self.refused(self.codex_settings(codex_home=str(own / ".gemini" / "x")), "codex"), [])

    def test_home_in_the_accounts_gemini_folder_through_a_link_or_another_case(self):
        own = self.tmp / "account"
        (own / ".gemini").mkdir(parents=True)
        link = self.tmp / "account-gemini-link"
        link.symlink_to(own / ".gemini")
        spellings = [str(link), str(link / "missing")]
        if self.ignores_case():
            spellings.append(str(own / ".GEMINI"))
        with as_home(own):
            for path in spellings:
                with self.subTest(path=path):
                    said = self.said(self.ag_settings(antigravity_home=path), "ag")
                    self.assertEqual(len(said), 1, said)
                    for word in (path, str(own / ".gemini"), "same folder as", "the account's Gemini folder"):
                        self.assertIn(word, said[0])

    def test_row_home_cannot_overlap_a_lanes_repository_the_desk_or_the_worktrees_folder(self):
        repo = Path(os.path.realpath(self.repo))
        for at, what, place in ((repo / "inner", f"{repo}, lane a's repository", "lane"),
                                (self.desk.root / "x", f"{self.desk.root}, the desk's folder", "desk"),
                                (self.desk.root / "worktrees", f"{self.desk.root / 'worktrees'}, the worktrees folder", "worktrees")):
            with self.subTest(place=place):
                said = self.said(self.ag_settings(antigravity_home=str(at)), "ag")
                self.assertIn(f"provider ag: antigravity_home {at} overlaps {what}", said)
                self.assertIn(f"provider codex: codex_home {at} overlaps {what}",
                              self.said(self.codex_settings(codex_home=str(at)), "codex"))

    def test_row_home_cannot_be_strictly_inside_or_above_an_entry_workers_may_not_read(self):
        entry = self.tmp / "secret"
        for at in (entry / "inside", self.tmp / "holder"):
            listed = entry if at != self.tmp / "holder" else at / "secret"
            with self.subTest(at=at):
                s = self.ag_settings(antigravity_home=str(at))
                s["workers_may_not_read"] = [str(listed)]
                [p] = self.refused(s, "ag")
                self.assertEqual(str(p), f"provider ag: antigravity_home {at} overlaps {listed}, which workers may not read")
                self.assertEqual((p.detail["values"]["rule"], p.detail["values"]["place"]), ("overlaps", "denied"))
                s = self.codex_settings(codex_home=str(at))
                s["workers_may_not_read"] = [str(listed)]
                self.assertEqual(self.said(s, "codex"),
                                 [f"provider codex: codex_home {at} overlaps {listed}, which workers may not read"])

    def test_home_equal_to_an_entry_workers_may_not_read_is_accepted(self):
        s = self.ag_settings()
        s["workers_may_not_read"] = [s["providers"]["ag"]["antigravity_home"]]
        self.assertEqual(validate(s, self.desk.root), [])

    def test_row_path_cannot_be_in_what_workers_may_not_read(self):
        own = self.tmp / "account"
        own.mkdir()
        other = self.tmp / "other-home"
        with as_home(own):
            places = {"listed": self.tmp / "listed", "claude": own / ".claude", "gemini": own / ".gemini",
                      "ssh": own / ".ssh", "own home": self.tmp / "agy-home", "desk": self.desk.root,
                      "codex home": self.tmp / "codex-login", "another antigravity home": other}
            for what, entry in places.items():
                with self.subTest(entry=what):
                    at = entry / "bin" / "agy"
                    s = self.codex_settings()
                    s["providers"].update(self.ag_settings(antigravity_path=str(at))["providers"])
                    s["providers"]["ag2"] = {**s["providers"]["ag"], "antigravity_path": str(self.tmp / "tools" / "agy"),
                                             "antigravity_home": str(other)}
                    s["workers_may_not_read"] = [str(places["listed"])]
                    said = self.said(s, "ag")
                    self.assertIn(f"provider ag: antigravity_path {at} is inside or equals {entry}, which workers may "
                                  "not read", said)
                    p = next(p for p in self.refused(s, "ag") if str(entry) == p.detail["values"].get("path"))
                    self.assertEqual((p.detail["values"]["rule"], p.detail["values"]["reason"]), ("inside_denied", "antigravity"))
                    if what != "gemini":  # Codex's own sentence for the same place, as it was
                        s = self.codex_settings(codex_path=str(entry / "bin" / "codex"))
                        s["providers"].update(self.ag_settings(antigravity_home=str(other))["providers"])
                        s["workers_may_not_read"] = [str(places["listed"])]
                        if what == "own home":
                            s["providers"]["codex"]["codex_home"] = str(entry)
                        self.assertIn(f"provider codex: codex_path {entry / 'bin' / 'codex'} is inside or equals {entry}, "
                                      "which workers may not read", self.said(s, "codex"))

    def test_two_providers_may_share_one_home(self):
        s = self.ag_settings()
        s["providers"]["ag2"] = {**s["providers"]["ag"], "model": "gemini-other"}
        self.assertEqual(validate(s, self.desk.root), [])

    def test_a_lanes_write_list_cannot_open_the_home(self):
        home = self.tmp / "agy-home"
        for at in (home, home / "cache"):
            with self.subTest(at=at):
                s = self.ag_settings()
                s["lanes"]["a"]["write"] = [str(at)]
                said = [str(p) for p in validate(s, self.desk.root)]
                self.assertEqual(len(said), 1, said)
                for word in (f"lane a: write cannot include {at}", str(home), "Antigravity home"):
                    self.assertIn(word, said[0])

    def test_a_lanes_env_cannot_set_the_kinds_variables(self):
        s = self.ag_settings()
        s["lanes"]["a"]["env"] = {"HANSA_ANTIGRAVITY_HOME": "/x"}
        self.assertEqual([str(p) for p in validate(s, self.desk.root)],
                         ["lane a: env HANSA_ANTIGRAVITY_HOME is set from the provider, not the lane"])

    def test_an_entry_takes_its_connection_from_an_antigravity_provider(self):
        s = self.ag_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        s = self.desk.settings()
        s["providers"]["ag2"] = {"connection": "ag", "model": "gemini-other", "effort": "low"}
        self.assertEqual(self.desk.save_settings(s), [])
        p = provider_entry(self.desk.settings(), "ag2")
        self.assertEqual((p["kind"], p["antigravity_home"], p["model"]),
                         ("antigravity", str(self.tmp / "agy-home"), "gemini-other"))
        for field in ("antigravity_path", "antigravity_home"):
            with self.subTest(field=field):
                bad = self.desk.settings()
                bad["providers"]["ag2"][field] = str(self.tmp / "elsewhere")
                self.assertEqual([str(x) for x in validate(bad, self.desk.root)],
                                 [f"provider ag2: {field} belong to the connection, which it takes from ag; an entry "
                                  "with connection holds only model, effort and note"])

    def test_the_other_kinds_fields_are_unknown_fields(self):
        s = self.ag_settings(codex_home=str(self.tmp / "codex-login"))
        self.assertEqual(self.said(s, "ag"), ["provider ag: unknown field(s): codex_home"])
        s = self.codex_settings(antigravity_home=str(self.tmp / "agy-home"))
        self.assertEqual(self.said(s, "codex"), ["provider codex: unknown field(s): antigravity_home"])

    def test_the_page_gets_a_suggestion_that_passes_the_checks(self):
        own = self.tmp / "account"
        own.mkdir()
        agy = self.tmp / "found" / "agy"
        agy.parent.mkdir()
        agy.write_text("#!/bin/sh\n")
        agy.chmod(0o755)
        with as_home(own), unittest.mock.patch.dict(os.environ, {"HANSA_ANTIGRAVITY_BIN": str(agy)}):
            suggestion = public_settings(self.desk)["antigravity_suggestion"]
        self.assertEqual(suggestion, {"antigravity_path": str(agy), "antigravity_home": str(own / "antigravity-home")})
        with as_home(own):
            s = self.ag_settings(**suggestion)
            self.assertEqual(validate(s, self.desk.root), [])

    # -- sign-in folders of two adapter kinds (desk._AdapterFences.other_kinds) --------------------------------
    def both(self, codex_home, ag_home, **more):
        s = self.codex_settings(codex_home=str(codex_home))
        s["providers"]["ag"] = self.ag_settings(antigravity_home=str(ag_home))["providers"]["ag"]
        s["providers"].update(more)
        return s

    def other_kind(self, s, name):
        return [p for p in self.refused(s, name) if p.detail["values"]["rule"] == "other_kind_home"]

    def test_row_the_sign_in_folders_of_two_kinds_may_not_be_the_same(self):
        home = self.tmp / "one-login"
        s = self.both(home, home)
        [c] = self.other_kind(s, "codex")
        [a] = self.other_kind(s, "ag")
        for p, (name, field, other, other_field) in ((c, ("codex", "codex_home", "ag", "antigravity_home")),
                                                     (a, ("ag", "antigravity_home", "codex", "codex_home"))):
            self.assertTrue(str(p).startswith(f"provider {name}: {field} {home} overlaps {home}, the {other_field} "
                                              f"of provider {other}"), str(p))
            self.assertIn("another kind", str(p))
            values = p.detail["values"]
            self.assertEqual({k: values[k] for k in ("provider", "field", "rule", "other_provider", "other_field", "path")},
                             {"provider": name, "field": field, "rule": "other_kind_home", "other_provider": other,
                              "other_field": other_field, "path": str(home)})
        self.assertEqual(self.desk.save_settings(s), [str(c), str(a)])

    def test_row_one_sign_in_folder_may_not_be_inside_the_other_either_way(self):
        outer, inner = self.tmp / "logins", self.tmp / "logins" / "inner"
        for codex_home, ag_home in ((outer, inner), (inner, outer)):
            with self.subTest(codex_home=codex_home):
                s = self.both(codex_home, ag_home)
                self.assertEqual(len(self.other_kind(s, "codex")), 1)
                self.assertEqual(len(self.other_kind(s, "ag")), 1)
                self.assertIn(f"overlaps {ag_home}, the antigravity_home of provider ag",
                              str(self.other_kind(s, "codex")[0]))

    def test_sign_in_folders_of_two_kinds_through_a_link_or_another_case(self):
        real = self.tmp / "real-login"
        real.mkdir()
        link = self.tmp / "login-link"
        link.symlink_to(real)
        spellings = [str(link), str(link / "missing")]
        if self.ignores_case():
            spellings.append(str(self.tmp / "REAL-LOGIN"))
        for path in spellings:
            with self.subTest(path=path):
                s = self.both(real, path)
                [a] = self.other_kind(s, "ag")
                for word in (path, str(real), "same folder as", "provider codex", "codex_home"):
                    self.assertIn(word, str(a))
                self.assertEqual(len(self.other_kind(s, "codex")), 1)

    def test_one_kind_may_share_or_nest_its_sign_in_folders_as_before(self):
        s = self.ag_settings()
        s["providers"]["ag2"] = {**s["providers"]["ag"], "model": "gemini-other"}
        self.assertEqual(validate(s, self.desk.root), [])
        s = self.codex_settings()
        s["providers"]["c2"] = {**s["providers"]["codex"]}
        s["providers"]["c3"] = {**s["providers"]["codex"], "codex_home": str(self.tmp / "codex-login" / "inner")}
        self.assertEqual(validate(s, self.desk.root), [])
        # two kinds with folders apart, and an entry taking ag's connection: nothing to refuse
        s = self.both(self.tmp / "codex-login", self.tmp / "agy-home",
                      ag2={"connection": "ag", "model": "gemini-other", "effort": ""},
                      c2={"connection": "codex", "model": "gpt-other", "effort": ""})
        self.assertEqual(validate(s, self.desk.root), [])
        self.assertEqual(self.desk.save_settings(s), [])
        # a clash is said once, between the entries that hold the folders, not again for the entries that take them
        s = self.both(self.tmp / "one", self.tmp / "one", ag2={"connection": "ag", "model": "gemini-other", "effort": ""})
        self.assertEqual([p.detail["values"]["provider"] for p in validate(s, self.desk.root)
                          if p.detail["values"].get("rule") == "other_kind_home"], ["codex", "ag"])

    # -- hansa explain ----------------------------------------------------------------------------------------
    def test_explain_provider_gives_the_kinds_program_sign_in_folder_and_command(self):
        s = self.both(self.tmp / "codex-login", self.tmp / "agy home's")
        self.assertEqual(self.desk.save_settings(s), [])
        ag, codex = s["providers"]["ag"], s["providers"]["codex"]
        shown = self.hansa("explain", "provider", "ag").splitlines()
        self.assertIn(f"  Antigravity program: {ag['antigravity_path']}", shown)
        self.assertIn(f"  Antigravity home: {ag['antigravity_home']}", shown)
        self.assertIn(f"  Antigravity's own login: `HOME={shlex.quote(ag['antigravity_home'])} "
                      f"{shlex.quote(ag['antigravity_path'])}`", shown)
        self.assertFalse([ln for ln in shown if "endpoint" in ln or "key" in ln], shown)
        shown = self.hansa("explain", "provider", "codex").splitlines()
        i = shown.index(f"  Codex program: {codex['codex_path']}")
        self.assertEqual(shown[i:i + 3], [f"  Codex program: {codex['codex_path']}", f"  Codex home: {codex['codex_home']}",
                                          f"  Codex's own login: `CODEX_HOME={shlex.quote(codex['codex_home'])} "
                                          f"{shlex.quote(codex['codex_path'])} login`"])

    def test_explain_lane_names_the_sign_in_folders_of_every_adapter_kind(self):
        s = self.codex_settings()
        s["providers"]["c2"] = {**s["providers"]["codex"], "codex_home": str(self.tmp / "second-login")}
        self.assertEqual(self.desk.save_settings(s), [])
        homes = [s["providers"][n]["codex_home"] for n in ("codex", "c2")]
        line = next(ln for ln in self.hansa("explain", "lane", "a").splitlines() if "kept from every run" in ln)
        self.assertEqual(line, "    the desk's Codex homes, kept from every run, whichever provider it uses: "
                               + ", ".join(homes))
        s = self.both(self.tmp / "codex-login", self.tmp / "agy-home")
        self.assertEqual(self.desk.save_settings(s), [])
        line = next(ln for ln in self.hansa("explain", "lane", "a").splitlines() if "kept from every run" in ln)
        self.assertEqual(line, "    the desk's Codex and Antigravity homes, kept from every run, whichever provider it "
                               f"uses: {homes[0]} (Codex), {homes[1]} (Codex), {self.tmp / 'agy-home'} (Antigravity)")

    # -- the sign-in command's quoting (run.antigravity_login, run.codex_login) --------------------------------
    def test_sign_in_commands_quote_a_space_and_a_quote_as_one_word_each(self):
        from hansa import run
        home, program = str(self.tmp / "my home's"), str(self.tmp / "my tools's" / "the program")
        for login, words in ((run.antigravity_login({"antigravity_home": home, "antigravity_path": program}),
                              [f"HOME={home}", program]),
                             (run.codex_login({"codex_home": home, "codex_path": program}),
                              [f"CODEX_HOME={home}", program, "login"])):
            with self.subTest(login=login):
                # the words a shell reads: sh sets them as its arguments and prints each on its own line
                said = subprocess.run(["/bin/sh", "-c", f"set -- {login}; printf '%s\\n' \"$@\""],
                                      capture_output=True, text=True, check=True).stdout
                self.assertEqual(said.splitlines(), words)
                self.assertEqual(shlex.split(login), words)


class AntigravityRunTest(DeskCase):
    """What a run of an antigravity provider gets (run.ADAPTERS["antigravity"]), with contrib/antigravity's
    claude-or-agy replaced by a stub that records its command line and environment and then runs the suite's worker
    program, as tests/test_providers.py's AdapterRunTableTest does for a made-up kind."""

    def setUp(self):
        super().setUp()
        root = self.tmp / "adapter"
        self.stub, self.seen = root / "bin" / "claude-or-agy", self.tmp / "agy-adapter-env.json"
        self.answer = self.tmp / "agy-adapter-answer.json"  # when there: the stub prints it and ends, failed
        self.stub.parent.mkdir(parents=True)
        (root / "shim").mkdir()
        (root / "shim" / "hansa_antigravity_shim.py").write_text("# the stub's shim\n")
        self.stub.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                             f"json.dump({{'argv': sys.argv, 'env': dict(os.environ)}}, open({str(self.seen)!r}, 'w'))\n"
                             f"if os.path.exists({str(self.answer)!r}):\n"
                             f"    print(open({str(self.answer)!r}).read())\n"
                             f"    sys.exit(1)\n"
                             f"os.execv({str(self.tmp / 'claude')!r}, [{str(self.tmp / 'claude')!r}, *sys.argv[1:]])\n")
        self.stub.chmod(0o755)
        self.agy = self.tmp / "tools" / "agy"
        self.agy.parent.mkdir(parents=True, exist_ok=True)
        self.agy.write_text("#!/bin/sh\n")
        self.agy.chmod(0o755)
        self.home = (self.tmp / "agy-home").resolve()
        for patch in (unittest.mock.patch("hansa.run_providers.ANTIGRAVITY_ADAPTER", self.stub),
                      unittest.mock.patch("hansa.run_providers.ANTIGRAVITY_SYSTEMS", (sys.platform,))):
            patch.start()
            self.addCleanup(patch.stop)

    def save(self, *, lanes=("a",), **more):
        s = self.desk.settings()
        s["providers"]["ag"] = {"kind": "antigravity", "model": "gemini-4-neon-high", "effort": "",
                                "antigravity_path": str(self.agy), "antigravity_home": str(self.home)}
        s["providers"].update(more)
        s["workers_may_not_read"] = [str(self.tmp / "listed")]
        for ln in lanes:
            s["lanes"][ln] = {**copy.deepcopy(s["lanes"]["a"]), "providers": ["ag"]}
        self.assertEqual(self.desk.save_settings(s), [])
        return self.desk.settings()

    def run_task(self, tid, provider="ag", lane="a"):
        from hansa import run
        popen, started = run.subprocess.Popen, []

        def start(argv, *args, **kwargs):
            started.append(list(argv))
            return popen(argv, *args, **kwargs)
        with unittest.mock.patch.object(run.subprocess, "Popen", start):
            proc = run.start(self.desk, tid, lane, provider)
        self.addCleanup(run.remove_sandbox_tmp, self.desk, tid, take_pictures=False)
        proc.wait(timeout=60)
        run.finish(self.desk, tid, proc.returncode)
        return started

    def policy(self, check):
        from hansa import run
        out = {"home": run.account_home(), "denied": [str(self.tmp / "listed")]}
        if check:
            out["check_denied"] = [str(x) for x in run.worker_read_denials(self.desk)]
        return out

    def test_a_task_runs_the_adapter_with_the_kinds_variables_and_no_key(self):
        from hansa import run
        self.save()
        tid = self.desk.new_task("Report the result", lane="a")
        started = self.run_task(tid)
        self.assertTrue(any(str(self.stub) in argv for argv in started), started)
        self.assertFalse(any(str(self.tmp / "claude") in argv for argv in started), started)
        env = json.loads(self.seen.read_text())["env"]
        self.assertEqual({k: v for k, v in env.items() if k.startswith("HANSA_ANTIGRAVITY_")},
                         {"HANSA_ANTIGRAVITY_RUN": "1", "HANSA_ANTIGRAVITY_BIN": str(self.agy),
                          "HANSA_ANTIGRAVITY_HOME": str(self.home), "HANSA_ANTIGRAVITY_SRT": run.srt_bin(),
                          "HANSA_ANTIGRAVITY_READ_POLICY": json.dumps(self.policy(False))})
        self.assertEqual([k for k in env if k.startswith(("ANTHROPIC_", "HANSA_CODEX_"))], [])
        self.assertFalse(self.desk.key_file("ag").exists())
        self.assertEqual(self.desk.meta(tid)["state"], "done", self.desk.meta(tid))

    def test_both_limits_reach_antigravity_workers_and_verifiers(self):
        s = self.save()
        s["lanes"]["a"].update(timeout_min=83, max_turns=47)
        self.assertEqual(self.desk.save_settings(s), [])
        for kind in ("task", "verify"):
            with self.subTest(kind=kind):
                tid = self.desk.new_task("Report the result", lane="a", kind=kind,
                                         max_turns=13 if kind == "task" else 0)
                self.run_task(tid)
                argv = json.loads(self.seen.read_text())["argv"]
                ceiling = argv[argv.index("--max-turns") + 1]
                self.assertEqual(ceiling, "13" if kind == "task" else "47")
                said = " ".join(argv[argv.index("--append-system-prompt") + 1].split())
                for words in ("83 minutes in all", f"ceiling of {ceiling} (counting tool steps)", "or when time is up",
                              "cannot continue the run", "what you have written in your messages",
                              "a few lines at a time", "before either limit"):
                    self.assertIn(words, said)
                if kind == "verify":
                    self.assertIn("write your verdict and report well before either limit, and a verdict on what you "
                                  "reached is worth more than none", said)
                else:
                    self.assertIn("write your report well before either limit.", said)
                    self.assertNotIn("a verdict on what you reached", said)

    def test_the_read_policy_of_a_run_and_of_a_check(self):
        from hansa import run
        self.save()
        p = provider_entry(self.desk.settings(), "ag")
        for check in (False, True):
            with self.subTest(check=check):
                env = run.provider_env(self.desk, "ag", p, check=check)
                self.assertEqual(json.loads(env["HANSA_ANTIGRAVITY_READ_POLICY"]), self.policy(check))
        seen = []

        def answer(argv, **kwargs):
            seen.append((argv, kwargs["env"]))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            self.assertTrue(run.check_provider(self.desk, "ag")["ok"])
        [(argv, env)] = seen
        self.assertEqual(argv[0], str(self.stub))
        self.assertEqual(json.loads(env["HANSA_ANTIGRAVITY_READ_POLICY"]), self.policy(True))
        self.assertIn(str(Path(run.account_home()) / ".gemini"), self.policy(True)["check_denied"])

    def test_a_ping_that_finds_the_model_unknown_names_the_kind_antigravity(self):
        from hansa import run
        from hansa.page_messages import describe
        self.save()
        answer = subprocess.CompletedProcess([], 1, json.dumps({"is_error": True, "result": "API Error: 400 model_not_found"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", return_value=answer):
            checked = run.check_provider(self.desk, "ag")
        self.assertEqual((checked["ok"], checked["detail"]), (False, run.model_text("gemini-4-neon-high", kind="antigravity")))
        self.assertEqual(checked["detail_message"]["code"], "provider_model")
        self.assertEqual(checked["detail_message"]["values"],
                         {"model": "gemini-4-neon-high", "kind": "antigravity", "codex": False, "key": False})
        # the words as before: the sentence read without its kind
        self.assertEqual(checked["detail_message"]["text"], describe(checked["detail"])["text"])

    def test_every_other_worker_may_not_read_the_home(self):
        from hansa import run
        s = self.desk.settings()
        s["providers"]["codex"] = {"kind": "codex", "model": "gpt-example", "effort": "",
                                   "codex_path": str(self.tmp / "tools" / "codex"),
                                   "codex_home": str((self.tmp / "codex-login").resolve())}
        self.assertEqual(self.desk.save_settings(s), [])
        self.save(lanes=("b",))
        self.assertIn(str(self.home), [str(x) for x in run.worker_read_denials(self.desk)])
        for name in ("claude", "codex", "ag"):
            with self.subTest(provider=name):
                p = provider_entry(self.desk.settings(), name)
                self.assertIn(str(self.home), [str(x) for x in run.lane_read_denials(self.desk, name, p)])

    def test_a_program_or_adapter_that_cannot_be_run_holds_the_work(self):
        from hansa import run
        s = self.save()
        tid = self.desk.new_task("Wait for installation", lane="a")
        shim = self.stub.parent.parent / "shim" / "hansa_antigravity_shim.py"
        for state in ("program not executable", "adapter missing", "shim missing"):
            with self.subTest(state=state):
                if state == "program not executable":
                    self.agy.chmod(0o644)
                    said = f"Antigravity program cannot be run: {self.agy} (missing or not an executable file)"
                elif state == "adapter missing":
                    self.agy.chmod(0o755)
                    self.stub.rename(self.stub.with_name("elsewhere"))
                    said = f"Antigravity adapter cannot be run: {self.stub} (missing or not an executable file)"
                else:
                    self.stub.with_name("elsewhere").rename(self.stub)
                    shim.unlink()
                    said = f"Antigravity adapter is missing: {shim}"
                with unittest.mock.patch("hansa.run_workers.provider_env", side_effect=AssertionError("started adapter")) as no_start, \
                        unittest.mock.patch("hansa.run_providers.provider_env", no_start):
                    self.assertEqual(provider_problem(self.desk, s, "ag"), said)
                    self.assertEqual(run.check_provider(self.desk, "ag")["detail"], said)
                    Dispatcher(self.desk).tick()
                    self.assertEqual(self.desk.meta(tid)["state"], "queued")
                    self.assertIn(said, waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set()))
                    no_start.assert_not_called()

    def test_not_on_a_mac_the_provider_cannot_take_work(self):
        from hansa import run
        s = self.save()
        said = "Antigravity adapter has been tried on macOS only, and this machine is not a Mac"
        with unittest.mock.patch("hansa.run_providers.ANTIGRAVITY_SYSTEMS", ("darwin",)), \
                unittest.mock.patch.object(run.sys, "platform", "linux"):
            self.assertEqual(provider_problem(self.desk, s, "ag"), said)
            self.stub.unlink()  # the platform comes first
            self.assertEqual(provider_problem(self.desk, s, "ag"), said)
        with unittest.mock.patch("hansa.run_providers.ANTIGRAVITY_SYSTEMS", ("darwin",)), \
                unittest.mock.patch.object(run.sys, "platform", "darwin"):
            self.assertIn("Antigravity adapter cannot be run", provider_problem(self.desk, s, "ag"))

    def test_a_lost_sign_in_rests_the_providers_on_that_home_and_a_good_ping_ends_it(self):
        from hansa import run
        self.save(ag2={"kind": "antigravity", "model": "gemini-other", "effort": "",
                       "antigravity_path": str(self.agy), "antigravity_home": str(self.home)},
                  ag3={"kind": "antigravity", "model": "gemini-other", "effort": "",
                       "antigravity_path": str(self.agy), "antigravity_home": str(self.tmp / "other home")})
        login = f"HOME={shlex.quote(str(self.home))} {shlex.quote(str(self.agy))}"
        self.assertEqual(run.provider_login_remedy(provider_entry(self.desk.settings(), "ag")), {"login": f"`{login}`"})
        self.answer.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                                           "api_error_status": 401, "num_turns": 1,
                                           "result": "API Error: 401 authentication_error"}))
        tid = self.desk.new_task("Report the result", lane="a")
        self.run_task(tid)
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["attempts"][-1]["kind"]), ("queued", "login"), m)
        st = self.desk.provider_state()
        self.assertEqual(st["ag"]["rest_kind"], "login")
        s = self.desk.settings()
        self.assertIn(f"log in with `{login}`, then `hansa ping ag` brings it back", provider_problem(self.desk, s, "ag"))
        self.assertIn("log in with", provider_problem(self.desk, s, "ag2"))  # the same home rests with it
        self.assertEqual(provider_problem(self.desk, s, "ag3"), "")  # another home does not
        self.answer.unlink()
        self.desk.set_provider_state("ag", cool_until=time.time() - 1)
        with unittest.mock.patch.object(cli.up, "recorded_program", side_effect=AssertionError("asked for claude")):
            shown = self.hansa("ping", "ag")
        self.assertIn("ag: ok", shown)
        self.assertIn("ag: ended its rest after the lost login", shown)
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "ag"), "")

    def test_no_run_goes_on_in_an_earlier_conversation_and_says_antigravity(self):
        from hansa import run
        self.save()
        p = provider_entry(self.desk.settings(), "ag")
        again = {"id": "t999", "attempts": [{"kind": "network", "launch": "sid-cut", "lane": "a", "provider": "ag",
                                             "model": p["model"]}]}
        self.assertEqual(run.continuation(self.desk, again, "a", "ag", p, p["model"]),
                         {"new": "its last try ran on the Antigravity adapter, which leaves no conversation to go on from"})

    def test_an_unknown_model_names_codexs_remedy_in_the_alert_and_the_status_line(self):
        from hansa import run
        self.save()
        self.assertEqual(run.model_change_text("antigravity"), run.MODEL_CHANGES["codex"])
        out = self.alert_fake()
        answer = subprocess.CompletedProcess([], 1, json.dumps({
            "is_error": True, "api_error_status": 404, "result": "model_not_found"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", return_value=answer):
            ping = self.hansa("ping", "ag")
        for command, shown in (("ping", ping), ("status", self.hansa("status"))):
            with self.subTest(command=command):
                line = next(line for line in shown.splitlines() if "does not know model" in line)
                self.assertIn("gemini-4-neon-high", line)
                self.assertIn("its model in settings", line)
                self.assertNotIn("key", line)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        sent = self.alerted(out)[-1]
        self.assertEqual(sent["kind"], "model")
        for word in ("ag", "gemini-4-neon-high", "next: change its model in settings"):
            self.assertIn(word, json.dumps(sent))
