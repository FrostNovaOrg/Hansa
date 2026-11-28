"""Stopping a run: hansa's --max-turns, a stop signal to the adapter, the adapter killed outright, and what agy's
commands leave running after any end (by process, process group and session, as measured with agy 1.5.14)."""
import json
import os
import signal
import subprocess
import time
import unittest
from unittest import mock

from .agykit import FIXTURES, Scratch, shim, wait_for

CID = "8bfc5a1a-0000-4000-8000-000000000001"


def text(index, words):
    return {"event": "step_update", "step_update": {"conversation_id": CID, "step_index": index, "state": "ACTIVE",
                                                    "step_type": "agent_response", "text_delta": words}}


def tool(index, state="ACTIVE", command="ls", *, name="run_command"):
    return {"event": "step_update", "step_update": {
        "conversation_id": CID, "step_index": index, "state": state, "step_type": "tool", "tool_name": name,
        "tool_info": {"name": name, "parameters": {"CommandLine": command}}}}


INIT = {"event": "init", "conversation_id": CID, "init": {"model": "gemini-3.8-flash-low"}}
# a command whose shell starts a child, both in a session of their own, and waits: as agy's command on its pty
RUNNING = {"fake": "command", "line": "sleep 300 & echo $! > @@DIR@@/cmd-child; echo $$ > @@DIR@@/cmd-shell; wait"}


class TurnCeiling(Scratch):
    def test_tools_only_ceiling_ends_with_nine_recent_steps(self):
        calls = [tool(i, command=f"echo {i}") for i in range(1, 11)]
        calls += [tool(10, "DONE", command=None), tool(11, command="printf 'first\n" + "x" * 200 + "'")]
        success = {"event": "result", "result": {"status": "SUCCESS", "response": "Done."}}
        fixture = self.fixture(INIT, *calls, success, base=None)
        run, code = self.run_worker(fixture, argv=self.worker_argv(max_turns=10))
        self.assertEqual((code, run["subtype"], run["num_turns"]), (1, "error_max_turns", 11), self.err)
        self.assertEqual(run["report_tail_lines"], 10)
        self.assertEqual(run["result"].splitlines(), ["Recent tool steps",
                         *[f"- run_command: echo {i}" for i in range(3, 11)],
                         "- run_command: printf 'first " + "x" * 90 + "…"])
        run, code = self.run_worker(fixture, argv=self.worker_argv(max_turns=11))
        self.assertEqual((code, run["subtype"], run["result"]), (0, "success", "Done."), self.err)

    def test_command_status_looks_do_not_count_towards_the_ceiling_or_replies(self):
        polls = [event for i in range(2, 7) for event in (
            tool(i, command="status", name="command_status"), tool(i, "DONE", command=None, name=""))]
        fixture = self.fixture(INIT, tool(1), *polls, tool(7), tool(8), text(9, "Done."),
                               {"event": "result", "result": {"status": "SUCCESS", "response": "Done."}}, base=None)
        run, code = self.run_worker(fixture, argv=self.worker_argv(max_turns=4))
        self.assertEqual((code, run["subtype"], run["num_turns"], run["result"]), (0, "success", 3, "Done."), self.err)
        self.assertEqual(self.progress()["replies"], 3)

    def test_five_non_poll_tools_stop_at_a_ceiling_of_four(self):
        fixture = self.fixture(INIT, tool(1), tool(2), tool(3), tool(4, name="unfamiliar_tool", command=None),
                               tool(5, name="", command=None), base=None)
        run, code = self.run_worker(fixture, argv=self.worker_argv(max_turns=4))
        self.assertEqual((code, run["subtype"], run["num_turns"]), (1, "error_max_turns", 5), self.err)
        self.assertEqual(self.progress()["replies"], 5)
        self.assertEqual(run["result"].splitlines()[-2:], ["- unfamiliar_tool", "- tool"])

    def test_a_third_tool_step_past_max_turns_2_stops_the_run(self):
        fixture = self.fixture(INIT, text(1, "Looking."), tool(2), tool(2, "DONE"), text(3, "Writing c.txt."),
                               tool(4), tool(5), {"fake": "hang"}, base=None)
        t0 = time.time()
        run, code = self.run_worker(fixture, argv=self.worker_argv(max_turns=2))
        self.assertLess(time.time() - t0, 30, "the fake agy hangs 300 s: it was stopped, not waited for")
        self.assertEqual(code, 1)
        self.assertEqual((run["subtype"], run["is_error"], run["num_turns"]), ("error_max_turns", True, 3))
        self.assertEqual(run["result"], "Looking.\n\nWriting c.txt.\n\nRecent tool steps\n"
                                       "- run_command: ls\n- run_command: ls\n- run_command: ls")
        self.assertEqual(run["session_id"], self.sid)
        self.assertEqual(run["antigravity_conversation_id"], CID)
        self.assertEqual(self.wait_gone([self.agy_called()["pid"], self.srt_called()["pid"]]), [])

    def test_two_tool_steps_at_max_turns_2_are_not_stopped(self):
        run, code = self.run_worker(argv=self.worker_argv(max_turns=2))
        self.assertEqual((code, run["subtype"], run["num_turns"]), (0, "success", 2))


class StopSignal(Scratch):
    def started(self, **extra):
        p = self.start(self.fixture(INIT, text(1, "Working."), tool(2, command="sleep 300"), RUNNING,
                                    {"fake": "hang"}, base=None), **extra)
        self.addCleanup(self.reap, p)
        pids = [self.pid_file("cmd-child"), self.pid_file("cmd-shell")]
        self.assertTrue(wait_for(lambda: (self.root / "agy-record.json").exists()))
        p.pids = [self.srt_called()["pid"], self.agy_called()["pid"], *pids]
        return p

    def reap(self, p):
        if p.poll() is None:
            p.kill()
        p.communicate()
        self.wait_gone(getattr(p, "pids", []), 0)

    def test_sigterm_stops_agy_and_its_command_and_answers(self):
        self.need_processes()
        for no_watchdog in ("1", ""):
            with self.subTest(no_watchdog=no_watchdog):
                for f in self.root.glob("cmd-*"):
                    f.unlink()
                p = self.started(HANSA_ANTIGRAVITY_TEST_NO_WATCHDOG=no_watchdog)
                t0 = time.time()
                p.send_signal(signal.SIGTERM)
                out, err = p.communicate(timeout=20)
                self.assertEqual(p.returncode, 128 + signal.SIGTERM, err.decode(errors="replace"))
                self.assertEqual(self.wait_gone(p.pids, 5 - (time.time() - t0)), [], "srt, agy, the command, its child")
                self.assertLess(time.time() - t0, 5)
                self.assertNotIn(b"Traceback", err)
                run = json.loads(out)
                self.assertEqual((run["subtype"], run["is_error"]), ("error_during_execution", True))
                self.assertEqual((run["result"], run["num_turns"]),
                                 ("Working.\n\nRecent tool steps\n- run_command: sleep 300", 1))
                self.assertEqual(run["antigravity_conversation_id"], CID)
                self.assertEqual(list(self.tmp.glob("agy-*")), [], "the run's own folder is removed")

    def test_a_stop_before_agy_said_anything_leaves_no_answer(self):
        self.need_processes()
        p = self.start(self.fixture(INIT, RUNNING, {"fake": "hang"}, base=None))
        self.addCleanup(self.reap, p)
        child = self.pid_file("cmd-child")
        p.pids = [child]
        p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=20)
        self.assertEqual((p.returncode, out), (143, b""))
        self.assertEqual(self.wait_gone([child], 5), [])

    def test_a_stop_after_only_a_command_status_keeps_the_step(self):
        self.need_processes()
        fixture = self.fixture(INIT, tool(1, command="status", name="command_status"), {"fake": "hang"}, base=None)
        p = self.start(fixture)
        self.addCleanup(self.reap, p)
        self.assertTrue(wait_for(lambda: (self.progress() or {}).get("note") == "command_status: status"))
        p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM, err.decode(errors="replace"))
        run = json.loads(out)
        self.assertEqual((run["num_turns"], run["subtype"]), (0, "error_during_execution"))
        self.assertEqual(run["result"].splitlines(), ["Recent tool steps", "- command_status: status"])

    def test_the_adapter_killed_outright_the_watchdog_stops_the_run(self):
        self.need_processes()
        p = self.started()
        p.send_signal(signal.SIGKILL)
        p.wait(10)
        self.assertEqual(self.wait_gone(p.pids, 10), [], "srt's group and what was recorded below it")


class LeftRunning(Scratch):
    """What agy's commands leave after agy itself ended normally."""

    def test_a_child_in_its_own_session_whose_parent_exited(self):
        self.need_processes()
        # the command's python starts a sleep in a new session and group, waits past the adapter's look (every
        # 2 s), and exits: the sleep's parent is then 1, and agy ends with a success
        line = ("@@PY@@ -c 'import subprocess, sys, time; "
                "p = subprocess.Popen([\"sleep\", \"300\"], start_new_session=True); "
                "open(sys.argv[1], \"w\").write(str(p.pid)); time.sleep(4.5)' @@DIR@@/orphan")
        fixture = self.fixture(tool(6, command="spawn"), {"fake": "command", "line": line, "wait": True},
                               *self.ending(), drop_last=1)
        self.addCleanup(lambda: self.wait_gone([self.pid_file("orphan")], 0))
        run, code = self.run_worker(fixture)
        self.assertEqual((code, run["subtype"]), (0, "success"), self.err)
        self.assertEqual(self.wait_gone([self.pid_file("orphan")], 5), [])

    def test_two_background_processes_in_one_new_group_after_exit_0(self):
        self.need_processes()
        # as `nohup sleep 317 >/dev/null 2>&1 & sleep 318 >/dev/null 2>&1 &`: both in the command's group, with
        # parent 1 once its shell ends. The second starts just before the shell ends: no look sees it by its parent.
        line = ("nohup sleep 317 >/dev/null 2>&1 & echo $! > @@DIR@@/first; sleep 4.5; "
                "sleep 318 >/dev/null 2>&1 & echo $! > @@DIR@@/second")
        fixture = self.fixture(tool(6, command="nohup"), {"fake": "command", "line": line, "wait": True},
                               *self.ending(), drop_last=1)
        self.addCleanup(lambda: self.wait_gone([self.pid_file(n, 1) for n in ("first", "second")
                                                if (self.root / n).exists()], 0))
        run, code = self.run_worker(fixture)
        self.assertEqual((code, run["subtype"], run["is_error"]), (0, "success", False), self.err)
        self.assertEqual(run["result"], "Created [c.txt](c.txt).\n")
        self.assertEqual(self.wait_gone([self.pid_file("first"), self.pid_file("second")], 5), [])

    def ending(self):
        """success.jsonl's result line: agy ends with exit 0."""
        return [json.loads((FIXTURES / "success.jsonl").read_text().strip().splitlines()[-1])]


class NeverSignalled(Scratch):
    def test_a_stop_spares_the_adapters_own_group_session_and_process_1(self):
        self.need_processes()
        # a "srt" left in this process's own group and session: stopped by its pid, never by the group
        child = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (child.poll() is None and child.kill(), child.wait()))
        protect = shim.protected()
        for k, v in (("pids", os.getpid()), ("pids", 1), ("groups", os.getpgid(0)), ("sessions", os.getsid(0)),
                     ("pids", os.getppid()), ("groups", os.getpgid(os.getppid()))):
            self.assertIn(v, protect[k])
        seen = shim.Seen(child.pid, protect)
        seen.look()
        self.assertIn(child.pid, seen.procs)
        self.assertEqual((seen.groups & set(protect["groups"]), seen.sessions & set(protect["sessions"])),
                         (set(), set()))
        seen.stop(grace=1)  # this test's process lives on to see it
        self.assertEqual(child.wait(5), -signal.SIGTERM)


class StopGroup(unittest.TestCase):
    TOP, CHILD = 5000001, 5000002

    def check_signals(self, table, group_signalled, leader_signalled, initial=None):
        top, child = self.TOP, self.CHILD
        if initial is None:
            initial = {top: (1, "100", top, top), child: (top, "101", child, child)}
        protect = {k: [] for k in ("pids", "groups", "sessions")}
        with mock.patch.object(shim, "process_table", return_value=initial) as listing, \
                mock.patch.object(shim.os, "killpg") as group, mock.patch.object(shim.os, "kill") as process:
            seen = shim.Seen(top, protect)
            seen.look()
            listing.return_value = table
            seen.stop(grace=0)
        signals = (signal.SIGTERM, signal.SIGKILL)
        # The original leader also puts its group in the list reached after the individual signals.
        top_signals = [mock.call(top, sig) for sig in signals for _ in range(1 + (top in table))]
        self.assertEqual([call for call in group.call_args_list if call.args[0] == top],
                         top_signals if group_signalled else [])
        self.assertEqual([call for call in group.call_args_list if call.args[0] != top],
                         [mock.call(child, sig) for sig in signals] if table else [])
        pids = (top, child) if leader_signalled else (child,)
        self.assertEqual(process.call_args_list, [mock.call(pid, sig) for sig in signals for pid in pids])

    def test_stop_signals_group_with_original_leader(self):
        top, child = self.TOP, self.CHILD
        self.check_signals({top: (1, "100", top, top), child: (top, "101", child, child)}, True, True)

    def test_stop_signals_group_with_reaped_leader(self):
        self.check_signals({self.CHILD: (1, "101", self.CHILD, self.CHILD)}, True, False)

    def test_stop_skips_group_with_reused_leader_pid(self):
        top, child = self.TOP, self.CHILD
        self.check_signals({top: (1, "102", top, top), child: (1, "101", child, child)}, False, False)
        # The watchdog can first look after the adapter has reaped srt.
        protect = {k: [] for k in ("pids", "groups", "sessions")}
        with mock.patch.object(shim, "process_table", return_value={top: (1, "100", top, top)}) as listing, \
                mock.patch.object(shim.os, "killpg") as group, mock.patch.object(shim.os, "kill") as process:
            seen = shim.Seen(top, protect)
            listing.return_value = {top: (1, "102", top, top)}
            seen.stop(grace=0)
        group.assert_not_called()
        process.assert_not_called()

    def test_stop_signals_group_when_table_is_unreadable(self):
        self.check_signals({}, True, True)

    def test_stop_signals_group_without_recorded_start(self):
        top, child = self.TOP, self.CHILD
        self.check_signals({top: (1, "100", top, top), child: (top, "101", child, child)}, True, True, initial={})

    def test_stop_signals_only_the_member_of_a_group_with_reused_leader_pid(self):
        top, child = self.TOP, self.CHILD
        initial = {top: (1, "100", top, top), child: (top, "101", top, top)}
        protect = {k: [] for k in ("pids", "groups", "sessions")}
        with mock.patch.object(shim, "process_table", return_value=initial) as listing, \
                mock.patch.object(shim.os, "killpg") as group, mock.patch.object(shim.os, "kill") as process:
            seen = shim.Seen(top, protect)
            seen.look()
            listing.return_value = {top: (1, "102", top, top), child: (1, "101", top, top)}
            seen.stop(grace=0)
        group.assert_not_called()
        self.assertEqual(process.call_args_list, [mock.call(child, signal.SIGTERM), mock.call(child, signal.SIGKILL)])


class AgyCallStopGroup(unittest.TestCase):
    TOP = 5000001

    def check_signals(self, table, group_signalled, start="100"):
        proc = mock.Mock(pid=self.TOP)
        initial = {self.TOP: (1, start, self.TOP, self.TOP)} if start else {}
        sent = []
        phase = "on_stop"

        def wait(timeout=None):
            nonlocal phase
            if timeout is not None:
                listing.return_value = table
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
                phase = "finally"
            return 0

        proc.wait.side_effect = wait
        with mock.patch.object(shim, "process_table", return_value=initial) as listing, \
                mock.patch.object(shim.subprocess, "Popen", return_value=proc), \
                mock.patch.object(shim.Call, "stopped", 0), \
                mock.patch.object(shim.os, "killpg", side_effect=lambda pid, sig: sent.append((phase, pid, sig))):
            code, _, _ = shim.agy_call("srt", "settings", "home", "agy", (), {}, os.getcwd())
        self.assertIsNone(code)
        self.assertEqual(sent, [(when, self.TOP, signal.SIGKILL) for when in ("on_stop", "finally")]
                         if group_signalled else [])

    def test_agy_call_signals_group_with_original_leader(self):
        self.check_signals({self.TOP: (1, "100", self.TOP, self.TOP)}, True)

    def test_agy_call_signals_group_with_reaped_leader(self):
        self.check_signals({self.TOP + 1: (1, "101", self.TOP, self.TOP)}, True)

    def test_agy_call_skips_group_with_reused_leader_pid(self):
        self.check_signals({self.TOP: (1, "102", self.TOP, self.TOP)}, False)

    def test_agy_call_signals_group_when_table_is_unreadable(self):
        self.check_signals({}, True)

    def test_agy_call_signals_group_without_recorded_start(self):
        self.check_signals({self.TOP: (1, "100", self.TOP, self.TOP)}, True, start="")
