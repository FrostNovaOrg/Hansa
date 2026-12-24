"""The tests of the server, status, waits and floors (hansa serve, status, wait, version, the memory and disk floors), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import errno
import fcntl
import io
import json
import os
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import types
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

import hansa  # noqa: E402
from hansa import account, alert, cli, notify, plugin, up, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.desk import Desk, now, public_settings, validate, write_json, write_problems  # noqa: E402
from hansa.run import Dispatcher, provider_problem, waiting_reason  # noqa: E402
from tests.kit import setUpModule, skip_unless_ports, stop_started_on, sh, as_home, unreadable_proc_root  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class ServerTest(DeskCase):
    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_status_says_the_project_file_size_and_when_it_is_long(self):
        project = self.desk.project_path
        project.write_text("# Rules\nbuild with make\n")
        st = views.status(self.desk)
        self.assertEqual(st["project"], {"file": "notes/PROJECT.md", "present": True, "bytes": 24, "lines": 2,
                                         "long": False})
        line = next(x for x in views.status_text(st).splitlines() if x.startswith("project rules:"))
        self.assertEqual(line, "project rules: notes/PROJECT.md, 24 bytes, 2 lines, loaded with the card")
        project.write_text("- a rule worth keeping, written out at some length\n" * 200)  # 10,200 bytes
        text = views.status_text(views.status(self.desk))
        self.assertIn("project rules: notes/PROJECT.md, 10,200 bytes, 200 lines, loaded with the card; long: the "
                      "coordinator rereads it at every turn, so keep it under 8 KB", text)
        self.assertEqual(text.count("rereads it at every turn"), 1)

    def test_status_says_one_line_and_when_an_old_card_does_not_import_the_project_file_yet(self):
        self.desk.project_path.write_text("x")
        text = views.status_text(views.status(self.desk))
        self.assertIn("project rules: notes/PROJECT.md, 1 byte, 1 line, loaded with the card\n", text)
        card = self.desk.root / "CLAUDE.md"
        card.write_text(card.read_text().replace("@notes/PROJECT.md", ""))  # a desk's card from before the import
        self.assertIn("1 line, loaded with the card from the coordinator's next start\n",
                      views.status_text(views.status(self.desk)))

    def test_status_shows_capped_single_lines_for_failed_and_requeued_runs(self):
        error = "first line\nsecond line " + "x" * 250
        failed = self.desk.new_task("Look at a failure", state="failed", lane="a", error=error)
        self.desk.new_task("Look at a requeued run", lane="a", error=error,
                           attempts=[{"kind": "killed", "error": error, "provider": "claude"}])
        short = r"first line\nsecond line " + "x" * 175 + "…"
        lines = self.hansa("status").splitlines()
        self.assertIn(f"  {failed} a: {short}", lines)
        self.assertIn(f"      last run: {short}", lines)

    def test_status_and_show_accept_a_missing_or_null_task_error(self):
        missing = self.desk.new_task("Missing error", state="failed", lane="a")
        null = self.desk.new_task("Null error", state="failed", lane="a")
        self.desk.update(null, error=None)
        command = [sys.executable, "-m", "hansa", "--desk", str(self.desk.root)]
        status = subprocess.run([*command, "status"], capture_output=True, text=True, timeout=60)
        self.assertEqual(status.returncode, 0, status.stderr)
        for tid in (missing, null):
            self.assertIn(f"  {tid} a: ", status.stdout.splitlines())
            shown = subprocess.run([*command, "show", tid], capture_output=True, text=True, timeout=60)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertEqual(shown.stdout.splitlines()[0], f"{tid} · failed · lane a")
            self.assertNotIn("\nerror:", shown.stdout)

        self.desk.new_task("Requeued without an error", lane="a", attempts=[{"kind": "killed", "provider": "claude"}])
        self.assertNotIn("\n      last run:", self.hansa("status"))

    def test_show_and_status_escape_the_last_progress_note(self):
        tid, path = self.running_task_progress_file()
        path.write_text(json.dumps({"replies": 2, "last": time.time(), "note": "run\ncheck · 2\x1b[2K"}))
        for shown in (self.hansa("show", tid), self.hansa("status")):
            self.assertIn(r'last note: "run\ncheck - 2\x1b[2K"', shown)

    def idle_dispatcher(self):
        d = Dispatcher(self.desk)
        d.tick()  # finish startup and its daily trim before counting opens
        return d

    @contextlib.contextmanager
    def task_opens(self, at=None):
        """Count real record opens. Advance only the clock used to compare file timestamps."""
        original = Path.open
        opened = []

        def traced(path, *args, **kwargs):
            if path.name == "meta.json":
                opened.append(path.parent.name)
            return original(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "open", traced), \
                unittest.mock.patch.object(time, "time_ns", return_value=at or time.time_ns() + 60_000_000_000):
            yield opened

    def test_round_opens_no_unchanged_task_records(self):
        d = self.idle_dispatcher()
        ids = [self.desk.new_task(f"Finished {i}", state=state)
               for i, state in enumerate(("done", "failed", "merged", "cancelled"))]
        with self.task_opens() as opened:
            d.tick()
            self.assertEqual(opened, ids)
            opened.clear()
            d.tick()
            self.assertEqual(opened, [])
            self.assertEqual([m["id"] for m in d.tasks()], ids)

    def test_round_sees_a_command_replace_one_task_record(self):
        d = self.idle_dispatcher()
        tid = self.desk.new_task("Close this", state="done")
        self.desk.new_task("Keep this", state="done")
        with self.task_opens() as opened:
            d.tick()
            subprocess.run([sys.executable, "-m", "hansa", "--desk", str(self.desk.root), "close", tid],
                           check=True, capture_output=True, timeout=60)
            opened.clear()
            d.tick()
            self.assertEqual(opened, [tid])
            self.assertEqual([m["state"] for m in d.tasks()], ["cancelled", "done"])

    def test_round_sees_new_and_removed_task_folders(self):
        d = self.idle_dispatcher()
        other = Desk(self.desk.root)
        first = other.new_task("First", state="done")
        with self.task_opens() as opened:
            d.tick()
            second = other.new_task("Second", state="done")
            (self.desk.tasks_dir / first).rename(self.tmp / "aside")
            opened.clear()
            d.tick()
            self.assertEqual([m["title"] for m in d.tasks()], ["Second"])
            self.assertEqual(opened, [second])
            (self.tmp / "aside").rename(self.desk.tasks_dir / first)
            opened.clear()
            d.tick()
            self.assertEqual([m["id"] for m in d.tasks()], [first, second])
            self.assertEqual(opened, [first])

    def test_round_retries_unreadable_and_malformed_records(self):
        d = self.idle_dispatcher()
        tid = self.desk.new_task("Old", state="done")
        path = self.desk.tasks_dir / tid / "meta.json"
        with self.task_opens() as opened:
            d.tick()
            path.unlink()
            path.mkdir()
            opened.clear()
            for _ in range(2):
                with self.assertRaises(IsADirectoryError):
                    d.tick()
            self.assertEqual(opened, [tid, tid])
            path.rmdir()
            for data in (b"\xff", b"{", b"[]", None):
                with self.subTest(data=data):
                    if data is None:
                        path.unlink()
                    else:
                        path.write_bytes(data)
                    opened.clear()
                    for _ in range(2):
                        if data == b"\xff":
                            with self.assertRaises(UnicodeDecodeError):
                                d.tick()
                        else:  # none is in the list; a malformed or non-object record is named, not a missing one
                            d.tick()
                            self.assertEqual((d.tasks(), d.tasks().broken), ([], [tid] if data else []))
                    self.assertEqual(opened, [tid, tid])
            write_json(path, {"id": tid, "state": "done", "title": "Repaired"})
            d.tick()
            self.assertEqual(d.tasks()[0]["title"], "Repaired")

    def test_round_cannot_change_a_later_rounds_nested_task_fields(self):
        d = self.idle_dispatcher()
        tid = self.desk.new_task("Saved", state="done", attempts=[{"notes": ["original"]}])
        saved = self.desk.meta(tid)
        with self.task_opens() as opened:
            for _ in range(3):  # mutate both a new read and a reused one
                d.tick()
                [task] = d.tasks()
                self.assertEqual(task, saved)
                task["title"] = "Temporary"
                task["attempts"][0]["notes"].append("temporary")
            self.assertEqual(opened, [tid])

    def test_round_rereads_recent_changes_until_two_seconds_old(self):
        d = self.idle_dispatcher()
        tid = self.desk.new_task("Recent", state="done")
        path = self.desk.tasks_dir / tid / "meta.json"
        for mtime in (1, time.time() + 60):  # exercise ctime and mtime independently
            with self.subTest(mtime=mtime):
                os.utime(path, (mtime, mtime))
                st = path.stat()
                changed = max(st.st_ctime_ns, st.st_mtime_ns)
                with self.task_opens(changed + 1_999_999_999) as opened:
                    d.tick()
                    d.tick()
                    self.assertEqual(opened, [tid, tid])
                with self.task_opens(changed + 2_000_000_000) as opened:
                    d.tick()
                    d.tick()
                    self.assertEqual(opened, [tid])

    def test_round_and_desk_reads_under_lock_go_to_disk(self):
        d = self.idle_dispatcher()
        tid = self.desk.new_task("Read me", state="done")
        with self.task_opens() as opened:
            d.tick()
            opened.clear()
            with self.desk.lock():
                d.tasks()
                self.desk.tasks()
            self.assertEqual(opened, [tid, tid])
            opened.clear()
            self.desk.tasks()
            self.desk.tasks(strict=True)
            self.assertEqual(opened, [tid, tid])

    def test_round_checks_every_file_attribute_from_the_open_record(self):
        tid = self.desk.new_task("Check the open file", state="done")
        path = self.desk.tasks_dir / tid / "meta.json"
        st, fstat = path.stat(), os.fstat
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")

        def changed(fd):
            actual = fstat(fd)
            if os.path.samestat(actual, st):
                return types.SimpleNamespace(**{k: getattr(actual, k) + (k == field) for k in fields})
            return actual

        for field in fields:
            with self.subTest(field=field), self.task_opens() as opened:
                d = Dispatcher(self.desk)
                with unittest.mock.patch.object(os, "fstat", changed):
                    d.tick()
                opened.clear()
                d.tick()
                self.assertEqual(opened, [tid])
                opened.clear()
                d.tick()
                self.assertEqual(opened, [])

    def test_a_worker_started_just_before_the_server_stopped_is_taken_over(self):
        tid, orphan = self.orphan_starting()
        Dispatcher(self.desk).tick()
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["phase"], m["pid"]), ("running", "", orphan.pid), m)
        self.assertIsNone(orphan.poll())  # still working, not stopped and started over

    def test_a_check_an_earlier_server_finished_is_not_run_again(self):
        marker = self.tmp / "checked"
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = f"touch {marker}"
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, state="running", phase="checking", lane="a", provider="claude", started=time.time(),
                         pid=None, launch="hansa-check-t0001-gone", worktree=str(self.repo), check_command=f"touch {marker}")
        raw = self.desk.raw_dir(tid)
        (raw / "check.exit").write_text("0\n")
        (raw / "check.log").write_text("all passed\n")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["check"]["ok"], m["check"]["tail"]), ("done", True, ["all passed"]), m)
        self.assertFalse(marker.exists())

    def test_start_record_group_waits_for_the_child_pid_to_be_written(self):
        marker = self.tmp / "delayed-child.pid"
        popen = subprocess.Popen

        def delayed_writer(argv, **kwargs):
            argv[2] = argv[2].replace(".write_text(str(os.getpid()))",
                                    ".touch(); time.sleep(0.2); pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))")
            return popen(argv, **kwargs)

        proc = self.start_record_group("delayed-marker", marker, delayed_writer)
        self.assertGreater(proc.child_pid, 0)
        self.assertEqual(proc.child_pid, int(marker.read_text()))

    def test_a_failed_pid_record_does_not_add_an_unbounded_wait_after_stop(self):
        from hansa import run
        for recovered in (False, True):
            with self.subTest(recovered=recovered):
                proc = self.start_record_group("bounded-start-record", self.tmp / f"bounded-{recovered}.pid",
                                               subprocess.Popen)
                waitpid, wait = os.waitpid, proc.wait

                def reap(pid, options):
                    self.assertNotEqual(options, 0, "unbounded wait after stopping a recovered group")
                    return waitpid(pid, options)

                def bounded_wait(timeout=None):
                    self.assertIsNotNone(timeout, "unbounded wait after stopping a child group")
                    return wait(timeout=timeout)

                def overdue(*args):
                    self.fail("stopping the fixture's group did not finish within three seconds")
                handler = signal.signal(signal.SIGALRM, overdue)
                signal.setitimer(signal.ITIMER_REAL, 3)
                try:
                    with unittest.mock.patch.object(os, "waitpid", side_effect=reap), \
                            unittest.mock.patch.object(proc, "wait", side_effect=bounded_wait):
                        with self.assertRaisesRegex(OSError, "start record disk full"):
                            with run.recording_start(self.desk, None, proc.pid, None if recovered else proc):
                                raise OSError(errno.ENOSPC, "start record disk full")
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                    signal.signal(signal.SIGALRM, handler)
                self.assert_start_record_group_stopped(proc)

    def test_a_failed_heartbeat_still_stops_overdue_and_cancelled_workers(self):
        d = Dispatcher(self.desk)
        overdue, p = self.serve_process(d, overdue=True)
        cancelled, q = self.serve_process(d, cancel=True)
        with unittest.mock.patch("hansa.run.beat", side_effect=OSError(errno.ENOSPC, "disk full")):
            self.failed_round(d)
        self.assertIsNotNone(p.poll(), "heartbeat failure skipped time limits")
        self.assertIsNotNone(q.poll(), "heartbeat failure skipped cancels")
        self.assertEqual(self.settle(d, overdue)["timed_out"], True)
        self.assertEqual(self.settle(d, cancelled)["state"], "cancelled")

    def test_serve_round_write_failure_table(self):
        from hansa import release, rests, run, run_records, run_results, run_sandbox, run_workers, run_worktrees
        start_files = ("worker command", "sandbox probe", "project files manifest")
        steps = ("heartbeat", "finishing worker", "recovering", "check", "merge check", "time limits",
                 "cancels", "tries", "releases", "starting new work", "publish", *start_files, "shared rest")
        s = self.desk.settings()
        s["concurrency"] = 8
        s["lanes"]["c"] = {**s["lanes"]["a"]}
        self.assertEqual(self.desk.save_settings(s), [])
        pending_recovery = None
        for step in steps:
            # The real worker-start rows fail before launch. The claim row also covers a persistent start failure.
            modes = (False,) if step in (*start_files, "shared rest") else (None, False, True)
            for sustained in modes:  # None: room on disk, including the base's record order
                with self.subTest(step=step, sustained=sustained), contextlib.ExitStack() as patches:
                    d = Dispatcher(self.desk)
                    worker, p = self.serve_process(d, code=7)
                    pending_log = self.desk.raw_dir(worker) / "run.err"
                    published_log = self.desk.tasks_dir / worker / "run.err"
                    if step == "publish":
                        pending_log.write_text("worker diagnostic\n")
                    if step == "shared rest":
                        # New work on c can still start when this worker's provider rests.
                        s["providers"]["limited"] = {**s["providers"]["claude"], "config_dir": str(self.tmp / "limited")}
                        s["lanes"]["limited"] = {**s["lanes"]["a"], "providers": ["limited"]}
                        self.assertEqual(self.desk.save_settings(s), [])
                        self.desk.update(worker, provider="limited", lane="limited")
                        wt, base = run.prepare(self.desk, "limited", s["lanes"]["limited"], self.desk.meta(worker))
                        self.desk.update(worker, worktree=str(wt), base=base)
                        write_json(self.desk.raw_dir(worker) / "run.json", {"is_error": True, "api_error_status": 429})
                    other_worker, _ = self.serve_process(d, code=8)
                    recoveries = [self.desk.new_task("Recover a cancelled claim", lane="a")]
                    for tid in recoveries:
                        self.desk.update(tid, state="running", phase="starting", cancel=True, started=time.time())
                    checks = [self.serve_check_exit(d, code=9)[0]]
                    for tid in checks:  # exercise check recovery, rather than the worker-finishing loop
                        del d.procs[tid]
                        self.desk.update(tid, pid=None)
                    merges = [self.serve_check_exit(d, merge=True, code=9)[0]]
                    overdue, expired_proc = self.serve_process(d, overdue=True)
                    cancelled, cancelled_proc = self.serve_process(d, cancel=True)
                    for ln, code in (("a", 11), ("b", 12)):
                        folder = self.desk.state_dir / "tries" / ln
                        folder.mkdir(parents=True, exist_ok=True)
                        # Same exit/seconds format as the try wrapper, from a real short command.
                        sh(sys.executable, "-c", "from pathlib import Path; import subprocess, sys; "
                           "p = subprocess.run([sys.executable, '-c', 'import sys; sys.exit(int(sys.argv[1]))', sys.argv[2]]); "
                           "Path(sys.argv[1]).write_text(str(p.returncode) + ' 0')", str(folder / "check.exit"), str(code), cwd=self.tmp)
                        run.write_try(self.desk, ln, {"phase": "running", "check": "fixture", "started": time.time(),
                                                     "worktree": str(self.repo), "onto": sh("git", "rev-parse", "HEAD", cwd=self.repo)})
                    release_dir = release.log_dir(self.desk)
                    release_dir.mkdir(exist_ok=True)
                    releases = []
                    for rid, code in ((1, 13), (2, 14)):
                        sh(sys.executable, "-c", "from pathlib import Path; import subprocess, sys; "
                           "p = subprocess.run([sys.executable, '-c', 'import sys; sys.exit(int(sys.argv[1]))', sys.argv[2]]); "
                           "Path(sys.argv[1]).write_text(str(p.returncode))", str(release_dir / f"{rid}.exit"), str(code), cwd=self.tmp)
                        releases.append({"id": rid, "state": "running", "lane": "a", "repo": str(self.repo),
                                         "started": time.time(), "launch": f"fixture-release-{rid}"})
                    release._write(self.desk, releases)
                    new = self.desk.new_task("Start once", lane="c")
                    command_file = self.desk.state_dir / "runs" / new / run.RESUME_ARGV
                    if step == "sandbox probe":
                        patches.enter_context(unittest.mock.patch.dict(run_sandbox.SANDBOX_TRIES, clear=True))
                    trace, attempted, starts = [], [], []

                    def observe(label, fn):
                        def observed(*args, **kwargs):
                            trace.append(label)
                            return fn(*args, **kwargs)
                        return observed

                    def ending(tid, code):
                        attempted.append(("worker", tid))
                        if tid == worker:
                            trace.append("finishing worker")
                        return ended(tid, code)

                    def recovering(m):
                        attempted.append(("recover", m["id"]))
                        trace.append("recovering")
                        return recover(m)

                    def checking(m, settings):
                        attempted.append(("check", m["id"]))
                        trace.append("check")
                        return check(m, settings)

                    def stopping(pid, *args, **kwargs):
                        if pid == expired_proc.pid:
                            trace.append("time limits")
                        if pid == cancelled_proc.pid:
                            trace.append("cancels")
                        return stop(pid, *args, **kwargs)

                    def starting(desk, tid, ln, pname):
                        trace.append("starting new work")
                        if step in start_files:
                            return run_workers.start(desk, tid, ln, pname)
                        # Fail the claim before a process starts: unrecorded starts are another task.
                        desk.update(tid, state="running", phase="starting", provider=pname, started=time.time(),
                                    launch=f"fixture-{tid}")
                        proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(6)"], start_new_session=True)
                        self.addCleanup(lambda: proc.poll() is None and (proc.kill(), proc.wait()))
                        proc.wait(timeout=10)
                        starts.append(tid)
                        desk.update(tid, phase="", pid=proc.pid, pid_start=run.proc_start(proc.pid))
                        return proc

                    def merge_end(desk, tid):
                        attempted.append(("merge", tid))
                        return finish_merge(desk, tid)

                    def try_end(desk, ln):
                        attempted.append(("try", ln))
                        return finish_try(desk, ln)

                    def release_end(desk, rid, *args, **kwargs):
                        attempted.append(("release", rid))
                        return finish_release(desk, rid, *args, **kwargs)

                    ended, recover, check, stop = d.ended, d.recover, d.check, run.stop
                    finish_merge, finish_try, finish_release = run.finish_merge_check, run.finish_try, release.finish
                    for obj, name, fn in ((d, "ended", ending), (d, "recover", recovering), (d, "check", checking),
                                          (run, "stop", stopping), (run, "start", starting),
                                          (run, "finish_merge_check", merge_end), (run, "finish_try", try_end),
                                          (release, "finish", release_end),
                                          (run, "beat", observe("heartbeat", run.beat)),
                                          (d, "tries", observe("tries", d.tries)),
                                          (release, "tick", observe("releases", release.tick)),
                                          (d, "merge_checks", observe("merge check", d.merge_checks))):
                        patches.enter_context(unittest.mock.patch.object(obj, name, side_effect=fn))
                    patches.enter_context(unittest.mock.patch.object(d, "look", return_value=(None, None)))
                    fired, available = [], [True] if sustained is None else []
                    before_events = len(self.desk.events_path.read_text().splitlines())
                    if pending_recovery:
                        self.assertEqual([e for e in self.events("task_finished")
                                          if e["task"] == pending_recovery["task"]], [])

                    def refuse(selected=False):
                        if not available and (selected and not fired or sustained and fired):
                            fired.append(True)
                            raise OSError(errno.ENOSPC, "disk full")

                    reports = []

                    def failing_write(obj, name, path, data):
                        if obj is run_results and path == self.desk.tasks_dir / worker / "result.md":
                            reports.append(path)
                        selected = (step == "publish" and (obj, name) == (run_records, "write_bytes")
                                    and path == published_log or
                                    step == "worker command" and (obj, name) == (run_workers, "write_text")
                                    and path == command_file or
                                    step == "sandbox probe" and (obj, name) == (run_sandbox, "write_json")
                                    and path.name == "try-settings.json" or
                                    step == "project files manifest" and (obj, name) == (run_worktrees, "write_json")
                                    and path == command_file.parent / run_worktrees.PROJECT_FILES_MANIFEST or
                                    step == "shared rest" and (obj, name) == (rests, "write_json")
                                    and path == rests.rests_file() or
                                    step in ("heartbeat", "cancels") and path.name == "heartbeat"
                                    and isinstance(data, dict) or
                                    step == "finishing worker" and path == self.desk.tasks_dir / worker / "meta.json"
                                    and isinstance(data, dict) and data.get("finished") is not None or
                                    step == "recovering" and path == self.desk.tasks_dir / recoveries[0] / "meta.json"
                                    and isinstance(data, dict) and data.get("state") == "cancelled" or
                                    step == "check" and path == self.desk.tasks_dir / checks[0] / "meta.json"
                                    and isinstance(data, dict) and data.get("check") is not None or
                                    step == "time limits" and path == self.desk.tasks_dir / overdue / "meta.json"
                                    and isinstance(data, dict) and data.get("timed_out") or
                                    step == "tries" and path == run.try_file(self.desk, "a")
                                    and isinstance(data, dict) and data.get("phase") == "done" or
                                    step == "releases" and path == release.releases_file(self.desk)
                                    and isinstance(data, list) and data[0].get("state") == "failed" or
                                    step == "starting new work" and path == self.desk.tasks_dir / new / "meta.json"
                                    and isinstance(data, dict) and data.get("phase") == "starting")
                        refuse(selected)

                    event = self.desk.event

                    def failing_event(name, **fields):
                        refuse(step == "merge check" and name == "merge_checked" and fields.get("task") == merges[0])
                        return event(name, **fields)
                    with self.serve_write_faults(failing_write), unittest.mock.patch.object(self.desk, "event", failing_event):
                        self.failed_round(d)
                        if sustained is None:
                            self.assertFalse(fired)
                            recorded = [json.loads(line) for line in
                                        self.desk.events_path.read_text().splitlines()[before_events:]]
                            # The previous case saved a cancelled claim without an end event. A fresh
                            # Dispatcher repairs that gap before this case's ordinary round events.
                            repaired = [pending_recovery] if pending_recovery else []
                            self.assertEqual(recorded[:len(repaired)], repaired)
                            self.assertEqual([e["event"] for e in recorded],
                                             ["task_finished"] * len(repaired)
                                             + ["task_finished", "task_finished", "task_checked", "lane_tried",
                                                "lane_tried", "release_ended", "release_ended", "merge_checked",
                                                "merge_check_ended"])
                        else:
                            self.assertTrue(fired, "the selected write was never attempted")
                        if step == "publish" and sustained is not None:
                            self.assertEqual(pending_log.read_text(), "worker diagnostic\n")
                            self.assertFalse(published_log.exists())
                            self.assertIs(d.procs.get(worker), p)
                        if step == "finishing worker":
                            self.assertEqual(reports, [self.desk.tasks_dir / worker / "result.md"])
                        # Actual base order, including releases before merge checks.
                        expected = ["heartbeat", "finishing worker", "recovering", "check", "time limits", "cancels",
                                    "tries", "releases", "merge check", "starting new work"]
                        first = list(dict.fromkeys(trace))
                        self.assertEqual(first, expected)
                        self.assertIsNotNone(expired_proc.poll())
                        self.assertIsNotNone(cancelled_proc.poll())
                        for item in (("worker", other_worker), ("try", "b"), ("release", 2)):
                            self.assertIn(item, attempted, "one failed run blocked the others in its step")
                        self.failed_round(d)  # another round, while the disk may still be full
                        available.append(True)
                        for _ in range(4):
                            d.tick()
                    if pending_recovery:
                        self.assertEqual([e for e in self.events("task_finished")
                                          if e["task"] == pending_recovery["task"]], [pending_recovery])
                    for tid, code in ((worker, 7), (other_worker, 8)):
                        m = self.desk.meta(tid)
                        self.assertEqual((m["exit"], m.get("timed_out", False)), (code, False))
                    for tid in recoveries:
                        self.assertEqual(self.desk.meta(tid)["state"], "cancelled")
                    for tids, key in ((checks, "check"), (merges, "merge_check_result")):
                        for tid, code in zip(tids, (9, 10)):
                            m = self.desk.meta(tid)
                            self.assertEqual((m["state"], m[key]["exit"], m[key]["ok"]), ("done", code, False))
                            self.assertNotIn("ceiling", m[key]["note"])
                    m = self.desk.meta(overdue)
                    self.assertEqual((m["state"], m["timed_out"], m["exit"]), ("failed", True, expired_proc.returncode))
                    self.assertEqual(self.desk.meta(cancelled)["state"], "cancelled")
                    for ln, code in (("a", 11), ("b", 12)):
                        self.assertEqual(run.read_try(self.desk, ln)["steps"]["check"]["exit"], code)
                    for rid, code in ((1, 13), (2, 14)):
                        self.assertEqual(release.get(self.desk, rid)["exit"], code)
                    if step == "publish":
                        self.assertFalse(pending_log.exists())
                        self.assertEqual(published_log.read_text(), "worker diagnostic\n")
                    if step == "shared rest":
                        self.assertFalse(rests.rests_file().exists())
                        self.assertGreater(self.desk.provider_state()["limited"]["cool_until"], time.time())
                        m = self.desk.meta(worker)
                        self.assertEqual((m["state"], m["attempts"][-1]["kind"]), ("queued", "limit"))
                    if step in start_files:
                        self.assertFalse(any(e["task"] == new for e in self.events("task_started")))
                        self.assertEqual(self.desk.meta(new)["state"], "failed")
                        self.assertIn("could not start: [Errno 28] disk full", self.desk.meta(new)["error"])
                    elif step == "starting new work" and sustained is False:
                        self.assertEqual(starts, [])  # base behaviour: a failed claim ends as not started
                        self.assertEqual(self.desk.meta(new)["state"], "failed")
                    else:
                        self.assertEqual(starts, [new])
                        self.assertEqual(self.desk.meta(new)["exit"], 6)
                    m = self.desk.meta(recoveries[0])
                    pending_recovery = {"ts": m["finished"], "event": "task_finished", "task": m["id"],
                                        "state": "cancelled", "provider": m.get("provider"), "error": m["error"]}

    def test_a_pulse_refused_by_a_full_disk_is_retried_at_its_next_interval(self):
        from hansa import run_processes
        pulse = self.desk.state_dir / "pulse"
        write_json(pulse, {"at": 1})
        with contextlib.ExitStack() as full:
            attempted = full.enter_context(self.serve_full_disk())

            def next_interval(every):
                if sleep.call_count == 2:
                    raise InterruptedError  # second interval, after the successful retry
                self.assertEqual(attempted, [(run_processes, "write_json", pulse)])
                self.assertEqual(json.loads(pulse.read_text()), {"at": 1})
                full.close()  # space returns between pulses

            with unittest.mock.patch.object(threading, "Thread") as thread, \
                    unittest.mock.patch.object(time, "sleep", side_effect=next_interval) as sleep:
                run_processes.pulse(self.desk)
                with self.assertRaises(InterruptedError):
                    thread.call_args.kwargs["target"]()
        self.assertEqual(json.loads(pulse.read_text())["pid"], os.getpid())

    def test_a_changed_git_file_is_repaired_after_space_returns_for_its_record(self):
        from hansa import run, run_worktrees
        d = Dispatcher(self.desk)
        tid, proc = self.serve_process(d, code=7)
        wt, base = run.prepare(self.desk, "a", self.desk.settings()["lanes"]["a"], self.desk.meta(tid))
        self.desk.update(tid, worktree=str(wt), base=base)
        dot = wt / ".git"
        right = dot.read_text()
        dot.write_text("changed\n")
        with self.serve_full_disk(only=(run_worktrees, "write_text")) as attempted:
            self.failed_round(d)
            self.assertEqual([(w, p.name) for _, w, p in attempted], [("write_text", "what-was-found.txt")])
            self.assertEqual(dot.read_text(), "changed\n")
            self.assertIs(d.procs.get(tid), proc)
        d.tick()
        self.assertEqual(dot.read_text(), right)
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["exit"]), ("failed", 7))
        self.assertIn(".git file was changed", m["error"])
        self.assertEqual([e["task"] for e in self.events("worktree_git_changed")], [tid])

    def test_a_finished_check_keeps_its_log_until_it_can_publish_it(self):
        from hansa import run_records
        d = Dispatcher(self.desk)
        tid, proc, exit_file = self.serve_check_exit(d, code=9)
        pending = exit_file.parent / "check.log"
        public = self.desk.tasks_dir / tid / "check.log"
        pending.write_text("check diagnostic\n")
        with self.serve_full_disk(only=(run_records, "write_bytes")) as attempted:
            self.failed_round(d)
            self.assertEqual(attempted, [(run_records, "write_bytes", public)])
            self.assertEqual(pending.read_text(), "check diagnostic\n")
            self.assertFalse(public.exists())
            self.assertIs(d.procs.get(tid), proc)
        d.tick()
        self.assertFalse(pending.exists())
        self.assertEqual(public.read_text(), "check diagnostic\n")
        check = self.desk.meta(tid)["check"]
        self.assertEqual((check["exit"], check["ok"]), (9, False))

    def test_a_lane_stays_held_until_serve_can_record_that_its_repo_is_back(self):
        from hansa import run_sandbox, run_worktrees
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Wait for the repository", lane="a")
        run_sandbox.start_hold(self.desk, tid, "a", run_worktrees.LaneCannotStart("repository was gone", "repo"))
        held = self.desk.state_dir / run_sandbox.SANDBOX_HELD
        before = held.read_bytes()
        with self.serve_full_disk() as attempted:
            self.failed_round(d)
            self.assertIn((run_sandbox, "write_json", held), attempted)
            self.assertEqual(held.read_bytes(), before)
            self.assertEqual(self.desk.meta(tid)["state"], "queued")
            self.assertEqual(self.events("task_started"), [])
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertNotIn("a", run_sandbox.sandbox_held(self.desk))
        self.assertEqual([e["task"] for e in self.events("task_started")], [tid])

    def test_a_shared_rest_write_failure_keeps_the_local_rest(self):
        from hansa import rests, run
        d = Dispatcher(self.desk)
        tid, _ = self.serve_process(d, code=1)
        wt, base = run.prepare(self.desk, "a", self.desk.settings()["lanes"]["a"], self.desk.meta(tid))
        self.desk.update(tid, worktree=str(wt), base=base)
        write_json(self.desk.raw_dir(tid) / "run.json",
                   {"is_error": True, "api_error_status": 429, "result": "usage limit resets in 20 hours"})
        with self.serve_full_disk(only=(rests, "write_json")) as attempted:
            d.tick()
        self.assertEqual(attempted, [(rests, "write_json", rests.rests_file())])
        self.assertFalse(rests.rests_file().exists())
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["attempts"][-1]["kind"]), ("queued", "limit"))
        self.assertGreater(self.desk.provider_state()["claude"]["cool_until"], time.time())

    def test_a_blocked_task_records_why_its_process_list_could_not_be_set_aside(self):
        from hansa import run_results
        d = Dispatcher(self.desk)
        tid, _ = self.serve_process(d, code=1)
        self.desk.update(tid, left_running=[{"pid": 123, "command": "earlier command"}])
        write_json(self.desk.raw_dir(tid) / "run.json", self.SAFETY_SHAPES[0][1])
        folder = run_results.blocked_folder(self.desk, tid)
        with self.serve_full_disk(only=(run_results, "write_json")) as attempted:
            d.tick()
        self.assertEqual(attempted, [(run_results, "write_json", folder / "left-running.json")])
        self.assertFalse((folder / "left-running.json").exists())
        self.assertTrue((folder / "run.json").exists())
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["left_running_count"], m["left_running"]), ("blocked", 1, []))
        self.assertIn("left-running.json could not be written", m["blocked"]["note"])
        self.assertEqual(run_results.blocked_todo(self.desk, m)["task"], tid)

    def safety_stop(self, d, kind):
        settings = self.desk.settings()
        settings["providers"]["claude"]["config_dir"] = str(self.tmp / "fixture-login")
        self.assertEqual(self.desk.save_settings(settings), [])
        tid, _ = self.serve_process(d, kind=kind, code=1)
        if kind == "verify":
            parent = self.desk.new_task("Task under verification", state="done", verify=tid)
            self.desk.update(tid, parent=parent)
        write_json(self.desk.raw_dir(tid) / "run.json", self.SAFETY_SHAPES[0][1])
        return tid

    def assert_safety_stop_finished(self, tid):
        from hansa import run_results
        m = self.desk.meta(tid)
        self.assertEqual(m["state"], "blocked")
        self.assertEqual([e["state"] for e in self.events("task_finished") if e["task"] == tid], ["blocked"])
        self.assertEqual([a["id"] for a in self.desk.asks() if a.get("task") == tid], [m["blocked"]["todo"]])
        self.assertEqual((self.desk.tasks_dir / tid / "result.md").read_text(), run_results.BLOCKED_REPORT)
        if m["kind"] == "verify":
            self.assertEqual(self.desk.meta(m["parent"])["verification_blocked"], tid)
            self.assertEqual(m["verdict"], "")
        for path in (self.desk.tasks_dir / tid / "meta.json", self.desk.events_path, self.desk.asks_path):
            self.assertNotIn("MARK", path.read_text())
        return m["blocked"].get("note", "")

    def test_a_safety_stop_hides_progress_and_output_before_during_and_after_block(self):
        from hansa import pictures, run, run_records
        tid, progress = self.running_task_progress_file()
        progress.write_text(json.dumps({"note": "MARK progress", "replies": 1, "last": now()}))
        self.plant_marks(tid, "MARK output")
        raw = self.desk.raw_dir(tid) / "run.json"
        raw.write_bytes(b'{"result":"\xc3')  # the provider is still writing its ordinary result
        self.assertIn("MARK progress", self.hansa("show", tid))
        self.desk.update(tid, setup_ran=True, pid=987654, error="MARK earlier error",
                         background_left=["MARK background description"],
                         pictures=[{"name": "MARK.png", "kind": "png", "bytes": len(self.PNG), "run": 1}])
        folder = pictures.kept_dir(self.desk, tid)
        folder.mkdir()
        (folder / "MARK.png").write_bytes(self.PNG)
        (raw.parent / "setup.log.done").touch()
        with unittest.mock.patch.object(cli, "server_state", return_value={"state": "running"}):
            for stage in ("provider result", "blocking", "blocked"):
                if stage == "provider result":
                    write_json(raw, self.SAFETY_SHAPES[6][1])  # notice only, no stop_reason
                else:
                    raw.unlink(missing_ok=True)
                    self.desk.update(tid, phase=stage if stage == "blocking" else "",
                                     state="running" if stage == "blocking" else "blocked",
                                     error=run.BLOCKED_ERROR if stage == "blocked" else "MARK earlier error")
                with self.subTest(stage=stage), unittest.mock.patch.object(
                        run_records, "_record", wraps=run_records._record) as conversation:
                    m = self.desk.meta(tid)
                    calls = [("show", tid, flag) for flag in
                             ("--full", "--report", "--check", "--check-log", "--merge-check-log")]
                    shown = self.outputs(("status",), ("wait", tid, "--timeout", "0"), ("diff", tid),
                                         ("git", "a", "log", f"task/{tid}"), *calls)
                    shown.update(progress=run.progress_of(self.desk, m), status=views.status(self.desk),
                                 page=views.task_page(self.desk, tid), report=views.report_of(self.desk, tid),
                                 post=notify.task_line(self.desk, m), pictures=pictures.own_lines(self.desk, m))
                    for reader, value in shown.items():
                        self.assertNotIn("MARK", str(value), reader)
                    self.assertIn("safety check", shown[calls[0]])
                    self.assertIn("safety check", shown[("diff", tid)])
                    self.assertIn("safety check", shown[("git", "a", "log", f"task/{tid}")])
                    self.assertIsNone(pictures.kept_bytes(self.desk, tid, 0))
                    conversation.assert_not_called()
                    if stage != "blocked":
                        self.assertIn("safety check", self.refused("git", "a", "--worktree", "diff"))
                        self.assertIsNone(shown["status"]["running"][0]["progress"])
                        self.assertIn("safety check", shown[("wait", tid, "--timeout", "0")])
                    with unittest.mock.patch.object(run, "sandbox_start_failure") as watch:
                        Dispatcher(self.desk).sandbox_watch(self.desk.settings())
                        watch.assert_not_called()

    def test_block_quiets_process_and_resume_events_before_setting_output_aside(self):
        from hansa import run_results, web
        d = Dispatcher(self.desk)
        tid = self.safety_stop(d, "verify")
        other = self.desk.new_task("Unrelated task", state="done")
        self.desk.event("task_resumed", task=other, left=["other command"])
        self.desk.update(tid, resumed={"left": ["MARK background description"]},
                         left_running=[{"pid": 123, "command": "MARK process"}])
        self.desk.event("left_running_stopped", task=tid, processes=["123 MARK process"])
        self.desk.event("task_resumed", task=tid, lane="a", left=["MARK background description"])
        offset = self.desk.events_path.stat().st_size
        self.desk.event("after_resume", task=tid)
        suffix = self.desk.events_path.read_bytes()[offset:]
        with self.subTest(stage="before the first round"):
            self.assertNotIn("MARK", str(web._events(self.desk)))
        with unittest.mock.patch.object(run_results, "finish_block", side_effect=OSError(errno.ENOSPC, "full")):
            self.failed_round(d)
        self.assertEqual(self.desk.meta(tid)["phase"], "blocking")
        self.assertNotIn("MARK", self.desk.events_path.read_text())
        [stopped] = self.events("left_running_stopped")
        self.assertEqual((stopped["processes"], stopped["count"]), (["123"], 1))
        other_event, resumed = self.events("task_resumed")
        self.assertEqual(other_event["left"], ["other command"])
        self.assertEqual((resumed["left"], resumed["count"]), ([], 1))
        self.assertTrue(self.desk.events_path.read_bytes()[offset:].startswith(suffix))
        # An older block finished its process-stop rewrite. A later try cleared its resume metadata.
        note = "its pictures could not be kept"
        old = self.desk.new_task("Older block", state="blocked",
                                 blocked={"reason": "safety", "pending": {}, "note": note})
        self.desk.event("task_resumed", task=old, left=["MARK older command"])
        self.desk.event("left_running_stopped", task=old, processes="MARK damaged process list")
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run_results, "open", side_effect=OSError(errno.EACCES, "MARK"), create=True):
            d.tick()
            self.assertIn("command lines", self.desk.meta(old)["blocked"]["note"])
            self.assertNotIn("MARK", str(web._events(self.desk, kind="task_resumed")))
        d.tick()
        self.assertEqual(self.desk.meta(old)["blocked"]["note"], note)
        self.assertNotIn("MARK", self.desk.events_path.read_text())

    def test_a_blocking_verification_is_held_through_cancel_and_parent_close(self):
        for stage, action in (("blocking", "close"), ("blocking", "retry"), ("blocked", "close"), ("blocked", "retry")):
            with self.subTest(stage=stage, action=action):
                tid = self.desk.new_task("Parent", state="done")
                vid = self.desk.new_task("Verification", kind="verify", parent=tid, lane="a",
                                         state="running" if stage == "blocking" else "blocked",
                                         phase="blocking" if stage == "blocking" else "",
                                         blocked={"reason": "safety", "todo": None})
                self.desk.update(tid, verify=vid)
                before = self.desk.meta(vid)
                with self.subTest(command="cancel"):
                    words = f"is ending {vid} as blocked" if stage == "blocking" else "has ended, blocked"
                    self.assertIn(words, self.refused("cancel", vid))
                    self.assertFalse([e for e in self.events("task_cancel") if e["task"] == vid])
                if action == "close":
                    self.hansa("close", tid)
                    why = f"closed: {tid} was cancelled"
                else:
                    notice = self.hansa("retry", tid, "--fresh", "Check again")
                    self.assertNotIn("was stopped", notice)
                    why = f"closed: {tid} was replaced by {self.desk.meta(tid)['replaced_by']}"
                self.assertEqual(self.desk.meta(vid), before if stage == "blocking" else {**before, "closed": why})

    def test_a_blocking_run_releases_its_pid_and_recovers_without_signalling_it(self):
        from hansa import run
        d = Dispatcher(self.desk)
        tid = self.safety_stop(d, "work")

        def refuse(module, writer, path, data):
            if writer == "write_json" and path == self.desk.tasks_dir / tid / "meta.json" and data["state"] == "blocked":
                raise OSError(errno.ENOSPC, "full")

        with self.serve_write_faults(refuse):
            self.failed_round(d)
            m = self.desk.meta(tid)
            self.assertEqual(m["phase"], "blocking")
            with self.subTest(stage="prepared"):
                self.assertEqual((m.get("pid"), m.get("pid_start")), (None, ""))
            # A blocking record written by the earlier server can still name a process, even past its time limit.
            self.desk.update(tid, pid=987654, pid_start="", started=now() - 86400)
            d = Dispatcher(self.desk)
            with unittest.mock.patch.object(run, "alive", return_value=True) as alive, \
                    unittest.mock.patch.object(run, "run_running", return_value=True) as running, \
                    unittest.mock.patch.object(run, "record_run") as record, \
                    unittest.mock.patch.object(run, "stop") as stop:
                self.failed_round(d)
                alive.assert_not_called()
                running.assert_not_called()
                record.assert_not_called()
                stop.assert_not_called()
        with unittest.mock.patch.object(run, "alive", return_value=True):
            d.tick()
        self.assert_safety_stop_finished(tid)
        self.assertFalse(self.desk.meta(tid).get("timed_out"))

    def test_a_missing_event_log_completes_the_block_without_a_rewrite_retry(self):
        from hansa import run, run_results
        d = Dispatcher(self.desk)
        tid = self.safety_stop(d, "work")
        self.desk.update(tid, left_running=[{"pid": 123, "command": "MARK process"}])
        self.desk.events_path.unlink()
        m = run.block(self.desk, tid, 1)
        self.assertNotIn("command lines", m["blocked"].get("note", ""))
        self.assertEqual(m["blocked"]["pending"], {})
        with unittest.mock.patch.object(run_results, "_quiet_left_running_events") as rewrite:
            d.tick()
            rewrite.assert_not_called()
        self.assert_safety_stop_finished(tid)

    def test_a_blocked_file_repair_reports_an_unwritable_task_record_once(self):
        d = Dispatcher(self.desk)
        tid = self.safety_stop(d, "verify")
        folder = self.desk.tasks_dir / tid

        def leave_pending(module, writer, path, data):
            if path == folder / "result.md" or (writer == "write_json" and path == folder / "meta.json"
                                                and (data.get("blocked") or {}).get("todo")):
                raise OSError(errno.ENOSPC, "MARK from the error")

        with self.serve_write_faults(leave_pending):
            d.tick()
        self.assertIsNone(self.desk.meta(tid)["blocked"]["todo"])
        self.assertEqual(len(self.desk.asks()), 1)
        attempted = []

        def refuse(module, writer, path, data):
            if writer == "write_json" and path == folder / "meta.json":
                attempted.append("to-do" if data["blocked"]["todo"] else "repair")
                raise OSError(errno.ENOSPC, "MARK from the error")

        errors = []
        with self.serve_write_faults(refuse):
            for _ in range(3):
                try:
                    d.tick()
                except OSError as e:
                    errors.append(e.errno)  # serve would record server_error for each
        self.assertEqual(attempted, ["repair", "to-do"] * 3)
        self.assertEqual(errors, [])
        self.assertEqual([e["task"] for e in self.events("blocked_repair_failed")], [tid])
        self.assertEqual([e["task"] for e in self.events("blocked_todo_not_opened")], [tid])
        d.tick()
        self.assertEqual(self.assert_safety_stop_finished(tid), "")
        self.assertEqual(self.desk.meta(tid)["blocked"]["pending"], {})

    def test_a_full_disk_preserves_the_safety_stop_for_the_next_round(self):
        from hansa import run
        for kind in ("work", "verify"):
            with self.subTest(kind=kind):
                d = Dispatcher(self.desk)
                tid = self.safety_stop(d, kind)
                wt, base = run.prepare(self.desk, "a", self.desk.settings()["lanes"]["a"], self.desk.meta(tid))
                self.desk.update(tid, worktree=str(wt), base=base)
                (wt / "fixture.txt").write_text("MARK from the worktree\n")
                raw = self.desk.raw_dir(tid)
                (raw / "run.err").write_text("MARK from the run")
                folder = run.blocked_folder(self.desk, tid)
                (folder / "run.err").mkdir(parents=True)  # this file cannot be kept even after space returns
                with self.serve_full_disk():
                    self.failed_round(d)
                if kind == "verify":
                    d = Dispatcher(self.desk)
                d.tick()
                d.tick()
                note = self.assert_safety_stop_finished(tid)
                self.assertIn("run.err could not be set aside", note)
                self.assertFalse((raw / "run.err").exists())
                self.assertFalse((raw / "run.json").exists())
                self.assertEqual(json.loads((folder / "run.json").read_text()), self.SAFETY_SHAPES[0][1])
                self.assertIn("MARK from the worktree", (folder / "changes.patch").read_text())
                self.assertFalse((wt / "fixture.txt").exists())

    def test_a_prepared_block_keeps_its_patch_and_exit_if_the_end_write_fails(self):
        from hansa import run
        d = Dispatcher(self.desk)
        tid = self.safety_stop(d, "work")
        wt, base = run.prepare(self.desk, "a", self.desk.settings()["lanes"]["a"], self.desk.meta(tid))
        self.desk.update(tid, worktree=str(wt), base=base, resumed={"left": ["MARK from the earlier process"]})
        (wt / "fixture.txt").write_text("MARK from the worktree\n")
        folder = run.blocked_folder(self.desk, tid)
        (folder / "run.err").mkdir(parents=True)
        (self.desk.raw_dir(tid) / "run.err").write_text("MARK from the run")
        sh("git", "branch", f"task/{tid}-tryMARK", base, cwd=wt)

        def refuse(module, writer, path, data):
            if writer == "write_json" and path == self.desk.tasks_dir / tid / "meta.json" and data["state"] == "blocked":
                raise OSError(errno.ENOSPC, "disk full")
            if writer == "write_bytes" and path.name.endswith("tryMARK.patch"):
                raise OSError(errno.ENOSPC, "MARK from the error")

        with self.serve_write_faults(refuse):
            self.failed_round(d)
            self.assertFalse((self.desk.raw_dir(tid) / "run.json").exists())
            self.assertNotIn("MARK", json.dumps(self.desk.meta(tid)))
        Dispatcher(self.desk).tick()
        note = self.assert_safety_stop_finished(tid)
        self.assertIn("run.err could not be set aside", note)
        self.assertIn("patch could not be kept", note)
        self.assertEqual(self.desk.meta(tid)["exit"], 1)
        self.assertIn("MARK from the worktree", (run.blocked_folder(self.desk, tid) / "changes.patch").read_text())
        self.assertFalse((wt / "fixture.txt").exists())

    def test_a_blocked_report_is_written_when_space_returns(self):
        for kind in ("work", "verify"):
            with self.subTest(kind=kind):
                d = Dispatcher(self.desk)
                tid = self.safety_stop(d, kind)
                report = self.desk.tasks_dir / tid / "result.md"
                report.write_text("MARK from an earlier try")
                attempts = []

                def refuse(module, writer, path, data):
                    if path == report:
                        attempts.append(path)
                        raise OSError(errno.ENOSPC, "disk full")

                with self.serve_write_faults(refuse):
                    d.tick()
                    d.tick()
                    m = self.desk.meta(tid)
                    self.assertEqual(m["state"], "blocked")
                    self.assertTrue(m["blocked"]["todo"])
                    self.assertIn("result.md", m["blocked"].get("note", ""))
                    self.assertFalse(report.exists())
                    self.assertEqual(attempts, [report, report])
                if kind == "verify":
                    d = Dispatcher(self.desk)
                d.tick()
                d.tick()
                self.assertEqual(self.assert_safety_stop_finished(tid), "")

    def test_a_blocked_event_log_is_quieted_when_it_can_be_rewritten(self):
        from hansa import run_results
        for kind in ("work", "verify"):
            with self.subTest(kind=kind):
                d = Dispatcher(self.desk)
                tid = self.safety_stop(d, kind)
                self.desk.update(tid, left_running=[{"pid": 123, "command": "MARK command"}])
                self.desk.event("left_running_stopped", task=tid, processes=["123 MARK command"])
                offset = self.desk.events_path.stat().st_size
                self.desk.event("after_sweep", task=tid)
                suffix = self.desk.events_path.read_bytes()[offset:]
                attempts = []

                def refuse(path, mode, *args, **kwargs):
                    if path == self.desk.events_path and mode == "r+b":
                        attempts.append(path)
                        raise OSError(errno.EACCES, "MARK from the error")
                    return open(path, mode, *args, **kwargs)

                with unittest.mock.patch.object(run_results, "open", refuse, create=True):
                    d.tick()
                    d.tick()
                    m = self.desk.meta(tid)
                    self.assertTrue(m["blocked"]["todo"])
                    self.assertIn("command lines", m["blocked"].get("note", ""))
                    self.assertNotIn("MARK", json.dumps(m))
                    self.assertIn("123 MARK command", self.desk.events_path.read_text())
                    self.assertEqual(attempts, [self.desk.events_path] * 2)
                if kind == "verify":
                    d = Dispatcher(self.desk)
                d.tick()
                d.tick()
                self.assertEqual(self.assert_safety_stop_finished(tid), "")
                [e] = [e for e in self.events("left_running_stopped") if e["task"] == tid]
                self.assertEqual((e["processes"], e["count"]), (["123"], 1))
                self.assertTrue(self.desk.events_path.read_bytes()[offset:].startswith(suffix))

    def test_serve_repairs_an_older_block_with_no_record_of_its_failed_writes(self):
        from hansa import run, run_results
        note = "its pictures could not be kept"
        tid = self.desk.new_task("An older block", state="blocked", left_running_count=1,
                                 blocked={"reason": "safety", "note": note})
        report = self.desk.tasks_dir / tid / "result.md"
        report.write_text("MARK from an earlier try")
        self.desk.event("left_running_stopped", task=tid, processes=["123 MARK command"])
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run_results, "open", side_effect=OSError(errno.EACCES, "MARK"), create=True):
            with self.serve_full_disk(only=(run_results, "write_text")):
                d.tick()
            pending = self.desk.meta(tid)["blocked"]["note"]
            for words in (note, "command lines", "result.md"):
                self.assertIn(words, pending)
            self.assertNotIn("MARK", pending)
            self.assertFalse(report.exists())
            d.tick()
            pending = self.desk.meta(tid)["blocked"]["note"]
            self.assertIn("command lines", pending)
            self.assertNotIn("result.md", pending)
        self.desk.update(tid, state="replaced", ended_as="blocked")  # the old task's log still needs its repair
        d.tick()
        self.assertEqual(self.desk.meta(tid)["blocked"]["note"], note)
        self.assertEqual((self.desk.tasks_dir / tid / "result.md").read_text(), run.BLOCKED_REPORT)
        [e] = self.events("left_running_stopped")
        self.assertEqual((e["processes"], e["count"]), (["123"], 1))

    def test_a_full_disk_still_stops_every_kind_at_its_limit_and_records_it_later(self):
        from hansa import release, run, run_checks, run_processes
        for kind in ("worker", "verification", "check", "merge check", "try", "release"):
            with self.subTest(kind=kind):
                d = Dispatcher(self.desk)
                if kind in ("worker", "verification", "check"):
                    key, proc = self.serve_process(d, overdue=True, phase="checking" if kind == "check" else "",
                                                   kind="verify" if kind == "verification" else "work")
                else:
                    key, proc = self.serve_other_run(d, kind)
                heartbeat = self.desk.state_dir / "heartbeat"
                write_json(heartbeat, {"at": 1})
                with self.serve_full_disk() as attempted:
                    self.failed_round(d)
                    self.assertIn((run_processes, "write_json", heartbeat), attempted)
                    self.assertEqual(json.loads(heartbeat.read_text()), {"at": 1})
                    self.assertIsNotNone(proc.poll(), "full disk prevented a time-limit stop")
                    self.failed_round(d)
                    if kind == "try":
                        self.assertIn((run_checks, "write_json", run.try_file(self.desk, key)), attempted)
                ending, finish_merge = [], run.finish_merge_check

                def merge_end(desk, tid):  # the merge check's record as its end is recorded; it is cleared after
                    ending.append((desk.meta(tid).get("merge_check") or {}).get("timed_out"))
                    return finish_merge(desk, tid)
                with unittest.mock.patch.object(run, "finish_merge_check", side_effect=merge_end):
                    d.tick()
                    d.tick()
                if kind == "try":
                    result = run.read_try(self.desk, key)
                    self.assertTrue(result["timed_out"])
                    self.assertIn("ceiling", result["note"])
                    self.assertIsNone(result["steps"]["check"]["exit"])  # no exit file: do not invent one
                elif kind == "release":
                    result = release.get(self.desk, key)
                    self.assertTrue(result["timed_out"])
                    self.assertIn("time limit", result["problem"])
                    self.assertIsNone(result["exit"])
                elif kind == "merge check":
                    self.assertEqual(ending, [True])  # marked once writes worked again, before its end was recorded
                    result = self.desk.meta(key)["merge_check_result"]
                    self.assertIn("ceiling", result["note"])
                    self.assertIsNone(result["exit"])
                else:
                    m = self.desk.meta(key)
                    self.assertTrue(m["timed_out"])
                    if kind == "check":
                        self.assertIn("ceiling", m["check"]["note"])
                        self.assertIsNone(m["check"]["exit"])
                    else:
                        self.assertEqual(m["exit"], proc.returncode)

    def test_a_full_disk_still_stops_every_cancelled_kind_and_records_it_later(self):
        from hansa import release
        # A try has no cancel: serve stops one only at its time limit, kept and recorded later as in
        # test_a_full_disk_still_stops_every_kind_at_its_limit_and_records_it_later.
        for kind in ("worker", "verification", "check", "merge check", "release"):
            with self.subTest(kind=kind):
                d = Dispatcher(self.desk)
                if kind in ("worker", "verification", "check"):
                    key, proc = self.serve_process(d, cancel=True, phase="checking" if kind == "check" else "",
                                                   kind="verify" if kind == "verification" else "work")
                else:
                    key, proc = self.serve_other_run(d, kind, cancelled=True, overdue=False)
                with self.serve_full_disk():
                    self.failed_round(d)
                    sent = time.time()  # the TERM went in that round; its mark is kept in memory
                    proc.wait(timeout=10)
                    self.failed_round(d)
                d.tick()
                d.tick()
                if kind == "release":
                    result = release.get(self.desk, key)
                    self.assertEqual(result["state"], "stopped")
                    self.assertTrue(result.get("termed"))
                    self.assertLessEqual(result["termed"], round(sent, 3), "the kept TERM mark was lost, and a later one saved")
                else:
                    m = self.desk.meta(key)
                    self.assertEqual(m["state"], "done" if kind == "merge check" else "cancelled")
                    self.assertFalse(m.get("timed_out"))

    def test_worktree_sweep_leaves_the_server_and_its_descendants_and_the_commands_children(self):
        from hansa import run
        started = time.time()
        pids = self.unmarked_worktree_process(self.repo, child=True)
        # The server may be another process: hansa's command reads its pid from the desk's lock.
        (self.desk.state_dir / "serve.lock").write_text(f"{pids[0]}\n")
        own = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=self.repo,
                               env={}, start_new_session=True)
        self.addCleanup(lambda: (own.kill(), own.wait()))
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, worktree=str(self.repo), started=started)
        self.assertCountEqual(run.working_in([str(self.repo)], since=started), [*pids, own.pid])
        self.assertEqual(run.sweep(self.desk, tid), [])
        self.assertTrue(all(run.alive(p) for p in [*pids, own.pid]))

    def test_status_counts_the_last_24_hours_each_thing_by_when_it_happened(self):
        now, h = time.time(), 3600
        across = self.desk.new_task("finished before midnight, merged after it")
        self.desk.update(across, state="merged", finished=now - 2 * h, merged=now - 10 * 60)
        old = self.desk.new_task("finished 25 h ago")
        self.desk.update(old, state="done", finished=now - 25 * h,
                         usage={"m": {"in": 1000, "out": 1000, "cache_read": 0, "cache_write": 0}})
        ran = self.desk.new_task("its run ended 23 h ago")
        self.desk.update(ran, state="done", finished=now - 23 * h,
                         usage={"m": {"in": 5, "out": 7, "cache_read": 0, "cache_write": 0}})
        long_merged = self.desk.new_task("finished and merged 30 h ago")
        self.desk.update(long_merged, state="merged", finished=now - 31 * h, merged=now - 30 * h)
        # a merge counts by when it was merged, not when its task finished: these fail at any hour if it did
        late = self.desk.new_task("finished 25 h ago, merged 10 min ago")
        self.desk.update(late, state="merged", finished=now - 25 * h, merged=now - 10 * 60)
        just_out = self.desk.new_task("finished 26 h ago, merged 25 h ago")
        self.desk.update(just_out, state="merged", finished=now - 26 * h, merged=now - 25 * h)
        t = views.status(self.desk)["last_24h"]
        self.assertEqual((t["finished"], t["merged"], t["worker_tokens"]), (2, 2, 12))
        self.assertIn("last 24 h: 2 finished, 2 merged; workers used 12 tokens",
                      views.status_text(views.status(self.desk)))

    def test_a_second_server_waits_for_the_lock_by_the_clock_not_by_counting_sleeps(self):
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        elapsed = 0.0

        def sleep(seconds):  # as macOS overshoots short sleeps
            nonlocal elapsed
            elapsed += 3 * seconds

        clock = unittest.mock.Mock(wraps=time, monotonic=lambda: elapsed)
        clock.sleep.side_effect = sleep
        with unittest.mock.patch.object(cli, "time", clock):
            self.assertIsNone(cli.hold_server_lock(self.desk))
        self.assertGreaterEqual(elapsed, cli.LOCK_WAIT)
        [seconds] = clock.sleep.call_args.args
        self.assertLess(elapsed, cli.LOCK_WAIT + 3 * seconds)

    def test_a_server_on_a_port_another_holds_says_so_in_one_line(self):
        skip_unless_ports(self)
        busy = socket.socket()
        self.addCleanup(busy.close)
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                            "serve", "--port", str(port)], capture_output=True, text=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(r.stderr.strip().splitlines(), [
            f"hansa: hansa serve could not serve the page on host 127.0.0.1, port {port}: Address already in use; "
            f"perhaps another desk's hansa serve holds that port. Start this desk's server on a free port with hansa "
            f"serve --port N (hansa web then finds it)"])

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_a_task_left_half_started_by_a_stopped_server_is_queued_again(self):
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, state="running", phase="starting", lane="a", provider="claude", started=time.time(),
                         pid=None)
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["files"]), ("done", ["hello.txt"]), m)

    def test_a_failing_setup_fails_the_task_with_its_output_and_never_holds_up_the_server(self):
        from concurrent.futures import ThreadPoolExecutor
        release = self.tmp / "release-setup"
        s = self.desk.settings()
        s["lanes"]["a"]["setup"] = (f"while test ! -f {shlex.quote(str(release))}; do sleep 0.05; done; "
                                     "echo 'registry: API Error: 429 rate_limit_error'; exit 3")
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        with ThreadPoolExecutor(max_workers=1) as server:
            try:
                # The tick must return while setup is still held, however long scheduling takes.
                server.submit(d.tick).result(timeout=30)
            finally:
                release.touch()
        m = self.settle(d, tid)
        self.assertEqual(m["state"], "failed", m)
        self.assertIn("setup command failed (exit 3)", m["error"])
        self.assert_page_code(m["error"], "setup_failed", exit="3", task=tid)
        self.assertEqual(self.srt_calls()[-1]["stdout"], "pipe")  # read into the log by a process outside srt
        self.assertIn("registry: API Error: 429", views.show_text(self.desk, tid))
        self.assertFalse(provider_problem(self.desk, self.desk.settings(), "claude"))  # not the provider's quota
        self.assertEqual(m["attempts"], [])

    def test_unreachable_probes_continue_while_paused_or_under_resource_floors(self):
        from hansa import run
        tid = self.desk.new_task("Wait", lane="a")
        for hold in ("paused", "disk", "memory"):
            with self.subTest(hold=hold):
                self.desk.resume()
                self.free = 500 * 10 ** 9
                self.memory_reading()
                if hold == "paused":
                    self.desk.pause("hold")
                elif hold == "disk":
                    self.free = 0
                else:
                    self.memory_reading(available=0)
                self.desk.set_provider_state("claude", unreachable_since=time.time() - 3600,
                                             unreachable_reason="offline", probe_at=0)
                d = Dispatcher(self.desk)
                with unittest.mock.patch.object(run, "check_provider", wraps=run.check_provider) as check:
                    d.tick()
                    self.join_provider_probes(d)
                    check.assert_called_once_with(self.desk, "claude")
                    self.assertFalse(self.desk.provider_state()["claude"]["unreachable_since"])
                    d.tick()
                    self.join_provider_probes(d)
                    self.assertEqual(check.call_count, 1)
                self.assertEqual(self.desk.meta(tid)["state"], "queued")

    def test_wait_other_queued_running_and_merging_lines_are_unchanged(self):
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        tid = self.desk.new_task("Waiting for lane", lane="a")
        busy = self.desk.new_task("Holding the lane", lane="a")
        self.desk.change(busy, lambda m: {"state": "running"})
        for state in ("queued", "running", "merging"):
            with self.subTest(state=state):
                self.desk.change(tid, lambda m: {"state": state})
                m = self.desk.meta(tid)
                expected = (f"{tid} queued" if state == "queued" else
                            f"{tid} running 0 min, so far: {views.progress_text(self.desk, m)}" if state == "running"
                            else f"{tid} merging: {views.merge_check_text(self.desk, m)}")
                out = self.hansa_out("wait", tid, "--timeout", "0")
                self.assertIn(expected + "\n", out)
                self.assertNotIn("no provider ready", out)

    def test_wait_ignores_request_answers_until_a_running_task_ends(self):
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        self.desk.add_ask("Still open")
        self.desk.add_ask("Old page request")
        tid = self.desk.new_task("Add hello.txt")
        self.desk.change(tid, lambda m: {"state": "running"})

        def progress(_):
            if len(sleeps) == 1:
                asks = self.desk.asks()
                asks[1].update(closed=now(), answer="Old page answer")
                write_json(self.desk.asks_path, asks)
            elif len(sleeps) == 2:
                self.desk.change(tid, lambda m: {"state": "done"})
            else:
                self.fail("wait did not notice the task ended")

        patcher, sleeps = self.patch_sleeps(progress)
        with patcher:
            out = self.hansa_out("wait", "--timeout", "1")
        self.assertEqual(len(sleeps), 2)
        self.assertIn(f"{tid} done", out)
        self.assertNotIn("request #", out)
        self.assertEqual([a["id"] for a in views.todo_list(self.desk, state="open")["rows"]], [1])

    def test_wait_asks_only_whether_hansa_serve_runs(self):
        self.desk.new_task("Add hello.txt")
        out = io.StringIO()
        with unittest.mock.patch("hansa.views.status", side_effect=AssertionError("a whole status was built")), \
                contextlib.redirect_stdout(out):
            main(["--desk", str(self.desk.root), "wait", "--timeout", "0", "--every", "0.1"])
        self.assertIn("note: hansa serve is not running, so no task will start or finish until it is", out.getvalue())
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--desk", str(self.desk.root), "wait", "--timeout", "0", "--every", "0.1"])
        self.assertNotIn("hansa serve is not running", out.getvalue())

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_startup_repairs_an_end_after_long_and_short_stops_through_serve_and_up(self):
        for command in ("serve", "up"):
            for stopped in (3 * 3600, 5 * 60):
                with self.subTest(command=command, stopped=stopped):
                    at = now() - stopped
                    with unittest.mock.patch("hansa.desk.now", return_value=at):
                        desk = init_desk(self.tmp / f"restart-{command}-{stopped}", str(self.repo), "a")
                        self.assertEqual(up.list_desk(desk), "")
                        tid = desk.new_task("Saved just before the stop")
                    with unittest.mock.patch.object(self, "desk", desk):
                        p, sock = self.session()
                        self.addCleanup(stop_started_on, desk.root, time.time())
                        with self.in_session(p, sock):
                            self.hansa_out("notify", "on")
                        # notify on returns once its follower reads from a position before what is logged next
                        follower = notify.running(self.desk, notify.key_of(
                            {"pid": p.pid, "start": notify.proc_start(p.pid)}))
                        self.assertLessEqual(follower["from"], notify.log_end(self.desk))
                        self.desk.update(tid, state="done", finished=at, error="")
                        # the stand-in session is python, not claude: its record names claude, as a real one's would,
                        # or hansa up starts nothing (up.recorded_start_problem)
                        rec = up.read_coordinator(self.desk)
                        write_json(self.desk.state_dir / up.COORDINATOR_START,
                                   {**rec, "argv": ["claude", *rec["argv"][1:]]})
                        pos = notify.log_end(self.desk)
                        self.start_server_once(command)
                        ends = [e for e in self.events("task_finished") if e.get("task") == tid]
                        self.assertEqual([(e["task"], e["ts"]) for e in ends], [(tid, at)])
                        [item] = [x for x in notify.items_for(self.desk, notify.read_log(self.desk, pos)[0],
                                                            {"key": "probe", "session": None})
                                  if x["key"] == ["task", tid]]
                        self.assertIn(f"{tid} done", item["line"])
                        self.soon(lambda: [x for x in self.posts(sock) if f"{tid} done" in x])  # the default, a last guard
                        end = notify.log_end(self.desk)
                        self.start_server_once(command)
                        self.assertEqual([e for e in self.events("task_finished") if e.get("task") == tid], ends)
                        self.assertEqual([x for x in notify.items_for(
                            self.desk, notify.read_log(self.desk, end)[0], {"key": "probe", "session": None})
                                          if x["key"] == ["task", tid]], [])
                        after = notify.log_end(self.desk)
                        self.soon(lambda: any(r.get("pos", 0) >= after for r in notify.records(self.desk)))
                        self.assertEqual(len([x for x in self.posts(sock) if f"{tid} done" in x]), 1)

    def test_a_missing_name_retries_without_advancing_the_status_lookup_clock(self):
        clock, names, statuses, named = [1000.0], [], [], []

        def name():
            names.append(clock[0])
            return "desk-87" if clock[0] >= 1010 else ""

        def status():
            statuses.append(clock[0])
            return {"name": "desk-87", "status": "busy"} if clock[0] >= 1010 else None

        with unittest.mock.patch.object(notify.time, "time", side_effect=lambda: clock[0]):
            watch = notify.Watch(1, look=status)
            namer = notify.Namer(1, look=name, clock=watch.clock)
            for _ in range(75):
                watch.tick(clock[0], False, {}, heard=namer.heard, want=True)
                if namer.tick():
                    named.append(clock[0])
                for lookup in (watch, namer):
                    if lookup.thread:
                        lookup.thread.join(10)
                        self.assertFalse(lookup.thread.is_alive())
                clock[0] += 1
        self.assertEqual(names, [1005, 1021])  # the first miss retries after NAME_FIRST, before the next status look
        self.assertEqual(named[0], 1022)
        self.assertEqual(statuses, [1000, 1060])  # name retries neither advance nor postpone the status clock

    def test_a_server_stop_it_missed_is_still_told_when_the_server_does_not_run(self):
        key, me = self.missed_a_server_stop()
        r = self.starts_again(me, {"state": "gone", "pid": None, "quiet": None, "answers": False})
        self.assertEqual(len(r["summary"]), 1, r["summary"])
        self.assertIn("hansa serve stopped: no task starts or ends until it runs again · next: hansa up",
                      r["summary"][0])
        self.assertIsNotNone(r["missed"])

    def test_a_heartbeat_from_before_the_server_started_counts_from_its_start(self):
        from hansa import run
        self.serving()
        lock = self.desk.state_dir / "serve.lock"
        started = time.time() - 10
        os.utime(lock, (started, started))
        at = time.time() - run.STUCK_AFTER - 600  # an earlier server's
        for heartbeat in (at, {"at": at, "monotonic": run._server_clock()}):
            write_json(self.desk.state_dir / "heartbeat", heartbeat)
            st = run.server_state(self.desk)
            self.assertEqual(st["state"], "up")
            self.assertLess(st["quiet"], 20)
            self.assertLess(views.status(self.desk)["server_seconds_ago"], 20)
            self.assertEqual(run.last_round(self.desk), started)
        started = time.time() - run.STUCK_AFTER - 60  # this one, up long enough to be stuck by its own count
        os.utime(lock, (started, started))
        self.assertEqual(run.server_state(self.desk)["state"], "stuck")

    def test_the_heartbeat_is_replaced_whole_not_rewritten_in_place(self):
        from hansa import run
        self.desk.state_dir.mkdir(exist_ok=True)
        hb = self.desk.state_dir / "heartbeat"
        hb.write_text("1")
        before = hb.stat().st_ino
        held = open(hb)  # a reader that opened it before the beat
        self.addCleanup(held.close)
        run.beat(self.desk)
        self.assertNotEqual(hb.stat().st_ino, before)  # a new file renamed over the old one
        self.assertEqual(held.read(), "1")  # what the reader opened was never emptied
        recorded = json.loads(hb.read_text())
        self.assertAlmostEqual(recorded["at"], time.time(), delta=5)
        if run._server_clock() is None:
            self.assertNotIn("monotonic", recorded)
        else:
            self.assertAlmostEqual(recorded["monotonic"], run._server_clock(), delta=5)
        self.assertEqual([f.name for f in self.desk.state_dir.iterdir() if f.name.startswith("heartbeat")],
                         ["heartbeat"])

    def test_server_state_and_server_news_use_wall_time_for_records_from_before_a_reboot(self):
        from hansa import run
        at = 1700000000.0
        self.server_recorded_at(at, 1000.0)
        with unittest.mock.patch.object(time, "time", return_value=at + 16 * 60) as wall, \
                unittest.mock.patch.object(time, "clock_gettime", return_value=100.0):
            self.assertEqual(run.server_state(self.desk),
                             {"state": "stuck", "pid": os.getpid(), "quiet": 960, "answers": False})
            st = views.status(self.desk)
            self.assertEqual(st["server_seconds_ago"], 960)
            items, _, _ = notify.server_news(st, [], True, 0.0, 0.0)
            self.assertIn("16 minutes: busy or stuck", items[0]["line"])
            wall.return_value = at + 5
            self.assertEqual(run.server_state(self.desk),
                             {"state": "up", "pid": os.getpid(), "quiet": 5, "answers": True})

    def test_a_live_server_in_a_long_round_is_not_down_and_one_quiet_for_long_is_busy_or_stuck(self):
        from hansa import run
        srv = self.serving()
        p, sock = self.session()
        with self.in_session(p, sock):
            self.hansa_out("notify", "on")
        self.soon(lambda: notify.live_records(self.desk))
        self.round_at(45)  # a round past half a minute: stopping a worker's group, sweeping, on a busy machine
        self.assertEqual(run.server_state(self.desk)["state"], "busy")
        self.assertTrue(views.status(self.desk)["server_up"])
        self.assertIn("server up (pid %d) but busy: no round finished for 45 seconds" % srv.pid,
                      self.hansa_out("status"))
        self.posted_through(sock)
        self.assertNotIn("hansa serve", self.server_posts(sock))
        self.round_at(run.STUCK_AFTER + 60)
        told = self.soon(lambda: "busy or stuck" in self.server_posts(sock) and self.server_posts(sock))
        self.assertIn(f"hansa serve (pid {srv.pid}) has not finished a round for 6 minutes: busy or stuck · next: "
                      f"hansa explain server", told)
        self.assertNotIn("not running", told)
        self.assertIn(f"hansa serve (pid {srv.pid}) has not finished a round for 6 minutes: busy or stuck",
                      self.hansa_out("status"))
        self.assertIn("now: hansa serve (pid", self.hansa_out("explain", "server"))
        self.assertEqual(views.status(self.desk)["server"]["state"], "stuck")
        self.posted_through(sock)
        self.assertEqual(self.server_posts(sock).count("busy or stuck"), 1)  # said once
        self.round_at(0)  # its round came
        self.soon(lambda: "hansa serve runs again" in self.server_posts(sock))
        self.posted_through(sock)
        self.assertEqual(self.server_posts(sock).count("hansa serve runs again"), 1)
        self.assertIn("server up · ", self.hansa_out("status"))

    def test_a_pid_passed_to_another_process_is_not_the_server_for_either_kind_of_lock(self):
        from hansa import run
        other, _ = self.session()  # alive, and given the number a server that stopped had
        self.desk.state_dir.mkdir(exist_ok=True)
        lock = self.desk.state_dir / "serve.lock"
        for words in (f"{other.pid}", f"{other.pid} {notify.proc_start(other.pid)}"):  # before and since the start
            lock.write_text(words)
            self.round_at(0)  # its last round was just now
            self.assertEqual(run.server_state(self.desk)["state"], "gone", words)
            self.round_at(run.STUCK_AFTER + 60)
            self.assertEqual(run.server_state(self.desk)["state"], "gone", words)  # never stuck either
        srv = self.serving(quiet=run.STUCK_AFTER + 60)
        self.assertEqual((run.server_state(self.desk)["state"], run.server_state(self.desk)["pid"]), ("stuck", srv.pid))

    def test_where_the_lock_cannot_be_asked_the_start_and_then_the_heartbeat_tell(self):
        from hansa import run, run_processes
        other, _ = self.session()
        start = notify.proc_start(other.pid)
        self.desk.state_dir.mkdir(exist_ok=True)
        lock = self.desk.state_dir / "serve.lock"
        real_kill = os.kill

        def not_ours(pid, sig):  # another account's process, as root's server is to a follower on Linux
            if pid == other.pid:
                raise PermissionError(1, "Operation not permitted")
            return real_kill(pid, sig)
        for kill in (real_kill, not_ours):
            with unittest.mock.patch.object(run_processes, "lock_held", lambda desk: None), \
                    unittest.mock.patch.object(run.os, "kill", kill):
                lock.write_text(f"{other.pid} {start}")
                self.round_at(run.STUCK_AFTER + 60)
                self.assertEqual(run.server_state(self.desk)["state"], "stuck" if start else "gone")
                if start:  # a start that does not match: another process given the number since
                    lock.write_text(f"{other.pid} {start}0")
                    self.assertEqual(run.server_state(self.desk)["state"], "gone")
                lock.write_text(f"{other.pid}")  # a number alone: the heartbeat, as before
                self.round_at(0)
                self.assertEqual(run.server_state(self.desk)["state"], "up")
                self.round_at(run.ROUND_QUIET + 5)
                self.assertEqual(run.server_state(self.desk)["state"], "gone")

    def test_a_failed_process_lookup_does_not_say_the_process_serve_lock_names_is_gone(self):
        from hansa import run, run_processes
        p = self.sleeper()
        start = run.proc_start(p.pid)
        self.assertTrue(start)
        self.assertTrue(run._exists(p.pid, start))  # it runs: still there, as before
        for error in (PermissionError(errno.EPERM, "denied"), PermissionError(errno.EACCES, "denied"),
                      OSError(errno.EIO, "denied")):
            with self.subTest(errno=error.errno), unittest.mock.patch.object(run.os, "kill", side_effect=error):
                self.assertTrue(run._exists(p.pid, start))  # the start saved is the one it has: still there
                self.assertFalse(run._exists(p.pid, "1.000000"))  # another start: gone
            with self.subTest(errno=error.errno, start_unreadable=True), \
                    unittest.mock.patch.object(run.os, "kill", side_effect=error), \
                    unittest.mock.patch.object(run_processes, "proc_start", return_value=""):
                self.assertTrue(run._exists(p.pid, start))  # its start cannot be read now: still there
        with unittest.mock.patch.object(run.os, "kill",
                                        side_effect=ProcessLookupError(errno.ESRCH, "no such process")):
            self.assertFalse(run._exists(p.pid, start))  # ESRCH: gone
        self.desk.state_dir.mkdir(exist_ok=True)
        (self.desk.state_dir / "serve.lock").write_text(f"{p.pid} {start}")
        self.round_at(run.STUCK_AFTER + 60)
        with unittest.mock.patch.object(run_processes, "lock_held", lambda desk: None), \
                unittest.mock.patch.object(run.os, "kill", side_effect=OSError(errno.EIO, "I/O error")):
            self.assertEqual(run.server_state(self.desk)["state"], "stuck")  # not gone: no second server starts
        self.assertIsNone(p.poll())

    def test_asking_whether_a_server_runs_does_not_keep_one_from_starting(self):
        self.desk.state_dir.mkdir(exist_ok=True)
        asking = open(self.desk.state_dir / "serve.lock", "a")  # as run.lock_held holds it for a moment
        fcntl.flock(asking, fcntl.LOCK_SH | fcntl.LOCK_NB)
        threading.Timer(0.3, asking.close).start()
        held = cli.hold_server_lock(self.desk)
        self.assertIsNotNone(held)
        self.addCleanup(held.close)
        from hansa import run
        self.assertEqual(run.lock_held(self.desk), True)
        self.assertEqual(run.server_state(self.desk)["pid"], os.getpid())

    def test_a_server_that_said_it_stopped_is_not_said_to_run_again_before_its_next_round(self):
        stopped = [{"key": ["server"], "line": "hansa serve stopped"}]  # read while its process is still ending
        items, down, stuck = notify.server_news({"server": {"state": "up", "quiet": 1}}, stopped, True, 0.0, 0.0)
        self.assertEqual([x["line"] for x in items], ["hansa serve stopped"])  # its last round came before
        self.assertTrue(down)
        items, down, stuck = notify.server_news({"server": {"state": "up", "quiet": 0}}, [], True, down - 5, 0.0)
        self.assertEqual(([x["line"] for x in items], down, stuck), (["hansa serve runs again"], 0.0, 0.0))

    def test_status_marks_todos_work_waits_on_and_names_hansa_ask(self):
        self.desk.add_ask("Review access " + "x" * 200, holds=True)
        self.desk.add_ask("Pick a name\nsecond line")
        text = views.status_text(views.status(self.desk))
        lines = text.splitlines()
        head = next(i for i, line in enumerate(lines) if "to-dos for the principal" in line)
        self.assertIn("hansa ask", lines[head])
        self.assertNotIn("asks", lines[head])
        first, second = lines[head + 1], lines[head + 2]
        self.assertIn("#1", first)
        self.assertIn("work waits", first)
        self.assertIn("Review access " + "x" * 86, first)
        self.assertNotIn("x" * 87, first)  # still cut at 100 characters
        self.assertIn("#2", second)
        self.assertNotIn("work waits", second)
        self.assertIn("Pick a name second line", second)  # still one line

    def test_status_warns_of_a_write_folder_another_listed_desk_writes_too(self):
        b = self.other_desk()
        shared = str(self.tmp / "hansa-cache" / "a" / "pip")
        s = self.desk.settings()
        s["lanes"]["a"]["write"] = [shared]
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertFalse(views.status(self.desk)["shared_writes"])  # B's lanes write elsewhere
        sb = json.loads(b.settings_path.read_text())
        sb["lanes"]["a"]["write"] = [shared]
        write_json(b.settings_path, sb)
        warned = [x for x in views.status_text(views.status(self.desk)).splitlines() if x.startswith("WARNING")]
        self.assertTrue(len(warned) == 1 and shared in warned[0] and str(b.root) in warned[0], warned)
        self.assertIn("<desk>", warned[0])  # the convention that keeps them apart

    def test_a_server_start_leaves_an_unusable_list_of_desks_as_it_is_and_runs_keep_waiting(self):
        from hansa import up
        listed = up.desks_file()
        self.assertTrue(str(listed).startswith(str(self.tmp)))  # never the account's real list
        b = self.other_desk()
        kept, d = listed.read_bytes(), Dispatcher(self.desk)
        options = types.SimpleNamespace(host="127.0.0.2", port=9123, every=1.25)
        patch = unittest.mock.patch.object(up, "record_tmux", return_value={})
        patch.start()
        self.addCleanup(patch.stop)
        gone = self.tmp / "gone.json"
        cases = [("empty", b""), ("not JSON", b"[{\"desk\": "), ("a JSON object", b'{"desk": "/x"}'),
                 ("a link that leads nowhere", None)]
        for n, (case, data) in enumerate(cases):
            with self.subTest(case):
                listed.unlink()
                listed.symlink_to(gone) if data is None else listed.write_bytes(data)
                try:
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        up.record_start(self.desk, options)
                    self.assertEqual(listed.is_symlink(), data is None)
                    self.assertFalse(gone.exists())
                    if data is not None:
                        self.assertEqual(listed.read_bytes(), data)  # not rewritten to hold this desk alone
                    self.assertIn("left the account's list of desks as it is", err.getvalue())
                    self.assertIn(str(listed), err.getvalue())
                    tid = self.desk.new_task(f"Add hello{n}.txt")
                    for _ in range(3):
                        d.tick()
                    self.assertEqual(self.desk.meta(tid)["state"], "queued")  # still waits
                finally:
                    listed.unlink()
                    listed.write_bytes(kept)
                self.assertEqual(self.settle(d, tid)["state"], "done")
        up.record_start(self.desk, options)  # a usable list gets this desk's entry, the others kept
        self.assertEqual({x["desk"] for x in json.loads(listed.read_text())}, {str(b.root), str(self.desk.root)})
        listed.unlink()
        up.record_start(self.desk, options)  # a missing one is made
        self.assertEqual([x["desk"] for x in json.loads(listed.read_text())], [str(self.desk.root)])

    def test_no_spelling_in_another_case_opens_a_fenced_folder_where_the_disk_ignores_case(self):
        if not self.ignores_case():
            self.skipTest("this disk tells names apart by case")
        home = self.tmp / "home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".claude" / "projects").mkdir(parents=True)
        good = self.tmp / "opt"
        good.mkdir()
        up = lambda p: Path(p).parent / Path(p).name.upper()
        bad = {str(up(home)): "home folder", str(up(self.tmp)): "home folder",
               str(home / ".SSH"): "login or key", str(up(home) / ".ssh"): "login or key",
               str(home / ".AWS"): "login or key",  # not there: by its name, in any case
               str(home / ".Config"): "login or key", str(home / ".CLAUDE"): "Claude Code folder",
               str(home / ".Claude" / "PROJECTS"): "Claude Code folder",
               str(up(self.desk.root)): "the desk", str(self.desk.root / "SECRETS"): "the desk",
               str(up(self.desk.root) / "Notes"): "the desk"}
        with as_home(home):
            s = self.desk.settings()
            for path, why in bad.items():
                s["lanes"]["a"]["write"] = [path]
                told = validate(s, self.desk.root)
                self.assertTrue(len(told) == 1 and path in told[0] and why.replace("the desk", "the desk's") in told[0],
                                (path, told))
            for path, why in {str(up(home)): "home folder", str(home / ".SSH"): "login or key",
                              str(home / ".AWS" / "sso"): "login or key", str(home / ".CLAUDE"): "Claude Code folder",
                              str(up(self.desk.root)): "the desk's", str(self.desk.root / "SECRETS"): "the desk's",
                              str(self.repo / ".GIT" / "hooks"): ".git folder",
                              str(up(self.repo)): "the lane's repository"}.items():
                s["lanes"]["a"]["write"] = [path]
                told = validate(s, self.desk.root)
                self.assertTrue(len(told) == 1 and path in told[0] and why in told[0], (path, told))
            s["lanes"]["a"]["write"] = [str(home / "Hansa-Cache" / "A" / "Pip"), str(up(good))]
            self.assertEqual(validate(s, self.desk.root), [])
            s["lanes"]["a"]["write"] = [str(home / ".M2" / "REPOSITORY"), str(home / ".CACHE" / "Pip")]  # a user's caches
            self.assertEqual(len(validate(s, self.desk.root)), 2)
            s["lanes"]["a"]["write"] = [str(home / "LIBRARY" / "x")]  # the rule for the home folder, in any case
            self.assertEqual(len(validate(s, self.desk.root)), 1)

    def test_other_names_for_the_whole_disk_open_nothing_in_either_list(self):
        good = (self.tmp / "opt").resolve()
        good.mkdir()
        hidden, own = "its first folder below / is hidden", "the system's own"
        bad = {"/.cache-of-mine": hidden, "/.cache-of-mine/x/y": hidden, "//.hidden/": hidden, "/opt/../.x": hidden,
               "/dev": own, "/dev/fd": own, "/proc": own, "/proc/1/root": own, "/proc/self/root/opt": own,
               "/sys": own, "/sys/kernel": own}
        if sys.platform != "darwin":  # there the volume everything is on is named first
            bad.update({"/System": own, "/System/Library": own})
        else:
            bad.update({"/System/Library": own, "/System/Volumes/Data" + str(good): own, "/SYSTEM/library/": own,
                        "/Library/Keychains": "/Library/Keychains", "/Library": "/Library/Keychains",
                        "/LIBRARY/keychains/x": "/Library/Keychains"})
            for top in ("/.nofollow", "/.resolve"):
                if os.path.isdir(top):
                    (self.tmp / f"l{top[2:]}").symlink_to(top)
                    bad.update({top: hidden, top.upper() + "/": hidden, top + str(good): hidden,
                                str(self.tmp / f"l{top[2:]}"): hidden})
            if os.path.isdir("/.resolve/1"):
                bad["/.resolve/1" + str(good)] = hidden
            root = next((str(v) for v in Path("/Volumes").iterdir() if v.is_symlink() and os.path.samefile(v, "/")), "") \
                if os.path.isdir("/Volumes") else ""
            if root and not set(root) & set("()[]{}*?") and os.path.isdir("/.nofollow"):
                bad[root + "/.nofollow"] = hidden
        (self.tmp / "ldev").symlink_to("/dev")
        bad[str(self.tmp / "ldev")] = own
        s = self.desk.settings()
        with unreadable_proc_root():
            for path, why in bad.items():
                s["lanes"]["a"]["write"] = [path]
                told = validate(s, self.desk.root)
                self.assertTrue(len(told) == 1 and f"write cannot include {path}: " in told[0] and why in told[0], (path, told))
        self.assertEqual(write_problems([str(good), "/opt/include", "/var/cache/x"]), [])
        self.assertIn("it would open /usr, where programs are installed", write_problems(["/usr/local/include/x"])[0])

    # -- the coordinator's mod (hansa/plugin.py, hansa/mod/) ------------------------------------------------------

    def test_serve_start_makes_the_desk_and_its_own_files_private_but_not_the_worktrees(self):
        desk = self.desk
        (desk.state_dir / "web-port").write_text("1\n")
        wt_file = desk.worktrees_dir / "a" / "kept.txt"
        wt_file.parent.mkdir(parents=True)
        wt_file.write_text("x")
        for p, mode in ((desk.root, 0o755), (desk.settings_path, 0o644), (desk.events_path, 0o644),
                        (desk.state_dir, 0o755), (desk.state_dir / "web-port", 0o644), (wt_file, 0o644)):
            p.chmod(mode)
        with unittest.mock.patch.object(cli, "hold_server_lock", return_value=None), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            main(["--desk", str(desk.root), "serve"])  # stops at the server lock: after the desk was made private
        self.assertNotIn("other accounts", err.getvalue())
        for p, mode in ((desk.root, 0o700), (desk.settings_path, 0o600), (desk.events_path, 0o600),
                        (desk.state_dir, 0o700), (desk.state_dir / "web-port", 0o600), (wt_file, 0o644)):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), mode, p)

    def test_a_desk_folder_of_another_account_is_said_once_and_by_status(self):
        from hansa.desk import desk_privacy
        with unittest.mock.patch.object(account, "uid", return_value=os.getuid() + 4242):
            said = desk_privacy(self.desk, fix=True)
            self.assertIn(f"{self.desk.root} belongs to another account", said)
            line = views.status_text(views.status(self.desk))
        self.assertIn("belongs to another account", line)
        self.assertEqual(desk_privacy(self.desk, fix=True), "")

    def test_an_older_hansa_writing_under_the_old_lock_is_waited_for(self):
        import hansa.desk as hdesk
        self.desk.event("first")
        released = []
        lock_refused = threading.Event()

        def sleep(seconds):  # event_log_lock pauses after it was refused the old lock
            lock_refused.set()
            time.sleep(seconds)

        clock = unittest.mock.Mock(wraps=time, sleep=sleep)
        with open(self.desk.events_path, "a+b") as old, \
                unittest.mock.patch.object(hdesk, "_old_lock_held_long", set()), \
                unittest.mock.patch.object(hdesk, "time", clock), \
                unittest.mock.patch.object(hdesk, "OLD_LOG_LOCK_WAIT", 60):
            fcntl.flock(old, fcntl.LOCK_EX)  # an older hansa process, mid-line

            def release():
                try:
                    if lock_refused.wait(60):
                        old.write(b'{"event": "older"}\n')
                        old.flush()
                        released.append(time.monotonic())
                finally:
                    fcntl.flock(old, fcntl.LOCK_UN)
            t = threading.Thread(target=release)
            t.start()
            try:
                self.desk.event("newer")
                wrote = time.monotonic()
            finally:
                t.join()
        self.assertTrue(released and wrote >= released[0])
        kinds = [json.loads(x)["event"] for x in self.desk.events_path.read_text().splitlines()]
        self.assertEqual(kinds[-2:], ["older", "newer"])

    def test_status_quotes_the_autocompact_options_of_the_command_line_as_given(self):
        # every --autocompact the command line Claude Code is started with has, hansa's first and the caller's after it,
        # quoted as given: hansa reads nothing into them (no unit, no window). What Claude Code receives is left as it is
        for extra, quoted in (
                ((), "--autocompact 550000"),
                (("--autocompact", "700"), "--autocompact 550000 --autocompact 700"),
                (("--autocompact=700000",), "--autocompact 550000 --autocompact=700000"),
                (("--autocompact", "600000", "--autocompact=650000"),
                 "--autocompact 550000 --autocompact 600000 --autocompact=650000"),
                (("--autocompact", "auto"), "--autocompact 550000 --autocompact auto"),
                (("--autocompact", "5 5"), "--autocompact 550000 --autocompact '5 5'"),
                (("--", "--autocompact=100000"), "--autocompact 550000 --autocompact=100000")):
            argv, _, said = self.start_with_mod(*extra)
            self.assertEqual(argv[len(argv) - len(extra):], list(extra), extra)
            self.assertEqual(argv[argv.index("--autocompact") + 1], "550000")  # hansa's own, before the caller's
            self.assertEqual(self.mod_record()["autocompact_options"], shlex.split(quoted))
            line = self.mod_line()
            self.assertTrue(line.endswith(f"hansa loaded the coordinator's mod; --autocompact options of its command line: "
                                          f"{quoted}."), line)
            self.assertNotIn("token", line)
        # hansa did not pass one: the start says so, and why; status quotes the caller's, or says there is none
        argv, _, said = self.start_with_mod("--autocompact", "700000", version="2.1.200")
        self.assertEqual(argv.count("--autocompact"), 1)
        self.assertEqual([x for x in self.mod_said.splitlines() if "did not" in x],
                         ["hansa: hansa did not load the coordinator's mod, because Claude Code 2.1.200 is older than "
                          "2.1.290 (claude update). More: hansa help inbox",
                          "hansa: hansa did not pass --autocompact, because Claude Code 2.1.200 is older than 2.1.290."])
        self.assertIn("hansa did not load the coordinator's mod, because Claude Code 2.1.200 is older than 2.1.290; "
                      "--autocompact options of its command line: --autocompact 700000.", self.mod_line())
        self.start_with_mod(version="2.1.200")
        self.assertTrue(self.mod_line().endswith("--autocompact options of its command line: none."))
        self.assertNotIn("window", self.mod_line())
        with unittest.mock.patch.object(plugin, "home", side_effect=KeyError("no home")):
            argv, _, said = self.start_with_mod("--autocompact=700000")
        self.assertEqual([x for x in self.mod_said.splitlines() if "did not" in x],
                         ["hansa: hansa did not load the coordinator's mod, because finding the folder for the mod's copy "
                          "(the home folder) failed (KeyError: 'no home'). More: hansa help inbox"])
        self.assertTrue(self.mod_line().endswith(
            "--autocompact options of its command line: --autocompact 550000 --autocompact=700000."))

    # -- the status line's summary, which hansa serve writes at each round (plugin.summary) --------------------------

    def test_hansa_serve_writes_the_status_lines_summary_at_each_round_with_the_time(self):
        path = self.desk.root / "statusline.json"
        self.assertFalse(path.exists())
        Dispatcher(self.desk).tick()
        first = json.loads(path.read_text())
        self.assertLessEqual(abs(first["at"] - time.time()), 60)
        self.desk.add_ask("Ask text")
        self.desk.pause("for the test")  # a paused desk's round stops before it starts work: written all the same
        Dispatcher(self.desk).tick()
        again = json.loads(path.read_text())
        self.assertGreaterEqual(again["at"], first["at"])
        self.assertEqual((again["todos"], again["paused"]), (1, True))
        # outside .hansa/ and secrets/, which the coordinator's session may not read; and not its to change
        rules = cli.permissions(self.desk)
        r = str(self.desk.root).lstrip("/")
        self.assertNotIn(f"Read(//{r}/statusline.json)", rules["deny"])
        self.assertIn(f"Edit(//{r}/statusline.json)", rules["deny"])
        self.assertIn(f"Edit(//{r}/statusline.json)", cli.launch_rules(self.desk, str(self.tmp)))

    def test_hansa_status_escapes_control_characters_in_the_autocompact_options(self):
        self.start_with_mod()
        rec = {**self.mod_record(), "autocompact_options": ["--autocompact", "\x1b[31m550000", "--autocompact=1\n2"]}
        (self.desk.mod_dir / "start.json").write_text(json.dumps(rec))
        self.assertIn("command line: --autocompact '\\x1b[31m550000' '--autocompact=1\\n2'.", self.mod_line())
        self.assertNotIn("\x1b", views.status_text(views.status(self.desk)))

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    # Tests cannot run as root, so the lookups that decide it are replaced: hansa "runs as root" on
    # "Linux", and the desk's owner is the test's own user, which stands for the account.

    def test_show_and_status_give_the_effort_each_run_started_with_and_where_it_came_from(self):
        from hansa import run
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        plain = self.desk.new_task("Add hello.txt")
        self.settle(d, plain)
        self.assertNotIn("--effort", json.loads(seen.read_text().splitlines()[-1]))
        self.assertIn(f"{plain} · done · lane a · claude (opus, claude's default effort) · ", views.show_text(self.desk, plain))
        asked = self.desk.new_task("Add hello.txt", effort="max")
        self.settle(d, asked)
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assertEqual(argv[argv.index("--effort") + 1], "max")
        self.assertIn(" · claude (opus, effort max from the task's --effort) · ", views.show_text(self.desk, asked))
        s = self.desk.settings()
        s["providers"]["claude"]["effort"] = "high"
        self.assertEqual(self.desk.save_settings(s), [])
        own = self.desk.new_task("Add hello.txt")
        self.settle(d, own)
        self.assertIn(" · claude (opus, effort high from the provider's default) · ", views.show_text(self.desk, own))
        # an endpoint that is not Claude's own may ignore it
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "low", "base_url": "https://example.invalid"}
        s["lanes"]["a"]["providers"] = ["mimo"]
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-effort-0001")
        compat = self.desk.new_task("Add hello.txt")
        self.settle(d, compat)
        said = ("mimo (mimo-x, effort low from the provider's default; its endpoint is not Claude's own and may ignore "
                "effort)")
        self.assertIn(f" · {said} · ", views.show_text(self.desk, compat))
        # hansa status, of a run under way
        self.desk.update(compat, state="running", phase="", pid=os.getpid(), pid_start=run.proc_start(os.getpid()),
                         started=time.time())
        st = views.status(self.desk)
        row = next(x for x in st["running"] if x["id"] == compat)
        self.assertEqual((row["effort"], row["effort_from"]), ("low", "provider"))
        self.assertIn(f"  {compat} a on {said}, 0 min: ", views.status_text(st))
        self.desk.update(compat, state="done", pid=None)
        # an earlier run started otherwise names its own; one started as the last does not repeat it
        keep = run.run_numbers(self.desk.meta(asked), {})
        self.assertEqual((keep["model"], keep["effort"], keep["effort_from"]), ("opus", "max", "task"))
        self.desk.update(own, attempts=[{"provider": "claude", "at": time.time(), "error": "it stopped",
                                         "kind": "refused", **keep},
                                        {"provider": "claude", "at": time.time(), "error": "again", "kind": "refused",
                                         **run.run_numbers(self.desk.meta(own), {})}])
        shown = views.show_text(self.desk, own)
        self.assertIn("earlier try on claude (opus, effort max from the task's --effort): it stopped\n", shown)
        self.assertIn("earlier try on claude: again\n", shown)

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------

    def test_without_claude_queued_tasks_wait_and_start_once_it_is_found(self):
        from hansa import run
        self.hansa("lane", "add", "b", "--like", "a")
        tids = [self.desk.new_task("Add hello.txt", lane="a"), self.desk.new_task("Add two.txt", lane="a"),
                self.desk.new_task("Add three.txt", lane="b")]
        fake = os.environ.pop("HANSA_CLAUDE")
        d = Dispatcher(self.desk)
        with unittest.mock.patch("hansa.desk.program_candidates", lambda name, env=None: []):
            d.tick()
            d.tick()
            for tid in tids:
                self.assertEqual(self.desk.meta(tid)["state"], "queued", self.desk.meta(tid))
            self.assertEqual(self.events("task_not_started"), [])
            shown = views.status_text(views.status(self.desk))
            lanes = shown.split("lanes:\n", 1)[1]
            self.assertEqual(lanes.count("UNABLE TO RUN"), 2, shown)
            self.assertIn("claude was not found", lanes)
            self.assertIn("install Claude Code", lanes)
            self.assertIn("HANSA_CLAUDE", lanes)
            self.assertIn("claude was not found", waiting_reason(self.desk, self.desk.settings(),
                                                                 self.desk.meta(tids[2]), set()))
            told = self.told_starts()
            self.assertEqual(len(told), 1, told)  # the coordinator is told once, for both lanes
            self.assertIn("claude was not found", told[0])
        os.environ["HANSA_CLAUDE"] = fake  # found now: they start, with no retry
        for tid in tids:
            m = self.settle(d, tid)
            self.assertEqual(m["state"], "done", m)
            self.assertEqual(m.get("attempts", []), [])
        self.assertEqual(run.sandbox_held(self.desk), {})
        self.assertNotIn("UNABLE TO RUN", views.status_text(views.status(self.desk)))

    def test_status_shows_how_long_the_check_itself_has_run(self):
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, state="running", lane="a", phase="checking", started=time.time() - 8 * 60 - 5,
                         check_started=time.time() - 60 - 5)
        said = views.status_text(views.status(self.desk))
        self.assertIn(f"{tid} a worker done, hansa is running the lane's check, 1 min so far (8 min in all): ", said)

    def test_running_cancel_says_requested_until_serve_records_the_end(self):
        for phase in ("", "starting", "checking", "verify"):
            with self.subTest(phase=phase):
                d = Dispatcher(self.desk)
                tid, proc = self.serve_process(d, phase="" if phase == "verify" else phase)
                if phase == "verify":
                    parent = self.desk.new_task("The task to verify", lane="a", state="done")
                    self.desk.update(tid, kind="verify", parent=parent)
                self.assertIn(f"hansa cancel {tid}", self.hansa("show", tid))
                said = self.hansa("cancel", tid)
                for part in (tid, "cancel requested", "cancelled", "seconds"):
                    self.assertIn(part, said)
                m = self.desk.meta(tid)
                self.assertEqual((m["state"], m["cancel"]), ("running", True))
                for text in (self.hansa("show", tid), self.hansa("status")):
                    self.assertIn("cancel requested", text)
                next_line = next(line for line in self.hansa("show", tid).splitlines() if line.startswith("next:"))
                self.assertNotIn(f"hansa cancel {tid}", next_line)
                proc.wait(timeout=60)
                self.assertEqual(self.settle(d, tid)["state"], "cancelled")
                self.assertNotIn("cancel requested", self.hansa("show", tid))
        queued = self.desk.new_task("Cancel before launch")
        self.assertIn(f"{queued} cancelled", self.hansa("cancel", queued))
        self.assertEqual(self.desk.meta(queued)["state"], "cancelled")

    def test_status_lists_the_latest_five_failed_not_closed_and_how_many_more(self):
        tids = [self.desk.new_task(f"Failed {i}", lane="a") for i in range(8)]
        for t in tids:
            self.desk.update(t, state="failed", error=f"error: {t}")
        self.hansa("close", tids[-1])
        said = self.hansa("status")
        for t in tids[2:7]:
            self.assertIn(f"{t} a: error: {t}", said)
        for t in (*tids[:2], tids[-1]):
            self.assertNotIn(f"error: {t}", said)
        self.assertIn("2 more failed", said)
        st = json.loads(self.hansa("status", "--json"))
        self.assertEqual(([m["id"] for m in st["failed"]], st["failed_count"]), (tids[2:7], 7))
        for t in tids[:2]:
            self.hansa("close", t)
        said = self.hansa("status")
        self.assertIn(tids[2], said)
        self.assertNotIn("more failed", said)
        self.assertEqual(json.loads(self.hansa("status", "--json"))["failed_count"], 5)

    def test_waiting_task_status_agrees_with_dispatch(self):
        from hansa import run
        cases = (
            ("ready", "ready", None),
            ("missing_lane", "lanes", "missing_lane"),
            ("after_lane", "lanes", "after_lane"),
            ("merge_lane", "lanes", "merge_lane"),
            ("verify_lane", "lanes", "verify_lane"),
            ("providers", "lanes", "providers"),
            ("start", "lanes", "start"),
            ("sandbox", "lanes", "sandbox"),
            ("busy", "lanes", "busy"),
            ("slot", "slot", None),
            ("paused", "paused", None),
            ("start+busy", "lanes", "start"),
            ("recovered_start+busy", "lanes", "start"),
            ("sandbox+start", "lanes", "start"),
            ("busy+providers", "lanes", "busy"),
        )
        refuse = self.tmp / "refuse-waiting-sandbox"
        self.refusing_srt(f"os.path.exists({str(refuse)!r}) and settings['filesystem']['denyRead']")

        def reap_workers(dispatcher):
            for proc in dispatcher.procs.values():
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    raise

        for case, code, lane_code in cases:
            with self.subTest(case=case), contextlib.ExitStack() as cleanup:
                conditions = set(case.split("+"))
                folder = self.tmp / case.replace("+", "-")
                repo = folder / "repo"
                shutil.copytree(self.repo, repo)
                desk = init_desk(folder / "desk", str(repo), "a")
                settings = desk.settings()
                lane = "a"
                if conditions & {"merge_lane", "verify_lane", "slot"}:
                    settings["lanes"]["b"] = dict(settings["lanes"]["a"])
                if case == "merge_lane":
                    settings["lanes"]["b"]["merge_lane"] = True
                    lane = "b"
                if case == "verify_lane":
                    settings["lanes"]["b"]["verify_for"] = ["a"]
                    lane = "b"
                if "busy" in conditions:
                    settings["concurrency"] = 2  # the busy lane leaves a concurrency slot free
                if "providers" in conditions:
                    settings["providers"]["backup"] = dict(settings["providers"]["claude"])
                    settings["lanes"][lane]["providers"] = ["claude", "backup"]
                self.assertEqual(desk.save_settings(settings), [])

                if case == "after_lane":
                    first = desk.new_task("Prerequisite", lane=lane)
                    desk.update(first, state="merged")
                    tid = desk.new_task("Queued", lane=lane, after=[first])
                    settings["lanes"][lane]["base"] = "other"
                    self.assertEqual(desk.save_settings(settings), [])
                elif case in ("merge_lane", "verify_lane"):
                    # Queueing and settings saves reject new work on these lane roles. Exercise a stale record.
                    tid = desk.new_task("Queued")
                    desk.update(tid, lane=lane)
                else:
                    tid = desk.new_task("Queued", lane=lane)
                if case == "missing_lane":
                    del settings["lanes"][lane]
                    self.assertEqual(desk.save_settings(settings), [])

                dispatcher = Dispatcher(desk)
                cleanup.callback(run.remove_sandbox_tmp, desk, tid, take_pictures=False)
                cleanup.callback(reap_workers, dispatcher)
                if "sandbox" in conditions:
                    refuse.touch()
                    cleanup.callback(refuse.unlink)
                    dispatcher.tick()  # fail a real sandbox try through the stand-in srt
                    self.assertIn("work", run.sandbox_held(desk)[lane])
                if "start" in conditions:
                    moved = repo.rename(repo.with_name("repo-moved"))
                    cleanup.callback(moved.rename, repo)
                if conditions & {"start", "recovered_start"}:
                    # For recovered_start, the saved hold remains and the repository is already back.
                    run.start_hold(desk, tid, lane, run.LaneCannotStart(f"its repository folder {repo} is gone", "repo"))
                if "providers" in conditions:
                    for provider in settings["lanes"][lane]["providers"]:
                        desk.set_provider_state(provider, cool_until=now() + 600, reason="taking a rest")
                if "busy" in conditions or case == "slot":
                    other = desk.new_task("Occupying a lane", lane="a" if "busy" in conditions else "b")
                    desk.update(other, state="running", started=now())
                    cleanup.enter_context(unittest.mock.patch.object(run, "alive", return_value=True))
                if case == "paused":
                    desk.pause("Paused for this test")

                [waiting] = views.status(desk)["queued"]
                self.assertEqual(waiting["id"], tid)
                shown = views.show_text(desk, tid)
                holds = run.sandbox_held(desk)
                with unittest.mock.patch.object(dispatcher, "sandbox_waits", wraps=dispatcher.sandbox_waits) as sandbox, \
                        unittest.mock.patch.object(dispatcher, "start_waits", wraps=dispatcher.start_waits) as start:
                    dispatcher.tick()

                said = waiting["waiting_code"]
                should_start = said == "ready"
                self.assertEqual((desk.meta(tid)["state"], tid in dispatcher.procs),
                                 ("running" if should_start else "queued", should_start), waiting)
                self.assertIn(said, run.WAITING_CODES)
                self.assertEqual(said, code)
                reasons = waiting["waiting_values"].get("reasons", [])
                self.assertEqual([reason["code"] for reason in reasons], [lane_code] if lane_code else [])
                if lane_code:
                    self.assertIn(lane_code, run.WAITING_LANE_CODES)
                if lane_code == "providers":
                    self.assertIn("rest", run.WAITING_PROVIDER_CODES)
                    self.assertEqual([(p["values"]["provider"], p["code"]) for p in reasons[0]["values"]["providers"]],
                                     [("claude", "rest"), ("backup", "rest")])
                self.assertIn(f"waits: {waiting['waiting']}", shown.splitlines())
                if case in ("start+busy", "recovered_start+busy", "sandbox+start"):
                    self.assertEqual(run.sandbox_held(desk), holds)
                    start.assert_not_called()
                if case == "sandbox+start":
                    sandbox.assert_called_once_with(lane, settings)

    def test_waiting_setup_progress_in_status_show_and_wait(self):
        tid = self.desk.new_task("Install first", lane="a")
        self.desk.change(tid, lambda m: {"state": "running", "phase": "working", "provider": "claude",
                                       "setup_ran": True, "started": time.time() - 120})
        raw = self.desk.state_dir / "runs" / tid
        raw.mkdir(parents=True)
        for text in (self.hansa("status"), self.hansa("show", tid),
                     views.progress_text(self.desk, self.desk.meta(tid))):
            self.assertIn("the lane's setup is running (2 min)", text)
            self.assertNotIn("no reply from the model yet", text)
            self.assertNotIn("a worker is on it", text)
        (raw / "setup.log.done").touch()
        self.assertEqual(views.progress_text(self.desk, self.desk.meta(tid)), "no reply from the model yet")
        for text in (self.hansa("status"), self.hansa("show", tid)):
            self.assertNotIn("setup is running", text)
            self.assertIn("no reply from the model yet", text)
        self.assertIn("a worker is on it", self.hansa("show", tid))
        self.desk.change(tid, lambda m: {"phase": "checking"})
        self.assertEqual(views.progress_text(self.desk, self.desk.meta(tid)), "checking now")

    def test_waiting_setup_reports_real_setup_until_done(self):
        gate = self.tmp / "setup-release"
        ready = self.tmp / "setup-ready"
        command = f"touch {shlex.quote(str(ready))}; while ! test -f {shlex.quote(str(gate))}; do sleep 0.1; done"
        self.hansa("lane", "set", "a", "setup", command)
        tid = self.desk.new_task("Add hello.txt", lane="a")
        d = Dispatcher(self.desk)
        try:
            d.tick()
            self.soon(ready.exists)
            for text in (self.hansa("status"), self.hansa("show", tid)):
                self.assertIn("the lane's setup is running", text)
                self.assertNotIn("no reply from the model yet", text)
        finally:
            gate.touch()
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertNotIn("setup is running", self.hansa("show", tid))

    def test_waiting_wait_notices_a_new_dispatch_hold(self):
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        tid = self.desk.new_task("Queued")
        # time.sleep is the process's own: a thread another test left running sleeps through it too, so only this
        # thread's sleeps are the wait's looks.
        real, here, looks = time.sleep, threading.current_thread(), []

        def sleep(seconds):
            if threading.current_thread() is not here:
                return real(seconds)
            looks.append(seconds)
            self.desk.pause("maintenance")
        with unittest.mock.patch.object(cli.time, "sleep", side_effect=sleep):
            out = self.hansa("wait", tid)
        self.assertEqual(len(looks), 1, looks)
        self.assertIn("dispatch is paused", out)

    def test_waiting_add_names_dispatch_holds(self):
        for case in ("paused", "disk", "memory", "down"):
            with self.subTest(case=case):
                self.desk = init_desk(self.tmp / ("add-" + case), str(self.repo), "a")
                self.free, self.memory_available = 500 * 10 ** 9, 8 * 10 ** 9
                reason = self.waiting_hold(case)
                held = cli.hold_server_lock(self.desk) if case != "down" else None
                try:
                    self.round_at(0)
                    with unittest.mock.patch.object(notify, "hears_of", return_value=True):
                        out = self.hansa("add", "A task")
                finally:
                    if held:
                        held.close()
                self.assertIn("t0001 queued", out)
                self.assertIn(reason, out)
                if case == "down":
                    self.assertNotIn("tells this session", out)
                    self.assertIn("next: hansa", out)
                    self.assertIn(" up", out)
                else:
                    self.assertIn("tells this session", out)

    def test_waiting_wait_without_ids_active_work_finishes_under_dispatch_holds(self):
        self.wait_for_active_work_under_hold(explicit=False)

    def test_waiting_startup_notice_gathered_with_a_task_counts_only_the_task(self):
        self.coordinator_desk("startup-with-task", no_session_min=1, window_min=1, review_min=0)
        self.agents_say({"4242": "waiting"})
        with unittest.mock.patch.object(notify, "post") as post:
            _, _, carried = self.follow_on_a_clock(5, restart_at=4, at={
                0.1: lambda: self.coordinator_task_ended("Task with startup")})
        self.assertEqual(post.call_count, 1)
        self.assertIn("not running", post.call_args.args[1])
        self.assertIn("Task with startup", post.call_args.args[1])
        [text] = self.coordinator_alerts()
        self.assertIn("1 thing(s)", text)
        self.assertIn("oldest: t0001 done: Task with startup", text)
        self.assertEqual(carried["watch"]["count"], 1)
        self.assertEqual(len(carried["turns"]["unhandled"]), 1)

    def test_waiting_reason_names_the_missing_piece(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": ""}
        s["lanes"]["a"]["providers"] = ["mimo"]
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Anything")
        Dispatcher(self.desk).tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        why = waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set())
        self.assertIn("mimo: no endpoint address", why)

    def test_waiting_reason_says_a_stuck_server_is_busy_or_stuck(self):
        from hansa import run
        tid = self.desk.new_task("Anything")
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        for quiet, said in ((0, "starts when `hansa serve` next looks (within seconds)"),
                            (run.ROUND_QUIET + 5, "starts when `hansa serve` next looks (within seconds)"),
                            (run.STUCK_AFTER + 60, "but `hansa serve` is busy or stuck: no round finished for 6 minutes")):
            self.round_at(quiet)
            why = waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set())
            self.assertIn(said, why)
            self.assertEqual("within seconds" in why, quiet < run.STUCK_AFTER, why)
        self.assertIn("busy or stuck", why)
        held.close()
        why = waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set())
        self.assertIn("but `hansa serve` is not running", why)

    def test_status_says_which_build_runs(self):
        st = views.status(self.desk)
        self.assertTrue(st["build"])
        self.assertIn(st["build"], views.status_text(st))

    def test_status_names_the_same_build_as_version_even_as_the_desks_account(self):
        import hansa
        first = views.status_text(views.status(self.desk)).splitlines()[0]
        self.assertIn(f" · hansa {hansa.build()} · ", first)  # as hansa --version says it
        with unittest.mock.patch.object(account, "runuser_bin", lambda: "/usr/sbin/runuser"):
            env, calls = account._as("someone", ["status"], self.desk.root)[1], []
        self.assertEqual(env["HANSA_BUILD"], hansa.build())  # root's hansa hands its answer to the account's
        self.addCleanup(hansa.build.cache_clear)

        def refused(argv, **kw):  # git refuses a checkout the account does not own
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 128, "", "fatal: detected dubious ownership")
        with unittest.mock.patch.object(hansa.subprocess, "run", refused), \
                unittest.mock.patch.object(hansa.Path, "read_text", side_effect=OSError):
            for handed, said in (("", hansa.__version__), (f"{hansa.__version__} abc1234", f"{hansa.__version__} abc1234"),
                                 ("9.9.9 abc1234", hansa.__version__)):  # another version's answer is not taken
                hansa.build.cache_clear()
                with unittest.mock.patch.object(hansa, "_handed", handed):
                    self.assertEqual(hansa.build(), said)
        self.assertIn(f"safe.directory={Path(hansa.__file__).resolve().parent.parent}", calls[0])

    def test_version_and_status_say_when_the_running_code_was_installed(self):
        import hansa
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["--version"])
        self.assertEqual(out.getvalue().strip(), f"hansa {hansa.build()}, {hansa.installed_text()}")
        self.assertRegex(hansa.installed_text(), r"^installed \d{4}-\d\d-\d\d \d\d:\d\d$")
        first = views.status_text(views.status(self.desk)).splitlines()[0]
        self.assertIn(f" · hansa {hansa.build()} · {hansa.installed_text()} · now ", first)

    def test_status_says_when_hansa_serve_runs_older_code_than_is_installed(self):
        import hansa
        import hansa.run as run
        self.assertEqual(run.serve_code(self.desk), "")  # no server: nothing to restart
        self.serving()
        pid = run.server_holder(self.desk)[0]
        rec = self.desk.state_dir / "serve-code"
        write_json(rec, {"pid": pid, "build": hansa.build(), "installed": hansa.installed()})
        self.assertEqual(run.serve_code(self.desk), "")  # the code it runs is the code installed
        self.assertEqual(views.status(self.desk)["serve_code"], "")
        old = hansa.installed() - 3600
        write_json(rec, {"pid": pid, "build": "0.5.0a1 0ld0000", "installed": old})
        said = run.serve_code(self.desk)
        self.assertEqual(said, f"hansa serve runs 0.5.0a1 0ld0000 ({hansa.installed_text(old)}), but {hansa.build()} "
                               f"was {hansa.installed_text()}: restart it")
        self.assertEqual(views.status_text(views.status(self.desk)).splitlines()[1], said)
        write_json(rec, {"pid": pid, "build": hansa.build(), "installed": old})  # the same commit, put in place again
        self.assertIn("restart it", run.serve_code(self.desk))
        write_json(rec, {"pid": pid + 1, "build": hansa.build(), "installed": hansa.installed()})  # another server's
        lock = self.desk.state_dir / "serve.lock"  # one that recorded nothing: by when it started
        os.utime(lock, (old, old))
        self.assertEqual(run.serve_code(self.desk), f"hansa serve started "
                         f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(old))}, before {hansa.build()} was "
                         f"{hansa.installed_text()}: restart it")
        os.utime(lock, None)  # started after the code was installed
        self.assertEqual(run.serve_code(self.desk), "")

    def test_hansa_serve_records_the_code_it_runs(self):
        import hansa
        import hansa.run as run
        run.record_serve_code(self.desk)
        path = self.desk.state_dir / "serve-code"
        base = {"pid": os.getpid(), "build": hansa.build(), "installed": hansa.installed()}
        self.assertEqual(json.loads(path.read_text()), base)
        run.record_serve_code(self.desk, page_bound=True)
        self.assertEqual(json.loads((self.desk.state_dir / "serve-code").read_text()),
                         {**base, "page_prefix_version": 1})

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_under_the_memory_floor_nothing_starts_and_running_work_goes_on(self):
        from hansa import alert
        self.memory_reading()
        s = self.desk.settings()
        s["lanes"]["b"] = json.loads(json.dumps(s["lanes"]["a"]))
        s["lanes"]["a"]["check"] = "test -f README.md"
        s["concurrency"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": "cat > /dev/null"}))["ok"])
        d = Dispatcher(self.desk)
        running = self.desk.new_task("Add hello.txt", lane="a")
        d.tick()
        self.assertEqual(self.desk.meta(running)["state"], "running")
        self.memory_available = 10 ** 9
        waiting = self.desk.new_task("Add more.txt", lane="b")
        d.tick()
        self.assertEqual(self.desk.meta(waiting)["state"], "queued")
        [low] = self.events("memory_low")
        self.assertEqual(low["floor"], 2)
        said = self.hansa("status")
        self.assertIn("memory: 1.0 GB available · floor 2 GB (hansa memory-floor)", said)
        self.assertIn("MEMORY LOW: 1.0 GB available (floor 2 GB)", said)
        self.assertIn("until 3.0 GB is available; what runs goes on", said)
        self.assertIn("waiting: hansa serve starts nothing new while available memory is under its floor", said)
        self.assertIn("now: MEMORY LOW", self.hansa("explain", "server"))
        self.assertEqual(self.settle(d, running)["state"], "done")
        self.assertEqual(self.desk.meta(running)["check"]["ok"], True)
        item = notify._item(self.desk, low)
        self.assertEqual(item[0], ("memory",))
        self.assertTrue(item[3])
        self.assertIn("available memory is under", item[1])
        alert.from_event(self.desk, "memory_low", low)
        self.assertEqual(alert.queued(self.desk), [])

    def test_memory_stays_low_without_repeating_the_notice(self):
        self.memory_reading(1)
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        for _ in range(6):
            d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertEqual(len(self.events("memory_low")), 1)
        self.assertEqual(self.events("memory_ok"), [])

    def test_memory_over_floor_but_below_margin_still_waits(self):
        self.memory_reading(1)
        d = Dispatcher(self.desk)
        d.tick()
        tid = self.desk.new_task("Add hello.txt")
        self.memory_available = int(2.5 * 10 ** 9)
        d = Dispatcher(self.desk)  # hysteresis survives a serve restart through memory.json
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertIn("MEMORY LOW:", self.hansa("status"))
        self.assertIn("until 3.0 GB is available", self.hansa("status"))
        self.assertEqual(self.events("memory_ok"), [])

    def test_six_gb_machine_uses_one_and_a_half_gb_memory_floor(self):
        self.memory_reading(1.5, 6)
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(self.events("memory_low"), [])
        self.assertIn("floor 1.5 GB for this 6.0 GB machine", self.hansa("status"))
        self.memory_available = 10 ** 9
        tid = self.desk.new_task("Add hello.txt")
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertIn("MEMORY LOW: 1.0 GB available (floor 1.5 GB)", self.hansa("status"))
        self.memory_available = int(2.4 * 10 ** 9)
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.memory_available = int(2.5 * 10 ** 9)
        self.assertEqual(self.settle(d, tid)["state"], "done")

    def test_memory_over_floor_does_not_override_low_disk(self):
        # This case also passes before memory support: disk remains an independent hold.
        d = Dispatcher(self.desk)
        self.free = 2 * 10 ** 9
        tid = self.desk.new_task("Add hello.txt")
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertEqual(len(self.events("disk_low")), 1)

    def test_memory_floor_command_shows_default_and_sets_gb(self):
        self.assertIn("memory floor: 2 GB; 8.0 GB available", self.hansa("memory-floor"))
        self.assertIn("memory floor: 2 GB -> 3 GB", self.hansa("memory-floor", "3"))
        self.assertEqual(self.desk.settings()["memory_floor"], 3)
        self.assertIn("memory-floor", self.hansa("help"))
        self.assertIn("four times the floor", " ".join(self.hansa("help", "memory-floor").split()))

    def test_under_the_disk_floor_serve_starts_nothing_new_and_what_runs_goes_on(self):
        from hansa import alert, disk
        GB = 10 ** 9
        s = self.desk.settings()
        s["lanes"]["b"] = json.loads(json.dumps(s["lanes"]["a"]))
        s["lanes"]["a"]["check"] = "sleep 1; test -f README.md"  # a check that still runs when the space runs low
        s["concurrency"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": "cat > /dev/null"}))["ok"], True)
        self.assertIn("disk floor: 10 GB; 500.0 GB free on the desk's volume", self.hansa("disk-floor"))
        d = Dispatcher(self.desk)
        t1 = self.desk.new_task("Add hello.txt", lane="a")
        d.tick()
        self.assertEqual(self.desk.meta(t1)["state"], "running")
        self.free_at = {self.repo: 5 * GB}  # lane a's repository's volume (the desk's too, here) has 5 GB free
        t2 = self.desk.new_task("Add more.txt", lane="b")
        for _ in range(3):
            d.tick()
        self.assertEqual(self.desk.meta(t2)["state"], "queued")
        [low] = self.events("disk_low")
        self.assertEqual(low["floor"], 10)
        self.assertIn("lane a's repository", low["volumes"][0])
        self.assertIn("has 5.0 GB free", low["volumes"][0])
        said = self.hansa("status")
        self.assertIn("DISK LOW: ", said)
        self.assertIn("(floor 10 GB): hansa serve starts no new task, verification, try, merge or merge check or "
                      "release until every volume has 11.0 GB free; what runs goes on", said)
        self.assertIn("disk: 500.0 GB free on the desk's volume · floor 10 GB (hansa disk-floor)", said)
        self.assertIn("waiting: hansa serve starts nothing new while free space is under the floor (10 GB)", said)
        self.assertIn("now: DISK LOW", self.hansa("explain", "server"))
        self.assertTrue(views.status(self.desk)["disk"]["low_text"].startswith("DISK LOW"))  # what the page shows
        m = self.settle(d, t1)  # what ran goes on, its check too
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True), m)
        for _ in range(3):
            d.tick()
        self.assertEqual(self.desk.meta(t2)["state"], "queued")
        # back over the floor, but not by the margin: still nothing new
        self.free_at = {self.repo: int(10.5 * GB)}
        d.tick()
        self.assertEqual(self.desk.meta(t2)["state"], "queued")
        self.assertIn("not yet 11.0 GB", self.hansa("status"))
        self.assertEqual(self.events("disk_ok"), [])
        self.free_at = {self.repo: int(11.2 * GB)}
        d.tick()
        self.assertEqual(self.desk.meta(t2)["state"], "running")
        self.assertEqual(self.settle(d, t2)["state"], "done")
        # one notice and alert each way
        self.assertEqual((len(self.events("disk_low")), len(self.events("disk_ok"))), (1, 1))
        self.assertNotIn("DISK LOW", self.hansa("status"))
        lines = [notify._item(self.desk, e) for e in (*self.events("disk_low"), *self.events("disk_ok"))]
        self.assertEqual([x[0] for x in lines], [("disk",), ("disk",)])
        self.assertTrue(all(x[3] for x in lines))  # desk-wide: the coordinator's session hears it
        self.assertIn("free space is under the floor (10 GB)", lines[0][1])
        self.assertIn("free space is back over the floor (10 GB): hansa serve starts things again", lines[1][1])
        [sent, recovered] = [x for x in alert.queued(self.desk) if x["kind"] == "disk"]
        self.assertIn("free space is under the floor (10 GB)", sent["text"])
        self.assertEqual(recovered["level"], "passive")
        self.assertIn("back over the floor", recovered["text"])
        self.assertIn("disk", alert.KINDS)

    def test_a_small_volume_has_a_quarter_of_its_size_as_its_floor_and_a_margin_scaled_with_it(self):
        from hansa import disk
        GB = 10 ** 9
        self.total = int(3.9 * GB)  # a tmpfs /tmp on a machine with 8 GB of memory
        self.free = int(3.8 * GB)  # nearly empty: not low under the default floor of 10 GB
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(disk.held(self.desk), [])
        self.assertEqual(self.events("disk_low"), [])
        said = self.hansa("status")
        self.assertNotIn("DISK LOW", said)
        self.assertIn("· floor 10 GB (floor 1.0 GB for the desk's 3.9 GB volume) (hansa disk-floor)", said)
        self.assertIn("has 3.8 GB free (floor 1.0 GB for this 3.9 GB volume)", self.hansa("explain", "server"))
        # nearly full: low, and what says so gives the floor that applies to it
        self.free = int(0.5 * GB)
        tid = self.desk.new_task("Add hello.txt")
        for _ in range(2):
            d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        [low] = self.events("disk_low")
        self.assertIn("has 0.5 GB free (floor 1.0 GB for this 3.9 GB volume)", low["volumes"][0])
        said = self.hansa("status")
        self.assertIn("has 0.5 GB free (floor 1.0 GB for this 3.9 GB volume): hansa serve starts no new task", said)
        self.assertNotIn("(floor 10 GB): hansa serve starts", said)
        self.assertRegex(said, r"until every volume has its own floor and margin free \(\S+ 1\.1 GB(; \S+ 1\.1 GB)*\); "
                               r"what runs goes on")
        self.assertIn("waiting: hansa serve starts nothing new while free space is under its floor: ", said)
        self.assertIn("(floor 1.0 GB for this 3.9 GB volume)", views.status(self.desk)["disk"]["low_text"])
        self.assertIn("now: DISK LOW", self.hansa("explain", "server"))
        self.assertIn("1.1 GB", notify._item(self.desk, low)[1])
        # once low, it starts again only past its own scaled margin (a tenth of a GB here, not 1 GB)
        self.free = int(1.0 * GB)  # over its floor, not by the margin
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertIn("not yet 1.1 GB", self.hansa("status"))
        self.free = int(1.08 * GB)
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "running")
        self.assertEqual(len(self.events("disk_ok")), 1)
        self.assertEqual(self.settle(d, tid)["state"], "done")

    def test_the_floor_of_a_volume_by_its_size(self):
        from hansa import disk
        GB = 10 ** 9
        small, large, unknown = {"total": int(3.9 * GB)}, {"total": 40 * GB}, {"total": None}
        self.assertAlmostEqual(disk.vol_floor(10, small), 0.975)
        self.assertAlmostEqual(disk.vol_margin(10, small), 0.0975)
        self.assertLessEqual(disk.vol_margin(2, {"total": 4 * GB}), disk.vol_floor(2, {"total": 4 * GB}) / 4)
        self.assertEqual((disk.vol_floor(10, large), disk.vol_margin(10, large)), (10, disk.MARGIN))  # as before
        self.assertEqual((disk.vol_floor(10, unknown), disk.vol_margin(10, unknown)), (10, disk.MARGIN))
        self.assertEqual(disk.vol_floor(10, {}), 10)  # a record from before the size was kept
        self.assertEqual((disk.vol_floor(0, small), disk.vol_floor(0, large)), (0, 0))
        self.assertEqual(disk.own_floor(10, large), "")
        # a large volume behaves as before: 9 GB free of 40 is low under 10, with the floor as set
        self.total, self.free = 40 * GB, 9 * GB
        rec = disk.look(self.desk, self.desk.settings())
        self.assertTrue(rec["low"])
        said = self.hansa("status")
        self.assertIn("has 9.0 GB free (floor 10 GB): hansa serve starts", said)
        self.assertIn("until every volume has 11.0 GB free;", said)
        self.free = int(10.5 * GB)
        self.assertTrue(disk.look(self.desk, self.desk.settings())["low"])  # not past the margin of 1 GB
        self.free = int(11.2 * GB)
        self.assertFalse(disk.look(self.desk, self.desk.settings())["low"])
        # a volume whose total is not known keeps the floor as set
        self.total, self.free = None, 5 * GB
        rec = disk.look(self.desk, self.desk.settings())
        self.assertTrue(rec["low"])
        self.assertIn("has 5.0 GB free (floor 10 GB): hansa serve starts", self.hansa("status"))
        # floor 0 is off for both
        self.hansa("disk-floor", "0")
        for total, free in ((int(3.9 * GB), 1), (40 * GB, 1)):
            self.total, self.free = total, free
            self.assertEqual(disk.look(self.desk, self.desk.settings())["low"], [])
        # the setting stays one number, and says the rule
        out = self.hansa("disk-floor", "10")
        self.assertIn("disk floor: off -> 10 GB", out)
        self.assertIn("a volume smaller than 40 GB has a quarter of its size as its floor", out)
        self.assertIn("smaller than four times the floor", self.hansa("help", "disk-floor").replace("\n", " "))
        self.assertIn("smaller than 4 times the floor", self.hansa("explain", "server"))

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_settings_dispatch_actions_preserve_unsaved_settings_and_failed_state(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                page = self.relocated_panels_page("settings-dispatch-actions", language)
                self.assertTrue(page["draft"])
                self.assertEqual(page["failed"], ["pause:transport", "pause:refused", "resume:transport", "resume:refused"])
                self.assertEqual(page["posts"], [{"path": path, "body": body} for path, body in
                    [("/api/pause", {"reason": "Review queue <&>"})] * 3 + [("/api/resume", {})] * 3])
                self.assertIn("Paused elsewhere", page["reopened"]["text"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_status_recent_events_sentences_and_fallback(self):
        st = self.picture_status()
        samples = [
            ("task_started", {"lane": "a", "provider": "claude"}, "started", "开始"),
            ("task_finished", {"state": "done"}, "finished", "结束"),
            ("check_started", {}, "Check started", "检查开始"),
            ("task_checked", {"ok": False}, "failed", "未通过"),
            ("verification_closed", {}, "Verification closed", "核验已关闭"),
            ("merge_check_queued", {}, "Merge check queued", "合并检查排队"),
            ("merge_check_started", {"lane": "a"}, "Merge check started", "合并检查开始"),
            ("merge_checked", {"ok": True}, "passed", "通过"),
            ("merge_check_ended", {"ok": False}, "failed", "未通过"),
            ("task_merged", {"into": "main"}, "merged", "已合并"),
            ("release_asked", {"id": 7, "lane": "a", "target": "web", "state": "waiting"}, "Release #7", "发布 #7"),
            ("release_started", {"id": 7, "lane": "a"}, "started", "开始"),
            ("release_ended", {"id": 7, "ok": False}, "failed", "未通过"),
            ("lane_try_started", {"lane": "a"}, "try started", "试跑开始"),
            ("lane_tried", {"lane": "a", "ok": True}, "passed", "通过"),
            ("sandbox_held", {"lane": "a", "why": "probe <&>"}, "Sandbox held", "沙箱暂缓"),
            ("provider_credit", {"provider": "claude"}, "topped up", "充值"),
            ("server_stopped", {}, "Server stopped", "后台已停止"),
            ("unknown_future", {"nested": {"x": 1}, "note": "raw <&>"}, "note=raw <&>", "note=raw <&>"),
        ]
        events = [{"ts": 1700000000 + i, "event": kind, **fields,
                   **({"task": "t0042"} if i < 10 or kind == "sandbox_held" else {})}
                  for i, (kind, fields, _, _) in enumerate(samples)]
        # Older entries still stop at 20; unknown events retain their raw fields.
        events += [{"ts": 1, "event": "extra", "note": "twentieth"}, {"ts": 1, "event": "extra", "note": "too old"}]
        for language in ("en", "zh"):
            [page] = self.page_header("status-picture", st, language, events=events)
            with self.subTest(language=language):
                self.assertEqual(len(page["events"]), 20)
                for event, (_, _, en, zh), rendered in zip(events, samples, page["events"]):
                    self.assertIn(en if language == "en" else zh, rendered["text"])
                    self.assertTrue(rendered["time"])
                    self.assertEqual(rendered["links"], [event["task"]] if event.get("task") and event["event"] != "unknown_future" else [])
                    if event["event"] != "unknown_future":
                        self.assertNotIn(event["event"], rendered["text"])
                self.assertIn('nested={"x":1}', page["events"][18]["text"])
                self.assertNotIn("too old", page["text"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_status_recent_events_results_and_other_sentences(self):
        st = self.picture_status()
        samples = [
            ("check_killed", {}, "Check killed", "检查被终止"),
            ("check_rerun_queued", {}, "Check rerun queued", "检查重跑已排队"),
            ("merge_queued", {}, "Merge queued", "合并已排队"),
            ("merge_check_killed", {}, "Merge check killed", "合并检查被终止"),
            ("merge_check_cancel", {}, "Merge check cancelled", "合并检查已取消"),
            ("merge_check_base_moved", {}, "Base moved", "基础分支已移动"),
            ("merge_batch_split", {}, "batch split", "批次已拆分"),
            ("release_answered", {"id": 8, "yes": True}, "approved", "已批准"),
            ("release_answered", {"id": 8, "yes": False}, "refused", "已拒绝"),
            ("release_void", {"id": 8}, "voided", "已作废"),
            ("release_forbidden", {"id": 8}, "forbidden words", "禁词"),
            ("release_waits", {"id": 8, "lane": "a", "target": "web"}, "waits for the principal's answer again", "再次等待负责人答复"),
            ("release_stopping", {"id": 8}, "stopping", "正在停止"),
            ("release_stopped", {"id": 8}, "stopped", "已停止"),
            ("lane_try_queued", {"lane": "a"}, "try queued", "试跑已排队"),
            ("lane_try_withdrawn", {"lane": "a"}, "try withdrawn", "试跑已撤回"),
            ("sandbox_ready", {"lane": "a"}, "Sandbox ready", "沙箱已恢复"),
            ("task_checked", {"ok": None}, "result unknown", "结果未知"),
            ("task_checked", {"ok": None, "could_not_run": True}, "could not run", "无法运行"),
        ]
        for language in ("en", "zh"):
            events = [{"event": kind, "ts": 1700000000, "task": "t0042", **fields}
                      for kind, fields, _, _ in samples]
            [page] = self.page_header("status-picture", st, language, events=events)
            for (kind, _, en, zh), rendered in zip(samples, page["events"]):
                with self.subTest(language=language, event=kind, expected=en):
                    self.assertIn(en if language == "en" else zh, rendered["text"])
                    self.assertEqual(rendered["links"], ["t0042"])
                    self.assertNotIn(kind, rendered["text"])

    def test_status_refresh_preserves_focused_controls_and_task_details(self):
        self.status_refresh_page("status-focus")

    def test_status_stop_refreshes_immediately_then_keeps_background_updates(self):
        self.status_refresh_page("status-action-stop")

    def test_status_refresh_discards_only_obsolete_drafts(self):
        self.status_refresh_page("status-draft-cleanup")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_status_and_settings_tabs_show_no_null_for_sections_a_desk_has_not(self):
        # a desk with nothing running, queued or waiting: the sections it has not are left out, not shown as "null"
        status = views.status(self.desk)
        self.assertEqual((status["running"], status["queued"], status["review"]), ([], [], []))
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        given = {"/api/settings": public_settings(self.desk), "/api/status": status, "/api/events": []}
        r = subprocess.run(["node", str(harness), str(page), "nulls"], input=json.dumps(given),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [])

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------

    def test_a_failed_request_of_the_principals_says_what_to_fix_first_and_what_waits_meanwhile(self):
        from hansa import alert
        t, who = time.time(), "pid 4242 (desk-4242)"
        for error in (*notify.TURN_PRINCIPAL, notify.TURN_LOGIN):
            with self.subTest(error=error):
                en, zh = alert.turn_text({"error": error, "principal": True, "at": t, "since": t, "count": 2}, who, who,
                                         t + 60)
                advice, advice_zh = alert.TURN_ADVICE[error]
                self.assertIn(f"{advice}, then type it again in that session", en)
                self.assertIn("2 thing(s) hansa posted meanwhile wait unhandled", en)
                self.assertIn(f"{advice_zh}，然后在那个会话里再输入一次", zh)
                self.assertIn("Hansa 期间发去的 2 件事尚未处理", zh)
        for error in (*notify.TURN_WAIT, notify.TURN_LONG):
            with self.subTest(error=error):
                en, zh = alert.turn_text({"error": error, "principal": True, "at": t, "since": t, "count": 0}, who, who,
                                         t + 60)
                self.assertTrue(en.endswith(" · type it again in that session"), en)
                self.assertNotIn("tries again", en)
                self.assertNotIn("unhandled", en)
                self.assertTrue(zh.endswith(" · 请在那个会话里再输入一次"), zh)

    def test_hansa_serve_writes_the_code_it_runs_before_the_page_binds(self):
        import hansa
        from hansa import web
        path = self.desk.state_dir / "serve-code"
        base = {"pid": os.getpid(), "build": hansa.build(), "installed": hansa.installed()}
        write_json(path, {**base, "page_prefix_version": 1})  # stale record, even if the pid is reused

        def taken(*args):
            self.assertEqual(json.loads(path.read_text()), base)
            raise OSError(errno.EADDRINUSE, "in use")

        held, real = [], cli.hold_server_lock

        def hold(desk):
            held.append(real(desk))
            return held[-1]
        with unittest.mock.patch.object(web, "start_web", taken), unittest.mock.patch.object(
                cli, "hold_server_lock", hold), self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "serve", "--port", "8765"])
        held[0].close()
        self.assertEqual(json.loads(path.read_text()), base)

    def test_on_linux_what_a_check_leaves_is_swept_by_its_marker_or_its_folder_on_disk(self):
        from hansa import run
        from hansa.run import alive
        out = self.tmp / "left.txt"
        leave = ('import os, subprocess as s, sys; e = dict(os.environ); e.pop("HANSA_RUN", None); '
                 'o = dict(start_new_session=True, stdin=s.DEVNULL, stdout=s.DEVNULL, stderr=s.DEVNULL); '
                 'w = [sys.executable, "-c", "import time; time.sleep(300)"]; '  # macOS hides /bin/sleep's environment
                 'a = s.Popen(w, **o); b = s.Popen(w, env=e, **o); '
                 'open(sys.argv[1], "w").write(" ".join([str(a.pid), str(b.pid), os.environ["TMPDIR"]]))')
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = f"test -f hello.txt && python3 -c {shlex.quote(leave)} {shlex.quote(str(out))}"
        self.assertEqual(self.desk.save_settings(s), [])
        with unittest.mock.patch.object(account, "LINUX", True), \
                unittest.mock.patch("hansa.run_processes.run_recorded", lambda m: {}):  # found by neither serve's record nor its group
            tid = self.desk.new_task("Add hello.txt")
            m = self.settle(Dispatcher(self.desk), tid)
        marked, bare, tmpdir = out.read_text().split()
        self.addCleanup(lambda: [alive(int(p)) and os.kill(int(p), 9) for p in (marked, bare)])
        self.assertEqual(Path(tmpdir).parent, self.desk.state_dir / run.RUN_TMP_DIR)  # its own folder, on disk
        self.assertIn(tmpdir, m["run_folders"])
        end = time.time() + 15  # the check's sweep comes after the task is recorded as done
        while "left_running" not in m and time.time() < end:
            time.sleep(0.1)
            m = self.desk.meta(tid)
        self.assertEqual(sorted(x["pid"] for x in m.get("left_running", [])), sorted([int(marked), int(bare)]))
        self.assertFalse(alive(int(marked)) or alive(int(bare)))


class BrokenTaskRecordTest(DeskCase):
    """A task's meta.json that is there but is no JSON object: nothing may start over a run that may still go on."""
    BROKEN = (b"{", b"", b"[]", b"null", b"\0" * 64)

    def setUp(self):
        super().setUp()
        s = self.desk.settings()
        s["lanes"]["b"] = json.loads(json.dumps(s["lanes"]["a"]))
        s["concurrency"] = 4
        self.assertEqual(self.desk.save_settings(s), [])

    def record(self, tid):
        return self.desk.tasks_dir / tid / "meta.json"

    def gated_worker(self):
        """A worker that writes unsaved work, then waits for the returned file before it does its task."""
        gate, worker = self.tmp / "gate", self.tmp / "gated-claude"
        self.addCleanup(gate.touch)
        worker.write_text(f'#!/bin/sh\ncase "$*" in *--append-system-prompt*) echo working > unsaved.txt\n'
                          f'until [ -e {shlex.quote(str(gate))} ]; do sleep 0.05; done;; esac\n'
                          f'exec {shlex.quote(os.environ["HANSA_CLAUDE"])} "$@"\n')
        worker.chmod(0o755)
        os.environ["HANSA_CLAUDE"] = str(worker)
        return gate

    @contextlib.contextmanager
    def starts(self):
        """The lanes in which a round would start a task, try or merge check; none is started."""
        from hansa import run
        seen = []
        with unittest.mock.patch.object(run, "start", lambda desk, tid, ln, p: seen.append(("task", ln))), \
                unittest.mock.patch.object(run, "start_try", lambda desk, ln, lane: seen.append(("try", ln))), \
                unittest.mock.patch.object(run, "start_merge_check",
                                           lambda desk, tid, ln, lane: seen.append(("merge", ln))):
            yield seen

    def running(self, **fields):
        """A task this process stands in for the worker of, on lane a."""
        from hansa.run import proc_start
        return self.desk.new_task("Runs", lane="a", state="running", started=now(), pid=os.getpid(),
                                  pid_start=proc_start(os.getpid()), provider="claude", **fields)

    def test_a_running_tasks_broken_record_keeps_its_lane_until_it_is_repaired(self):
        gate = self.gated_worker()
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt", lane="a")
        d.tick()
        proc = d.procs[tid]
        unsaved = self.desk.worktrees_dir / "a" / "unsaved.txt"
        self.soon(unsaved.exists)
        d.tick()  # reads the record of the run it started
        good = self.record(tid).read_bytes()
        waits = self.desk.new_task("Waits for the lane", lane="a")
        other = self.desk.new_task("Add other.txt", lane="b")
        for data in self.BROKEN:
            with self.subTest(data=data):
                self.record(tid).write_bytes(data)
                d.tick()
                self.assertEqual(self.desk.meta(waits)["state"], "queued")
                self.assertTrue(unsaved.exists())
        self.assertNotEqual(self.desk.meta(other)["state"], "queued")  # its lane is not the broken record's
        self.assertEqual([(e["task"], e["held"]) for e in self.events("task_record_broken")], [(tid, "lane a")])
        gate.touch()
        proc.wait(timeout=60)
        for _ in range(2):  # its end waits for the record too, and does not end the server
            d.tick()
        self.assertEqual(self.desk.meta(waits)["state"], "queued")
        self.record(tid).write_bytes(good)
        self.assertEqual(self.settle(d, tid)["state"], "done")  # the same server goes on
        self.assertEqual(self.settle(d, waits)["state"], "done")
        self.assertIn("unsaved.txt", self.desk.meta(tid)["files"])

    def test_without_a_copy_of_the_record_nothing_new_starts_on_the_desk(self):
        from hansa import run
        tid = self.running()
        merge = self.desk.new_task("Merges", lane="b", state="merging", merge_check={"phase": "queued"})
        self.desk.new_task("Waits")
        run.write_try(self.desk, "b", {"id": "y1", "phase": "queued", "asked": now()})
        good = self.record(tid).read_bytes()
        self.record(tid).write_bytes(b"{")
        d = Dispatcher(self.desk)  # as after a restart
        with self.starts() as seen, unittest.mock.patch("hansa.release.tick") as releases:
            d.tick()
            d.tick()
            self.assertEqual(seen, [])
            self.assertFalse(releases.call_args.kwargs["starting"])
            [e] = self.events("task_record_broken")
            self.assertEqual((e["task"], e["held"]), (tid, "all"))
            self.record(tid).write_bytes(good)
            d.tick()
            self.assertEqual(seen, [("try", "b")])  # which holds lane b; the repaired task holds lane a
            self.assertTrue(releases.call_args.kwargs["starting"])
        self.assertEqual(self.desk.meta(merge)["state"], "merging")

    def test_the_copy_tells_which_lane_is_held_and_a_later_start_outdates_it(self):
        from hansa import run
        d = Dispatcher(self.desk)
        merging = {"state": "merging", "merge_check": {"phase": "running", "lane": "b", "pid": os.getpid(),
                                                       "pid_start": run.proc_start(os.getpid()), "started": now()}}
        for fields, held, free in (({"state": "done"}, "", ["a", "b"]), (merging, "lane b", ["a"]),
                                   ({"state": "failed", "lane_wait_since": now(), "launch": "x"}, "lane a", ["b"])):
            with self.subTest(held=held), unittest.mock.patch.object(run, "pids_with_arg", return_value=[1]), \
                    unittest.mock.patch.object(run, "leader", return_value=os.getpid()):
                tid = self.desk.new_task("Breaks", lane="a", **fields)
                queued = [self.desk.new_task("Waits", lane=ln) for ln in ("a", "b")]
                with self.starts() as seen:
                    d.tick()
                    seen.clear()
                    self.record(tid).write_bytes(b"{")
                    d.tick()
                self.assertEqual(seen, [("task", ln) for ln in free])
                self.assertEqual(self.events("task_record_broken")[-1]["held"], held)
                for x in (tid, *queued):
                    shutil.rmtree(self.desk.tasks_dir / x)
        tid = self.desk.new_task("Starts", lane="a")
        d.read = None
        d.tasks()
        d.procs[tid] = object()  # started after that read
        self.record(tid).write_bytes(b"{")
        d.read = None
        self.assertEqual(d.broken_holds(), ([], [tid]))

    def test_a_lane_try_waits_for_a_broken_record_that_holds_its_lane(self):
        from hansa import run
        tid = self.running()
        d = Dispatcher(self.desk)
        with self.starts() as seen:
            d.tick()
            self.record(tid).write_bytes(b"{")
            for ln in ("a", "b"):
                run.write_try(self.desk, ln, {"id": ln, "phase": "queued", "asked": now()})
            d.tick()
        self.assertEqual(seen, [("try", "b")])

    def test_a_gone_record_is_left_out_and_an_unreadable_one_stops_the_round(self):
        tid = self.running()
        self.desk.new_task("Waits", lane="a")
        d = Dispatcher(self.desk)
        with self.starts() as seen:
            d.tick()
            good = self.record(tid).read_bytes()
            self.record(tid).unlink()
            self.record(tid).mkdir()  # stands for any OSError
            with self.assertRaises(OSError):
                d.tick()
            self.assertEqual(seen, [])
            self.record(tid).rmdir()
            d.tick()
            self.assertEqual(seen, [("task", "a")])
            self.record(tid).write_bytes(good)
        self.assertEqual(self.events("task_record_broken"), [])

    def test_a_merge_batch_member_waits_while_its_leaders_record_is_broken(self):
        from hansa import run
        leader = self.desk.new_task("Leads", lane="a", state="merging")
        member = self.desk.new_task("Follows", lane="a", state="merging",
                                    merge_check={"phase": "batched", "leader": leader})
        self.desk.update(leader, merge_check={"phase": "running", "members": [leader, member]})
        self.record(leader).write_bytes(b"{")
        run.recover_merge_batches(self.desk, self.desk.tasks())
        self.assertEqual(self.desk.meta(member)["merge_check"], {"phase": "batched", "leader": leader})

    def test_status_and_the_post_name_the_file_and_other_commands_go_on(self):
        tid = self.running()
        file, waits = str(self.record(tid)), self.desk.new_task("Waits", lane="a")
        self.record(tid).write_bytes(b"{")
        Dispatcher(self.desk).tick()
        [line] = [x for x in self.hansa("status").splitlines() if x.startswith("STOPPED: broken task record")]
        self.assertIn(file, line)
        self.assertIn("Repair the file", line)
        self.assertIn("before the task started only once its worker has ended", line)
        self.assertIn("free, or held by the broken task record", self.hansa("status"))
        [row] = views.status(self.desk)["queued"]
        self.assertEqual(row["waiting_code"], "task_record")
        self.assertIn(file, row["waiting"])
        self.assertIn(file, self.hansa("show", waits))
        for held, says in (("all", "nothing new starts"), ("lane a", "nothing starts in lane a"), ("", "holds no lane"),
                           ("all", "no verification is queued"), ("", "tasks that follow it")):
            _, post, _, desk_wide, _ = notify._item(self.desk, {"event": "task_record_broken", "task": tid, "held": held})
            self.assertIn(file, post)
            self.assertIn("Repair the file", post)
            self.assertIn(says, post)
            self.assertTrue(desk_wide)
        with self.assertRaises(SystemExit) as e:
            self.hansa("show", tid)
        self.assertIn(file, str(e.exception))
        self.assertIn("lane a", self.hansa("explain", "lane", "a"))

    def test_only_tasks_that_follow_the_broken_one_miss_their_notice_or_verification(self):
        broken, failed = (self.desk.new_task(x, lane="a", state="failed") for x in ("Breaks", "Failed"))
        target = {"repo": str(self.repo.resolve()), "base": "main"}
        follows, other = (self.desk.new_task("Follows", lane="a", after=[x], after_target=target) for x in (broken, failed))
        d = Dispatcher(self.desk)
        d.tasks()  # the server's copy: it holds no lane
        done = self.desk.new_task("Verify me", lane="a", state="done", commits=1,
                                  verify_after={"lane": "", "effort": "", "note": ""})
        good = self.record(broken).read_bytes()
        self.record(broken).write_bytes(b"{")
        told = lambda: [e["task"] for e in self.events("task_after_held")]
        with self.starts():
            with unittest.mock.patch.object(Dispatcher, "verify_after") as verify:
                Dispatcher(self.desk).tick()  # without a copy: any of them may name it
                self.assertEqual((told(), verify.call_args_list), ([], []))
                d.tick()
                verify.assert_called_once_with(done)
            self.assertEqual(told(), [other])
            self.assertIn(f"waiting for {broken}", self.hansa("show", follows))
            self.record(broken).write_bytes(good)
            self.desk.update(done, verify_after=None)
            d.tick()
        self.assertEqual(told(), [other, follows])

    def broken_copy(self, **fields):
        """A dispatcher that read a task on lane a with these fields, whose record broke since; its good bytes."""
        tid = self.running(**fields) if not fields else self.desk.new_task("Breaks", lane="a", **fields)
        d = Dispatcher(self.desk)
        d.tasks()
        good = self.record(tid).read_bytes()
        self.record(tid).write_bytes(b"{")
        return d, tid, good

    def broken_merge(self):
        from hansa.run import proc_start
        return self.broken_copy(state="merging", merge_check={"phase": "running", "pid": os.getpid(), "started": now(),
                                                              "pid_start": proc_start(os.getpid())})

    def ended(self):
        proc = subprocess.Popen(["/usr/bin/true"], start_new_session=True)
        proc.wait(timeout=60)
        return proc

    def test_no_merge_check_starts_beside_one_whose_record_is_broken(self):
        d, tid, _ = self.broken_merge()
        self.desk.new_task("Merges", lane="b", state="merging", merge_check={"phase": "queued"})
        with self.starts() as seen:
            d.tick()
            self.assertEqual(seen, [])
            shutil.rmtree(self.desk.tasks_dir / tid)
            d.tick()
            self.assertEqual(seen, [("merge", "b")])

    def test_a_merge_checks_end_waits_for_its_broken_record(self):
        from hansa import run
        d, tid, good = self.broken_merge()
        d.merge_procs[tid] = self.ended()
        with unittest.mock.patch.object(run, "finish_merge_check") as finish:
            d.tick()  # and reports no error each round
            finish.assert_not_called()
            self.record(tid).write_bytes(good)
            d.tick()
            finish.assert_called_once_with(self.desk, tid)

    def test_a_release_waits_for_a_merge_check_whose_record_is_broken(self):
        from hansa import release
        d, tid, _ = self.broken_merge()
        write_json(release.releases_file(self.desk), [{"id": 1, "lane": "a", "target": "web", "state": "approved",
                                                       "repo": release.repo_key(self.repo), "base": "main"}])
        with unittest.mock.patch.object(release, "start", return_value=None) as start:
            d.tick()
            start.assert_not_called()
            shutil.rmtree(self.desk.tasks_dir / tid)
            d.tick()
            start.assert_called_once_with(self.desk, 1)

    def test_a_lane_held_by_a_broken_record_counts_against_concurrency(self):
        d, _, _ = self.broken_copy()
        self.desk.new_task("Merges", lane="b", state="merging", merge_check={"phase": "queued"})
        self.desk.new_task("Waits", lane="b")
        for n, started in ((1, []), (2, [("merge", "b"), ("task", "b")])):
            self.assertEqual(self.desk.save_settings({**self.desk.settings(), "concurrency": n}), [])
            with self.subTest(concurrency=n), self.starts() as seen:
                d.tick()
                self.assertEqual(seen, started)

    def test_a_record_that_breaks_inside_a_round_does_not_stop_the_server(self):
        d, tid, good = self.broken_copy()
        self.record(tid).write_bytes(good)
        d.procs[tid] = self.ended()
        with unittest.mock.patch.object(d, "record", side_effect=lambda tasks: self.record(tid).write_bytes(b"{")), \
                self.assertRaises(OSError) as e:  # what cmd_serve records and goes on from; a SystemExit ends it
            d.tick()
        self.assertIn(str(self.record(tid)), str(e.exception))
        d.tick()
        self.assertEqual(self.events("task_record_broken")[-1]["held"], "lane a")

    def test_a_retry_starts_and_a_verifier_is_briefed_while_the_parents_record_is_broken(self):
        from hansa import run
        d, tid, _ = self.broken_copy(state="failed")
        lane = {**self.desk.settings()["lanes"]["a"], "check": "true"}
        for data in (b"{", b"[1]", b"42"):
            with self.subTest(data=data):
                self.record(tid).write_bytes(data)
                retry = self.desk.new_task("Add hello.txt", lane="a", parent=tid)
                m = self.settle(d, retry)
                self.assertEqual((m["state"], m.get("error", "")), ("done", ""))
                self.desk.update(retry, state="cancelled")
                self.assertIn("lane's check", run.around_note(self.desk, lane, {"kind": "verify", "parent": tid}, "a",
                                                              str(self.tmp)))

    def test_views_of_other_tasks_survive_any_related_broken_record(self):
        work = self.desk.new_task("Work", lane="a", state="done", commits=1, finished=now())
        check = self.desk.new_task("Verify", lane="a", kind="verify", parent=work, state="done", verdict="holds")
        self.desk.update(work, verify=check)
        retry = self.desk.new_task("Again", lane="a", parent=work, state="done", commits=1, finished=now())
        lead = self.desk.new_task("Leads", lane="a", state="merging")
        batched = self.desk.new_task("Follows", lane="a", state="merging")
        for x in (lead, batched):
            self.desk.update(x, merge_check={"phase": "running" if x == lead else "batched", "leader": lead,
                                             "members": [lead, batched]})
        ids = [work, check, retry, lead, batched]
        for tid, data in ((x, y) for x in ids for y in (b"{", b"[1]", b"42")):
            good = self.record(tid).read_bytes()
            self.record(tid).write_bytes(data)
            self.assertEqual(views.task_list(self.desk)["total"], len(ids) - 1 - (tid != check))
            for args in (("status",), ("explain", "lane", "a"), *(("show", x) for x in ids if x != tid)):
                with self.subTest(broken=tid, data=data, args=args):
                    self.hansa(*args)
            self.record(tid).write_bytes(good)

    def test_removing_a_lane_and_changing_its_base_refuse_while_a_record_is_broken(self):
        wt = self.run_on("a")
        (wt / "unsaved.txt").write_text("a run may still write here\n")
        tid = self.running()
        good = self.record(tid).read_bytes()
        self.record(tid).write_bytes(b"{")
        for args in (("lane", "remove", "a", "--discard"), ("lane", "set", "a", "base", "next")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as e:
                self.hansa(*args)
            self.assertIn(str(self.record(tid)), str(e.exception))
        self.assertTrue((wt / "unsaved.txt").exists())
        self.assertEqual(self.desk.settings()["lanes"]["a"].get("base", "main"), "main")
        self.hansa("lane", "set", "b", "timeout_min", "33")  # a change that no run depends on
        self.record(tid).write_bytes(good)
        self.desk.update(tid, state="cancelled")
        self.hansa("lane", "remove", "a", "--discard")
        self.assertFalse(wt.exists())
