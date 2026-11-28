"""The turn ceiling stops codex; hansa's kill at its time ceiling reaches srt, codex and what codex started."""
import json
import os
import signal
import subprocess
import time
import unittest
from unittest import mock

from .codexkit import Scratch, alive, hansa_run, shim


class Descendants(unittest.TestCase):
    def test_records_child_of_matching_parent(self):
        table = {10: (1, "100"), 11: (10, "101")}
        with mock.patch.object(shim, "process_table", return_value=table):
            self.assertEqual(shim.descendants(10, {10: "100"}), {10: "100", 11: "101"})

    def test_skips_child_of_reused_parent_pid(self):
        table = {10: (1, "101"), 11: (10, "102")}
        with mock.patch.object(shim, "process_table", return_value=table):
            self.assertEqual(shim.descendants(10, {10: "100"}), {10: "100"})

    def test_keeps_recorded_child_when_parent_is_missing(self):
        table = {11: (10, "101"), 12: (10, "102"), 13: (11, "103")}
        with mock.patch.object(shim, "process_table", return_value=table):
            seen = shim.descendants(10, {10: "100", 11: "101"})
        self.assertEqual(seen, {10: "100", 11: "101", 13: "103"})


class StopTreeGroup(unittest.TestCase):
    TOP, CHILD = 5000001, 5000002

    def check_signals(self, table, group_signalled, leader_signalled):
        seen = {self.TOP: "100", self.CHILD: "101"}
        with mock.patch.object(shim, "process_table", return_value=table), \
                mock.patch.object(shim.os, "killpg") as group, mock.patch.object(shim.os, "kill") as process:
            shim.stop_tree(self.TOP, grace=0, seen=seen)
        signals = (signal.SIGTERM, signal.SIGKILL)
        self.assertEqual(group.call_args_list, [mock.call(self.TOP, sig) for sig in signals] if group_signalled else [])
        pids = (self.TOP, self.CHILD) if leader_signalled else (self.CHILD,)
        self.assertEqual(process.call_args_list, [mock.call(pid, sig) for sig in signals for pid in pids])

    def test_stop_tree_signals_group_with_original_leader(self):
        self.check_signals({self.TOP: (1, "100"), self.CHILD: (self.TOP, "101")}, True, True)

    def test_stop_tree_signals_group_with_reaped_leader(self):
        self.check_signals({self.CHILD: (1, "101")}, True, False)

    def test_stop_tree_skips_group_with_reused_leader_pid(self):
        self.check_signals({self.TOP: (1, "102"), self.CHILD: (1, "101")}, False, False)

    def test_stop_tree_signals_group_when_table_is_unreadable(self):
        self.check_signals({}, True, True)

    def test_stop_tree_signals_group_without_recorded_start(self):
        with mock.patch.object(shim, "process_table", return_value={self.TOP: (1, "100")}), \
                mock.patch.object(shim.os, "killpg") as group, mock.patch.object(shim.os, "kill"):
            shim.stop_tree(self.TOP, grace=0)
        self.assertEqual(group.call_args_list, [mock.call(self.TOP, sig) for sig in (signal.SIGTERM, signal.SIGKILL)])


class LoginStatusStopGroup(unittest.TestCase):
    def test_login_status_skips_group_with_reused_leader_pid(self):
        pid = 5000001
        proc = mock.Mock(pid=pid)

        def wait(timeout=None):
            if timeout is not None:
                listing.return_value = {pid: (1, "102")}
                raise subprocess.TimeoutExpired(["codex", "login", "status"], timeout)
            return 0

        proc.wait.side_effect = wait
        with mock.patch.object(shim, "process_table", return_value={pid: (1, "100")}) as listing, \
                mock.patch.object(shim.subprocess, "Popen", return_value=proc), \
                mock.patch.object(shim.os, "killpg") as group, mock.patch.object(shim.os, "kill") as process:
            good, how = shim.login_status("codex", "home", {}, timeout=1)
        self.assertFalse(good)
        self.assertIn("did not answer", how)
        group.assert_not_called()
        process.assert_not_called()


class TurnCeiling(Scratch):
    def test_ceiling_keeps_all_three_messages_in_order(self):
        run, code = self.run_worker("many_items.jsonl", argv=self.worker_argv(max_turns=3))
        self.assertEqual((code, run["subtype"], run["num_turns"]), (1, "error_max_turns", 4))
        messages = run["result"].partition("\n\nRecent tool steps\n")[0]
        self.assertEqual(messages.split("\n\n"), [f"Done step {i}." for i in range(3)])

    def test_a_stopped_verifier_can_leave_a_verdict_before_the_tail(self):
        fixture = self.root / "stopped-verifier.jsonl"
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "VERDICT: does not hold"}},
                  {"type": "item.started", "item": {"type": "command_execution", "id": "a", "command": "ls"}},
                  {"type": "item.started", "item": {"type": "command_execution", "id": "b", "command": "git diff"}}]
        fixture.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        run, code = self.run_worker(fixture, argv=self.worker_argv(max_turns=1))
        self.assertEqual((code, run["subtype"]), (1, "error_max_turns"))
        self.assertTrue(run["result"].endswith("- command: git diff"))
        self.assertEqual(hansa_run.verdict_of_answer(run, run["result"]), "does not hold")

    def test_more_items_than_max_turns_stops_codex(self):
        done = self.root / "codex-finished"
        t0 = time.time()
        # many_items_long.jsonl: many_items.jsonl with 150 more lines before its end, 30 s more at 0.2 s a line,
        # so codex cannot reach its end before the turn ceiling stops it, however slow the shim is to react
        run, code = self.run_worker("many_items_long.jsonl", argv=self.worker_argv(max_turns=3),
                                    FAKE_CODEX_DELAY="0.2", FAKE_CODEX_DONE=str(done))
        self.assertLess(time.time() - t0, 60, "a hang guard only: that codex was stopped, not waited for, is below")
        self.assertEqual(code, 1)
        self.assertEqual((run["subtype"], run["is_error"], run["num_turns"]), ("error_max_turns", True, 4))
        self.assertEqual(run["result"], "Done step 0.\n\nDone step 1.\n\nDone step 2.\n\nRecent tool steps\n" +
                         "\n".join(f"- command: bash -lc 'echo step {i}'" for i in range(4)))
        pid, end = self.codex_called()["pid"], time.time() + 10
        while alive(pid) and time.time() < end:
            time.sleep(0.1)
        self.assertFalse(alive(pid), "codex was stopped")
        self.assertFalse(done.exists(), "codex never got to its end")
        # hansa's finish: error_max_turns is its turn ceiling, whatever the rest says
        self.assertEqual(run.get("subtype"), "error_max_turns")


class Kill(Scratch):
    def started(self, **extra):
        p = self.start(self.worker_argv(), self.env(FAKE_CODEX_HANG="1", **extra))
        self.addCleanup(self.reap, p)
        end = time.time() + 20
        while time.time() < end:
            try:
                rec = self.codex_called()
                if rec.get("children"):
                    return p, [self.srt_called()["pid"], rec["pid"], *rec["children"]]
            except (OSError, ValueError):
                pass
            time.sleep(0.1)
        self.fail("the fake codex did not start")

    def reap(self, p):
        for pid in getattr(self, "pids", []):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if p.poll() is None:
            p.kill()
        p.communicate()

    def wait_gone(self, pids, seconds):
        end = time.time() + seconds
        while time.time() < end and any(alive(x) for x in pids):
            time.sleep(0.1)
        return [x for x in pids if alive(x)]

    def test_hansas_group_kill_reaches_the_children(self):
        p, self.pids = self.started()
        self.assertTrue(all(alive(x) for x in self.pids))
        hansa_run.stop_group(p.pid)  # what hansa does at a run's time ceiling: SIGTERM, 5 s, SIGKILL, to the group
        p.wait(10)
        self.assertEqual(self.wait_gone(self.pids, 3), [], "codex, its child and a grandchild in its own session")

    def test_shim_killed_outright_still_stops_them(self):
        p, self.pids = self.started()
        os.kill(p.pid, signal.SIGKILL)  # no chance to pass anything on: the watchdog in srt's group does
        p.wait(10)
        self.assertEqual(self.wait_gone(self.pids, 10), [])
        self.assertFalse(self.logs.exists())

    def test_sigterm_to_the_shim_alone_with_no_watchdog(self):
        # the shim's own handler, nothing else, passes the signal on: srt does not, and no watchdog runs
        p, self.pids = self.started(HANSA_CODEX_TEST_NO_WATCHDOG="1")
        os.kill(p.pid, signal.SIGTERM)
        p.wait(10)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM)
        self.assertEqual(self.wait_gone(self.pids, 2), [], "srt, codex, its child and a grandchild")

    def test_signal_between_srts_start_and_run_proc(self):
        # SIGTERM lands while the shim pauses after Popen returns, before Run.proc is set: held back till then
        marker = self.root / "srt-started"
        p = self.start(self.worker_argv(), self.env(FAKE_CODEX_HANG="1", HANSA_CODEX_TEST_NO_WATCHDOG="1",
                                                    HANSA_CODEX_TEST_PAUSE=str(marker)))
        self.addCleanup(self.reap, p)
        end = time.time() + 20
        while time.time() < end and not (marker.exists() and marker.read_text()):
            time.sleep(0.01)
        self.pids = [int(marker.read_text())]
        os.kill(p.pid, signal.SIGTERM)
        p.wait(10)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM)
        time.sleep(1)  # codex, had srt lived on, would have started by now
        if self.codex_record.exists():
            rec = self.codex_called()
            self.pids += [rec["pid"], *rec.get("children", [])]
        self.assertEqual(self.wait_gone(self.pids, 2), [], "srt and whatever it started")
