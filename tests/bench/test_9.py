"""Worker integration through fake model commands and VM; no network or VM."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

from hansa import cli, run, run_results, run_sandbox, run_workers
from hansa.desk import write_json


class BenchIntegrationTest(unittest.TestCase):
    def setUp(self):
        from tests.desk_case import DeskCase
        self.c = DeskCase()
        self.addCleanup(self.c.doCleanups)
        self.c.setUp()
        self.desk, self.dispatch = self.c.desk, run.Dispatcher(self.c.desk)
        from hansa.bench import manage, selftest
        settings = self.desk.settings()
        settings["bench"].update(build="ready", generation=1, recipe=manage.recipe_hash(), acceptance=dict(
            generation=1, status="passed", results={n: dict(status="passed", checks=dict.fromkeys(f, "passed"))
                                                  for n, f in selftest.mandatory().items()}))
        write_json(self.desk.settings_path, settings)

    def assert_rebuild_instructions(self, message):
        self.assertIn("recipe changed since the bench was built", message)
        self.assertEqual(re.findall(r"\bhansa bench (off|rebuild|selftest|on)\b", message),
                         ["off", "rebuild", "selftest", "on"])

    def test_bench_status_reports_rebuild_or_missing_selftest(self):
        settings = self.desk.settings()
        current = dict(settings["bench"], enabled=True, acceptance=None)
        for bench in (dict(current, recipe="stale"), current):
            settings["bench"] = bench
            write_json(self.desk.settings_path, settings)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cli.main(["--desk", str(self.desk.root), "bench", "status"])
            with self.subTest(recipe=bench["recipe"]):
                message = out.getvalue().split("; ", 1)[0]
                self.assertTrue(message.startswith("bench: on, not in use: "))
                if bench["recipe"] == "stale":
                    self.assert_rebuild_instructions(message)
                else:
                    self.assertIn("bench needs a passing selftest for the current build", message)
                    self.assertNotIn("hansa bench rebuild", message)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cli.main(["--desk", str(self.desk.root), "bench", "status", "--json"])
            self.assertEqual(json.loads(out.getvalue()), bench)

    def test_status_reports_enabled_bench_with_stale_recipe(self):
        settings = self.desk.settings()
        current = dict(settings["bench"], enabled=True, acceptance=None)
        for bench in (dict(current, recipe="stale"), current):
            settings["bench"] = bench
            write_json(self.desk.settings_path, settings)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cli.main(["--desk", str(self.desk.root), "status"])
            with self.subTest(recipe=bench["recipe"]):
                if bench["recipe"] == "stale":
                    self.assert_rebuild_instructions(out.getvalue())
                else:
                    self.assertNotIn("hansa bench rebuild", out.getvalue())

    def test_selftest_reports_rebuild_or_requires_disabled_build(self):
        settings = self.desk.settings()
        current = dict(settings["bench"], enabled=True, acceptance=None)
        for bench in (dict(current, recipe="stale"), dict(current, recipe="stale", enabled=False), current):
            with self.subTest(recipe=bench["recipe"], enabled=bench["enabled"]):
                settings["bench"] = bench
                write_json(self.desk.settings_path, settings)
                with patch("hansa.bench.manage.managed_vm") as machine, self.assertRaises(SystemExit) as error:
                    cli.main(["--desk", str(self.desk.root), "bench", "selftest"])
                machine.assert_not_called()
                message = str(error.exception)
                if bench["recipe"] == "stale":
                    self.assert_rebuild_instructions(message)
                else:
                    self.assertIn("selftest requires a disabled, current ready build", message)
                    self.assertNotIn("hansa bench rebuild", message)

    def test_serve_rechecks_acceptance_and_reports_once(self):
        import copy
        good = self.desk.settings()["bench"]
        good["enabled"] = True
        bad = [dict(good, **change) for change in (dict(build="failed"), dict(generation=0),
               dict(generation=2), dict(recipe="stale"), dict(acceptance=None))]
        for change in (dict(status="failed"), dict(status="incomplete"), dict(results={}), dict(error="uncertain")):
            bad.append(dict(good, acceptance=dict(good["acceptance"], **change)))
        missing = copy.deepcopy(good); missing["acceptance"]["results"]["1/root-edge"]["checks"].pop("host")
        bad.append(missing)
        for block in bad:
            for existing in (False, True):
                with self.subTest(block=block, existing=existing), patch.object(run, "WorkerBench") as factory, \
                        contextlib.redirect_stderr(io.StringIO()) as out:
                    self.dispatch.bench_error = None
                    self.desk._bench = Mock() if existing else None
                    settings = self.desk.settings(); settings["bench"] = block
                    write_json(self.desk.settings_path, settings)
                    self.dispatch.tick(); self.dispatch.tick()
                    factory.assert_not_called()
                    self.assertTrue(self.desk._bench_off)
                    if existing: self.assertEqual([c.args[0] for c in self.desk._bench.poll.call_args_list], [False, False])
                    message = out.getvalue()
                    self.assertEqual(message.count("hansa serve: bench is off for this round"), 1)
                    if block["recipe"] == "stale":
                        self.assert_rebuild_instructions(message)
                    else:
                        self.assertIn("bench needs a passing selftest for the current build", message)
                        self.assertNotIn("hansa bench rebuild", message)
        settings["bench"] = good; write_json(self.desk.settings_path, settings)
        self.dispatch.tick()
        self.assertFalse(self.desk._bench_off)
        self.assertTrue(self.desk._bench.poll.call_args.args[0])

    def enable(self):
        with patch("hansa.bench.manage.VM") as machine:
            self.dispatch.tick()
            machine.assert_not_called()  # default off must not touch Lima, even during serve startup.
        settings = self.desk.settings()
        settings["bench"]["enabled"] = True
        write_json(self.desk.settings_path, settings)
        with patch("hansa.bench.manage.VM", return_value=Mock(port=None)):
            self.dispatch.tick()
        self.bench = self.desk._bench
        self.addCleanup(self.bench.close)
        self.bench.pending.result(timeout=10)

    def bench_failure_starts(self, block):
        settings = self.desk.settings()
        settings["bench"] = block
        write_json(self.desk.settings_path, settings)
        with contextlib.redirect_stderr(io.StringIO()) as out:
            for _ in range(2):
                tid = self.desk.new_task("keep serving", lane="a")
                self.dispatch.tick()
                self.assertEqual(self.desk.meta(tid)["state"], "running")
                self.assertNotIn("Use the enabled bench", (self.desk.raw_dir(tid) / run.RESUME_ARGV).read_text())
                self.assertEqual(self.dispatch.procs[tid].wait(timeout=30), 0)
            self.dispatch.tick()
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertIn("bench", out.getvalue())
        return out.getvalue()

    def test_malformed_bench_keeps_queue_moving(self):
        self.assertIn("KeyError", self.bench_failure_starts({}))

    def test_non_macos_bench_keeps_queue_moving(self):
        settings = self.desk.settings()["bench"]
        settings["enabled"] = True
        with patch("hansa.bench.vm.sys.platform", "linux"):
            self.assertIn("macOS", self.bench_failure_starts(settings))
        self.bench_failure_starts({})  # A different reason on the same server must also be reported.

    def test_poll_failure_keeps_queue_moving(self):
        self.desk._bench = Mock()
        self.desk._bench.poll.side_effect = ValueError("poll failed")
        settings = self.desk.settings()["bench"]
        settings["enabled"] = True
        self.assertIn("poll failed", self.bench_failure_starts(settings))
        self.desk._bench.register.assert_not_called()

    def test_all_three_workers_submit(self):
        from contrib.antigravity.tests import agykit
        from contrib.codex.tests.codexkit import WRAPPER, FAKES, shim
        self.enable()
        fake = self.c.tmp / "submit-worker"
        fake.write_text(f"#!{sys.executable}\n" +
            "import contextlib, io, json, os, sys\nfrom pathlib import Path\n" +
            f"sys.path.insert(0, {str(cli.DOCS.parent)!r})\nfrom hansa.cli import main\n" +
            "folder = Path(os.environ['HANSA_BENCH_DIR'])\nscript = folder / 'run.sh'\n" +
            "script.write_text('echo evidence')\n" +
            "with contextlib.redirect_stdout(io.StringIO()): main(['bench', 'run', '--script', str(script)])\n" +
            "if 'stream-json' in sys.argv:\n" +
            "    assert 'HANSA_BENCH_DIR' in sys.stdin.read()\n" +
            "    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}}))\n" +
            "else:\n" +
            "    print(json.dumps({'type': 'turn.completed'} if 'exec' in sys.argv else {'result': 'done'}))\n")
        fake.chmod(0o755)
        agy_runs = self.c.tmp / "agy-runs"
        agy_runs.mkdir(exist_ok=True)
        (self.c.tmp / "fake.json").write_text("{}")
        for kind in ("claude", "codex", "antigravity"):
            with self.subTest(worker=kind):
                if kind == "codex" and sys.platform != "darwin":
                    self.skipTest("Codex adapter workers require macOS; its sandbox guard is unchanged")
                if kind == "antigravity":
                    settings = self.desk.settings()
                    lane_net = settings["lanes"]["a"].setdefault("network", [])
                    if "localhost" not in lane_net:
                        lane_net.append("localhost")
                    write_json(self.desk.settings_path, settings)
                tid = self.desk.new_task("submit evidence", lane="a")
                env = run.provider_env(self.desk, "claude", self.desk.settings()["providers"]["claude"])
                program = fake
                if kind == "codex":
                    program = WRAPPER
                    env.update(ANTHROPIC_BASE_URL=shim.PLACEHOLDER, HANSA_CODEX_BIN=str(fake),
                               HANSA_CODEX_HOME=str(self.c.tmp / "codex-home"),
                               HANSA_CODEX_LOGS=str(self.c.tmp / "logs"), HANSA_CODEX_SRT=str(FAKES / "srt"))
                elif kind == "antigravity":
                    program = agykit.WRAPPER
                    env.update(HANSA_ANTIGRAVITY_RUN="1", HANSA_ANTIGRAVITY_BIN=str(fake),
                               HANSA_ANTIGRAVITY_HOME=str(self.c.tmp / "agy-home"),
                               HANSA_ANTIGRAVITY_SRT=str(agykit.FAKES / "srt"),
                               HANSA_ANTIGRAVITY_READ_POLICY=run.antigravity_read_policy(self.desk))
                with contextlib.ExitStack() as stack:
                    if kind == "antigravity":
                        stack.enter_context(patch.object(run_sandbox, "WORKER_TMP_ROOT", str(agy_runs)))
                    stack.enter_context(patch("hansa.run_providers.claude_bin", return_value=str(program)))
                    stack.enter_context(patch.object(run_workers, "provider_env", return_value=env))
                    proc = run.start(self.desk, tid, "a", "claude")
                    self.assertEqual(proc.wait(timeout=30), 0, (self.desk.raw_dir(tid) / "run.err").read_text())
                worker, deadline = self.bench.workers[tid]
                request = next(worker.directories[0][0].glob("*.request"))
                self.bench.poll(True, True)  # a resource hold still queues, without starting a VM.
                self.bench.pending.result(timeout=10)
                self.assertEqual(self.bench.broker.waiting[-1].request["script"], "echo evidence")
                self.assertIn(request.stem, worker.claimed)
                self.bench.broker.vm.start.assert_not_called()
                self.assertLessEqual(deadline - run.time.monotonic(), 60 * 240)
                resume_argv = json.loads((self.desk.raw_dir(tid) / run.RESUME_ARGV).read_text())
                prompt = resume_argv[resume_argv.index("--append-system-prompt") + 1]
                self.assertIn("/out", prompt)
                artifact_location = re.search(r"\bArtifacts appear\b[^.]*", prompt)
                self.assertIsNotNone(artifact_location, "Worker prompt must say where artifacts appear")
                self.assertNotRegex(artifact_location[0], r"\btemporary\s+folder\b")
                self.assertRegex(artifact_location[0], r"\bin\s+`?HANSA_BENCH_DIR\b")
                run.remove_sandbox_tmp(self.desk, tid)
                self.desk.update(tid, state="done", pid=None)

    def test_teardown_precedes_commit(self):
        self.enable()
        tid = self.desk.new_task("finish evidence", lane="a")
        proc = run.start(self.desk, tid, "a", "claude")
        self.assertEqual(proc.wait(timeout=30), 0)
        self.dispatch.procs[tid] = proc
        folder = Path(self.desk.meta(tid)["worker_tmp"])
        entered, released = threading.Event(), threading.Event()
        def revoke(worker, *, wait=True):
            if not wait:
                return False
            entered.set()
            self.assertTrue(released.wait(15))
            self.assertTrue(folder.exists())
        self.addCleanup(released.set)
        with patch.object(self.bench.broker, "revoke", side_effect=revoke), \
                patch.object(run_results, "commit_work", wraps=run.commit_work) as commit:
            self.desk.update(tid, cancel=True)
            with patch.object(run, "has_ended", return_value=False), \
                    patch.object(run, "run_running", return_value=True), patch.object(run, "stop") as stop:
                self.dispatch.tick()
                stop.assert_called_once()  # worker cancellation proceeds while guest teardown waits.
            self.dispatch.tick()  # must return even while guest cleanup is waiting.
            self.assertTrue(entered.wait(10))
            self.assertTrue(folder.exists())
            commit.assert_not_called()
            released.set()
            self.bench.revoking[tid].result(timeout=10)
            self.dispatch.tick()
            self.assertFalse(folder.exists())
            commit.assert_called_once()
        self.assertFalse(self.bench.workers)

    def test_ended_worker_commits_and_starts_check_while_its_folder_is_scanned(self):
        from hansa.bench import channel
        self.enable()
        self.c.hansa("lane", "set", "a", "check", "test -f hello.txt")
        from tests.kit import NEED_PROCESSES, processes_refused, skip_in_sandbox
        why = processes_refused()
        if why:  # the tick looks for a check an earlier server may have started (Dispatcher.check) before it starts one
            skip_in_sandbox(self, why, *NEED_PROCESSES)
        tid = self.desk.new_task("finish and check hello.txt", lane="a")
        proc = run.start(self.desk, tid, "a", "claude")
        self.assertEqual(proc.wait(timeout=30), 0)
        self.dispatch.procs[tid] = proc
        worker = self.bench.workers[tid][0]
        channel.submit(worker.directory, worker.epoch, "true")
        directory = os.fstat(worker.directory)
        entered, release = threading.Event(), threading.Event()
        scandir = os.scandir
        def scan(path):
            if not entered.is_set() and isinstance(path, int) and os.path.samestat(os.fstat(path), directory):
                entered.set()
                self.assertTrue(release.wait(30))
            return scandir(path)
        with patch.object(os, "scandir", side_effect=scan):
            self.bench.poll(True, False)
            poll = self.bench.pending
            try:
                self.assertTrue(entered.wait(10))
                self.dispatch.tick()
                meta = self.desk.meta(tid)
                self.assertEqual(meta["files"], ["hello.txt"])
                self.assertEqual(meta["phase"], "checking")
                self.assertEqual(worker.directories, [])
                self.assertFalse(poll.done())
                self.assertEqual(self.dispatch.procs[tid].wait(timeout=30), 0)
                self.dispatch.tick()
                self.assertTrue(self.desk.meta(tid)["check"]["ok"])
            finally:
                release.set()
                poll.result(timeout=10)
        self.assertEqual(worker.claimed, set())
        self.bench.broker.vm.start.assert_not_called()

    def test_active_guest_is_joined_while_poll_reads_another_request(self):
        from hansa.bench import channel
        self.enable()
        tid = self.desk.new_task("run a bench check", lane="a")
        self.desk.update(tid, started=time.time())
        tmp = run.make_worker_tmp(self.desk, tid)
        self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
        self.bench.register(tid, {}, tmp, self.c.repo)
        worker = self.bench.workers[tid][0]
        folder = worker.directories[0][0]
        first = channel.submit(worker.directory, worker.epoch, "true")
        resetting, finish_reset = threading.Event(), threading.Event()
        reading, finish_read = threading.Event(), threading.Event()
        def reset(deadline):
            resetting.set()
            self.assertTrue(finish_reset.wait(30))
        read = channel._read
        def read_request(directory, name):
            reading.set()
            self.assertTrue(finish_read.wait(30))
            return read(directory, name)
        with patch.object(self.bench.broker.vm, "reset", side_effect=reset):
            try:
                self.bench.poll(True, False)
                self.bench.pending.result(timeout=10)
                self.assertTrue(resetting.wait(10))
                job = self.bench.broker.active
                second = channel.submit(worker.directory, worker.epoch, "true")
                with patch.object(channel, "_read", side_effect=read_request):
                    self.bench.poll(True, False)
                    self.assertTrue(reading.wait(10))
                    self.assertFalse(self.bench.revoke(tid))
                    self.assertTrue(job.cancel.wait(10))
                    finish_reset.set()
                    self.bench.revoking[tid].result(timeout=10)
                    self.assertFalse(job.thread.is_alive())
                    self.assertEqual(worker.directories, [])
                    self.assertFalse(self.bench.pending.done())
            finally:
                finish_reset.set()
                finish_read.set()
                self.bench.pending.result(timeout=10)
        self.assertEqual(json.loads((folder / (first + ".reply")).read_text())["result"], {"status": "cancelled"})
        self.assertEqual(worker.claimed, {first})
        self.assertFalse((folder / (second + ".claimed")).exists())
        self.assertFalse((folder / (second + ".reply")).exists())

    def test_cancel_before_start_defers_cleanup_without_bench_wait(self):
        self.enable()
        tid = self.desk.new_task("cancel while preparing", lane="a")
        entered, released = threading.Event(), threading.Event()
        self.addCleanup(released.set)
        def revoke(worker, *, wait=True):
            if not wait:
                return False
            entered.set()
            self.assertTrue(released.wait(15))
        def cancel(*args):
            self.desk.update(tid, cancel=True)
            return []
        real_revoke = run.bench_revoke
        def nonblocking(desk, task, wait=False):
            self.assertFalse(wait, "serve must not wait for bench teardown")
            return real_revoke(desk, task, wait=wait)
        with patch.object(self.bench.broker, "revoke", side_effect=revoke), \
                patch.object(run_sandbox, "bench_revoke", side_effect=nonblocking), \
                patch.object(run_workers, "with_setup", side_effect=cancel):
            self.dispatch.tick()
            self.assertTrue(entered.wait(10))
            folder = Path(self.desk.meta(tid)["worker_tmp"])
            self.assertTrue(folder.is_dir())
            with self.desk.lock():
                self.dispatch.tick()  # pending cleanup must also avoid waiting under the desk lock.
            self.desk.update(tid, state="queued", cancel=False)
            self.assertIsNone(run.start(self.desk, tid, "a", "claude"))
            self.assertEqual(self.desk.meta(tid)["state"], "queued")
            self.desk.update(tid, state="cancelled", cancel=True)
            released.set()
            self.bench.revoking[tid].result(timeout=10)
            self.dispatch.tick()
        self.assertFalse(folder.exists())
        self.assertEqual(self.desk.meta(tid)["state"], "cancelled")

    def test_bench_failure_keeps_only_the_latest_reason(self):
        self.desk._bench = Mock()
        self.desk._bench.poll.side_effect = [ValueError("worker one"), ValueError("worker two"),
                                             ValueError("worker one")]
        settings = self.desk.settings()["bench"]
        settings["enabled"] = True
        write_json(self.desk.settings_path, settings)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for _ in range(3):
                self.dispatch.tick()
        lines = [x for x in err.getvalue().splitlines() if "bench is off for this round" in x]
        self.assertEqual([x.split("for this round: ", 1)[-1] for x in lines],
                         ["ValueError: worker one", "ValueError: worker two", "ValueError: worker one"], err.getvalue())
        self.assertEqual(self.dispatch.bench_error, "ValueError: worker one")  # only the latest is kept

    def test_bench_failure_reason_withholds_keys(self):
        key = "sk-bench-test-secret"
        self.desk.write_key("claude", key, by="test")
        self.desk._bench = Mock()
        self.desk._bench.poll.side_effect = ValueError(f"cannot reach the worker with {key}")
        settings = self.desk.settings()["bench"]
        settings["enabled"] = True
        out = self.bench_failure_starts(settings)
        self.assertNotIn(key, out)
        self.assertIn("[key of claude]", out)

    def test_remove_sandbox_tmp_revokes_a_worker_serve_never_reaped(self):
        self.enable()
        tid = self.desk.new_task("leave a worker behind", lane="a")
        self.desk.update(tid, started=time.time())
        tmp = run.make_worker_tmp(self.desk, tid)
        self.bench.register(tid, {}, tmp, str(self.c.repo))
        worker = self.bench.workers[tid][0]
        entered, released = threading.Event(), threading.Event()
        def revoke(w, *, wait=True):
            if not wait:
                return False
            entered.set()
            self.assertTrue(released.wait(15))
        self.addCleanup(released.set)
        with patch.object(self.bench.broker, "revoke", side_effect=revoke):
            run.remove_sandbox_tmp(self.desk, tid)  # teardown waits, then serve retries the cleanup
            self.assertTrue(entered.wait(10))
            self.assertIn(tid, self.desk._bench_removing)
            self.assertNotIn(tid, self.bench.workers)
            self.assertTrue(Path(tmp).is_dir())
            released.set()
            self.bench.revoking[tid].result(timeout=10)
            run.remove_sandbox_tmp(self.desk, tid)
        self.assertEqual(worker.directories, [])
        self.assertNotIn(tid, self.desk._bench_removing)
        self.assertFalse(Path(tmp).exists())

    def test_cancel_revokes_the_bench_guest(self):
        self.enable()
        tid = self.desk.new_task("cancel the guest", lane="a")
        proc = run.start(self.desk, tid, "a", "claude")
        self.assertEqual(proc.wait(timeout=30), 0)
        self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
        self.assertIn(tid, self.bench.workers)
        self.desk.update(tid, cancel=True)
        self.dispatch.procs[tid] = proc  # reaped only after the guest is revoked, so the earlier branch skips it
        entered, released = threading.Event(), threading.Event()
        def revoke(w, *, wait=True):
            if not wait:
                return False
            entered.set()
            self.assertTrue(released.wait(15))
        self.addCleanup(released.set)
        with patch.object(self.bench.broker, "revoke", side_effect=revoke), \
                patch.object(run, "has_ended", return_value=False), \
                patch.object(run, "run_running", return_value=False):
            self.dispatch.tick()  # only the cancellation branch reaches this run's guest
            self.assertTrue(entered.wait(10))
            self.assertNotIn(tid, self.bench.workers)
            released.set()
            self.bench.revoking[tid].result(timeout=10)

    def test_serve_shutdown_closes_the_bench(self):
        import hansa.web as web
        machine = Mock(port=None, clean=False)
        with patch("hansa.bench.manage.VM", return_value=machine):
            bench = run.WorkerBench(self.desk)
        self.addCleanup(bench.pool.shutdown, wait=False)
        self.addCleanup(bench.revoke_pool.shutdown, wait=False)
        tid = self.desk.new_task("a guest at shutdown", lane="a")
        self.desk.update(tid, started=time.time())
        tmp = run.make_worker_tmp(self.desk, tid)
        self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
        bench.register(tid, {}, tmp, str(self.c.repo))
        worker = bench.workers[tid][0]
        def stop(deadline):
            self.assertFalse(bench.revoking)
            self.assertEqual(worker.directories, [])
            machine.port = None
        machine.stop.side_effect = stop
        machine.port = 2200
        joining = threading.Event()
        self.addCleanup(joining.set)
        revoke = bench.broker.revoke
        def teardown(w=None, *, wait=True):
            if w is worker:
                if not wait:
                    return False
                self.assertTrue(joining.wait(30))
            return revoke(w, wait=wait)
        class Once:  # one round, then Ctrl+C, as cmd_serve's shutdown path sees it
            def __init__(self, desk):
                desk._bench = bench

            def tick(self):
                raise KeyboardInterrupt
        # no pulse writer left running: its daemon thread would write for the rest of the process
        before = {t for t in threading.enumerate() if t.name == "hansa-pulse"}
        with patch.object(bench.broker, "revoke", side_effect=teardown), \
                patch.object(web, "start_web", return_value=Mock(server_address=("h", 1))), \
                patch.object(cli, "Dispatcher", Once), patch.object(cli, "pulse"), \
                patch.object(cli, "try_srt_at_start", return_value={}), \
                patch.object(cli.alert, "start_thread"), patch.object(cli.signal, "signal"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(bench.revoke(tid))  # the run is already ending when serve shuts down
            future = bench.revoking[tid]
            result = future.result
            def join():
                joining.set()
                return result(timeout=10)
            with patch.object(future, "result", side_effect=join):
                cli.main(["--desk", str(self.desk.root), "serve", "--port", "0"])
        self.assertEqual({t for t in threading.enumerate() if t.name == "hansa-pulse"} - before, set(),
                         "a hansa serve pulse writer started by this test is still running")
        self.assertNotIn(tid, bench.workers)
        self.assertEqual(worker.directories, [])  # closed after the guest was revoked
        machine.stop.assert_called_once()  # the off poll that close runs stops the VM
        self.assertIsNone(machine.port)

    def test_bench_is_a_registered_command(self):
        with patch("hansa.bench.manage.command") as manage:
            self.assertEqual(cli.main(["--desk", str(self.desk.root), "bench", "status", "--json"]), 0)
        args, = manage.call_args.args
        self.assertEqual((args.cmd, args.bench_command, args.json), ("bench", "status", True))
        with patch("hansa.bench.channel.command", return_value=0) as channel_command:
            self.assertEqual(cli.main(["--desk", str(self.desk.root), "bench", "run", "--script", "check.sh"]), 0)
        args, = channel_command.call_args.args
        self.assertEqual((args.bench_command, args.script), ("run", "check.sh"))

    def test_bench_help(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["help", "test-bench"])
        for phrase in ("off by default", "--script", "ID.reply", "64 MiB", "selftest", "fresh epoch"):
            self.assertIn(phrase, out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            cli.main(["bench", "run", "--help"])
        for phrase in ("request ID", "900", "300"):
            self.assertIn(phrase, out.getvalue())
