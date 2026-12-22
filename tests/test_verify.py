"""The tests of verification and follow-ups (hansa verify, verify lanes, verdicts, retries and their conversations), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import errno
import fcntl
import io
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import account, alert, cli, cost, notify, up, views  # noqa: E402
from hansa.cli import main  # noqa: E402
from hansa.desk import Desk, now, write_json  # noqa: E402
from hansa.run import Dispatcher, provider_problem, waiting_reason  # noqa: E402
from tests.kit import setUpModule, sh, sh_out, as_home, partial_write, until  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase, probe_minutes  # noqa: E402


class VerifyTest(DeskCase):
    def test_linked_todo_replaces_merge_in_show_status_and_posts(self):
        tid, vid, _ = self.verdict_message("holds")
        self.hansa("ask", "Show the sample\nSecond line", "--holds", "--task", tid)
        step = 'hansa ask --close 1 "<outcome>"'
        show = self.hansa("show", tid)
        self.assertIn('#1 "Show the sample"', show)
        self.assertEqual(show.splitlines()[-1], "next: record the principal's answer with " + step)
        self.assertEqual(views.next_step(self.desk, self.desk.meta(tid)), "record the principal's answer with " + step)
        status = self.hansa("status").splitlines()
        self.assertTrue(any(tid in line and "merge held by #1" in line for line in status))
        for task, event in ((tid, "task_finished"), (vid, "task_finished"), (tid, "merge_check_ended")):
            with self.subTest(task=task, event=event):
                [post] = notify.items_for(self.desk, [{"event": event, "task": task, "state": "done"}], {})
                self.assertIn("Record the principal's answer with " + step, post["line"])
                self.assertIn("#1", post["line"])
                self.assertNotIn("hansa merge", post["line"].partition(" · next: ")[2])

    def test_held_task_keeps_its_nonmerge_next_steps(self):
        tid, vid, _ = self.verdict_message("does not hold")
        self.hansa("ask", "Review the sample", "--holds", "--task", tid)
        for task in (tid, vid):
            step = self.hansa("show", task).splitlines()[-1]
            self.assertIn(f"hansa retry {tid}", step)
            self.assertIn(f"hansa show {vid} --report", step)
            self.assertNotIn("hansa merge", step)
            self.assertIn(f"hansa retry {tid}", notify._next_step(self.desk, task))
        for state, advice in (("failed", "hansa retry"), ("queued", "hansa status"), ("running", "hansa cancel")):
            with self.subTest(state=state):
                m = self.desk.update(tid, state=state)
                usual = views.next_step(self.desk, m, close_hold="")
                self.assertIn(advice, usual)
                self.assertEqual(views.next_step(self.desk, m), usual)
                self.assertNotIn("ask --close", notify._next_step(self.desk, tid))

    def test_unreadable_todos_keep_the_usual_next_step_on_show_and_in_posts(self):
        tid, vid, _ = self.verdict_message("holds")
        def steps():
            return [(self.hansa("show", task).splitlines()[-1], notify._next_step(self.desk, task))
                    for task in (tid, vid)]
        usual = steps()
        self.desk.asks_path.write_text("{")
        self.assertEqual(steps(), usual)

    def test_replaced_task_commands_name_the_follow_up_without_changes(self):
        tid = self.desk.new_task("First", lane="a")
        self.desk.update(tid, state="done")
        follow = self.hansa("retry", tid, "Continue").split()[0]
        before = self.desk.events_path.read_bytes(), self.desk.tasks()
        for command in ("merge", "verify", "cancel", "close"):
            with self.subTest(command=command):
                refused = self.refused(command, tid)
                for part in (f"{tid} was replaced by {follow}", "use", follow):
                    self.assertIn(part, refused)
                self.assertEqual((self.desk.events_path.read_bytes(), self.desk.tasks()), before)

    def test_replaced_task_commands_name_last_follow_up_without_changes(self):
        first = self.desk.new_task("First", lane="a", state="done")
        next_task = self.hansa("retry", first, "Continue").split()[0]
        self.desk.update(next_task, state="done")
        latest = self.hansa("retry", next_task, "Continue again").split()[0]
        for state in ("queued", "done", "replaced"):
            # The last record has no replaced_by, even when an old record says it is replaced.
            self.desk.update(latest, state=state)
            before = self.desk.events_path.read_bytes(), self.desk.tasks()
            for command in ("merge", "verify", "cancel", "close", "retry"):
                with self.subTest(command=command, state=state):
                    refused = self.refused(command, first)
                    for part in (first, "replaced by", latest,
                                 "send that one back" if command == "retry" else "use"):
                        self.assertIn(part, refused)
                    self.assertNotIn(next_task, refused)
                    self.assertEqual((self.desk.events_path.read_bytes(), self.desk.tasks()), before)

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_show_keeps_full_indented_git_and_verification_errors(self):
        first = "details " * 30 + "end"
        error = f"{first}\nlast\x08 detail\u2066"
        shown_error = f"{first}\n  last\\x08 detail\\u2066"
        tid = self.desk.new_task("Read diagnostics", state="failed", lane="a", git_error=error,
                                 kept_error=error, verify_after_error=error)
        shown = self.hansa("show", tid)
        for label in ("verification could not be queued", "git said",
                      "worktree, and the lane's next task sets it aside in git stash"):
            self.assertIn(f"{label}: {shown_error}\n", shown)

    def test_show_indents_each_line_of_a_check_retry_tail(self):
        first = "retry " * 40 + "detail"
        tid = self.desk.new_task("Run a check again", state="done", lane="a", check={
            "ok": True, "note": "", "seconds": 1, "command": "check",
            "retried": {"exit": 137, "oom_kills": 1, "tail": [f"\x1b[31m{first}\x1b[0m\nnext line\x08"]},
        })
        self.assertIn(f"\n  {first}\n  next line\\x08\n", self.hansa("show", tid))
        self.assertIn(f"\n     {first}\n     next line\\x08\n", self.hansa("show", tid, "--check"))

    def test_a_failed_resume_pid_record_stops_worker_and_verification_groups(self):
        from hansa import run, run_results
        for kind in ("work", "verify"):
            with self.subTest(kind=kind):
                tid = self.desk.new_task("Add hello.txt", kind=kind, lane="a")
                first = run.start(self.desk, tid, "a", "claude")
                first.wait(timeout=20)
                procs, popen, write, detail = [], subprocess.Popen, write_json, run.read_detail
                marker = self.tmp / f"resume-child-{kind}.pid"

                def launch(argv, **kwargs):
                    if not kwargs.get("start_new_session"):
                        return popen(argv, **kwargs)
                    procs.append(self.start_record_group(tid, marker, popen))
                    return procs[-1]

                def save(path, data):
                    if procs and data.get("pid") == procs[0].pid:
                        raise OSError(errno.ENOSPC, "resume record disk full")
                    return write(path, data)

                def background(desk, task, what, *args):
                    return ["the original background command"] if what == "background work left" else detail(desk, task, what, *args)
                with unittest.mock.patch.object(subprocess, "Popen", side_effect=launch), \
                        unittest.mock.patch("hansa.run_workers.read_detail", side_effect=background) as reading, \
                        unittest.mock.patch.object(run_results, "read_detail", reading):
                    with unittest.mock.patch("hansa.desk.write_json", side_effect=save):
                        Dispatcher(self.desk).ended(tid, first.returncode)
                    self.assertEqual(len(procs), 1)
                    self.assert_start_record_group_stopped(procs[0])
                    d = Dispatcher(self.desk)
                    for _ in range(3):
                        d.tick()
                    self.assertEqual(len(procs), 1)
                self.assertEqual(self.desk.meta(tid)["state"], "failed")
                self.assertEqual(self.desk.meta(tid)["background_left"], ["the original background command"])
                self.assertIn("resume record disk full", self.events("resume_failed")[-1]["error"])

    def test_a_full_disk_refuses_the_ceiling_notes_before_a_wrap_up_starts(self):
        from hansa import run, run_workers
        tid = self.desk.new_task("Write a report", lane="a")
        first = run.start(self.desk, tid, "a", "claude")
        self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
        self.assertEqual(first.wait(timeout=20), 0)
        self.desk.update(tid, timed_out=True)
        with self.serve_full_disk() as attempted, self.assertRaises(OSError) as full:
            run.wrap_up(self.desk, tid)
        self.assertEqual(full.exception.errno, errno.ENOSPC)
        self.assertEqual(attempted, [(run_workers, "write_text", self.desk.raw_dir(tid) / run.CEILING_NOTES)])
        self.assertIsNone(self.desk.meta(tid)["wrap_up"])

    def test_a_worker_or_verifier_keeps_its_exit_until_its_end_is_recorded(self):
        for kind in ("work", "verify"):
            with self.subTest(kind=kind):
                d = Dispatcher(self.desk)
                tid, proc = self.serve_process(d, code=7, kind=kind, overdue=True)
                real = self.desk.change

                def full(task, decide):
                    if task == tid:
                        raise OSError(errno.ENOSPC, "disk full")
                    return real(task, decide)
                with unittest.mock.patch.object(self.desk, "change", side_effect=full):
                    self.failed_round(d)
                    self.assertIs(d.procs.get(tid), proc, "ended process was forgotten before recording its exit")
                    self.failed_round(d)
                    self.assertIs(d.procs.get(tid), proc)
                m = self.settle(d, tid)
                self.assertEqual((m["exit"], m.get("timed_out", False)), (7, False))
                self.assertNotIn(tid, d.procs)

    def test_a_verification_keeps_its_success_and_verdict_after_a_failed_end_write(self):
        from hansa import run_results
        d = Dispatcher(self.desk)
        tid, proc = self.serve_process(d, code=0, kind="verify")
        write_json(self.desk.raw_dir(tid) / "run.json", {"subtype": "success", "result": "VERDICT: holds",
                                                       "num_turns": 2, "session_id": "fixture"})
        with self.serve_full_disk(only=(run_results, "write_text")) as attempted:
            self.failed_round(d)
            self.assertEqual(attempted, [(run_results, "write_text", self.desk.tasks_dir / tid / "result.md")])
            self.assertIs(d.procs.get(tid), proc)
        m = self.settle(d, tid)
        self.assertEqual((m["state"], m["exit"], m["verdict"], m["turns"]), ("done", 0, "holds", 2))
        self.assertEqual((self.desk.tasks_dir / tid / "result.md").read_text(), "VERDICT: holds\n")

    def test_a_verification_keeps_its_success_and_verdict_when_the_whole_disk_is_full(self):
        d = Dispatcher(self.desk)
        tid, proc = self.serve_process(d, code=0, kind="verify")
        answer = {"subtype": "success", "result": "VERDICT: holds", "num_turns": 2, "session_id": "fixture"}
        write_json(self.desk.raw_dir(tid) / "run.json", answer)
        before = self.desk.events_path.read_bytes()
        with self.serve_full_disk():
            self.failed_round(d)
            self.assertIs(d.procs.get(tid), proc)
            self.assertEqual(self.desk.events_path.read_bytes(), before)
        m = self.settle(d, tid)
        self.assertEqual((m["state"], m["exit"], m["verdict"], m["turns"]), ("done", 0, "holds", 2))
        self.assertEqual((self.desk.tasks_dir / tid / "result.md").read_text(), "VERDICT: holds\n")
        self.assertEqual([e["task"] for e in self.events("task_finished")], [tid])

    def test_a_verification_is_swept_at_its_end_too(self):
        from hansa import run
        tmp = str(self.tmp / "worker")
        bare = {k: v for k, v in os.environ.items() if k not in ("HANSA_TASK", "HANSA_RUN")}
        vid = self.desk.new_task("Check the badge")
        self.desk.update(vid, lane="a", provider="claude", worktree=str(self.repo), kind="verify",
                         worker_tmps=[{"path": tmp + "v", "removed": True}])
        left = self.sleeper(tmp + "v/load.sh", env=bare)
        m = run.finish(self.desk, vid, 0)
        self.assertEqual([x["pid"] for x in m["left_running"]], [left.pid])

    def test_check_sweeps_use_the_checks_start_including_before_retry_and_when_it_never_started(self):
        from hansa import run, run_checks
        self.hansa("lane", "set", "a", "check", "true")
        for ending in ("finished", "retry", "failed start", "sandbox unavailable", "cancelled before start"):
            with self.subTest(ending=ending):
                [pid] = self.unmarked_worktree_process(self.repo)
                when = run.process_table()[pid][2]
                tid = self.desk.new_task("A finished check", lane="a")
                m = self.desk.update(tid, state="running", phase="checking", worktree=str(self.repo),
                                     started=when - 20, check_started=when + 10 if ending in ("finished", "retry") else None)
                raw = self.desk.raw_dir(tid)
                if ending in ("finished", "retry"):
                    (raw / "check.exit").write_text("137\n" if ending == "retry" else "0\n")
                    with unittest.mock.patch.object(run_checks, "check_killed", return_value=ending == "retry"):
                        run.finish_check(self.desk, tid)
                    if ending == "retry":
                        self.assertIsNone(self.desk.meta(tid)["check_started"])
                        self.assertTrue(self.desk.meta(tid)["check_retry"])
                elif ending == "failed start":
                    run.check_not_started(self.desk, tid, RuntimeError("could not launch"))
                else:
                    if ending == "cancelled before start":
                        self.desk.update(tid, cancel=True)
                    with unittest.mock.patch.object(run, "start_check", return_value=None,
                                                    side_effect=run.SrtCannotRun("unavailable")
                                                    if ending == "sandbox unavailable" else None) as start:
                        Dispatcher(self.desk).check(m, self.desk.settings())
                    start.assert_called_once()
                    saved = self.desk.meta(tid)
                    if ending == "sandbox unavailable":
                        self.assertTrue(saved["check"]["could_not_run"])
                    else:
                        self.assertEqual(saved["state"], "cancelled")
                self.assertTrue(run.alive(pid))
                self.assertFalse(self.desk.meta(tid).get("left_running"))

    def test_diff_takes_paths_and_new_shows_only_what_a_follow_up_added(self):
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE": "some notes"}  # the worker writes hello.txt and notes.txt
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        t1 = self.desk.new_task("Add hello.txt")
        self.settle(d, t1)
        only = self.hansa("diff", t1, "notes.txt")
        self.assertIn("+some notes", only)
        self.assertNotIn("hello.txt", only)
        stat = self.hansa("diff", t1, "notes.txt", "--stat")
        self.assertIn("notes.txt", stat)
        self.assertNotIn("hello.txt", stat)
        self.assertIn("(no changes in nothing.txt)", self.hansa("diff", t1, "nothing.txt"))
        self.assertIn(f"{t1} did not continue from an earlier task", self.hansa("diff", t1, "--new"))
        (self.repo / "base.txt").write_text("the base moved\n")  # the follow-up gets this merged in
        sh("git", "add", ".", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base moves", cwd=self.repo)
        self.hansa("retry", t1, "--update", "say it again")
        t2 = self.desk.meta(t1)["replaced_by"]
        m = self.settle(d, t2)
        self.assertEqual((m["state"], m["update_conflicts"]), ("done", []), m)
        self.assertIn("notes.txt", self.hansa("diff", t2))  # against the base: t1's work too
        new = self.hansa("diff", t2, "--new")
        self.assertIn(f"what {t2} added on top of {t1}'s last commit ({m['start_from'][:10]}), without the base", new)
        self.assertIn(f"+hello from {t2}", new)
        self.assertNotIn("notes.txt", new)  # t1's
        self.assertNotIn("base.txt", new)  # the base's
        self.assertIn("hello.txt", self.hansa("diff", t2, "--new", "--stat", "hello.txt"))
        self.assertNotIn("hello.txt", self.hansa("diff", t2, "--new", "notes.txt"))

    def test_diff_new_plain_follow_up_still_shows_only_its_work(self):
        tid = self.done_with(env={"FAKE_WRITE": "parent's notes"})
        self.commit_in_repo("base-only.txt", "only the base added this\n")
        self.hansa("retry", tid, "say it again")
        follow = self.desk.meta(tid)["replaced_by"]
        m = self.settle(Dispatcher(self.desk), follow)
        self.assertEqual(m["state"], "done", m)
        said = self.hansa("diff", follow, "--new")
        self.assertIn(f"-hello from {tid}", said)
        self.assertIn(f"+hello from {follow}", said)
        self.assertNotIn("notes.txt", said)
        self.assertNotIn("base-only.txt", said)
        self.assertNotIn("conflicts", said)

    def test_retry_options_may_come_before_or_after_the_note(self):
        tid = self.desk.new_task("Add hello.txt")
        self.settle(Dispatcher(self.desk), tid)
        self.assertIn("from the base branch", self.hansa("retry", tid, "--fresh", "the", "same", "change"))
        t2 = self.desk.meta(tid)["replaced_by"]
        self.assertIn("What to change: the same change", (self.desk.tasks_dir / t2 / "task.md").read_text())
        self.assertNotIn("start_from", self.desk.meta(t2))
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "merge", tid, "stray"])  # other commands still refuse extra words

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_a_verification_whose_scratch_changes_cannot_be_kept_keeps_its_verdict_and_says_so(self):
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.settle(d, tid)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_VERDICT": "holds", "FAKE_WRITE": "evidence", "FAKE_WRITE_FILE": "scratch.txt"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("verify", tid)
        vid = self.desk.meta(tid)["verify"]
        lock = self.repo / ".git" / "refs" / "hansa" / "scratch" / f"{vid}.lock"  # the ref cannot be written
        lock.parent.mkdir(parents=True)
        lock.touch()
        v = self.settle(d, vid)
        self.assertEqual((v["state"], v["verdict"]), ("done", "holds"), v)
        self.assertFalse(v.get("scratch_ref"))
        self.assertIn(f"{vid}: holds", self.hansa("show", tid))
        [line] = [x for x in self.hansa("show", vid).splitlines() if "scratch changes" in x]
        self.assertIn("could not be kept", line)
        self.assertIn("refs/hansa/scratch/", line)  # git's words

    def test_retry_is_only_for_a_task_that_has_ended(self):
        tid = self.desk.new_task("Add hello.txt")
        with self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "retry", tid, "again"])
        self.assertEqual([m["id"] for m in self.desk.tasks()], [tid])

    def test_system_killed_checks_retry_by_the_rule_table(self):
        # Rows 1-5, and row 7's first two cases, all with real check commands and fake /proc/vmstat.
        with self.oom_counter() as vmstat:
            for merge in (False, True):
                for row, mode, starts, ok in ((1, "kill-once", 2, True), (2, "kill-twice", 2, False),
                                               (3, "rise-fail", 2, False), (4, "fail", 1, False),
                                               (5, "rise-pass", 1, True)):
                    with self.subTest(row=row, merge=merge):
                        d, desk, tid, root = self.oom_check_task(f"{row}-{merge}", mode, vmstat, merge)
                        m = self.oom_settle(d, desk, tid)
                        result = m["merge_check_result" if merge else "check"]
                        self.assertEqual((result["ok"], int((root / "count").read_text())), (ok, starts), m)
                        self.assertEqual(m["state"], "merged" if merge and ok else "done")
                        if merge:
                            self.assertEqual(result["lane"], "m")
                        shown = views.check_output_text(desk, tid)
                        if starts == 2:
                            self.assertIn("ran again", shown)
                            self.assertIn("it failed while the system's out-of-memory killer killed 1 process on this machine", shown)
                            self.assertIn("last output from run 1", shown)
                            self.assertEqual(result["retried"]["exit"], 1 if row == 3 else 137)
                        else:
                            self.assertNotIn("retried", result)
                        if row == 2:
                            for words in ("failed twice while the out-of-memory killer ran (1, then 2)", "short of memory", "hansa concurrency"):
                                self.assertIn(words, shown)
                            self.assertEqual(result["exit"], 137)
                        if row in (3, 4):
                            self.assertEqual((result["exit"], result["note"]), (1, ""))
                            self.assertNotIn("short of memory", shown)
                        if row in (3, 5):
                            counted = result["retried"] if row == 3 else result
                            self.assertEqual(counted["oom_kills"], 1)
                            for text in (shown, views.show_text(desk, tid)):
                                self.assertIn("out-of-memory killer killed 1 process while", text)
                                self.assertIn("a count for the whole machine", text)
                            # The end notice uses the saved result even after the raw folder is swept.
                            ended = next(json.loads(x) for x in reversed(desk.events_path.read_text().splitlines())
                                         if json.loads(x).get("event") in ("task_checked", "task_merged", "merge_check_ended"))
                            self.assertIn("out-of-memory killer", notify._item(desk, ended)[1])

    def test_hansas_check_stops_never_retry_a_sigkill(self):
        # Rows 6 and 7: exercise the real cancel and timeout paths, forcing their escalation to SIGKILL.
        from hansa import run
        real_stop = run.stop
        with self.oom_counter() as vmstat:
            for merge in (False, True):
                for cause in ("cancel", "ceiling"):
                    with self.subTest(merge=merge, cause=cause):
                        d, desk, tid, root = self.oom_check_task(f"6-{merge}-{cause}", "wait", vmstat, merge)
                        try:
                            self.soon(lambda: (d.tick(), (root / "ready").exists())[1])
                            def kill(pid, start="", proc=None):
                                if proc is not None and proc.poll() is not None:
                                    return real_stop(pid, start, proc)
                                current = desk.meta(tid)
                                record = current["merge_check"] if merge else current
                                self.assertTrue(record.get("cancel") or record.get("timed_out"), record)
                                os.killpg(pid, signal.SIGKILL)
                                if proc:
                                    proc.wait(timeout=10)
                            with unittest.mock.patch.object(run, "stop", side_effect=kill), \
                                    unittest.mock.patch.object(cli, "stop", side_effect=kill):
                                if cause == "cancel":
                                    with contextlib.redirect_stdout(io.StringIO()):
                                        main(["--desk", str(desk.root), "cancel", tid])
                                else:
                                    m = desk.meta(tid)
                                    if merge:
                                        desk.update(tid, merge_check={**m["merge_check"], "started": now() - 100000})
                                    else:
                                        desk.update(tid, started=now() - 100000)
                                    d.tick()
                                m = self.oom_settle(d, desk, tid)
                            result = m["merge_check_result" if merge else "check"]
                            self.assertEqual(int((root / "count").read_text()), 1)
                            if merge and cause == "cancel":
                                self.assertIsNone(result)
                                self.assertEqual(m["state"], "done")
                                continue
                            self.assertNotIn("retried", result)
                            self.assertFalse(result["ok"])
                            self.assertEqual(m["state"], "done" if merge else "cancelled" if cause == "cancel" else "done")
                            self.assertIn("request" if cause == "cancel" else "ceiling", result["note"])
                        finally:
                            for proc in [*d.procs.values(), *d.merge_procs.values()]:
                                real_stop(proc.pid, proc=proc)

    def test_a_cancel_arriving_while_a_killed_checks_output_is_published_prevents_its_retry(self):
        from hansa import run, run_checks
        publish = run.publish
        with self.oom_counter() as vmstat:
            for merge in (False, True):
                with self.subTest(merge=merge):
                    d, desk, tid, root = self.oom_check_task(f"cancel-at-end-{merge}", "kill-once", vmstat, merge)
                    def started():
                        d.tick()
                        m = desk.meta(tid)
                        return (tid in d.merge_procs if merge else
                                m.get("phase") == "checking" and m.get("check_started") and tid in d.procs)
                    self.soon(started)
                    proc = (d.merge_procs if merge else d.procs)[tid]
                    proc.wait(timeout=15)
                    def cancel(desk, task, *names, **kwargs):
                        publish(desk, task, *names, **kwargs)
                        m = desk.meta(task)
                        if merge:
                            desk.update(task, merge_check={**m["merge_check"], "cancel": True})
                        else:
                            desk.update(task, cancel=True)
                    with unittest.mock.patch.object(run_checks, "publish", side_effect=cancel):
                        d.tick()
                    m = desk.meta(tid)
                    self.assertEqual(m["state"], "done" if merge else "cancelled")
                    self.assertNotIn("retried", (m["merge_check_result" if merge else "check"] or {}))
                    self.assertNotIn("ran again", views.check_output_text(desk, tid))
                    self.assertEqual((root / "count").read_text(), "1")

    def test_checks_self_killed_without_a_rising_count_do_not_retry_on_linux_or_macos(self):
        # Rows 11 and 13, both check types: SIGKILL of the command or of its child is not OOM evidence.
        with self.oom_counter() as vmstat:
            for linux in (True, False):
                for merge in (False, True):
                    for child in (False, True):
                        with self.subTest(linux=linux, merge=merge, child=child), \
                                unittest.mock.patch.object(account, "LINUX", linux):
                            d, desk, tid, root = self.oom_check_task(f"self-{linux}-{merge}-{child}", "self-kill", vmstat, merge)
                            if child:
                                script = root / "check.py"
                                script.write_text(script.read_text().replace(
                                    "os.kill(os.getpid(), signal.SIGKILL)",
                                    "import subprocess\n    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                                    "    p.kill()\n    raise SystemExit(128 - p.wait())").replace(
                                    "import os, signal, time", "import os, signal, time, sys"))
                            m = self.oom_settle(d, desk, tid)
                            result = m["merge_check_result" if merge else "check"]
                            self.assertEqual((result["exit"], result["ok"], (root / "count").read_text()), (137, False, "1"))
                            self.assertNotIn("retried", result)
                            self.assertNotIn("oom_kills", result)
                            shown = views.check_output_text(desk, tid)
                            for words in ("ran again", "short of memory", "hansa concurrency"):
                                self.assertNotIn(words, shown)

    def test_a_failed_check_with_an_unreadable_oom_counter_does_not_retry(self):
        # Row 10's check policy: both snapshots must be readable, even for exit 137.
        from hansa import run_processes
        with self.oom_counter() as vmstat:
            for merge in (False, True):
                for unavailable in ("start", "end", "both"):
                    with self.subTest(merge=merge, unavailable=unavailable):
                        d, desk, tid, root = self.oom_check_task(f"unknown-{merge}-{unavailable}", "kill-once", vmstat, merge)
                        with unittest.mock.patch.object(run_processes, "oom_kill", return_value=None) if unavailable in ("start", "both") else contextlib.nullcontext():
                            proc = self.oom_started_check(d, desk, tid, merge)
                            proc.wait(timeout=15)
                        with unittest.mock.patch.object(run_processes, "oom_kill", return_value=None) if unavailable in ("end", "both") else contextlib.nullcontext():
                            result = self.oom_settle(d, desk, tid)["merge_check_result" if merge else "check"]
                        self.assertFalse(result["ok"])
                        self.assertNotIn("oom_kills", result)
                        self.assertNotIn("retried", result)
                        self.assertEqual((root / "count").read_text(), "1")

    def test_an_automatic_follow_up_rerun_keeps_earlier_work_when_the_run_holds_a_key(self):
        key = "sk-test-interrupted-follow-up-0987"
        self.desk.write_key("mimo", key)
        self.automatic_follow_up_restart("the interrupted run's commits hold a key", FAKE_NET_PARTIAL=key + "\n")

    def test_an_automatic_follow_up_rerun_does_not_carry_on_a_run_that_left_no_commits(self):
        self.automatic_follow_up_restart("the interrupted run left no commits", FAKE_NET_NO_COMMIT="1")

    def test_an_automatic_follow_up_rerun_repeats_an_unsettled_update_and_its_note(self):
        from hansa import run
        for what in ("econnreset", "limit"):
            with self.subTest(what):
                s = self.desk.settings()
                s["lanes"]["a"]["env"] = {}
                self.assertEqual(self.desk.save_settings(s), [])
                d = Dispatcher(self.desk)
                t1, t2 = self.desk.new_task("Add hello.txt"), self.desk.new_task("Add hello.txt too")
                for tid in (t1, t2):
                    self.assertEqual(self.settle(d, tid)["state"], "done")
                self.hansa("merge", t1)
                earlier = self.desk.meta(t2)["head"]
                seen = self.tmp / f"{what}-starts.jsonl"
                count = self.net_lane(what, 1, FAKE_NET_SEE=str(seen), FAKE_NET_NO_COMMIT="1")
                self.hansa("retry", t2, "--update", "settle the greeting")
                tid = self.desk.meta(t2)["replaced_by"]
                reason = "the interrupted run's commits hold conflict markers"
                proc = run.start(self.desk, tid, "a", "claude")
                self.assertEqual(proc.wait(timeout=20), 1)
                queued = run.finish(self.desk, tid, 1)
                self.assertEqual(queued["state"], "queued", queued)
                self.assertIn(reason, views.show_text(self.desk, tid))
                added = f"base-{what}.txt"  # --update takes the current tip again, even if it moved between runs
                (self.repo / added).write_text("the base moved\n")
                sh("git", "add", added, cwd=self.repo)
                sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base moves", cwd=self.repo)
                if what == "limit":
                    self.desk.set_provider_state("claude", cool_until=0)
                m = self.settle(d, tid)
                self.assertEqual((m["state"], count.read_text(), m["update_conflicts"]), ("done", "2", ["hello.txt"]), m)
                first, second = map(json.loads, seen.read_text().splitlines())
                self.assertEqual((first["head"], second["head"]), (earlier, earlier))
                for start in (first, second):
                    self.assertIn("<<<<<<<", start["hello"])
                for old in (t1, t2):
                    for start in (first, second):
                        self.assertIn(f"hello from {old}", start["hello"])
                    self.git_out("merge-base", "--is-ancestor", self.desk.meta(old)["head"], m["head"])
                for start in (first, second):
                    self.assertIn("conflicts in these files, which now hold git's conflict markers", start["system"])
                    self.assertIn("hello.txt", start["system"])
                self.assertNotIn("You carry on an interrupted run", second["system"])
                self.assertEqual(m["base"], self.git_out("rev-parse", "main"))
                self.assertEqual(self.git_out("show", f"{m['head']}:{added}"), "the base moved")
                self.assertIn(f"run started from: earlier task's commit {earlier[:12]} ({reason})",
                              views.show_text(self.desk, tid))
                self.assertIn("<<<<<<<", self.git_out("show", f"task/{tid}-try1:hello.txt"))

    def test_an_automatic_follow_up_rerun_checks_only_the_interrupted_runs_commits(self):
        key = "sk-test-earlier-task-0987"
        for what, text in (("key", key), ("markers", "<<<<<<< ours\nfirst\n=======\nsecond\n>>>>>>> theirs")):
            with self.subTest(what):
                s = self.desk.settings()
                s["lanes"]["a"]["env"] = {"FAKE_WRITE": text, "FAKE_WRITE_FILE": "earlier.txt"}
                self.assertEqual(self.desk.save_settings(s), [])
                d = Dispatcher(self.desk)
                parent = self.desk.new_task("Add earlier.txt")
                self.assertEqual(self.settle(d, parent)["state"], "done")
                seen = self.tmp / f"{what}-starts.jsonl"
                count = self.net_lane("econnreset", 1, FAKE_NET_SEE=str(seen))
                if count.exists():
                    count.unlink()  # each follow-up loses its connection on its first run
                self.hansa("retry", parent, "carry on")
                if what == "key":
                    self.desk.write_key("mimo", key)  # learned after retry; merge guards must still catch it
                tid = self.desk.meta(parent)["replaced_by"]
                m = self.settle(d, tid)
                self.assertEqual((m["state"], count.read_text()), ("done", "2"), m)
                first, second = map(json.loads, seen.read_text().splitlines())
                kept = self.git_out("rev-parse", f"task/{tid}-try1")
                self.assertEqual((first["head"], second["head"]), (m["start_from"], kept))
                self.assertNotEqual(kept, m["start_from"])
                self.assertEqual(second["partial"], f"half done for {tid}\n")
                self.assertIn("You carry on an interrupted run", second["system"])
                self.assertIn(f"run started from: earlier run's commit {kept[:12]}", views.show_text(self.desk, tid))
                self.assertEqual(m["run_start"]["why"], "")
                self.assertTrue(m["leaked"] if what == "key" else m["markers"])  # merge guards still cover the whole task

    def test_claude_workers_and_verifiers_are_told_both_limits_and_claim_time(self):
        from hansa import run, run_results
        seen = self.tmp / "time-argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"].update(max_turns=47, timeout_min=83, merge_timeout_min=11, setup="true", check="true",
                                env={"FAKE_SHOW_ARGV": str(seen)})
        self.assertEqual(self.desk.save_settings(s), [])
        prepare = run.prepare
        clock = [1900000000]

        def prepared(*args):
            result = prepare(*args)
            clock[0] += 7 * 60  # preparing the lane must not move the advertised start
            return result

        for kind in ("task", "verify"):
            with self.subTest(kind=kind):
                began = clock[0]
                tid = self.desk.new_task("Add hello.txt", kind=kind, lane="a", max_turns=13 if kind == "task" else 0)
                with unittest.mock.patch.object(run_results, "now", side_effect=lambda: clock[0]) as now_on_clock, \
                        unittest.mock.patch("hansa.run_workers.now", now_on_clock), \
                        unittest.mock.patch("hansa.run_checks.now", now_on_clock), \
                        unittest.mock.patch("hansa.run_processes.now", now_on_clock), \
                        unittest.mock.patch("hansa.run_sandbox.now", now_on_clock), \
                        unittest.mock.patch("hansa.run_workers.prepare", side_effect=prepared):
                    m = self.settle(Dispatcher(self.desk), tid)
                self.assertEqual(m["state"], "done", m)
                self.assertEqual(m["started"], began)
                self.assertEqual(m["finished"], clock[0])
                if kind == "task":
                    self.assertEqual(m["check_started"], clock[0])
                argv = json.loads(seen.read_text().splitlines()[-1])
                said = " ".join(argv[argv.index("--append-system-prompt") + 1].split())
                self.assertIn("83 minutes in all", said)
                self.assertIn("counted from " + time.strftime("%H:%M", time.localtime(began)), said)
                self.assertNotIn("counted from " + time.strftime("%H:%M", time.localtime(clock[0])), said)
                ceiling = argv[argv.index("--max-turns") + 1]
                self.assertEqual(ceiling, "13" if kind == "task" else "47")
                for words in ("local time", "lane setup", "`date`", f"ceiling is {ceiling} (counted in Claude Code turns)",
                              "hansa stops the run at either limit", "one short chance to write"):
                    self.assertIn(words, said)
                if kind == "verify":
                    self.assertIn("write your verdict and report, and a verdict on what you reached is worth more than none",
                                  said)
                else:
                    self.assertIn("check after you end", said)
                    self.assertIn("write your report", said)
                    self.assertNotIn("a verdict on what you reached", said)

    def test_workers_and_verifiers_get_bash_limits_from_the_lanes_check_limit(self):
        from hansa import run
        seen, argvs = self.tmp / "bash.jsonl", self.tmp / "argv.jsonl"
        d = Dispatcher(self.desk)
        # the most is the check's limit + 5, capped by the worker's; a call that asks for none, 10 or that if less
        for merge_min, minutes, default in ((20, 25, 10), (None, 240, 10), (600, 240, 10), (3, 8, 8)):
            with self.subTest(merge_timeout_min=merge_min):
                seen.unlink(missing_ok=True)
                argvs.unlink(missing_ok=True)
                s = self.desk.settings()
                s["lanes"]["a"]["env"] = {"FAKE_SEE_BASH": str(seen), "FAKE_SHOW_ARGV": str(argvs)}
                s["lanes"]["a"]["timeout_min"] = 240
                s["lanes"]["a"].pop("merge_timeout_min", None)
                if merge_min:
                    s["lanes"]["a"]["merge_timeout_min"] = merge_min
                self.assertEqual(self.desk.save_settings(s), [])
                tid = self.desk.new_task("Add hello.txt")
                self.settle(d, tid)
                with contextlib.redirect_stdout(io.StringIO()):
                    main(["--desk", str(self.desk.root), "verify", tid])
                self.settle(d, self.desk.meta(tid)["verify"])
                self.assertEqual([json.loads(x) for x in seen.read_text().splitlines()],
                                 [{"BASH_DEFAULT_TIMEOUT_MS": str(60000 * default),
                                   "BASH_MAX_TIMEOUT_MS": str(60000 * minutes)}] * 2)
                for argv in map(json.loads, argvs.read_text().splitlines()):
                    said = " ".join(argv[argv.index("--append-system-prompt") + 1].split())
                    self.assertIn(f"give the Bash tool's timeout, in milliseconds, up to {60000 * minutes} "
                                  f"({minutes} minutes, the most one call may run here)", said)
                    self.assertIn(f"A call that gives none stops after {default} minutes", said)
                    self.assertIn(f"The lane's check may run {merge_min or 240} minutes", said)
                    self.assertIn("Run a long build or test suite in the foreground, in one Bash call", said)
                    self.assertIn("Never start one in the background and end your turn while it runs", said)
        self.assertEqual(run.bash_minutes({"timeout_min": 30}), 30)
        self.assertEqual(run.bash_minutes({"timeout_min": 60, "merge_timeout_min": 10}), 15)
        self.assertEqual(run.bash_limits({"timeout_min": 60, "merge_timeout_min": 30}),
                         {"BASH_DEFAULT_TIMEOUT_MS": "600000", "BASH_MAX_TIMEOUT_MS": "2100000"})
        self.assertEqual(run.bash_limits({"timeout_min": 6}),
                         {"BASH_DEFAULT_TIMEOUT_MS": "360000", "BASH_MAX_TIMEOUT_MS": "360000"})

    def test_a_verification_that_lost_the_connection_twice_says_how_to_run_it_again(self):
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        self.net_lane("econnreset", 2)
        self.assertEqual(main(["--desk", str(self.desk.root), "verify", tid]), 0)
        vid = [m["id"] for m in self.desk.tasks() if m.get("kind") == "verify"][0]
        m = self.settle(Dispatcher(self.desk), vid)
        self.assertEqual(m["state"], "failed", m)
        self.assertTrue(m["error"].endswith(f"when the connection is back, hansa verify {tid}"), m["error"])

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_startup_repairs_saved_terminal_states_and_verifications_once(self):
        self.desk.pause("hold queued work")
        sess = {"pid": os.getpid(), "start": notify.proc_start(os.getpid())}
        expected = {}
        at = now() - 60
        for kind in ("task", "verify"):
            for state, error in (("done", ""), ("failed", "worker failed"), ("cancelled", "cancelled"),
                                 ("failed", "stopped at the ceiling of 200 turns"),
                                 ("failed", "stopped at the ceiling of 30 minutes"),
                                 ("failed", "could not start: missing executable")):
                tid = self.desk.new_task(f"{kind}: {error or state}", kind=kind, session=sess)
                self.desk.update(tid, state=state, finished=at, error=error, provider="claude",
                                 verdict="holds" if kind == "verify" and state == "done" else "")
                event = "task_not_started" if error.startswith("could not start:") else "task_finished"
                expected[tid] = {"ts": at, "event": event, "task": tid, "error": error,
                                 **({"state": state, "provider": "claude"} if event == "task_finished" else {})}
                # An earlier try or the hand-off to a check must not hide a missing terminal event.
                self.desk.event("task_finished", ts=at, task=tid, state="queued")
                self.desk.event("task_finished", ts=at, task=tid, state="checking")
        pos = notify.log_end(self.desk)
        d = Dispatcher(self.desk)
        d.tick()
        events, end = notify.read_log(self.desk, pos)
        repaired = [e for e in events if e.get("task") in expected]
        self.assertEqual({e["task"]: e for e in repaired}, expected)
        self.assertEqual(len(repaired), len(expected))
        items = notify.items_for(self.desk, repaired, {"key": "probe", "session": sess})
        self.assertEqual({x["key"][1] for x in items}, set(expected))
        for x in items:
            self.assertIn(x["key"][1], x["line"])
        d.tick()
        Dispatcher(self.desk).tick()
        self.assertEqual(notify.read_log(self.desk, end)[0], [])

    def test_startup_repairs_a_verification_lost_by_process_exit(self):
        from hansa import run
        tid = self.desk.new_task("Verify the change", kind="verify", lane="a")
        self.desk.update(tid, state="running", provider="claude")
        write_json(self.desk.raw_dir(tid) / "run.json",
                   {"subtype": "success", "result": "VERDICT: holds"})
        self.stop_before_end_event(tid, "task_finished", "run.finish(desk, tid, 0)\n")
        self.assertEqual((self.desk.meta(tid)["state"], self.desk.meta(tid)["verdict"]), ("done", "holds"))
        Dispatcher(self.desk).tick()
        [event] = self.events("task_finished")
        [item] = notify.items_for(self.desk, [event], {"key": "probe", "session": None})
        self.assertIn(tid, item["line"])
        self.assertIn("holds", item["line"])
        self.assertEqual(event["ts"], self.desk.meta(tid)["finished"])

    def test_startup_recovers_a_verification_queue_refusal_once(self):
        from hansa import alert, desk

        def checked(title, *, verify=False, finished=None):
            tid = self.desk.new_task(title, lane="a")
            check = {"ok": True, "exit": 0, "note": ""}
            finished = now() if finished is None else finished
            self.desk.update(tid, state="done", commits=1, finished=finished, check=check,
                             verify_after={"lane": "", "effort": "", "note": ""} if verify else None)
            self.desk.event("task_checked", ts=finished, task=tid, **check)
            return tid

        pos = notify.log_end(self.desk)
        alert.unheard_check(self.desk)  # start looking before the checks and refusals
        interrupted = checked("Interrupted verification refusal", verify=True, finished=now() - 3660)
        written = checked("Written verification refusal", verify=True)
        plain = checked("Checked without a refusal")
        reason = "verification lane is unavailable"
        append = desk.append_event

        def fail_one_append(path, line):
            event = json.loads(line)
            if event.get("task") == interrupted and event.get("verification_error"):
                raise OSError(errno.ENOSPC, "event log full")
            append(path, line)

        refused_at = now()
        with unittest.mock.patch.object(cli, "queue_verification", side_effect=ValueError(reason)), \
                unittest.mock.patch.object(time, "time", return_value=refused_at):
            Dispatcher(self.desk).verify_after(written)
            with unittest.mock.patch.object(desk, "append_event", side_effect=fail_one_append), \
                    self.assertRaises(OSError) as failed:
                Dispatcher(self.desk).verify_after(interrupted)
        self.assertEqual(failed.exception.errno, errno.ENOSPC)
        self.assertEqual(self.desk.meta(interrupted)["verify_after_error"], reason)
        self.assertEqual([e["task"] for e in self.events("task_finished")], [written])

        me = {"key": "probe", "session": None}
        before, after_write = notify.read_log(self.desk, pos)
        before_items = notify.items_for(self.desk, before, me)
        before_waits = alert.unheard_check(self.desk)["waits"]
        Dispatcher(Desk(self.desk.root)).recover_ends()
        first, after_first = notify.read_log(self.desk, after_write)
        first_items = notify.items_for(self.desk, first, me)
        first_waits = alert.unheard_check(self.desk)["waits"]
        Dispatcher(Desk(self.desk.root)).recover_ends()
        second, _ = notify.read_log(self.desk, after_first)
        second_items = notify.items_for(self.desk, second, me)
        refusal = "verification could not be queued"

        old = {"key": "4242-0123abcd", "session": None, "uid": os.getuid(), "pos": pos,
               "seen": now() - 1, "ended": now() - 1}
        notify._write_record(self.desk, old["key"], old)
        catch_up = notify.handle(self.desk, {
            "op": "start", "me": {**me, "key": "5252-0123abcd", "uid": os.getuid()}})["summary_items"]

        with self.subTest(case="failed append after task_checked"):
            self.assertEqual([(e["event"], e["task"], e["ts"], e.get("verification_error")) for e in first],
                             [("task_finished", interrupted, refused_at, reason)])
            [item] = first_items
            self.assertEqual((item["key"], item["review"]), (["task", interrupted], interrupted))
            self.assertIn(refusal, item["line"])
            self.assertIn(reason, item["line"])
            self.assertEqual(first_waits[f"task {interrupted}"]["event"], first[0])
        with self.subTest(case="two recoveries"):
            self.assertEqual(second, [])
            self.assertEqual([item["key"] for item in before_items + first_items + second_items].count(
                ["task", interrupted]), 1)
            self.assertEqual(catch_up, before_items + first_items)
        with self.subTest(case="refusal already written"):
            [item] = [x for x in before_items if x["key"] == ["task", written]]
            self.assertIn(refusal, item["line"])
            self.assertIn(reason, before_waits[f"task {written}"]["line"])
            self.assertNotIn(written, [e["task"] for e in first + second])
        with self.subTest(case="checked without refusal"):
            [item] = [x for x in before_items if x["key"] == ["task", plain]]
            self.assertIn("check passed", item["line"])
            self.assertNotIn(refusal, item["line"])
            self.assertEqual(before_waits[f"task {plain}"]["event"]["event"], "task_checked")
            self.assertNotIn(plain, [e["task"] for e in first + second])
        self.assertNotIn(f"task {interrupted}", before_waits)

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    # Tests cannot run as root, so the lookups that decide it are replaced: hansa "runs as root" on
    # "Linux", and the desk's owner is the test's own user, which stands for the account.

    def test_workers_and_verifiers_run_a_probe_from_a_script_file_in_a_lane_with_no_allowed_commands(self):
        from hansa import run
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["allow"] = []
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        vid = self.desk.meta(tid)["verify"]
        self.settle(Dispatcher(self.desk), vid)
        argvs = [json.loads(x) for x in seen.read_text().splitlines()]
        self.assertEqual(len(argvs), 2)
        for argv, who in zip(argvs, (tid, vid)):
            tmp = run.commands_tmp(self.desk.meta(who)["worker_tmps"][-1]["path"])
            told = " ".join(argv[argv.index("--append-system-prompt") + 1].split())
            self.assertIn("To try a line taken from a build or other script (one that holds rm, say), write it to a "
                          f"script file in your temporary folder and run that with sh: `sh {tmp}/probe.sh`, not "
                          '`bash -c "..."`. Claude Code refuses a shell -c it cannot check', told)
            # no allowed command of the lane's, yet sh with a script runs: Bash is let through in the sandbox
            self.assertIn("Bash", self.allowed_by(argv))
            self.assertFalse([r for r in self.denied_by(argv) if r.startswith(("Bash(sh", "Bash(bash", "Bash(/bin"))])
            box = self.sandbox_of(argv)
            self.assertEqual((box["autoAllowBashIfSandboxed"], box["allowUnsandboxedCommands"]), (True, False))
        probe = self.tmp / "probe"
        probe.mkdir()
        (probe / "probe.sh").write_text(f'mkdir -p "{probe}/out" && touch "{probe}/out/x" && rm -r "{probe}/out" '
                                        '&& echo ran\n')
        r = subprocess.run(["sh", str(probe / "probe.sh")], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, "ran\n"), r.stderr)
        self.assertFalse((probe / "out").exists())

    def test_workers_and_verifiers_are_given_the_lanes_allow_list(self):
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        unavailable = ["SendMessage", "ListAgents", "Agent", "Skill", "ToolSearch", "FutureTool",
                       "TaskCreate", "TaskGet", "TaskList", "TaskUpdate"]
        s["lanes"]["a"]["allow"] = ["Bash(pnpm test:*)", "WebFetch(domain:docs.python.org)", "WebSearch", "Monitor",
                                    *unavailable]
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assert_worker_tools(argv, "WebFetch", "WebSearch")
        worker = self.allowed_by(argv)
        s["lanes"]["a"]["allow"].append("WebFetch")  # saved before it was refused: left out of the run
        self.desk.settings_path.write_text(json.dumps(s))
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        self.settle(Dispatcher(self.desk), self.desk.meta(tid)["verify"])
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assert_worker_tools(argv, "WebFetch", "WebSearch")
        self.assertIn("checking another worker's finished task", argv[argv.index("--append-system-prompt") + 1])
        verifier = self.allowed_by(argv)
        for allowed in (worker, verifier):
            self.assertFalse(set(unavailable).intersection(allowed))
            self.assertNotIn("Monitor", allowed)  # available for commands, never a blanket connection grant
            for r in ("Bash(pnpm test:*)", "WebFetch(domain:docs.python.org)", "WebSearch"):
                self.assertIn(r, allowed)
        self.assertNotIn("WebFetch", verifier)

    def test_workers_and_verifiers_are_told_the_lanes_setup_and_check_as_hansa_runs_them(self):
        from hansa import run
        seen = self.tmp / "argv.jsonl"
        key = "sk-registry-0123456789abcdef"
        self.desk.secrets_dir.mkdir(parents=True, exist_ok=True)
        (self.desk.secrets_dir / "registry.key").write_text(key)
        setup, check = f"echo installing --token {key}", "test -f hello.txt && echo 'tests  pass'"
        s = self.desk.settings()
        s["lanes"]["a"].update(env={"FAKE_SHOW_ARGV": str(seen)}, setup=setup, check=check)
        self.assertEqual(self.desk.save_settings(s), [])

        def prompts(verdict=None):
            tid = self.desk.new_task("Add hello.txt")
            m = self.settle(Dispatcher(self.desk), tid)
            self.assertEqual((m["state"], m["check"]["command"]), ("done", self.desk.settings()["lanes"]["a"]["check"]), m)
            if verdict is not None:
                self.desk.change(tid, lambda m: {"check": {**m["check"], "ok": verdict}})
            with contextlib.redirect_stdout(io.StringIO()):
                main(["--desk", str(self.desk.root), "verify", tid])
            self.settle(Dispatcher(self.desk), self.desk.meta(tid)["verify"])
            return [a[a.index("--append-system-prompt") + 1] for a in map(json.loads, seen.read_text().splitlines()[-2:])]
        task, verify = prompts()
        hidden = "`echo installing --token [key of registry]`"
        for prompt in (task, verify):
            self.assertIn(f"hansa ran the lane's setup in this worktree: {hidden}", prompt)
            self.assertIn(f"`{check}`", prompt)  # as run, its two spaces too
            self.assertNotIn(key, prompt)
        self.assertIn(f"After you end, hansa runs the lane's check here, in the same sandbox, and judges the task by it: `{check}`", task)
        self.assertIn("checking another worker's finished task", verify)
        self.assertIn(f"`{check}` The task's own run of it passed. You may run the same command yourself.", verify)
        self.assertNotIn("After you end, hansa runs", verify)  # a verification is never checked
        self.assertIn("The task's own run of it failed.", prompts(verdict=False)[1])

        lane = {"check": "make test"}  # a check of another lane, or one changed since: hansa does not know how it went
        other = self.desk.new_task("Done elsewhere")
        verify = {"kind": "verify", "parent": other}
        self.desk.update(other, lane="a", check={"command": "make other", "ok": True})
        note = run.around_note(self.desk, lane, verify, "a")
        self.assertIn("`make test` You may run", note)
        self.desk.update(other, check={"command": "make test", "ok": True})
        self.assertIn("`make test` The task's own run of it passed.", run.around_note(self.desk, lane, verify, "a"))
        # the same text on another lane ran under that lane's env and sandbox: no result of it here
        self.assertIn("`make test` You may run", run.around_note(self.desk, lane, verify, "b"))
        self.assertNotIn("own run", run.around_note(self.desk, lane, {"kind": "verify", "parent": "t9999"}, "a"))
        self.assertNotIn("setup", note)
        # a check that could not run is the machine's problem: the verifier does not read that it failed
        self.desk.update(other, check={"command": "make test", "ok": None, "could_not_run": True})
        self.assertIn("`make test` hansa could not run it for the task itself. You may run",
                      run.around_note(self.desk, lane, verify, "a"))
        for record in ({"command": "make test"}, {"command": "make test", "ok": None}):  # no result known: none said
            self.desk.update(other, check=record)
            self.assertIn("`make test` You may run", run.around_note(self.desk, lane, verify, "a"))

        long = "echo " + "x" * 700 + key  # a long command is given whole, its keys hidden
        note = run.around_note(self.desk, {"check": long}, {})
        self.assertIn(f"`echo {'x' * 700}[key of registry]`\n", note)
        self.assertEqual(note.count(key[:6]), 0)
        folder = self.tmp / "run-folder"  # a very long one, whole in a file in the run's folder: no key there either
        folder.mkdir()
        note = run.around_note(self.desk, {"check": "echo " + "x" * run.COMMAND_SHOWN + key}, {}, "a", str(folder))
        self.assertEqual((folder / "lane-check-command.txt").read_text(),
                         f"echo {'x' * run.COMMAND_SHOWN}[key of registry]\n")
        self.assertEqual(note.count(key[:6]), 0)

        s = self.desk.settings()  # a lane without a check says so, in one line
        s["lanes"]["a"].update(setup="", check="")
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt again")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        self.settle(Dispatcher(self.desk), self.desk.meta(tid)["verify"])
        for a in map(json.loads, seen.read_text().splitlines()[-2:]):
            prompt = a[a.index("--append-system-prompt") + 1]
            self.assertIn("- This lane has no check command: hansa runs nothing here after you end.\n", prompt)
            self.assertNotIn("lane's setup", prompt)

    def test_worker_and_verifier_read_rules_close_the_desk_and_other_runs_folders_but_their_own(self):
        from hansa import run
        closed, _ = self.fenced_runs()  # WORKER_TMP_ROOT and the system's temporary folder are the test's own
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        wt = self.desk.worktrees_dir / "a"
        for kind in ("work", "verify"):
            tid = self.desk.new_task(f"A {kind} run", lane="a", kind=kind)
            proc = run.start(self.desk, tid, "a", "claude")
            self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
            self.addCleanup(lambda p=proc: p.kill() if p.poll() is None else None)
            self.assertEqual(proc.wait(timeout=60), 0, (self.desk.raw_dir(tid) / "run.err").read_text())
            rules = self.denied_by(json.loads(seen.read_text().splitlines()[-1]))
            mine = self.desk.meta(tid)["worker_tmp"]
            for path in [*closed, self.desk.worktrees_dir / "b", self.desk.tasks_dir / tid / "task.md"]:
                for spelling in dict.fromkeys([str(path), os.path.realpath(path)]):
                    with self.subTest(kind=kind, path=spelling):
                        self.assertTrue(self.read_ruled(rules, spelling), rules)
            for path in (wt, wt / "README.md", self.desk.given / "worktrees" / "a" / "README.md", Path(mine),
                         Path(mine) / "attach" / "f", self.repo / ".git" / "HEAD"):
                for spelling in dict.fromkeys([str(path), os.path.realpath(path)]):
                    with self.subTest(kind=kind, path=spelling):
                        self.assertFalse(self.read_ruled(rules, spelling), rules)

    def test_claude_read_rules_match_sandbox_denials_for_workers_and_verifiers(self):
        from hansa import run, run_sandbox, up
        from hansa.desk import HOME_STARTS, argv_rules_problem
        seen, home = self.tmp / "argv.jsonl", self.tmp / "account"
        # The launch and the expected fence must see the same run folders during parallel checks.
        worker_tmp, system_tmp = self.tmp / "runs", self.tmp / "system-tmp"
        other_runs = [root / "hansa-other" / "private.txt" for root in (worker_tmp, system_tmp)]
        s = self.codex_settings()
        active, other = self.tmp / "active provider", self.tmp / "other provider"
        s["providers"]["claude"]["config_dir"] = str(active)
        s["providers"]["other"] = {"kind": "subscription", "model": "opus", "config_dir": str(other)}
        principal = self.tmp / "private data"
        s["workers_may_not_read"] = [str(principal)]
        lane = s["lanes"]["a"]
        lane["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        closed = [up.desks_file().parent / "beside.txt", home / ".npmrc", home / ".claude" / "settings.json",
                  other / "settings.json", Path(s["providers"]["codex"]["codex_home"]) / "config.toml",
                  active / "settings.json", principal]
        for path in [*closed, *other_runs, *(home / name for name in HOME_STARTS[0][1])]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic data\n")
        projects = active / "projects"
        project = projects / "fixture-project"
        private_files = {
            "fixture-index.json": "*.json",
            "fixture-project/earlier-session.jsonl": "*/*.jsonl",
            "fixture-project/earlier-session.jsonl.superseded-1": "*/*.jsonl.*",
            "fixture-project/sessions-index.json": "*/*.json",
            "fixture-project/earlier-session.precompact.json.tmp.1": "*/*.json.*",
            "fixture-project/earlier-session.cast": "*/*.cast",
            "fixture-project/earlier-session/custom-title.json": "*/*/*.json*",
            "fixture-project/earlier-session/1700000000000.cast": "*/*/*.cast",
            "fixture-project/earlier-session/skill-proposal.md": "*/*/*.md",
        }
        private_folders = {
            "fixture-project/memory": "*/memory",
            "fixture-project/tiny_memory": "*/tiny_memory",
            "fixture-project/bagel": "*/bagel",
            "fixture-project/cloud-snapshots": "*/cloud-snapshots",
            "fixture-project/connector-downloads": "*/connector-downloads",
            "fixture-project/.session-aliases": "*/.session-aliases",
            "fixture-project/earlier-session/subagents": "*/*/subagents",
            "fixture-project/earlier-session/workflows": "*/*/workflows",
            "fixture-project/earlier-session/remote-agents": "*/*/remote-agents",
            "fixture-project/earlier-session/mcp-tasks": "*/*/mcp-tasks",
        }
        previous = project / "earlier-session" / "tool-results" / "previous.txt"
        other_output = projects / "another-project" / "older-session" / "tool-results" / "output.json"
        private = [*(projects / name for name in private_files),
                   *(projects / name / "nested" / "fixture.jsonl" for name in private_folders)]
        for path in [*private, previous, other_output]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic data\n")
        coordinator = self.tmp / "coordinator folder"
        coordinator.mkdir()
        self.record_folder(coordinator)
        with as_home(home), unittest.mock.patch.object(run_sandbox, "WORKER_TMP_ROOT", str(worker_tmp)), \
                unittest.mock.patch.object(tempfile, "tempdir", str(system_tmp)):
            self.assertEqual(self.desk.save_settings(s), [])
            for kind, allow in (("work", "Read(//Users/**)"), ("verify", "Read")):
                with self.subTest(kind=kind, allow=allow):
                    lane["allow"] = [allow]
                    self.assertEqual(self.desk.save_settings(s), [])
                    tid = self.desk.new_task("Read fence", lane="a", kind=kind)
                    proc = run.start(self.desk, tid, "a", "claude")
                    self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
                    self.assertEqual(proc.wait(timeout=60), 0)
                    argv = json.loads(seen.read_text().splitlines()[-1])
                    wt = Path(self.desk.meta(tid)["worktree"])
                    tmp = self.desk.meta(tid)["worker_tmp"]
                    sid = argv[argv.index("--session-id") + 1]
                    rules = [r for r in self.denied_by(argv) if r.startswith("Read(")]
                    self.assertIn(allow, self.allowed_by(argv))
                    self.assertEqual(argv_rules_problem(argv), "")
                    self.assertIn(f"Read(//{str(principal).lstrip('/')}/**)", rules)
                    fs = self.sandbox_of(argv)["filesystem"]
                    fence, _ = run.desk_fence(self.desk, wt, [tmp], [])
                    shared = set(fs["denyRead"]) - set(fence)
                    self.assertTrue(set(run.full_paths([active])).issubset(shared))
                    shared.difference_update(run.full_paths([active]))
                    self.assertCountEqual(rules, set([
                        *run.no_read_rules([*shared, active / "settings.json"]),
                        *run.desk_fence_rules(self.desk, wt, tmp),
                        *(f"Read(//{path.lstrip('/')}/{pattern})" for path in run.full_paths([projects])
                          for pattern in [*private_files.values(), *private_folders.values(),
                                          *(f"{p}/**" for p in private_folders.values())]),
                    ]))
                    late_transcript = projects / f"new-project-{kind}" / f"{sid}.jsonl"
                    late_transcript.parent.mkdir()
                    late_transcript.write_text("synthetic transcript\n")
                    for path in run.full_paths([*closed, *other_runs, *private, *(projects / n for n in private_folders),
                                                late_transcript]):
                        self.assertTrue(self.read_ruled(rules, path), path)
                    for path in run.full_paths([wt / "README.md", Path(tmp) / "mine.txt", previous, other_output,
                                                project / sid / "tool-results" / "output.txt"]):
                        self.assertFalse(self.read_ruled(rules, path), path)
                    with tempfile.NamedTemporaryFile(dir=active, prefix="new-top-level-") as late:
                        for path in run.full_paths([late.name]):
                            self.assertFalse(self.read_ruled(rules, path), path)
                    self.assertFalse(self.read_open(fs, project / sid / "tool-results" / "output.txt"))

    def test_shell_startup_files_are_kept_from_workers_and_verifiers(self):
        from hansa import run
        from hansa.desk import HOME_STARTS
        from contrib.codex.tests.codexkit import shim
        home, seen = self.tmp / "shell-home", self.tmp / "argv.jsonl"
        for name in HOME_STARTS[0][1]:
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("export EXAMPLE=value\n")
        settings = self.desk.settings()
        settings["lanes"]["a"].update(setup="true", check="true", merge_check="true", env={"FAKE_SHOW_ARGV": str(seen)})
        self.assertEqual(self.desk.save_settings(settings), [])
        with unittest.mock.patch("hansa.desk.account_home", return_value=str(home)), \
                unittest.mock.patch("hansa.run_sandbox.account_home", return_value=str(home)):
            worker_tid = tid = self.desk.new_task("Add hello.txt")
            for role in ("worker", "verifier"):
                if role == "verifier":
                    self.hansa("verify", tid)
                    tid = self.desk.meta(tid)["verify"]
                meta = self.settle(Dispatcher(self.desk), tid)
                self.assertEqual(meta["state"], "done", meta)
                argv = json.loads(seen.read_text().splitlines()[-1])
                box, rules = self.sandbox_of(argv), self.denied_by(argv)
                codex = shim.srt_settings({"sandbox": box}, meta["worktree"], str(self.tmp / "codex-tmp"),
                                          str(self.tmp / "codex-home"))["filesystem"]
                for path in run.full_paths(home / name for name in HOME_STARTS[0][1]):
                    self.assertIn(path, box["filesystem"]["denyRead"], role)
                    self.assertIn(f"Read(//{path.lstrip('/')})", rules, role)
                    self.assertIn(f"Read(//{path.lstrip('/')}/**)", rules, role)
                    self.assertIn(path, codex["denyRead"], role)
            self.hansa("merge", worker_tid)
            self.assertEqual(self.settle_merge(Dispatcher(self.desk), worker_tid)["state"], "merged")
            calls = self.srt_calls()
            self.assertTrue(calls)
            for call in calls:
                for name in HOME_STARTS[0][1]:
                    self.assertIn(str(home / name), call["settings"]["filesystem"]["denyRead"])

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------

    def test_a_follow_up_is_not_given_a_blocked_verifications_report(self):
        mark = "MARK" + uuid.uuid4().hex[:12]
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        vid = self.desk.new_task("Verify it", kind="verify", parent=tid, lane="a")
        self.desk.update(vid, state="blocked", verdict="", finished=time.time())
        (self.desk.tasks_dir / vid / "result.md").write_text(f"report {mark}\n")
        self.desk.update(tid, verify=vid)
        new = self.hansa("retry", tid, "Carry on").split()[0]
        text = (self.desk.tasks_dir / new / "task.md").read_text()
        self.assertNotIn(mark, text)
        self.assertNotIn(f"The report of {vid}", text)

    def test_a_follow_up_never_goes_on_in_a_blocked_tasks_conversation(self):
        from hansa import run
        m, _, _ = self.blocked_run(Dispatcher(self.desk), "work", "start", self.SAFETY_SHAPES[0][1])
        tid = self.desk.new_task("Carry on", parent=m["id"], lane="a", start_from=m["run_start"]["commit"])
        said = run.continuation(self.desk, self.desk.meta(tid), "a", "mimo",
                                self.desk.settings()["providers"]["mimo"], "mimo-x")
        self.assertEqual(said, {"new": "the earlier task is blocked: its provider's safety check stopped it"})

    def test_a_task_whose_verification_is_blocked(self):
        from hansa import run
        d = Dispatcher(self.desk)
        f = self.safety_lane("start", {})
        tid = self.desk.new_task("Add hello.txt")
        t = self.settle(d, tid)
        self.assertEqual((t["state"], t["provider"]), ("done", "mimo"), t)
        mark = "MARK" + uuid.uuid4().hex[:12]
        f.write_text(json.dumps({"at": "start", "shape": self.SAFETY_SHAPES[5][1], "mark": mark, "git": True}))
        vid = self.hansa("verify", tid).split()[0]
        v = self.settle(d, vid)
        self.assertEqual(v["state"], "blocked", v)
        n = v["blocked"]["todo"]
        self.plant_marks(vid, mark)
        held = self.outputs(("show", tid), ("show", tid, "--full"), ("show", vid), ("show", vid, "--report"),
                            ("merge", tid), ("merge", tid, "--despite-check"), ("verify", tid),
                            ("verify", tid, "--lane", "a"), ("wait", vid), ("status",))
        post = notify.task_line(self.desk, self.desk.meta(vid))
        self.assert_nothing_of([mark], {" ".join(k): x for k, x in held.items()} | {"post": post}, vid)
        self.assertIn(f"its verification {vid} is blocked: its provider's safety check stopped it; to-do #{n} is open",
                      held[("show", tid)])
        self.assertIn(f"next: tell the principal about to-do #{n}", held[("show", tid)])
        self.assertIn(f"verification of: {tid}", held[("show", vid)])
        self.assertEqual(held[("show", vid)], held[("show", vid, "--report")])
        for args in (("merge", tid), ("merge", tid, "--despite-check"), ("verify", tid), ("verify", tid, "--lane", "a")):
            self.assertIn(f"verification {vid} is held for the principal", held[args], args)
            self.assertIn(f"to-do #{n}", held[args], args)
        self.assertEqual(post, f"{vid}, the verification of {tid}, blocked: its provider's safety check stopped it · "
                               f"to-do #{n} is open for the principal: tell them · do not retry it or look for its output")
        self.assertIn(f"{vid}, the verification of {tid}, Verify {tid}", held[("status",)])
        self.assertEqual([x["id"] for x in self.desk.tasks()], [tid, vid])
        # once its to-do is closed: verified again in a new conversation, given nothing of it
        self.hansa("ask", "--close", str(n), "Verify it on another provider")
        self.assertIn(f"to-do #{n} closed: Verify it on another provider", self.hansa("show", tid))
        f.unlink(missing_ok=True)  # the safety check stops once (it is renamed then)
        again = self.hansa("verify", tid).split()[0]
        self.assertNotEqual(again, vid)
        text = (self.desk.tasks_dir / again / "task.md").read_text()
        self.assertNotIn(mark, text)
        self.assertNotIn(vid, text)
        self.assertEqual(run.earlier_verifications(self.desk, self.desk.meta(again)), [])
        self.assertIn(f"still verifying {tid}", self.refused("merge", tid))  # the usual rules
        self.hansa("cancel", again)
        # a follow-up to the task carries its own report and nothing of the blocked verification
        new = self.hansa("retry", tid, "Carry on").split()[0]
        text = (self.desk.tasks_dir / new / "task.md").read_text()
        self.assertIn("The earlier task's report", text)
        self.assertNotIn(mark, text)
        self.assertNotIn(f"The report of {vid}", text)

    def test_a_blocked_verification_leaves_status_after_its_parent_and_todo_close(self):
        from hansa.run import open_blocked_todo
        for action, todo_first in (("close", False), ("close", True), ("merge", True)):
            with self.subTest(parent=action, todo_first=todo_first):
                tid = self.done_with() if action == "merge" else self.desk.new_task("Parent", state="done", lane="a")
                vid = self.desk.new_task("Verification", kind="verify", lane="a", parent=tid, state="blocked",
                                         blocked={"reason": "safety"})
                self.desk.update(tid, verify=vid, verification_blocked=vid)
                open_blocked_todo(self.desk, vid)
                todo = str(self.desk.meta(vid)["blocked"]["todo"])
                if todo_first:
                    self.hansa("ask", "--close", todo, "Proceed")
                    self.assertIn(f"next: hansa verify {tid}", self.hansa("status"))

                asks = self.desk.asks()
                self.hansa(action, tid)
                self.assertEqual(self.desk.asks(), asks)
                if not todo_first:
                    self.assertIn(vid, self.hansa("status"))
                    self.hansa("ask", "--close", todo, "Proceed")
                self.assertNotIn(vid, self.hansa("status"))
                v = self.desk.meta(vid)
                ending = "merged" if action == "merge" else "cancelled"
                self.assertEqual((v["state"], v.get("closed")), ("blocked", f"closed: {tid} was {ending}"))

    def test_a_blocked_verifications_conversation_is_never_gone_on_in(self):
        from hansa import run
        d = Dispatcher(self.desk)
        m, _, parent = self.blocked_run(d, "verify", "start", self.SAFETY_SHAPES[0][1])
        self.desk.update(parent, verify=None)
        again = self.desk.new_task("Verify the badge again", kind="verify", lane="a", parent=parent)
        self.assertEqual(run.earlier_verifications(self.desk, self.desk.meta(again)), [])
        # and a follow-up never goes on in a blocked task's conversation
        tid = self.desk.new_task("Carry on", parent=m["id"], lane="a", start_from=m["run_start"]["commit"])
        said = run.continuation(self.desk, self.desk.meta(tid), "a", "mimo",
                                self.desk.settings()["providers"]["mimo"], "mimo-x")
        self.assertIn("blocked", said["new"])

    def test_close_of_a_failed_verification_leaves_the_task_it_checked_as_it_was(self):
        tid = self.desk.new_task("Merged task")
        vid = self.desk.new_task("Its verification", kind="verify", parent=tid, lane="a")
        self.desk.update(tid, state="merged", verify=vid)
        self.desk.update(vid, state="failed", error=self.FAILURES["error"])
        self.assertIn(vid, self.hansa("status"))
        before = (self.desk.tasks_dir / tid / "meta.json").read_bytes()
        said = self.hansa("close", vid)
        self.assertIn(f"{vid} had failed", said)
        self.assertIn("now closed", said)
        self.assertEqual((self.desk.tasks_dir / tid / "meta.json").read_bytes(), before)
        v = self.desk.meta(vid)
        self.assertEqual((v["state"], v["error"]), ("failed", self.FAILURES["error"]))
        shown = self.hansa("show", vid)
        self.assertIn("closed", shown)
        self.assertIn(self.FAILURES["error"], shown)
        self.assertNotIn("next:", shown)
        self.assertNotIn(vid, self.hansa("status"))
        self.assertEqual(json.loads(self.hansa("status", "--json"))["failed_count"], 0)
        self.assertEqual([e["task"] for e in self.events("verification_closed")], [vid])

    def test_retry_of_a_closed_failed_task_goes_as_for_a_task_closed_from_review(self):
        replies = []
        for ending in ("failed", "done"):
            tid = self.desk.new_task("Earlier " + ending, lane="a")
            self.desk.update(tid, state=ending, error="error: no" if ending == "failed" else "")
            self.hansa("close", tid)
            follow = self.hansa("retry", tid, "Try again").split()[0]
            m = self.desk.meta(tid)
            self.assertEqual((m["state"], m["replaced_by"], m["ended_as"]), ("replaced", follow, "cancelled"))
            self.assertIn(f"Follow-up to {tid} (cancelled)", (self.desk.tasks_dir / follow / "task.md").read_text())
            reply = self.hansa("cancel", follow)
            self.assertIn(f"{follow} cancelled", reply)
            self.assertIn(f"{tid} restored to closed", reply)
            replies.append(self.desk.meta(tid)["state"])
        self.assertEqual(replies, ["cancelled", "cancelled"])

    def test_verifier_lists_demands_before_running(self):
        from hansa.run import VERIFY_TASK
        self.assertEqual(re.findall(r"^(\d+)\. ", VERIFY_TASK, re.M), ["1", "2", "3", "4"])
        first, rest = " ".join(VERIFY_TASK.split()).split("2. Then run.")
        for words in ("1. Before you run anything, list what the task asked for",
                      "its own text and, for a follow-up, this round's note, not from the worker's report",
                      "Find each in the change: done, done in part, not done, or done another way",
                      "Then read the report", "what it leaves out or calls done that is not"):
            self.assertIn(words, first)
        self.assertIn("3. Read the code", rest)
        self.assertIn("4. For text or documentation", rest)

    def test_disclosed_omissions_still_fail_verification(self):
        from hansa.run import VERIFY_END
        text = " ".join(VERIFY_END.split())
        self.assertIn('Say "does not hold" when any of these is true: - In ordinary use, '
                      'something the task asked for is missing or does not hold', text)
        self.assertIn("that the worker's report says so changes nothing, unless the task or a later note allows it",
                      text)

    def test_verifier_judges_the_rest_of_a_faulty_task(self):
        from hansa.run import VERIFY_END
        text = " ".join(VERIFY_END.split())
        for words in ("Judge by what you saw when you ran it", "not by the verdict you think is expected",
                      "takes back one demand of the task takes back that one only", "When the task's own text is wrong",
                      "two of its demands cannot both hold", "say so at the top of your report",
                      "judge the rest", "If nothing else is against the change, end with `VERDICT: unsure`"):
            self.assertIn(words, text)

    def test_verifier_allows_omissions_for_real_faults_including_data_loss(self):
        from hansa.run import PROTOCOL, VERIFY_END
        faults = ("it says something about the code that is not so, two of its demands cannot both hold, "
                  "or it would lose data or break what works")
        for prompt in (PROTOCOL, VERIFY_END):
            self.assertIn(faults, " ".join(prompt.split()))
        self.assertIn("If the fault is real, the part the worker left out because of it does not count against "
                      "the change", " ".join(VERIFY_END.split()))

    def test_the_verification_tells_tests_for_a_defect_from_coverage_tests(self):
        from hansa.run import VERIFY_END, VERIFY_TASK
        text = " ".join((VERIFY_TASK + VERIFY_END).split())  # the verifier's instructions, before and after the task
        for words in ("Each defect the task names", "a test that fails with the code undone",
                      "behaviour that already worked (coverage)", "may pass either way",
                      "whether it tests what its name says", "name promises one case and tests another",
                      "coverage or not", "undo each part the task asks for, in turn",
                      "run only the tests it adds or changes, selected by name",
                      "one test, a class, or a name pattern, as the project's test runner allows",
                      "not their whole file or suite",
                      "run only the tests that concern that part, selected the same way",
                      "each part no test fails without", "each part no test watches",
                      "Run the project's whole check at most once, at the end, and only if you need to"):
            self.assertIn(words, text)
        self.assertIn("VERDICT: does not hold", text)

    def test_retry_replaces_the_original(self):
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        main(["--desk", str(self.desk.root), "retry", m["id"], "also", "add", "a", "second", "line"])
        old = self.desk.meta(m["id"])
        self.assertEqual(old["state"], "replaced")
        self.assertNotIn(m["id"], [r["id"] for r in views.status(self.desk)["review"]])
        self.assertEqual(self.desk.meta(old["replaced_by"])["parent"], m["id"])

    def test_retry_records_queued_cancel_reopens_the_verification(self):
        tid = self.desk.new_task("Add hello.txt", lane="a")
        vid = self.ended(tid, "done", "Earlier report", "holds", "Verification report")
        follow = self.hansa("retry", tid, "wrong note").split()[0]
        self.assertIn("replaced", self.desk.meta(vid)["closed"])
        self.hansa("cancel", follow)
        self.assertFalse(self.desk.meta(vid).get("closed"))
        self.assertIn(f"next: hansa merge {tid}", self.hansa("show", vid))

    def test_retry_names_the_queued_verification_and_keeps_its_lane_in_the_command(self):
        d, tid = self.verify_lane_task()
        self.hansa("lane", "add", "b", "--like", "a")
        self.add_verify_lane("first-look", "b")
        self.add_verify_lane("second-look", "a", "b")
        vid = self.assert_verifies_on(tid, "second-look")
        self.assertEqual(self.desk.meta(vid)["state"], "queued")

        out = self.hansa("retry", tid, "Change the badge", "--lane", "b")
        follow = out.split()[0]
        v = self.desk.meta(vid)
        self.assertEqual((v["state"], v["error"]), ("cancelled", f"closed: {tid} was replaced by {follow}"))
        self.assertEqual(len(out.splitlines()), 2, out)
        notice = out.splitlines()[1]
        for words in (f"Verification {vid} on lane second-look was stopped", "work the follow-up replaces",
                      f"hansa verify {follow} --lane second-look", f"once {follow} ends"):
            self.assertIn(words, notice)

        self.assertEqual(self.settle(d, follow)["state"], "done")
        self.hansa("verify", follow)
        plain = self.desk.meta(follow)["verify"]
        self.assertEqual(self.desk.meta(plain)["lane"], "first-look")
        self.hansa("cancel", plain)
        self.hansa("verify", follow, "--lane", "second-look")
        asked_again = self.desk.meta(follow)["verify"]
        self.assertEqual(self.desk.meta(asked_again)["lane"], "second-look")

    def test_retry_names_the_running_verification_without_a_flag_for_the_default_lane(self):
        d, tid = self.verify_lane_task()
        self.add_verify_lane("first-look")
        self.add_verify_lane("second-look")
        ready = self.tmp / "verification-ready"
        s = self.desk.settings()
        s["lanes"]["first-look"]["env"] = {"FAKE_SEE_TMP": str(ready), "FAKE_TMP_WAIT": "60"}
        self.assertEqual(self.desk.save_settings(s), [])
        vid = self.assert_verifies_on(tid, "first-look")
        until(self, ready.exists, timeout=30, tick=d.tick, desks=(self.desk,))
        self.assertEqual(self.desk.meta(vid)["state"], "running")
        self.hansa("pause")

        out = self.hansa("retry", tid, "Change the badge")
        follow = out.split()[0]
        v = self.settle(d, vid)
        self.assertEqual((v["state"], v["error"], v["closed"]),
                         ("cancelled", "cancelled", f"closed: {tid} was replaced by {follow}"))
        self.assertEqual(len(out.splitlines()), 2, out)
        notice = out.splitlines()[1]
        for words in (f"Verification {vid} on lane first-look was stopped", "work the follow-up replaces",
                      f"hansa verify {follow} once {follow} ends"):
            self.assertIn(words, notice)

    def test_retry_leaves_output_unchanged_for_an_ended_verification_but_names_its_replacement(self):
        _, tid = self.verify_lane_task()
        ended = self.ended(tid, "done", "Earlier report", "holds", "Verification report")
        out = self.hansa("retry", tid, "Change the badge")
        follow = out.split()[0]
        self.assertEqual(out, f"{follow} queued as a follow-up to {tid}\n")
        v = self.desk.meta(ended)
        self.assertEqual((v["state"], v["verdict"]), ("done", "holds"))

        self.hansa("cancel", follow)
        vid = self.assert_verifies_on(tid, "a", automatic=False)
        out = self.hansa("retry", tid, "Change the badge")
        follow = out.split()[0]
        self.assertEqual(len(out.splitlines()), 2, out)
        notice = out.splitlines()[1]
        self.assertIn(f"Verification {vid} on lane a was stopped", notice)
        self.assertIn(f"hansa verify {follow} once {follow} ends", notice)
        self.assertNotIn(ended, notice)

    def test_retry_stops_a_running_verification_with_its_reason_and_no_claim_of_a_verdict(self):
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt", lane="a")
        self.settle(d, tid)
        ready = self.tmp / "verification-ready"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SEE_TMP": str(ready), "FAKE_TMP_WAIT": "60"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("verify", tid)
        vid = self.desk.meta(tid)["verify"]
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            d.tick()
            time.sleep(0.05)
        self.assertTrue(ready.exists(), "verification worker did not become ready")
        self.assertEqual(self.desk.meta(vid)["state"], "running")
        self.hansa("pause")  # let cancellation finish without starting the follow-up
        new = self.hansa("retry", tid, "Change the badge").split()[0]
        v = self.settle(d, vid)
        self.assertEqual(v["state"], "cancelled")
        shown = self.hansa("show", vid)
        for part in (tid, new, "replaced"):
            self.assertIn(part, shown)
            self.assertIn(part, v.get("closed", "") + v.get("error", ""))
        text = (self.desk.tasks_dir / new / "task.md").read_text()
        for part in (vid, "stopped before a verdict"):
            self.assertIn(part, text)
        self.assertNotIn(f"verified by {vid}", text)
        self.desk.update(new, state="done")
        _, later = self.follow_up(new, "One more change")
        self.assertIn("stopped before a verdict", later)
        self.assertNotIn(f"verified by {vid}", later)

    def test_retry_records_machine_failure_keeps_start_and_report(self):
        from hansa import run
        d = Dispatcher(self.desk)
        first = self.desk.new_task("Add hello.txt", lane="a")
        earlier = self.settle(d, first)
        report = (self.desk.tasks_dir / first / "result.md").read_text().strip()
        vid = self.ended(first, "done", report, "holds", "The earlier work was verified.")
        follow = self.hansa("retry", first, "Add second.txt").split()[0]
        self.assertIn("was replaced", self.desk.meta(vid)["closed"])
        # A real dispatch reaches not_started, before a worktree or head exists.
        with unittest.mock.patch("hansa.run_workers.prepare", side_effect=run.SrtCannotRun("sandbox unavailable")):
            failed = self.settle(d, follow)
        self.assertEqual(failed["state"], "failed")
        self.assertTrue(failed["machine_problem"])
        self.assertFalse(failed.get("head"))
        self.assertIn(f"hansa retry {follow}", self.hansa("show", follow))
        last = self.hansa("retry", follow).split()[0]
        text = (self.desk.tasks_dir / last / "task.md").read_text()
        self.assertEqual(self.desk.meta(last).get("start_from"), earlier["head"])
        self.assertIn("You start from", text)
        self.assertIn(earlier["head"][:10], text)
        self.assertIn(report, text)
        self.assertIn(f"The report of {vid}, the verification of the earlier task", text)
        self.assertIn("its verdict: holds):\n"
                      + self.quoted(text, "The earlier work was verified.", f"the worker who verified it ({vid})"), text)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_HELLO": "second.txt"}
        self.assertEqual(self.desk.save_settings(s), [])
        finished = self.settle(d, last)
        self.assertEqual(finished["state"], "done", finished)
        self.assertEqual(self.git_out("show", f"{finished['head']}:hello.txt"), f"hello from {first}")
        self.assertEqual(self.git_out("show", f"{finished['head']}:second.txt"), f"hello from {last}")
        self.assertIn(f"run started from: earlier task's commit {earlier['head'][:12]}", self.hansa("show", last))

    def test_retry_records_machine_failure_quotes_earlier_standing_verification(self):
        from hansa import run
        d = Dispatcher(self.desk)
        first = self.desk.new_task("Add hello.txt", lane="a")
        self.settle(d, first)
        standing = self.ended(first, "done", "Earlier report", "does not hold", "The file needs a fix.")
        latest = self.ended(first, "done", "Earlier report", "unsure", "The later attempt could not tell.")
        follow = self.hansa("retry", first, "Fix the file").split()[0]
        self.assertIn("was replaced", self.desk.meta(latest)["closed"])
        with unittest.mock.patch("hansa.run_workers.prepare", side_effect=run.SrtCannotRun("sandbox unavailable")):
            failed = self.settle(d, follow)
        self.assertFalse(failed.get("head"))
        last = self.hansa("retry", follow).split()[0]
        text = (self.desk.tasks_dir / last / "task.md").read_text()
        self.assertIn(f"The report of {standing}, the verification of the earlier task", text)
        self.assertIn("its verdict: does not hold):\n"
                      + self.quoted(text, "The file needs a fix.", f"the worker who verified it ({standing})"), text)
        self.assertNotIn("The later attempt could not tell.", text)

    def test_retry_records_started_failure_and_cancel_keep_head(self):
        for ending in ("setup failed", "cancelled running"):
            with self.subTest(ending=ending):
                d = Dispatcher(self.desk)
                first = self.desk.new_task("Add hello.txt", lane="a")
                earlier = self.settle(d, first)
                follow = self.hansa("retry", first, "Continue").split()[0]
                ready, release = self.tmp / (follow + "-ready"), self.tmp / (follow + "-release")
                s = self.desk.settings()
                s["lanes"]["a"]["setup"] = "exit 3" if ending == "setup failed" else (
                    f"touch {shlex.quote(str(ready))}; "
                    f"while test ! -f {shlex.quote(str(release))}; do sleep 0.05; done")
                self.assertEqual(self.desk.save_settings(s), [])
                if ending == "cancelled running":
                    try:
                        deadline = time.time() + 30
                        while not ready.exists() and time.time() < deadline:
                            d.tick()
                            time.sleep(0.05)
                        self.assertTrue(ready.exists(), self.desk.meta(follow))
                        self.assertEqual(self.desk.meta(follow)["state"], "running")
                        self.hansa("cancel", follow)
                    finally:
                        release.touch()
                ended = self.settle(d, follow)
                self.assertEqual(ended["state"], "failed" if ending == "setup failed" else "cancelled")
                self.assertEqual(ended["head"], earlier["head"])
                self.assertEqual(self.desk.meta(first)["state"], "replaced")
                s["lanes"]["a"]["setup"] = ""
                self.assertEqual(self.desk.save_settings(s), [])
                last = self.hansa("retry", follow, "Continue").split()[0]
                self.assertEqual(self.desk.meta(last)["start_from"], ended["head"])
                self.assertEqual(self.settle(d, last)["state"], "done")

    def test_retry_records_closed_and_cancelled_replace_once(self):
        for ending in ("closed", "cancelled"):
            with self.subTest(ending=ending):
                first = self.desk.new_task("Earlier work", lane="a")
                if ending == "closed":
                    self.desk.update(first, state="done")
                    self.hansa("close", first)
                else:
                    self.hansa("cancel", first)
                follow = self.hansa("retry", first, "Try again").split()[0]
                before = len(self.desk.tasks())
                self.assertEqual(self.desk.meta(first)["state"], "replaced")
                self.assertEqual(self.desk.meta(first)["ended_as"], "cancelled")
                refused = self.refused("retry", first, "Try again")
                for word in (first, "already replaced", follow, "send that one back"):
                    self.assertIn(word, refused)
                self.assertEqual(len(self.desk.tasks()), before)

    def test_retry_records_dependency_uses_recorded_replacement(self):
        from hansa import after
        for ending in ("closed", "cancelled"):
            with self.subTest(ending=ending):
                first = self.desk.new_task("Earlier work", lane="a")
                dependent = self.hansa("add", "Needs earlier work", "--lane", "a", "--after", first).split()[0]
                if ending == "closed":
                    self.desk.update(first, state="done")
                    self.hansa("close", first)
                else:
                    self.hansa("cancel", first)
                follow = self.hansa("retry", first, "Finish it").split()[0]
                self.settle(Dispatcher(self.desk), follow)
                self.hansa("merge", follow)
                # Older desks can already hold two children. The saved replacement wins.
                self.desk.update(first, state="replaced", replaced_by=follow, ended_as="cancelled")
                stray = self.desk.new_task("Old duplicate retry", lane="a", parent=first, state="cancelled")
                self.assertEqual(after.pending(self.desk.meta(dependent), self.desk.tasks()), [])
                self.assertNotIn(stray, self.hansa("show", dependent))
                self.assertEqual(self.settle(Dispatcher(self.desk), dependent)["state"], "done")

    def test_retry_keeps_a_long_explicit_title_whole(self):
        title = self.LONG_RETRY_TITLE
        self.assertEqual(len(title), 96)
        self.hansa("add", "--lane", "a", "--title", title, "Add hello.txt")
        tid = self.desk.tasks()[-1]["id"]
        self.assertEqual(self.desk.meta(tid)["title"], title)
        self.desk.update(tid, state="done")
        retry, _ = self.follow_up(tid, "--fresh")
        self.assertEqual(self.desk.meta(retry)["title"], f"{title} (retry of {tid})")

    def test_retry_of_a_retry_names_only_the_latest_earlier_task(self):
        title = "Add hello.txt"
        tid = self.desk.new_task(title, lane="a")
        self.desk.update(tid, state="done")
        retry, _ = self.follow_up(tid)
        self.assertEqual(self.desk.meta(retry)["title"], f"{title} (retry of {tid})")
        self.desk.update(retry, state="done")
        third, _ = self.follow_up(retry)
        self.assertEqual(self.desk.meta(third)["title"], f"{title} (retry of {retry})")

    def test_retry_refuses_a_removed_or_recreated_own_lane_even_when_fresh_or_on_another_lane(self):
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt", lane="a"))
        self.ended(m["id"], "done", "Earlier report", "holds", "Verification report")
        self.hansa("lane", "add", "b", "--like", "a")
        s = self.desk.settings()
        own = s["lanes"].pop("a")
        self.assertEqual(self.desk.save_settings(s), [])
        for args in ((), ("--fresh",), ("--lane", "b")):
            with self.subTest(removed=True, args=args):
                suggestion = "hansa add --lane b" if args == ("--lane", "b") else "hansa add --lane L"
                self.assert_retry_lane_refused_unchanged(m["id"], args, ("no longer on the desk", suggestion))
        other = self.tmp / "other"
        sh("git", "clone", "-q", str(self.repo), str(other), cwd=self.tmp)
        s["lanes"]["a"] = {**own, "repo": str(other.resolve())}
        self.assertEqual(self.desk.save_settings(s), [])
        for args in ((), ("--fresh",), ("--lane", "b")):
            with self.subTest(removed=False, args=args):
                suggestion = "hansa add --lane b" if args == ("--lane", "b") else "hansa add --lane L"
                self.assert_retry_lane_refused_unchanged(m["id"], args, ("now on", str(other), str(self.repo), suggestion))

    def test_retry_lane_starts_a_failed_tasks_follow_up_while_its_own_lane_is_busy(self):
        self.hansa("lane", "add", "b", "--like", "a")
        failed = self.desk.new_task("Add hello.txt", lane="a")
        self.ended(failed, "failed", "Try again")
        ready, release = self.tmp / "busy-ready", self.tmp / "busy-release"
        gate = self.tmp / "gate.py"
        gate.write_text("from pathlib import Path\nimport time\n"
                        f"Path({str(ready)!r}).touch()\n"
                        f"while not Path({str(release)!r}).exists(): time.sleep(.05)\n")
        self.addCleanup(release.touch)
        s = self.desk.settings()
        s["concurrency"] = 2
        s["lanes"]["a"]["setup"] = f"{shlex.quote(sys.executable)} {shlex.quote(str(gate))}"
        self.assertEqual(self.desk.save_settings(s), [])
        busy = self.desk.new_task("Add hello.txt while busy", lane="a")
        d = Dispatcher(self.desk)
        try:
            deadline = time.monotonic() + 20
            while not ready.exists() and time.monotonic() < deadline:
                d.tick()
                time.sleep(.05)
            self.assertTrue(ready.exists(), self.desk.meta(busy))
            out = self.hansa("retry", failed, "--lane", "b", "carry on")
            follow = self.settle(d, out.split()[0])
            self.assertEqual((follow["state"], follow["lane"]), ("done", "b"), follow)
            self.assertEqual(self.desk.meta(busy)["state"], "running")
            self.assertFalse(release.exists())
        finally:
            release.touch()
            self.assertEqual(self.settle(d, busy)["state"], "done")

    def test_retry_without_a_lane_keeps_unassigned_cancelled_tasks_but_refuses_a_lane_override(self):
        self.hansa("lane", "add", "b", "--like", "a")
        tid = self.desk.new_task("Never started")
        self.hansa("cancel", tid)
        self.assert_retry_lane_refused_unchanged(tid, ("--lane", "b"), ("(none)", "hansa add --lane b"))
        retry = self.hansa("retry", tid, "carry on").split()[0]
        self.assertEqual((self.desk.meta(retry)["state"], self.desk.meta(retry)["lane"]), ("queued", ""))

    def test_retry_lane_accepts_legacy_records_and_compares_the_current_own_base(self):
        tid = self.desk.new_task("Legacy task", lane="a")
        self.ended(tid, "failed", "Earlier report")
        self.desk.change(tid, lambda m: {"repo": None})  # a record predating repository recording
        other = self.tmp / "other"
        sh("git", "clone", "-q", str(self.repo), str(other), cwd=self.tmp)
        sh("git", "branch", "dev", cwd=other)
        s = self.desk.settings()
        s["lanes"]["a"].update(repo=str(other.resolve()), base="dev")
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("lane", "add", "b", "--like", "a")
        out = self.hansa("retry", tid, "--lane", "b", "--fresh", "carry on")
        self.assertEqual(self.desk.meta(out.split()[0])["lane"], "b")

    def test_a_retry_gives_its_worker_the_latest_verification_report_whatever_its_verdict(self):
        d = Dispatcher(self.desk)
        tid = self.settle(d, self.desk.new_task("Add hello.txt"))["id"]
        main(["--desk", str(self.desk.root), "retry", tid, "no", "verification", "yet"])
        tid2 = self.desk.meta(tid)["replaced_by"]
        self.assertNotIn("verification", (self.desk.tasks_dir / tid2 / "task.md").read_text().split("---")[-1]
                         .replace("no verification yet", ""))
        tid = self.settle(d, tid2)["id"]
        for verdict in ("does not hold", "holds"):
            s = self.desk.settings()
            s["lanes"]["a"]["env"] = {"FAKE_VERDICT": verdict}
            self.assertEqual(self.desk.save_settings(s), [])
            with contextlib.redirect_stdout(io.StringIO()):
                main(["--desk", str(self.desk.root), "verify", tid])
            vid = self.desk.meta(tid)["verify"]
            self.assertEqual(self.settle(d, vid)["verdict"], verdict)
            s["lanes"]["a"]["env"] = {}
            self.assertEqual(self.desk.save_settings(s), [])
            vreport = (self.desk.tasks_dir / vid / "result.md").read_text().strip()
            self.assertGreater(len(vreport), 400)
            with contextlib.redirect_stdout(io.StringIO()):
                main(["--desk", str(self.desk.root), "retry", tid, "fix", "what", "it", "found"])
            new = self.desk.meta(tid)["replaced_by"]
            text = (self.desk.tasks_dir / new / "task.md").read_text()
            self.assertIn(f"The report of {vid}, the verification of the earlier task", text)
            self.assertIn(f"its verdict: {verdict}):\n"  # whole, marked as the verification's
                          + self.quoted(text, vreport, f"the worker who verified it ({vid})"), text)
            self.settle(d, new)
            tid = new

    def test_a_follow_up_with_update_or_from_the_previous_commit_is_built_the_same_way(self):
        d = Dispatcher(self.desk)
        tid = self.desk.new_task(self.ORIGINAL)
        m = self.settle(d, tid)
        self.assertEqual(m["state"], "done", m)
        new, text = self.follow_up(tid, "--update", "bring it up to date")
        self.assert_follow_up(new, text, [tid], "bring it up to date", [
            "The earlier task's report:\n"
            + self.quoted(text, "Added hello.txt. Checked it exists.", "the earlier task's worker"),
            f"\nYou start from the earlier task's last commit ({m['head'][:10]}), with main as it is now merged "
            f"into it."], [])
        m2 = self.settle(d, new)
        self.assertEqual(m2["state"], "done", m2)
        third, text = self.follow_up(new, "keep", "going")
        self.assert_follow_up(third, text, [tid, new], "keep going", [
            f"\nYou start from the earlier task's last commit ({m2['head'][:10]}).",
            f"\n- {new}: done, not verified; its note: \"bring it up to date\"; "], ["merged into it"])
        self.assertEqual(text.count("Added hello.txt. Checked it exists."), 1)  # the previous report only

    def test_a_follow_up_says_its_round_and_when_to_rethink_it(self):
        dnh = "does not hold"
        for verdicts, before, times in (([dnh], 0, None), ([dnh, dnh], 1, 2), (["holds", dnh], 0, None),
                                        ([None, dnh], 0, None), ([dnh, "holds"], 1, None),
                                        ([dnh, "holds", dnh], 1, 2), (["holds", "", dnh], 0, None),
                                        ([dnh, dnh, "holds"], 2, None), ([dnh, dnh, None], 2, None),
                                        ([dnh, dnh, dnh], 2, 3)):
            with self.subTest(verdicts):
                ids, vid = self.chain(verdicts)
                self.assertEqual(self.rounds_line(ids[-1]), [] if len(ids) == 1 else [
                    f"rounds: this is round {len(ids)}; earlier rounds, oldest first: {', '.join(ids[:-1])}; "
                    f"a verification judged {before} of them \"does not hold\""])
                self.assert_rethink(ids[-1], vid, times)
        # sent back all the same: true no longer, so said no longer; the new round counts all three
        new, _ = self.follow_up(ids[-1], "smaller")
        self.assert_rethink(ids[-1], vid, None)
        self.assertEqual(self.rounds_line(new), [f"rounds: this is round 4; earlier rounds, oldest first: "
                                                 f"{', '.join(ids)}; a verification judged 3 of them \"does not hold\""])
        self.assert_rethink(new, None, None)

    def test_a_verification_is_told_how_the_tasks_last_check_ended(self):
        d = Dispatcher(self.desk)
        for check, how in (("test -f README.md", "passed at {}"), ("false", "failed at {} (exit 1)"), ("", None)):
            with self.subTest(check=check):
                s = self.desk.settings()
                s["lanes"]["a"]["check"] = check
                self.assertEqual(self.desk.save_settings(s), [])
                m = self.settle(d, self.desk.new_task("Add hello.txt"))
                self.assertEqual(m["state"], "done", m)
                if how:  # started 23:59:30 and took 90 s: it ended at 00:01 the next day, not at its start's 23:59
                    self.desk.update(m["id"], check_started=time.mktime((2026, 3, 14, 23, 59, 30, 0, 0, -1)),
                                     check={**m["check"], "seconds": 90})
                with contextlib.redirect_stdout(io.StringIO()):
                    main(["--desk", str(self.desk.root), "verify", m["id"]])
                text = (self.desk.tasks_dir / self.desk.meta(m["id"])["verify"] / "task.md").read_text()
                if how:
                    said = (f"\nThe task's last check, which hansa ran on it: `{check}`. It {how.format('2026-03-15 00:01')}. "
                            f"The whole check need not be run again unless you need to.\n")
                else:
                    said = f"\nTask {m['id']} has no check: hansa ran none on it.\n"
                    self.assertNotIn("need not be run again", text)
                self.assertEqual(text.count(said), 1, text)
                self.assertLess(text.index(said), text.index(f"## Task {m['id']} as it was given"))

    def test_a_verification_of_a_follow_up_judges_the_original_and_this_rounds_note(self):
        from hansa.run import VERIFY_END, VERIFY_TASK
        d = Dispatcher(self.desk)
        phrases = ("This task is a follow-up", "original task together with this round's note",
                   "restates what still holds of earlier rounds' notes", "Where the two differ, the note stands",
                   "judge each of those asks against the whole change")
        for mode in (None, (), ("--fresh",)):
            with self.subTest(mode=mode):
                m = self.settle(d, self.desk.new_task("Add hello.txt"))
                self.assertEqual(m["state"], "done", m)
                self.assertNotIn("verify", m)  # the original asks have not been verified
                if mode is not None:
                    tid, _ = self.follow_up(m["id"], *mode, "Also add a second line")
                    m = self.settle(d, tid)
                    self.assertEqual(m["state"], "done", m)
                    self.assertTrue(m["parent"])
                tid = m["id"]
                self.hansa("verify", tid, "Check both lines")
                text = (self.desk.tasks_dir / self.desk.meta(tid)["verify"] / "task.md").read_text()
                task = (self.desk.tasks_dir / tid / "task.md").read_text().strip()
                report = (self.desk.tasks_dir / tid / "result.md").read_text().strip()
                prefix = (VERIFY_TASK.format(id=tid, base=m["base"][:12], head=m["head"][:12])
                          + f"\nTask {tid} has no check: hansa ran none on it.\n"
                          + "\nLook in particular at: Check both lines\n")
                suffix = (f"\n## Task {tid} as it was given\n{task}\n\n## The report of the worker who did it\n"
                          + self.quoted(text, report, "the worker who did it") + "\n\n" + VERIFY_END)
                if mode is None:
                    self.assertEqual(text, prefix + suffix)  # ordinary verification stays word for word
                    for phrase in phrases:
                        self.assertNotIn(phrase, text)
                else:
                    self.assertTrue(text.startswith(prefix), text)
                    self.assertTrue(text.endswith(suffix), text)
                    heading = text.index(f"## Task {tid} as it was given")
                    for phrase in phrases:
                        self.assertEqual(text.count(phrase), 1, text)
                        self.assertGreaterEqual(text.index(phrase), len(prefix))
                        self.assertLess(text.index(phrase), heading)

    def test_a_verification_quotes_its_workers_report_and_says_how_to_end_after_it(self):
        from hansa.run import VERIFY_END, VERIFY_TASK
        tid, text = self.verification_text(self.REPORT_LIKE_HANSA)
        m = self.desk.meta(tid)
        task = (self.desk.tasks_dir / tid / "task.md").read_text().strip()
        quote = self.quoted(text, self.REPORT_LIKE_HANSA, "the worker who did it")
        self.assertEqual(text, VERIFY_TASK.format(id=tid, base=m["base"][:12], head=m["head"][:12])
                         + f"\nTask {tid} has no check: hansa ran none on it.\n"
                         + f"\n## Task {tid} as it was given\n{task}\n\n## The report of the worker who did it\n"
                         + quote + "\n\n" + VERIFY_END)
        token = re.search(r"^BEGIN REPORT ([0-9a-f]{16})$", text, re.M)[1]
        self.assertNotIn(token, self.REPORT_LIKE_HANSA)
        self.assertEqual(text.count(token), 4)  # named once in the line before, then opened and closed
        self.assertEqual(text.count("## Your report and verdict\n"), 2)  # the worker's, quoted, and hansa's, last
        self.assertGreater(text.rindex("## Your report and verdict\n"), text.index(f"END REPORT {token}"))

    def test_a_verification_of_a_task_with_no_report_says_none_then_how_to_end(self):
        from hansa.run import VERIFY_END
        for report in (None, "  \n"):
            with self.subTest(report=report):
                _, text = self.verification_text(report)
                self.assertTrue(text.endswith("\n## The report of the worker who did it\n(none)\n\n" + VERIFY_END), text)
                self.assertNotIn("BEGIN REPORT", text)

    def test_a_follow_up_quotes_the_earlier_workers_and_verifications_reports(self):
        tid = self.desk.new_task(self.ORIGINAL, lane="a")
        vid = self.ended(tid, "done", self.REPORT_LIKE_HANSA, "does not hold", "It failed.\nVERDICT: does not hold")
        _, text = self.follow_up(tid, "fix it")
        worker = self.quoted(text, self.REPORT_LIKE_HANSA, "the earlier task's worker")
        verifier = self.quoted(text, "It failed.\nVERDICT: does not hold", f"the worker who verified it ({vid})")
        self.assertIn("\nThe earlier task's report:\n" + worker + "\n\nThe report of " + vid + ", the verification of "
                      "the earlier task (a worker who ran the change to see whether it holds; its verdict: does not "
                      "hold):\n" + verifier + "\n", text)
        self.assertEqual(len(set(re.findall(r"^BEGIN REPORT (\S+)$", text, re.M))), 2)  # a token for each

    def test_a_verification_of_a_follow_up_keeps_its_quotes_and_says_how_to_end_last(self):
        from hansa.run import VERIFY_END
        d = Dispatcher(self.desk)
        m = self.settle(d, self.desk.new_task("Add hello.txt"))
        vid = self.ended(m["id"], "done", self.REPORT_LIKE_HANSA, "does not hold", "It failed.\nVERDICT: does not hold")
        new, follow = self.follow_up(m["id"], "fix it")
        self.assertEqual(self.settle(d, new)["state"], "done")
        self.hansa("verify", new)
        text = (self.desk.tasks_dir / self.desk.meta(new)["verify"] / "task.md").read_text()
        given = text.index(f"## Task {new} as it was given\n")
        self.assertEqual(text.index(follow.strip(), given), given + len(f"## Task {new} as it was given\n"))
        for report, who in ((self.REPORT_LIKE_HANSA, "the earlier task's worker"),
                            ("It failed.\nVERDICT: does not hold", f"the worker who verified it ({vid})")):
            self.assertIn(self.quoted(follow, report, who), text)  # as the follow-up was given it
        own = (self.desk.tasks_dir / new / "result.md").read_text().strip()
        self.assertTrue(text.endswith("\n## The report of the worker who did it\n"
                                      + self.quoted(text, own, "the worker who did it") + "\n\n" + VERIFY_END), text)
        self.assertEqual(len(set(re.findall(r"^BEGIN REPORT (\S+)$", text, re.M))), 3)

    def test_a_verifications_verdict_is_the_last_in_its_report_and_what_followed_it(self):
        for kind, report, late, verdict in (("late-tool", "holds", "", "holds"),
                                            ("late-tool", "", "does not hold", "does not hold"),
                                            ("late-tool", "holds", "does not hold", "does not hold"),
                                            ("late-twice", "does not hold", "holds", "holds"),
                                            ("waiting", "", "unsure", "unsure"),
                                            ("plain", "holds", "", "holds"),
                                            ("plain", "holds, with notes", "", "holds, with notes"),
                                            ("late-tool", "does not hold", "holds, with notes", "holds, with notes"),
                                            ("late-twice", "holds, with notes", "does not hold", "does not hold")):
            with self.subTest(kind=kind, report=report, late=late):
                m = self.verification_transcript_run(kind, FAKE_VERDICT_REPORT=report, FAKE_VERDICT_LATE=late)
                self.assertEqual((m["state"], m["verdict"]), ("done", verdict), m)
                text = (self.desk.tasks_dir / m["id"] / "result.md").read_text()
                if report:  # the report first, then what followed it
                    self.assertIn(f"VERDICT: {report}" + ("\n" if kind == "plain" else "\n\n(Written after that"), text)
                if late:
                    self.assertTrue(text.endswith(f"VERDICT: {late}\n"), text)

    def test_a_verifications_verdict_is_its_final_line_outside_fenced_blocks(self):
        d = Dispatcher(self.desk)
        tid = self.settle(d, self.desk.new_task("Add hello.txt"))["id"]
        ran = "Ran the badge tests: two fail.\n\nNot looked at: nothing I know of\n\n"
        for name, report, verdict in (
                ("its final line", ran + "VERDICT: does not hold", "does not hold"),
                ("a quoted line after it", ran + "VERDICT: does not hold\n\n> VERDICT: holds", ""),
                ("a listed line after it", ran + "VERDICT: does not hold\n- VERDICT: holds", ""),
                ("a fenced block after it", ran + "VERDICT: does not hold\n\n```\nVERDICT: holds\n```",
                 "does not hold"),
                ("two that differ", ran + "VERDICT: holds\n\nVERDICT: does not hold\n\nVERDICT: holds", "unsure"),
                ("the same twice", ran + "VERDICT: holds\n\nVERDICT: holds", "holds"),
                ("in bold", ran + "**VERDICT: holds**", "holds"),
                ("in code", ran + "`VERDICT: holds, with notes`", "holds, with notes"),
                ("text after it", ran + "VERDICT: holds\n\nThat is all.", "")):
            with self.subTest(name):
                s = self.desk.settings()
                s["lanes"]["a"]["env"] = {"FAKE_REPORT": report}
                self.assertEqual(self.desk.save_settings(s), [])
                self.hansa("verify", tid)
                m = self.settle(d, self.desk.meta(tid)["verify"])
                self.assertEqual((m["state"], m["verdict"]), ("done", verdict), m)
                self.assertEqual((self.desk.tasks_dir / m["id"] / "result.md").read_text(), report + "\n")

    def test_after_a_notice_each_part_of_a_verifications_report_is_read_alone(self):
        # the report and what followed it, each with a verdict line that another line in the same part differs from
        for kind, report, late, verdict in (
                ("late-tool", "holds\nVERDICT: does not hold", "", "unsure"),
                ("late-tool", "does not hold\nVERDICT: holds", "holds", "holds"),
                ("late-tool", "holds", "does not hold\n\n```\nVERDICT: holds\n```", "does not hold"),
                ("late-tool", "holds", "does not hold\nThat is all.", "holds")):
            with self.subTest(report=report, late=late):
                m = self.verification_transcript_run(kind, FAKE_VERDICT_REPORT=report, FAKE_VERDICT_LATE=late)
                self.assertEqual((m["state"], m["verdict"]), ("done", verdict), m)

    def test_workers_and_verifiers_start_plain_local_subagents_only(self):
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.settle(d, tid)
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        self.settle(d, self.desk.meta(tid)["verify"])
        plain = {"prompt": "read the repository", "description": "survey", "subagent_type": "Explore",
                 "model": "haiku", "effort": "low", "run_in_background": True}
        for kind, argv in zip(("worker", "verifier"), [json.loads(x) for x in seen.read_text().splitlines()]):
            command = self.subagent_guard(argv)
            self.assertIn("Agent", argv[argv.index("--tools") + 1].split(","))
            self.assertNotIn("Agent", self.denied_by(argv))
            for args in (plain, {"prompt": "read it"}, {"prompt": "read it", "subagent_type": "general-purpose"}):
                with self.subTest(kind=kind, args=args):
                    self.assertEqual(self.guard_says(command, args)[0], 0)
            for extra in ({"name": "reader"}, {"team_name": "group"}, {"isolation": "remote"},
                          {"isolation": "worktree"}, {"cwd": "/"}, {"mode": "plan"}, {"a_later_field": True},
                          {"name": ""}):
                with self.subTest(kind=kind, extra=extra):
                    status, said = self.guard_says(command, {**plain, **extra})
                    self.assertEqual(status, 2)
                    self.assertIn("plain subagent", said)
                    self.assertNotIn("read the repository", said)
            for event in ("{", '{"tool_input": null}', '{"tool_input": ["prompt"]}',
                          '{"tool_input": {"prompt": "x", "subagent_type": 3}}'):
                with self.subTest(kind=kind, event=event):
                    r = subprocess.run(command, shell=True, input=event, capture_output=True, text=True, timeout=30)
                    self.assertEqual(r.returncode, 2)

    def test_a_verifier_stopped_at_the_ceiling_gives_the_verdict_it_writes_after_the_stop(self):
        parent = self.desk.new_task("Fix the badge")
        self.desk.update(parent, state="done", commits=1)
        m, [call] = self.ceiling_run("verify", parent=parent, env={
            "FAKE_RESUME_REPORT": "Ran the badge tests: they pass. Did not reach the docs.\nVERDICT: unsure"})
        self.assertEqual((m["state"], m["verdict"], m["error"]), ("done", "unsure", ""), m)
        prompt = " ".join(call["prompt"].split())
        for words in ("what you ran", "did not reach", "verdict", "holds only if everything", "does not hold if",
                      "otherwise unsure"):
            self.assertIn(words, prompt)
        for shown in (views.show_text(self.desk, m["id"]), views.show_text(self.desk, parent),
                      notify.task_line(self.desk, m)):
            self.assertIn("unsure (written after the stop at the ceiling of 240 minutes)", shown)
        # without a verdict in its answer: failed, with the answer as its report
        m, _ = self.ceiling_run("verify", env={"FAKE_RESUME_REPORT": "Ran the badge tests; no time for more."})
        self.assertEqual((m["state"], m["verdict"]), ("failed", ""), m)
        self.assertIn("report was written after the stop", m["error"])
        self.assertEqual((self.desk.tasks_dir / m["id"] / "result.md").read_text(),
                         "Ran the badge tests; no time for more.\n")
        self.assertNotIn("written after the stop at the ceiling", views.show_text(self.desk, m["id"]))
        # with its verdict line and then more: failed too
        m, _ = self.ceiling_run("verify", env={"FAKE_RESUME_REPORT": "Ran the badge tests.\nVERDICT: holds\nThanks."})
        self.assertEqual((m["state"], m["verdict"]), ("failed", ""), m)
        self.assertIn("report was written after the stop", m["error"])

    def test_a_verifier_whose_continuation_writes_nothing_has_no_verdict_from_before_the_stop(self):
        from hansa import run
        m, [_] = self.ceiling_run("verify", env={"FAKE_CEILING_SAID": "Ran the badge tests.\nVERDICT: holds",
                                                 "FAKE_RESUME_EMPTY": "1"})
        self.assertEqual((m["state"], m["verdict"]), ("failed", ""), m)
        self.assertEqual(m["error"], f"stopped at the ceiling of 240 minutes: {run.CEILING}")
        self.assert_page_code(m["error"], "task_ceiling", count="240", unit="minutes")
        self.assertIn("VERDICT: holds", (self.desk.tasks_dir / m["id"] / "result.md").read_text())

    def test_a_follow_up_goes_on_in_its_parents_conversation_and_counts_its_own_part(self):
        from hansa import run
        tid = self.continued_parent()
        parent = self.desk.meta(tid)
        home = run.config_home(self.desk, "mimo", self.desk.settings()["providers"]["mimo"])
        [record] = home.glob(f"projects/*/{parent['session_id']}.jsonl")
        before = record.read_bytes()
        self.assertEqual(parent["usage"]["mimo-x"]["in"], 300)
        self.desk.update(tid, error="")  # whatever it ended as, see test_how_the_parent_ended_is_no_reason_against_going_on
        new, _ = self.follow_up(tid, "Make the badge bold")
        m = self.settle(Dispatcher(self.desk), new)
        self.assertEqual(m["state"], "done", m)
        # the command line (FORK_FACTS 1, 3): forked from the parent's session, with an id of its own
        [argv] = [a for a in self.calls_of() if "--fork-session" in a]
        self.assert_worker_tools(argv)
        self.assertEqual(argv[argv.index("--resume") + 1], parent["session_id"])
        sid = argv[argv.index("--session-id") + 1]
        self.assertNotEqual(sid, parent["session_id"])
        self.assertEqual(m["session_id"], sid)
        self.assertEqual(argv[argv.index("--system-prompt-snapshot") + 1], "off")
        self.assertIn(new, argv[argv.index("--append-system-prompt") + 1])  # its instructions are the new task's
        # its first message: what changed since, then the task text
        [seen] = self.calls_of("forked.jsonl")
        said = seen["prompt"]
        for part in (new, f"task/{new}", m["start_from"][:12], run.commands_tmp(seen["tmp"]), tid):
            self.assertIn(part, said)
        self.assertTrue(said.endswith((self.desk.tasks_dir / new / "task.md").read_text()))
        self.assertLess(said.index(f"task/{new}"), said.index("Make the badge bold"))
        self.assertIn("git status", said)
        self.assertEqual(record.read_bytes(), before)  # the parent's record is as it was
        self.assertIn(f"conversation: continued that of task {tid}", views.show_text(self.desk, new))
        # its numbers are its own: the forked record begins with the parent's rows, and its answer counts them in
        self.assertEqual((m["usage"]["mimo-x"]["in"], m["usage"]["mimo-x"]["out"]), (300, 60))
        self.assertEqual(self.counted(m), (300, 300))
        self.assertEqual(sum(r["in"] for r in cost.report(self.desk, 1)["rows"] if r["task"] in (tid, new)), 600)
        own = run.own_session(self.desk, m)
        self.assertEqual(run.progress_of(self.desk, m)["replies"], 3)
        self.assertEqual(len(run._record(home, own)[0]), 3)  # its notes
        self.assertEqual(len(run._record(home, m["session_id"])[0]), 6)  # the whole record holds the parent's too
        lost = run.keep_lost_run(self.desk, {**m, "launch": m["session_id"], "earlier_runs": [], "attempts": []})
        self.assertEqual(lost["earlier_runs"][-1]["usage"]["mimo-x"]["in"], 300)

    def test_a_follow_up_whose_list_of_copied_rows_cannot_be_saved_starts_anew(self):
        # without the list its record's reads would count the parent's copied rows as its own (FORK_FACTS 1)
        from hansa import run
        tid = self.continued_parent()
        new, _ = self.follow_up(tid, "Make the badge bold")
        rows = self.desk.tasks_dir / new / run.FORKED_ROWS
        with partial_write(rows) as hit:  # a full disk part way through that one write
            m = self.settle(Dispatcher(self.desk), new)
        self.assertTrue(hit)
        self.assertEqual(m["state"], "done", m)
        self.assertFalse(rows.exists())
        self.assertEqual(sorted(p.name for p in rows.parent.iterdir() if "forked-rows" in p.name), [])
        argv = self.calls_of()[-1]
        self.assertNotIn("--resume", argv)
        self.assertNotIn("--fork-session", argv)
        self.assertNotIn("--system-prompt-snapshot", argv)
        self.assertNotEqual(argv[argv.index("--session-id") + 1], self.desk.meta(tid)["session_id"])
        self.assertEqual(self.calls_of("forked.jsonl"), [])
        self.assertIn("rows", m["conversation"]["new"])
        self.assertIn("conversation: a new one, as hansa could not save", views.show_text(self.desk, new))
        self.assertEqual(m["usage"]["mimo-x"]["in"], 300)

    def test_a_follow_up_starts_a_new_conversation_where_it_cannot_go_on(self):
        # each a run of its own: --fresh; --lane L; another provider than the earlier task's last run; another model
        tid = self.continued_parent()
        s = self.desk.settings()
        s["providers"]["mimo2"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://y"}
        s["lanes"]["b"] = {**s["lanes"]["a"]}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo2", "sk-test-02")

        def follow(earlier, *args, change=None):
            if change:
                s = self.desk.settings()
                change(s)
                self.assertEqual(self.desk.save_settings(s), [])
            n = len(self.calls_of())
            new, _ = self.follow_up(earlier, *args, "Make the badge bold")
            m = self.settle(Dispatcher(self.desk), new)
            self.assertEqual(m["state"], "done", m)
            [argv] = self.calls_of()[n:]
            self.assertNotIn("--resume", argv)
            self.assertNotIn("--fork-session", argv)
            self.assertNotEqual(argv[argv.index("--session-id") + 1], self.desk.meta(earlier)["session_id"])
            self.assertEqual(m["usage"]["mimo-x"]["in"], 300)
            return new, views.show_text(self.desk, new)

        t2, shown = follow(tid, "--fresh")
        self.assertIn("conversation: a new one, as it starts over from the base branch (--fresh)", shown)
        t3, shown = follow(t2, "--lane", "b")
        self.assertIn("conversation: a new one, as it runs on lane b, not on a", shown)
        t4, shown = follow(t3, change=lambda s: s["lanes"]["b"].update(providers=["mimo2"]))
        self.assertIn("conversation: a new one, as it runs on mimo2, not on mimo", shown)
        t5, shown = follow(t4, change=lambda s: s["providers"]["mimo2"].update(model="mimo-y"))
        self.assertIn("conversation: a new one, as it runs model mimo-y, not mimo-x", shown)
        self.assertEqual(self.calls_of("forked.jsonl"), [])

    @probe_minutes(0)
    def test_a_follow_up_hansa_starts_again_after_a_dropped_connection_starts_a_new_conversation(self):
        # its first try went on from its parent's conversation, then the connection dropped before the model replied:
        # that try's own part holds no reply (only the parent's copied rows), so the next one begins a new conversation
        tid = self.continued_parent()
        s = self.desk.settings()
        s["lanes"]["a"]["env"]["FAKE_NET"] = f"econnreset:1:{self.tmp / 'net-count'}"
        self.assertEqual(self.desk.save_settings(s), [])
        new, _ = self.follow_up(tid, "Make the badge bold")
        d, end = Dispatcher(self.desk), time.time() + 60
        while self.desk.meta(new)["state"] in ("queued", "running") and time.time() < end:
            d.tick()
            if (self.desk.provider_state().get("mimo") or {}).get("cool_until", 0) > time.time():
                self.desk.set_provider_state("mimo", cool_until=time.time() - 1)
            time.sleep(0.1)
        m = self.desk.meta(new)
        self.assertEqual(m["state"], "done", m)
        first, again = [a for a in self.calls_of() if "--session-id" in a][1:]  # not the provider's check
        self.assertIn("--fork-session", first)
        self.assertNotIn("--resume", again)
        self.assertNotIn(first[first.index("--session-id") + 1], again)
        self.assertIn("never reached the model", m["conversation"]["new"])
        self.assertIn("conversation: a new one, as its last try never reached the model",
                      views.show_text(self.desk, new))

    @probe_minutes(0)
    def test_a_verification_hansa_starts_again_goes_on_in_its_last_tries_conversation(self):
        from hansa import run
        tid = self.continued_parent()
        self.desk.update(tid, commits=1)  # so it can be verified
        s = self.desk.settings()
        s["lanes"]["a"]["env"].update(FAKE_NET=f"econnreset:1:{self.tmp / 'net-v'}", FAKE_NET_RECORD="1",
                                      FAKE_NET_PARTIAL="a scratch change for a check\n", FAKE_VERDICT_REPORT="holds")
        self.assertEqual(self.desk.save_settings(s), [])
        n = len(self.calls_of())
        self.hansa("verify", tid)
        vid = self.desk.meta(tid)["verify"]
        v = self.through(vid)
        self.assertEqual((v["state"], v["verdict"]), ("done", "holds"), v)
        first, again = self.workers(n)
        was = first[first.index("--session-id") + 1]
        self.assertEqual(again[again.index("--resume") + 1], was)
        self.assertNotEqual(again[again.index("--session-id") + 1], was)
        [seen] = self.calls_of("forked.jsonl")
        said = seen["prompt"]
        ref = f"refs/hansa/scratch/{vid}"
        for part in (vid, tid, "the connection to the provider dropped", "did not finish", v["start_from"][:12],
                     "clean again", ref, "takes its place", run.commands_tmp(seen["tmp"]), "verdict"):
            self.assertIn(part, said)
        self.assertNotIn("committed what you had left", said)
        self.assertIn("conversation: continued its last try's, which ended because the connection to the provider "
                      "dropped", views.show_text(self.desk, vid))
        self.assertEqual(v["attempts"][0]["usage"]["mimo-x"]["in"], 40)
        self.assertEqual(v["usage"]["mimo-x"]["in"], 300)

    def test_a_verification_and_a_follow_up_never_go_on_in_the_others_conversation(self):
        from hansa import run
        tid = self.continued_parent()
        self.desk.update(tid, commits=1)  # so it can be verified
        self.hansa("verify", tid)  # a verification of a worker's task: a conversation of its own
        vid = self.desk.meta(tid)["verify"]
        v = self.settle(Dispatcher(self.desk), vid)
        argv = self.calls_of()[-1]
        self.assertNotIn("--resume", argv)
        self.assertNotIn("--fork-session", argv)
        self.assertNotEqual(argv[argv.index("--session-id") + 1], self.desk.meta(tid)["session_id"])
        self.assertIsNone(v.get("conversation"))
        self.assertNotIn("conversation:", views.show_text(self.desk, vid))
        # a follow-up never goes on in a verifier's, though its record is there on the same lane, provider and model
        p = self.desk.settings()["providers"]["mimo"]
        home = run.config_home(self.desk, "mimo", p)
        self.assertTrue(list(home.glob(f"projects/*/{v['session_id']}.jsonl")))
        new, _ = self.follow_up(tid, "Make the badge bold")
        talk = run.continuation(self.desk, {**self.desk.meta(new), "parent": vid}, "a", "mimo", p, "mimo-x")
        self.assertIn("verification", talk["new"])

    def repeated_verification_text(self, report, *, adapter=True, state="done", other_lane=False):
        commit = self.git_out("rev-parse", "HEAD")
        tid = self.desk.new_task("Export CSV", lane="a", branch="main", commits=1, base=commit, head=commit)
        older = self.ended(tid, "done", "Added CSV", "holds", "Old finding")
        self.desk.update(older, adapter_run=True)
        vid = self.ended(tid, "done", "Added CSV", "does not hold", report)
        if adapter is None:
            self.desk.update(vid, provider="codex", verdict="")
        else:
            self.desk.update(vid, adapter_run=adapter, state=state)
        if other_lane:
            self.add_verify_lane()
        self.hansa("verify", tid)
        new = self.desk.meta(tid)["verify"]
        text = (self.desk.tasks_dir / new / "task.md").read_text()
        self.assertNotIn("Old finding", text)
        return vid, text

    def test_repeated_verification_quotes_latest_adapter_report_on_same_lane(self):
        from hansa.run import VERIFY_END
        tail = "字" * 5990 + "CSV broken"
        vid, text = self.repeated_verification_text("cut here" + tail)
        self.assertNotIn("cut here", text)
        self.assertIn(self.quoted(text, "Added CSV", "the worker who did it")
                      + f"\n\n## Earlier verification {vid} (verdict: does not hold)\n", text)
        self.assertIn("earlier check of this same commit", text)
        self.assertIn("judge for yourself", text)
        self.assertIn("say of each defect it named whether you find it too", text)
        self.assertTrue(text.endswith(self.quoted(text, tail, f"the worker who verified it ({vid})")
                                      + "\n\n" + VERIFY_END), text)

    def test_repeated_verification_recognizes_older_codex_record_without_verdict(self):
        self.assertEqual(self.desk.save_settings(self.codex_settings()), [])
        vid, text = self.repeated_verification_text("CSV broken", adapter=None)
        self.assertIn(f"## Earlier verification {vid} (verdict: none)", text)
        self.assertIn("CSV broken", text)

    def test_repeated_verification_leaves_claude_report_to_the_conversation(self):
        _, text = self.repeated_verification_text("CSV broken", adapter=False)
        self.assertNotIn("CSV broken", text)

    def test_repeated_verification_on_another_lane_omits_adapter_report(self):
        _, text = self.repeated_verification_text("CSV broken", other_lane=True)
        self.assertNotIn("CSV broken", text)

    def test_repeated_verification_skips_blocked_or_missing_adapter_report(self):
        for state, report in (("blocked", "Hidden finding"), ("done", "")):
            with self.subTest(state=state):
                vid, text = self.repeated_verification_text(report, state=state)
                self.assertNotIn("Hidden finding", text)
                self.assertNotIn(vid, text)

    def test_a_repeated_verification_goes_on_in_the_earlier_ones_conversation(self):
        from hansa import run
        tid = self.continued_parent()
        self.desk.update(tid, commits=1)  # so it can be verified
        v1 = self.verified(tid, FAKE_VERDICT_REPORT="does not hold")
        self.assertEqual((v1["state"], v1["verdict"]), ("done", "does not hold"), v1)
        self.assertIsNone(v1.get("conversation"))  # the first verification of the task: a conversation of its own
        ref = f"refs/hansa/scratch/{v1['id']}"
        self.desk.update(v1["id"], scratch_ref=ref)  # what it changed for its checks, kept aside as finish keeps it
        home = run.config_home(self.desk, "mimo", self.desk.settings()["providers"]["mimo"])
        [record] = home.glob(f"projects/*/{v1['session_id']}.jsonl")
        before = record.read_bytes()
        n = len(self.calls_of())
        v2 = self.verified(tid, FAKE_VERDICT_REPORT=None)  # its own answer gives no verdict
        self.assertEqual(v2["state"], "done", v2)
        [argv] = self.forks_of(n)
        self.assertEqual(argv[argv.index("--resume") + 1], v1["session_id"])
        sid = argv[argv.index("--session-id") + 1]
        self.assertNotIn(sid, (v1["session_id"], self.desk.meta(tid)["session_id"]))
        self.assertEqual(v2["session_id"], sid)
        self.assertEqual(argv[argv.index("--system-prompt-snapshot") + 1], "off")
        self.assertIn(v2["id"], argv[argv.index("--append-system-prompt") + 1])  # its instructions are its own
        [seen] = self.calls_of("forked.jsonl")
        said = seen["prompt"]
        for part in (v2["id"], v1["id"], tid, ref, f"git show {ref}", run.commands_tmp(seen["tmp"]), v2["worktree"],
                     self.desk.meta(tid)["head"][:12], "not reached", "verdict on the whole change"):
            self.assertIn(part, said)
        self.assertNotIn("as it was given", said)  # its task text is the one its conversation began with
        for part in ("BEGIN REPORT", "## Your report and verdict"):  # nor the report or how to end again
            self.assertNotIn(part, said)
        self.assertEqual(record.read_bytes(), before)  # the earlier verification's record is as it was
        self.assertIn(f"conversation: continued that of verification {v1['id']}", views.show_text(self.desk, v2["id"]))
        # its verdict is its own answer's, though the rows its record copied end with the earlier one's
        [forked] = home.glob(f"projects/*/{v2['session_id']}.jsonl")
        self.assertIn("VERDICT: does not hold", forked.read_text())
        self.assertEqual(v2["verdict"], "")
        # its numbers are its own part only
        self.assertEqual((v2["usage"]["mimo-x"]["in"], v2["usage"]["mimo-x"]["out"]), (300, 60))
        self.assertEqual(self.counted(v2), (300, 300))
        own = run.own_session(self.desk, v2)
        self.assertEqual(len(run._record(home, own)[0]), 3)
        self.assertEqual(len(run._record(home, v2["session_id"])[0]), 6)
        self.assertEqual(run.progress_of(self.desk, v2)["replies"], 3)
        # a third, with what the coordinator asks it to look at, goes on from the second's own session
        n = len(self.calls_of())
        v3 = self.verified(tid, "the badge's colour", FAKE_VERDICT_REPORT="holds")
        self.assertEqual((v3["state"], v3["verdict"], v3["verify_note"]), ("done", "holds", "the badge's colour"), v3)
        [argv] = self.forks_of(n)
        self.assertEqual(argv[argv.index("--resume") + 1], v2["session_id"])
        said = self.calls_of("forked.jsonl")[-1]["prompt"]
        self.assertIn("the badge's colour", said)
        self.assertNotIn("not reached", said)
        self.assertIn("keeps nothing", said)  # the second left no changes kept aside
        self.assertIn(f"conversation: continued that of verification {v2['id']}", views.show_text(self.desk, v3["id"]))
        self.assertEqual((v3["usage"]["mimo-x"]["in"], v3["usage"]["mimo-x"]["out"]), (300, 60))
        self.assertEqual(sum(r["in"] for r in cost.report(self.desk, 1)["rows"]
                             if r["task"] in (v1["id"], v2["id"], v3["id"])), 900)

    def test_a_repeated_verification_on_other_eyes_starts_a_new_conversation(self):
        # --lane L, another provider, another model: a new conversation; of several earlier ones, the latest it can
        tid = self.continued_parent()
        self.desk.update(tid, commits=1)
        s = self.desk.settings()
        s["providers"]["mimo2"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://y"}
        s["lanes"]["b"] = {**s["lanes"]["a"]}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo2", "sk-test-02")

        def anew(*args, change=None):
            if change:
                s = self.desk.settings()
                change(s)
                self.assertEqual(self.desk.save_settings(s), [])
            n = len(self.calls_of())
            v = self.verified(tid, *args)
            self.assertEqual(v["state"], "done", v)
            [argv] = self.calls_of()[n:]
            self.assertNotIn("--resume", argv)
            self.assertNotIn("--fork-session", argv)
            self.assertEqual(v["usage"]["mimo-x"]["in"], 300)
            return v, views.show_text(self.desk, v["id"])

        v1, shown = anew()
        self.assertNotIn("conversation:", shown)  # the task's first verification
        v2, shown = anew("--lane", "b")
        self.assertIn("conversation: a new one, as it runs on lane b, not on a", shown)
        n = len(self.calls_of())
        v3 = self.verified(tid)  # on lane a again: the latest it can go on from is v1, not v2 (lane b)
        [argv] = self.forks_of(n)
        self.assertEqual((v3["conversation"]["from"], argv[argv.index("--resume") + 1]), (v1["id"], v1["session_id"]))
        n = len(self.calls_of())
        v4 = self.verified(tid)  # and then v3, the latest of all
        [argv] = self.forks_of(n)
        self.assertEqual((v4["conversation"]["from"], argv[argv.index("--resume") + 1]), (v3["id"], v3["session_id"]))
        v5, shown = anew(change=lambda s: s["lanes"]["a"].update(providers=["mimo2"]))
        self.assertIn("conversation: a new one, as it runs on mimo2, not on mimo", shown)
        v6, shown = anew(change=lambda s: s["providers"]["mimo2"].update(model="mimo-y"))
        self.assertIn("conversation: a new one, as it runs model mimo-y, not mimo-x", shown)

    def test_a_verification_of_a_follow_up_never_goes_on_in_its_parents_verification(self):
        tid = self.continued_parent()
        self.desk.update(tid, commits=1)
        v1 = self.verified(tid)
        new, _ = self.follow_up(tid, "Make the badge bold")
        self.assertEqual(self.settle(Dispatcher(self.desk), new)["state"], "done")
        self.desk.update(new, commits=1)
        n = len(self.calls_of())
        v2 = self.verified(new)
        [argv] = self.calls_of()[n:]
        self.assertNotIn("--resume", argv)
        self.assertNotIn(argv[argv.index("--session-id") + 1], (v1["session_id"], self.desk.meta(new)["session_id"]))
        self.assertIsNone(v2.get("conversation"))
        self.assertNotIn("conversation:", views.show_text(self.desk, v2["id"]))

    def test_a_verification_queued_after_the_check_starts_a_new_conversation(self):
        # hansa run --verify: queued by the server once the task's check passes, through the same queue_verification;
        # of a task never verified before, so a conversation of its own
        tid = self.continued_parent()
        self.desk.update(tid, commits=1, verify_after={"lane": "", "effort": "", "note": "the badge"})
        d = Dispatcher(self.desk)
        d.verify_after(tid)
        vid = self.desk.meta(tid)["verify"]
        n = len(self.calls_of())
        v = self.settle(d, vid)
        self.assertEqual(v["state"], "done", v)
        [argv] = self.calls_of()[n:]
        self.assertNotIn("--resume", argv)
        self.assertIsNone(v.get("conversation"))

    @probe_minutes(0)
    def test_a_continued_verification_claude_code_cannot_go_on_with_starts_again_anew(self):
        from hansa import run
        tid = self.continued_parent()
        self.desk.update(tid, commits=1)
        v1 = self.verified(tid)
        n = len(self.calls_of())
        v2 = self.verified(tid, FAKE_FORK_LOST="gone", FAKE_VERDICT_REPORT="holds")
        self.assertEqual((v2["state"], v2["verdict"]), ("done", "holds"), v2)
        first, again = [a for a in self.calls_of()[n:] if "--session-id" in a]
        self.assertIn("--fork-session", first)
        self.assertNotIn("--resume", again)
        self.assertEqual(v2["session_id"], again[again.index("--session-id") + 1])
        self.assertEqual([a["kind"] for a in v2["attempts"]], ["conversation"])
        self.assertEqual(run.tries_used(v2["attempts"]), 0)
        shown = views.show_text(self.desk, v2["id"])
        self.assertIn(f"conversation: a new one, as Claude Code could not go on in the conversation of verification "
                      f"{v1['id']}", shown)
        self.assertIn("no try used", shown)
        self.assertEqual(v2["usage"]["mimo-x"]["in"], 300)

    def test_a_follow_up_of_a_task_that_left_nothing_is_told_so_and_where_the_worktree_is(self):
        tid = self.continued_parent()  # the stand-in changes no file: its head is where it started
        parent = self.desk.meta(tid)
        self.assertEqual(parent["head"], parent["run_start"]["commit"])
        new, _ = self.follow_up(tid, "Make the badge bold")
        m = self.settle(Dispatcher(self.desk), new)
        self.assertEqual(m["conversation"]["from"], tid)
        [seen] = self.calls_of("forked.jsonl")
        told = seen["prompt"][:seen["prompt"].index("Make the badge bold")]
        self.assertIn("nothing to commit", told)
        self.assertNotIn("committed what you had left", told)
        self.assertIn(m["worktree"], told)
        self.assertIn(parent["head"][:12], told)

    @probe_minutes(0)
    def test_a_retry_after_a_resumed_run_dropped_its_connection_keeps_its_own_record(self):
        # Resumed, the run ends on a dropped connection: the task is queued again, in a new session, which also
        # leaves background work. That try is resumed in its own right, and nothing of the first try's carries.
        seen, drop = self.tmp / "resumed.jsonl", self.tmp / "dropped"
        report = self.transcript_run("bg-cmd", env={"FAKE_RESUMED": str(seen), "FAKE_RESUME_DROP": str(drop)})
        self.assertEqual(report, "Report after the resume: the suite passes.\n")
        tid = self.desk.tasks()[-1]["id"]
        m = self.desk.meta(tid)
        self.assertTrue(drop.exists())
        calls = [json.loads(x) for x in seen.read_text().splitlines()]
        self.assertEqual(len(calls), 2)  # each try resumed once
        first, second = [c["argv"][c["argv"].index("--resume") + 1] for c in calls]
        self.assertNotEqual(first, second)
        self.assertEqual(second, m["session_id"])
        self.assertEqual(m["resumed"]["left"], ["Run the full test suite"])
        self.assertEqual(m["background_left"], [])
        self.assertEqual(m["turns"], 5 + 2)  # this try's runs only
        [a] = m["attempts"]
        self.assertEqual((a["kind"], a["turns"]), ("network", 5 + 1))  # the first try's, kept in its attempt
        self.assertIn("usage", a)
        from hansa import run
        for text in ("API Error: Unable to connect to API. Check your internet connection",
                     "API Error: Unable to connect to API (ENETUNREACH)", "connect ENETUNREACH 10.0.0.1:443 (ENETUNREACH)",
                     "Connection lost while your computer was asleep"):
            self.assertTrue(run.network_reason({"is_error": True, "result": text}, ""), text)
        # a certificate the machine does not trust is not a dropped connection: running it again changes nothing
        self.assertEqual(run.network_reason({"is_error": True, "result": "API Error: Unable to connect to API: "
                                             "SSL certificate has expired"}, ""), "")

    def question_run(self, report, *, change=False, failed=False, **fields):
        from hansa import run
        tid, wt, _ = self.started_run("Update badge")
        if fields:
            self.desk.update(tid, **fields)
        if change:
            (wt / "badge.txt").write_text("Badge\n")
        write_json(self.desk.raw_dir(tid) / "run.json", {"subtype": "success", "is_error": failed, "result": report})
        return run.finish(self.desk, tid, 1 if failed else 0)

    def test_worker_question_near_the_top(self):
        m = self.question_run("Question: X does not exist; I propose Y.\nFixed the badge.\nChangelog: none")
        self.assertEqual(m["state"], "done")
        self.assertIs(m.get("asks"), True)

    def test_worker_question_bullets_and_bold(self):
        from hansa.run_records import report_asks
        for label in ("- **Question:**", "* **Question**:", "  - Question:", "**Question:**"):
            with self.subTest(label=label):
                self.assertTrue(report_asks(f"Question: none\n{label} Which colour?\nQuestion: nothing."))

    def test_worker_question_empty_or_none(self):
        from hansa.run_records import report_asks
        for answer in ("", "  ", "none", "None.", "NOTHING", "nothing."):
            with self.subTest(answer=answer):
                self.assertFalse(report_asks(f"Question: {answer}\n- **Question:** {answer}  "))
        self.assertTrue(report_asks("Question: Nothing matches. Should I add it?"))

    def test_worker_question_ignores_code_and_prose(self):
        from hansa.run_records import report_asks
        self.assertFalse(report_asks("Example Question: Which?\n```md\nQuestion: Sample\n```\n~~~~\n"
                                     "- **Question:** Sample\n~~~\nQuestion: Still fenced"))

    def test_worker_question_after_ceiling_or_failure_is_ignored(self):
        for options in ({"wrap_up": {"limit_min": 5}}, {"failed": True}):
            with self.subTest(options=options):
                m = self.question_run("Question: How far?", **options)
                self.assertEqual(m["state"], "failed")
                self.assertFalse(m.get("asks"))
                if "wrap_up" in options:
                    self.assertTrue(m["wrap_up"]["wrote"])

    def test_verification_question_is_ignored(self):
        m = self.question_run("Question: Which?\nVERDICT: unsure", kind="verify")
        self.assertEqual((m["state"], m["verdict"]), ("done", "unsure"))
        self.assertFalse(m.get("asks"))

    def test_worker_question_post_offers_an_answer(self):
        m = self.question_run("Question: Which colour?")
        [post] = notify.items_for(self.desk, self.events("task_finished"), {})
        tid = m["id"]
        self.assertIn(f'{tid} asks a question: Update badge (no changes)', post["line"])
        self.assertEqual(post["line"].split(" · next: ")[1], f'hansa show {tid} · hansa retry {tid} "<answer>"')

    def test_worker_question_post_keeps_the_requested_verification_on_retry(self):
        self.add_verify_lane()
        for flags in (("--verify",), ("--verify-note=--smoke",),
                      ("--verify-lane", "v1", "--verify-effort", "high",
                       "--verify-note", "read the report above and check the badge's colour in hansa show")):
            with self.subTest(flags=flags):
                tid = self.hansa("add", "Update badge", "--lane", "a", *flags).split()[0]
                m = self.desk.update(tid, state="done", asks=True)
                step = notify.task_line(self.desk, m).split(" · next: ")[1]
                self.assertTrue(step.startswith(f'hansa show {tid} · hansa retry {tid} "<answer>" --verify'))
                retry = shlex.split(step.split(" · ", 1)[1].replace("<answer>", "Use blue", 1))
                follow = self.hansa(*retry[1:]).split()[0]
                self.assertEqual(self.desk.meta(follow)["verify_after"], m["verify_after"])
                self.assertNotIn("asks a question", self.hansa("wait", tid))

    def test_worker_question_stops_automatic_verification_after_a_passing_check(self):
        from hansa import run
        self.hansa("lane", "set", "a", "check", "true")
        m = self.question_run("Question: Which colour?", change=True, verify_after={"lane": "", "effort": "", "note": ""})
        tid = m["id"]
        self.assertEqual(m["phase"], "checking")
        (self.desk.raw_dir(tid) / "check.exit").write_text("0\n")
        m = run.finish_check(self.desk, tid)
        self.assertTrue(m["check"]["ok"])
        Dispatcher(self.desk).verify_after(tid)
        self.assertNotIn("verify", self.desk.meta(tid))
        [post] = self.queue_time_items(tid)
        self.assertIn("asks a question: Update badge (check passed)", post["line"])
        self.assertTrue(notify.waits_review(self.desk, tid))

    def test_worker_question_in_status(self):
        tid = self.desk.new_task("Update badge", lane="a", state="done", asks=True)
        self.assertIn(f"  {tid} a: Update badge [asks a question; no changes]", self.hansa("status").splitlines())

    def test_worker_question_in_wait_only_while_awaiting_review(self):
        tid = self.desk.new_task("Update badge", lane="a", state="done", asks=True)
        self.assertIn(f"{tid} asks a question: Update badge", self.hansa("wait", tid))
        for state in ("merged", "replaced", "cancelled"):
            with self.subTest(state=state):
                m = self.desk.update(tid, state=state)
                self.assertIn(f"{tid} {state}:", self.hansa("wait", tid))
                self.assertNotIn("asks a question", notify.task_line(self.desk, m))
                self.assertNotIn("<answer>", self.hansa("show", tid))

    def test_worker_question_show_does_not_promise_verification(self):
        m = self.question_run("Question: Which colour?", verify_after={"lane": "", "effort": "", "note": ""})
        shown = self.hansa("show", m["id"])
        self.assertIn("Question: Which colour?", shown)
        self.assertNotIn("verification requested:", shown)
        self.assertIn(f'hansa retry {m["id"]} "<answer>" --verify', shown)

    def test_worker_question_follows_blockers_and_running_verification(self):
        tid = self.desk.new_task("Update badge", lane="a", state="done", asks=True)
        vid = self.desk.new_task("Check badge", lane="a", kind="verify", parent=tid)
        for fields, words in (({"leaked": ["claude"]}, "without the key"),
                              ({"markers": {"badge.txt": [1]}}, "settle the markers"),
                              ({"merge_check_result": {"ok": False, "exit": 1}}, "hansa merge"),
                              ({"verify": vid}, "wait for the verification")):
            with self.subTest(fields=fields):
                step = views.next_step(self.desk, {**self.desk.meta(tid), **fields})
                self.assertIn(words, step)
                self.assertNotIn("<answer>", step)

    def test_worker_question_in_verify_help(self):
        for command in ("add", "retry"):
            help_text = " ".join(self.hansa("help", command).split())
            self.assertIn("asks a question", help_text)
            self.assertIn('hansa retry ID "<answer>" --verify', help_text)

    def test_queue_time_verification_missing_folder_keeps_the_task_waiting_for_review(self):
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                tid = self.desk.new_task("Work waiting for review", lane="a")
                vid = self.desk.new_task("Verify the work", lane="a", kind="verify", parent=tid)
                options = {"verify_after": {"lane": "", "effort": "", "note": ""}} if automatic else {}
                self.desk.update(tid, state="done", commits=1, verify=vid, **options)
                self.assertFalse(notify.waits_review(self.desk, tid))  # its verification is queued
                shutil.rmtree(self.desk.tasks_dir / vid)
                self.assertTrue(notify.waits_review(self.desk, tid))
                me = {"key": "4242-0123abcd", "session": None, "uid": os.getuid()}
                feed = notify.handle(self.desk, {"op": "feed", "me": me, "pos": notify.log_end(self.desk),
                                                 "review": [tid]})
                self.assertEqual(feed["review"], [tid])

    def test_queue_time_verification_add_reads_stdin_before_locking_the_desk(self):
        from hansa import notes

        def read(size):
            self.assertEqual(size, notes.PAGE_LIMIT + 1)
            # A slow pipe can block here; another command or server must be able to take the lock.
            with open(self.desk.state_dir / "lock", "a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(held, fcntl.LOCK_UN)
            return "Add hello.txt from standard input\n"

        with unittest.mock.patch("sys.stdin", io.StringIO()) as stdin:
            with unittest.mock.patch.object(stdin, "read", side_effect=read):
                out = self.hansa("add", "--file", "-", "--lane", "a", "--verify")
        self.assertIn("verification will follow", out)
        [m] = self.desk.tasks()
        self.assertIn("verify_after", m)
        self.assertEqual((self.desk.tasks_dir / m["id"] / "task.md").read_text(),
                         "Add hello.txt from standard input\n")

    def test_queue_time_verification_without_a_check_uses_the_own_lane(self):
        _, tid = self.queue_time_gap(check="")
        self.assertEqual(self.queue_time_items(tid), [])
        self.desk.pause("hold starts")
        Dispatcher(self.desk).tick()
        vid = self.desk.meta(tid)["verify"]
        self.assertEqual((self.desk.meta(vid)["lane"], self.desk.meta(vid)["state"]), ("a", "queued"))
        self.assertIn(f"Task {tid} has no check", (self.desk.tasks_dir / vid / "task.md").read_text())

    def test_queue_time_verification_each_option_implies_verify_and_is_not_inherited(self):
        held = cli.hold_server_lock(self.desk)  # notification promises require a running server
        self.addCleanup(held.close)
        self.round_at(0)
        _, tid = self.queue_time_gap(check="")
        self.hansa("lane", "add", "b", "--like", "a")
        for option, value, field in (("--verify-lane", "b", "lane"), ("--verify-effort", "high", "effort"),
                                     ("--verify-note", "check the edge case", "note")):
            for command in ("add", "retry"):
                with self.subTest(option=option, command=command):
                    out = self.hansa(*(("add", "work", "--lane", "a") if command == "add" else
                                       ("retry", tid, "again")), option, value)
                    self.assertIn("verification will follow", out)
                    queued = self.desk.tasks()[-1]
                    self.assertEqual(queued["verify_after"][field], value)
                    self.assertIn("verification requested:", self.hansa("show", queued["id"]))
                    if command == "retry":
                        tid = queued["id"]
                        self.desk.update(tid, state="done")
        self.hansa("retry", tid, "without verification")
        retry = self.desk.tasks()[-1]
        self.assertNotIn("verify_after", retry)
        self.assertNotIn("verification requested:", self.hansa("show", retry["id"]))
        self.hansa("add", "ordinary work")
        self.assertNotIn("verify_after", self.desk.tasks()[-1])
        with unittest.mock.patch.object(notify, "hears_of", return_value=True):
            out = self.hansa("add", "work", "--verify")
            self.assertIn("tells this session the verdict", out)
            tid = self.desk.tasks()[-1]["id"]
            self.desk.update(tid, state="done")
            out = self.hansa("retry", tid, "again", "--verify")
            self.assertIn("tells this session the verdict", out)

    def test_queue_time_verification_options_reach_the_shared_builder(self):
        self.add_verify_lane()
        _, tid = self.queue_time_gap("--verify-lane", "v1", "--verify-effort", "high",
                                     "--verify-note", "check the edge case")
        self.desk.pause("hold starts")
        queue = cli.queue_verification
        def locked_queue(desk, *args, **kwargs):
            self.assertGreater(desk._held, 0)
            return queue(desk, *args, **kwargs)
        with unittest.mock.patch.object(cli, "queue_verification", side_effect=locked_queue) as builder:
            Dispatcher(self.desk).tick()
            builder.assert_called_once()
        v = self.desk.meta(self.desk.meta(tid)["verify"])
        self.assertEqual((v["lane"], v["effort"]), ("v1", "high"))
        self.assertIn("Look in particular at: check the edge case", (self.desk.tasks_dir / v["id"] / "task.md").read_text())
        # The command uses the same builder, also while holding the lock.
        self.desk.update(v["id"], state="done")
        with unittest.mock.patch.object(cli, "queue_verification", side_effect=locked_queue) as builder:
            self.hansa("verify", tid)
            builder.assert_called_once()

    def test_queue_time_verification_refuses_lanes_atomically_for_add_and_retry(self):
        _, tid = self.queue_time_gap(check="")
        other = self.tmp / "other"
        shutil.copytree(self.repo, other)
        s = self.desk.settings()
        s["lanes"]["b"] = {**s["lanes"]["a"], "repo": str(other)}
        s["lanes"]["m"] = {**s["lanes"]["a"], "merge_lane": True}
        self.assertEqual(self.desk.save_settings(s), [])
        for lane, why in (("z", "there is no lane z"), ("m", "merge lane and takes no work"),
                          ("b", "cannot reach")):
            for args in (("add", "work", "--lane", "a"), ("retry", tid, "again")):
                before = self.desk.tasks()
                with self.subTest(args=args, lane=lane), self.assertRaises(SystemExit) as error:
                    self.hansa(*args, "--verify-lane", lane)
                self.assertIn(why, str(error.exception))
                self.assertIn("nothing was queued", str(error.exception))
                self.assertEqual(self.desk.tasks(), before)
        for command in (("add", "work"), ("retry", tid, "again")):
            before = self.desk.tasks()
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.hansa(*command, "--verify-effort", "bogus")
            self.assertEqual(self.desk.tasks(), before)

    def test_queue_time_verification_unassigned_task_defers_only_the_repository_comparison(self):
        other = self.tmp / "other"
        shutil.copytree(self.repo, other)
        self.hansa("lane", "add", "b", "--repo", str(other))
        self.hansa("add", "Add hello.txt", "--verify-lane", "b")
        tid = self.desk.tasks()[-1]["id"]
        self.assertEqual(self.desk.meta(tid)["lane"], "")
        self.assertNotIn("verify_after_error", self.desk.meta(tid))
        d = Dispatcher(self.desk)
        m = self.settle(d, tid)
        self.assertEqual((m["lane"], m["state"]), ("a", "done"))
        self.assertIn("cannot reach", m["verify_after_error"])
        self.assertNotIn("verify", m)
        [item] = notify.items_for(self.desk, notify.read_log(self.desk, 0)[0], {"key": "test", "session": None})
        self.assertEqual(item["key"], ["task", tid])
        self.assertIn("verification could not be queued", item["line"])
        self.assertIn("cannot reach", item["line"])
        self.assertEqual(item["review"], tid)
        with self.assertRaises(SystemExit):
            self.hansa("add", "unassigned", "--verify-lane", "missing")

    def test_queue_time_verification_waits_for_a_killed_checks_second_run(self):
        from hansa import run
        with self.oom_counter() as vmstat:
            command = self.oom_command(self.tmp, "kill-once", vmstat)
            s = self.desk.settings()
            s["lanes"]["a"]["check"] = command
            self.assertEqual(self.desk.save_settings(s), [])
            self.hansa("add", "Add hello.txt", "--verify", "--lane", "a")
            tid = self.desk.tasks()[-1]["id"]
            d = Dispatcher(self.desk)
            original = run.finish_check
            observed = []
            def finish_check(*args):
                m = original(*args)
                if m.get("check_retry") and m["state"] == "running":
                    observed.append(m)
                    self.assertNotIn("verify", m)
                    self.assertEqual(self.queue_time_items(tid), [])
                return m
            with unittest.mock.patch.object(run, "finish_check", side_effect=finish_check):
                m = self.settle(d, tid)
            self.assertEqual(len(observed), 1)
            self.assertEqual((m["check"]["ok"], (self.tmp / "count").read_text()), (True, "2"))
            self.assertIn("verify", m)
            self.settle(d, m["verify"])

    def test_queue_time_verification_recovers_from_metadata_without_a_completion_event(self):
        _, original = self.verify_lane_task()
        m = self.desk.meta(original)
        tid = self.desk.new_task("A saved worker result", lane="a")
        # Completion metadata saved before its event, with a real branch at the recorded commit.
        self.desk.update(tid, **{k: m[k] for k in ("state", "commits", "base", "head", "branch")},
                         verify_after={"lane": "", "effort": "", "note": ""})
        self.assertFalse(any(e["task"] == tid for e in self.events("task_finished")))
        self.desk.pause("hold starts")
        Dispatcher(self.desk).tick()
        self.assertIsNotNone(self.desk.meta(tid).get("verify"))
        self.assertEqual(self.desk.meta(self.desk.meta(tid)["verify"])["kind"], "verify")
        self.assertEqual(self.queue_time_items(tid), [])

    def test_queue_time_verification_retry_builds_and_verifies_the_follow_up(self):
        d, tid = self.verify_lane_task()
        self.add_verify_lane()
        self.hansa("lane", "set", "v1", "env", "FAKE_VERDICT=holds")
        self.hansa("retry", tid, "also check the edge case", "--verify")
        retry = self.desk.tasks()[-1]["id"]
        m = self.settle(d, retry)
        self.assertEqual(self.desk.meta(tid)["state"], "replaced")
        vid = m["verify"]
        text = (self.desk.tasks_dir / vid / "task.md").read_text()
        self.assertIn("also check the edge case", text)
        self.assertIn("This task is a follow-up", text)
        self.assertEqual(self.queue_time_items(retry), [])
        self.settle(d, vid)
        self.assertEqual(self.desk.meta(vid)["verdict"], "holds")

    def test_verify_lane_free_lane_runs_the_verification(self):
        d, tid = self.verify_lane_task()
        self.add_verify_lane()
        self.hansa("lane", "set", "v1", "env", "FAKE_VERDICT=holds")
        vid = self.assert_verifies_on(tid, "v1")
        v = self.settle(d, vid)
        self.assertEqual((v["lane"], v["kind"], v["verdict"]), ("v1", "verify", "holds"))

    def test_verify_lane_prefers_free_over_running(self):
        _, tid = self.verify_lane_task()
        self.add_verify_lane("v1")
        self.add_verify_lane("v2")
        busy = self.desk.new_task("checking", lane="v1", kind="verify")
        self.desk.update(busy, state="running")
        vid = self.assert_verifies_on(tid, "v2")
        self.desk.update(vid, state="done")
        self.desk.update(busy, state="queued")
        self.assert_verifies_on(tid, "v2")  # queued work also prevents a lane being free

    def test_verify_lane_busy_lanes_choose_fewest_queued(self):
        _, tid = self.verify_lane_task()
        for lane, queued in (("v1", 2), ("v2", 1)):
            self.add_verify_lane(lane)
            busy = self.desk.new_task("checking", lane=lane, kind="verify")
            self.desk.update(busy, state="running")
            for _ in range(queued):
                self.desk.new_task("waiting", lane=lane, kind="verify")
        self.assert_verifies_on(tid, "v2")

    def test_verify_lane_free_lanes_follow_settings_order(self):
        _, tid = self.verify_lane_task()
        self.add_verify_lane("v2")
        self.add_verify_lane("v1")
        first = next(n for n, ln in self.desk.settings()["lanes"].items() if ln.get("verify_for"))
        vid = self.assert_verifies_on(tid, first)
        self.desk.update(vid, state="done")
        for lane in ("v1", "v2"):
            busy = self.desk.new_task("checking", lane=lane, kind="verify")
            self.desk.update(busy, state="running")
        self.assert_verifies_on(tid, first)  # ties among busy lanes follow the same order

    def test_verify_lane_with_a_queued_try_is_chosen_as_free(self):
        from hansa import run
        d, tid = self.verify_lane_task()
        self.add_verify_lane("v1")
        self.add_verify_lane("v2")
        first = next(n for n, ln in self.desk.settings()["lanes"].items() if ln.get("verify_for"))
        run.write_try(self.desk, first, {"id": "y1", "phase": "queued", "asked": now()})
        vid = self.assert_verifies_on(tid, first)
        with unittest.mock.patch.object(run, "start_try", return_value=None), \
                unittest.mock.patch.object(run, "start", return_value=None) as start:
            d.tick()
        start.assert_not_called()
        self.assertEqual(self.desk.meta(vid)["state"], "queued")
        run.end_try(self.desk, first, {"ok": True})
        self.assertEqual(self.settle(d, vid)["state"], "done")

    def test_verify_without_verify_lanes_uses_own_lane(self):
        _, tid = self.verify_lane_task()
        self.assert_verifies_on(tid, "a", automatic=False)

    def test_verify_lane_explicit_lane_overrides_automatic_choice(self):
        _, tid = self.verify_lane_task()
        self.hansa("lane", "add", "b", "--like", "a")
        self.add_verify_lane("v1")
        self.add_verify_lane("v2", "b")  # an explicit verify lane need not list the task's lane
        for lane in ("b", "v2"):
            with self.subTest(lane=lane):
                out = self.hansa("verify", tid, "--lane", lane)
                vid = self.desk.meta(tid)["verify"]
                self.assertEqual(self.desk.meta(vid)["lane"], lane)
                self.assertIn(f"{vid} queued on lane {lane}:", out)
                self.assertNotIn("chosen as a verify lane", out)
                self.desk.update(vid, state="done", verdict="holds")
        self.hansa("lane", "set", "v1", "verify_for", "none")
        self.assert_verifies_on(tid, "a", automatic=False)  # v2 verifies b, so it does not match a

    def test_verify_lane_refuses_add_retry_and_direct_work(self):
        _, tid = self.verify_lane_task()
        self.add_verify_lane()
        before = self.desk.tasks()
        for args in (("add", "--lane", "v1", "work"), ("retry", tid, "--lane", "v1", "again")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as e:
                self.hansa(*args)
            self.assertIn("lane v1 is a verify lane and takes only verifications", str(e.exception))
            self.assertIn("nothing was queued", str(e.exception))
            self.assertEqual(self.desk.tasks(), before)
        with self.assertRaises(SystemExit) as e:
            self.desk.new_task("direct work", lane="v1")
        self.assertIn("lane v1 is a verify lane and takes only verifications", str(e.exception))
        self.assertEqual(self.desk.tasks(), before)

    def test_verify_lane_automatic_work_assignment_and_dispatch_guards(self):
        from hansa import run
        self.add_verify_lane("0")  # first ordinary automatic candidate before this feature
        s = self.desk.settings()
        s["providers"]["verifier"] = dict(s["providers"]["claude"])
        s["lanes"]["0"]["providers"] = ["verifier"]
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.desk.set_provider_state("verifier", unreachable_since=now(), unreachable_reason="offline")
        self.assertIn("0 tasks wait for it", views.provider_status_problem(
            self.desk, self.desk.settings(), "verifier", [self.desk.meta(tid)]))
        self.assertIn("ready for lane a", waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set()))
        self.assertIsNone(run.start(self.desk, tid, "0", "claude"))
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertEqual(self.settle(d, tid)["lane"], "a")
        # An old or hand-written queue entry cannot bypass the dispatcher or its explanation.
        stale = self.desk.new_task("work")
        self.desk.update(stale, lane="0")
        d.tick()
        self.assertEqual(self.desk.meta(stale)["state"], "queued")
        self.assertIn("lane 0 is a verify lane and takes only verifications",
                      waiting_reason(self.desk, self.desk.settings(), self.desk.meta(stale), set()))
        self.assertIn("1 task waits for it", views.provider_status_problem(
            self.desk, self.desk.settings(), "verifier", [{**self.desk.meta(stale), "kind": "verify"}]))
        self.desk.set_provider_state("verifier", unreachable_since=0, unreachable_reason="")
        self.hansa("lane", "set", "0", "verify_for", "none")
        self.hansa("lane", "set", "a", "verify_for", "0")
        self.desk.update(stale, lane="")
        self.assertIn("ready for lane 0", waiting_reason(self.desk, self.desk.settings(), self.desk.meta(stale), set()))

    def test_verify_lane_dispatcher_skips_ready_first_candidate(self):
        from hansa import run
        self.add_verify_lane("0")
        s = self.desk.settings()
        self.assertEqual(sorted(s["lanes"])[0], "0")
        self.assertEqual(provider_problem(self.desk, s, "claude"), "")
        tid = self.desk.new_task("Unassigned work")
        # Observe the dispatcher's choice independently of start's own guard.
        with unittest.mock.patch.object(run, "start", return_value=None) as start:
            Dispatcher(self.desk).tick()
        start.assert_called_once_with(self.desk, tid, "a", "claude")
        self.assertEqual(self.desk.meta(tid)["state"], "queued")

    def test_verify_lane_waiting_reason_excludes_ready_first_candidate(self):
        self.add_verify_lane("0")
        s = self.desk.settings()
        s["providers"]["verifier"] = dict(s["providers"]["claude"])
        s["lanes"]["0"]["providers"] = ["verifier"]
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.set_provider_state("claude", cool_until=now() + 600, reason="taking a rest")
        self.assertEqual(sorted(s["lanes"])[0], "0")
        self.assertEqual(provider_problem(self.desk, s, "verifier"), "")
        tid = self.desk.new_task("Unassigned work")
        reason = waiting_reason(self.desk, s, self.desk.meta(tid), set())
        self.assertIn("lane a has no provider ready (claude: resting", reason)
        self.assertNotIn("lane 0", reason)

    def test_verify_lane_set_refuses_repo(self):
        self.add_verify_lane()
        before = self.desk.settings_path.read_bytes()
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as e:
            self.hansa("lane", "set", "a", "repo", str(self.repo))
        self.assertEqual(e.exception.code, 2)
        with unittest.mock.patch("hansa.cli.cmd_help") as helped:
            main(["help"])
        field = next(x for x in helped.call_args[0][0].lane_commands["set"]._actions if x.dest == "field")
        self.assertNotIn("repo", field.choices)  # from the parser: argparse's message differs by Python
        self.assertIn("repo", errors.getvalue())
        self.assertEqual(self.desk.settings_path.read_bytes(), before)

    def test_verify_lane_settings_recheck_relationships_on_every_save(self):
        self.add_verify_lane()
        other = self.tmp / "other"
        shutil.copytree(self.repo, other)
        before = self.desk.settings_path.read_bytes()
        for args, reason in ((("a", "merge_lane", "true"), "merge lane"),
                             (("a", "verify_for", "v1"), "verify lane"),
                             (("v1", "merge_lane", "true"), "merge lane cannot be a verify lane")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as e:
                self.hansa("lane", "set", *args)
            self.assertIn("lane v1:", str(e.exception))
            self.assertIn(reason, str(e.exception))
            self.assertEqual(self.desk.settings_path.read_bytes(), before)
        s = self.desk.settings()
        s["lanes"]["a"]["repo"] = str(other)
        self.assertIn("lane v1: verify_for cannot name lane a: it is on another repository",
                      self.desk.save_settings(s))
        self.assertEqual(self.desk.settings_path.read_bytes(), before)
        s = self.desk.settings()
        del s["lanes"]["a"]
        self.assertTrue(any("lane v1:" in p and "no lane a" in p for p in self.desk.save_settings(s)))
        self.assertEqual(self.desk.settings_path.read_bytes(), before)

    def test_verify_lane_like_copies_verify_for(self):
        self.add_verify_lane()
        self.hansa("lane", "add", "v3", "--like", "v1")
        self.assertEqual(self.desk.settings()["lanes"]["v3"]["verify_for"], ["a"])
        self.hansa("lane", "set", "v1", "verify_for", "none")
        self.assertEqual(self.desk.settings()["lanes"]["v3"]["verify_for"], ["a"])

    def test_verify_lane_views_name_served_lanes_and_verifiers(self):
        self.hansa("lane", "add", "b", "--like", "a")
        self.add_verify_lane("v1", "a", "b")
        self.add_verify_lane("v2")
        line = "verify lane for lanes a, b; takes only verifications"
        for args in (("lane",), ("status",), ("explain", "lane", "v1")):
            with self.subTest(args=args):
                self.assertIn(line, self.hansa(*args))
        self.assertIn("verifications on lanes v1, v2", self.hansa("explain", "lane", "a"))
        self.assertIn("verifications on lanes v1", self.hansa("explain", "lane", "b"))

    def test_show_finished_verification_does_not_offer_close(self):
        for verdict in ("holds", "holds, with notes", "does not hold", "unsure", ""):
            with self.subTest(verdict=verdict):
                tid, vid, _ = self.verdict_message(verdict)
                shown = self.hansa("show", vid)
                self.assertIn("next:", shown)
                self.assertIn(tid, shown.split("next: ", 1)[1])
                self.assertNotIn(f"hansa close {vid}", shown)

    def test_failed_verification_suggested_retry_keeps_verification_request(self):
        self.hansa("lane", "add", "b", "--like", "a")
        for options in ({"lane": "", "effort": "", "note": ""},
                        {"lane": "b", "effort": "", "note": ""},
                        {"lane": "", "effort": "high", "note": ""},
                        {"lane": "b", "effort": "high", "note": "check ordinary use"}):
            with self.subTest(options=options):
                tid, vid, nxt = self.verdict_message("does not hold", verify_after=options)
                retry = f'hansa retry {tid} "fix what {vid} found: ..." --verify'
                for text in (nxt, self.hansa("show", tid), self.hansa("show", vid)):
                    self.assertIn(retry, text)
                    self.assertIn(f"hansa merge {tid} --despite-check", text)
                    for field in ("lane", "effort"):
                        if options[field]:
                            self.assertIn(f"--verify-{field} {options[field]}", text)
                        else:
                            self.assertNotIn(f"--verify-{field}", text)
                # Copy the offered command: queue-time verification reaches the follow-up.
                offered = nxt[nxt.index("hansa retry"):].split(" · ", 1)[0]
                follow = self.hansa(*shlex.split(offered)[1:]).split()[0]
                request = self.desk.meta(follow)["verify_after"]
                self.assertEqual((request["lane"], request["effort"]), (options["lane"], options["effort"]))

    def test_failed_manual_verification_suggested_retry_keeps_lane_and_effort(self):
        self.hansa("lane", "add", "b", "--like", "a")
        tid, vid, _ = self.verdict_message("does not hold")
        self.desk.update(vid, lane="b", effort="high")
        nxt = notify._next_step(self.desk, vid)
        for text in (nxt, self.hansa("show", tid)):
            self.assertIn(f'hansa retry {tid} "fix what {vid} found: ..." --verify', text)
            self.assertIn("--verify-lane b", text)
            self.assertIn("--verify-effort high", text)
        offered = nxt[nxt.index("hansa retry"):].split(" · ", 1)[0]
        follow = self.hansa(*shlex.split(offered)[1:]).split()[0]
        self.assertEqual(self.desk.meta(follow)["verify_after"], {"lane": "b", "effort": "high", "note": ""})

    def test_wait_finished_verification_includes_verdict_on_its_line(self):
        for verdict in ("holds", "holds, with notes", "does not hold", "unsure"):
            with self.subTest(verdict=verdict):
                tid, vid, _ = self.verdict_message(verdict)
                lines = self.hansa("wait", vid).splitlines()
                line = next(line for line in lines if line.startswith(f"{vid} done:"))
                self.assertIn(f"verdict: {verdict}", line)
                self.assertIn(f"hansa show {vid}", line)
                ordinary = self.hansa("wait", tid)
                self.assertIn(f"{tid} done: Add hello.txt", ordinary)
                self.assertIn(f"hansa show {tid}", ordinary)
                self.assertNotIn("verdict:", ordinary)

    def repeated_verdicts(self, *verdicts):
        self.hansa("goal", "add", "Monthly reports")
        commit = self.git_out("rev-parse", "HEAD")
        tid = self.desk.new_task("Export CSV", lane="a", state="done", goal="g1", branch="main",
                                 commits=1, base=commit, head=commit)
        for verdict in verdicts:
            self.hansa("verify", tid)
            vid = self.desk.meta(tid)["verify"]
            self.desk.update(vid, state="done", verdict=verdict)
        return tid

    def test_opposite_verdict_show(self):
        tid = self.repeated_verdicts("does not hold", "holds")
        self.assertIn("t0003: holds (t0002 judged the same commit: does not hold); hansa show t0003",
                      self.hansa("show", tid))

    def test_opposite_verdict_status(self):
        self.repeated_verdicts("does not hold", "holds")
        self.assertIn("verification t0003: holds (t0002 judged the same commit: does not hold)", self.hansa("status"))

    def test_opposite_verdict_goal_evidence(self):
        self.repeated_verdicts("does not hold", "holds")
        self.assertIn("verification: holds (t0003; t0002 judged the same commit: does not hold)",
                      self.hansa("goal", "show", "g1"))

    def test_opposite_verdict_goal_rows_give_each_verifications_own_answer(self):
        self.repeated_verdicts("does not hold", "holds", "unsure", "")
        lines = self.hansa("goal", "show", "g1").splitlines()
        for vid, verdict in (("t0002", "does not hold"), ("t0003", "holds"), ("t0004", "unsure"), ("t0005", "")):
            row = next(line for line in lines if line.startswith(vid + " "))
            self.assertTrue(row.endswith("verification of t0001" + (" · " + verdict if verdict else "")), row)

    def test_opposite_verdict_post(self):
        self.repeated_verdicts("does not hold", "holds")
        [post] = notify.items_for(self.desk, [{"event": "task_finished", "task": "t0003", "state": "done"}], {})
        self.assertIn("verdict: holds (t0002 judged the same commit: does not hold)", post["line"])
        self.assertIn("hansa merge t0001", post["line"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_opposite_verdict_page_in_both_languages(self):
        from hansa import goals, web
        tid = self.repeated_verdicts("does not hold", "holds")
        harness = self.tmp / "verdict.js"
        harness.write_text(self.PAGE_HARNESS)
        replies = {"/api/status": views.status(self.desk), "/api/tasks": views.task_list(self.desk),
                   "/api/goals": goals.page_list(self.desk), "/api/task?id=" + tid: views.task_page(self.desk, tid),
                   "/api/task?id=t0003": views.task_page(self.desk, "t0003")}
        for language, expected, goal in (
                ("en", "holds (t0002 judged the same commit: does not hold)",
                 "holds (t0003; t0002 judged the same commit: does not hold)"),
                ("zh", "通过（t0002 对同一提交的核验结论：未通过）", "通过（t0003；t0002 对同一提交的核验结论：未通过）")):
            result = subprocess.run(["node", str(harness), str(web.UI), "opposite-verdict", language],
                                    input=json.dumps(replies), capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            page = json.loads(result.stdout)
            for place in ("step", "report", "tasks", "review", "goal"):
                with self.subTest(language=language, place=place):
                    self.assertIn(goal if place == "goal" else expected, page[place])
            self.assertTrue(any("t0002" in note for note in page["muted"]))

    def test_opposite_verdict_step_distinguishes_a_later_unsure_attempt(self):
        tid = self.repeated_verdicts("does not hold", "holds", "unsure")
        page = views.task_page(self.desk, tid)
        related = {"t0004": views.task_page(self.desk, "t0004")["meta"]}
        step = self.task_steps_page(page["meta"], "en", related)["steps"][-1]["text"]
        self.assertIn("unsure", step)
        self.assertIn("holds (t0003; t0002 judged the same commit: does not hold)", step)
        self.assertNotIn("unsure (t0002", step)

    def test_opposite_verdict_requires_same_task_and_commit(self):
        tid = self.repeated_verdicts("does not hold", "holds")
        self.desk.update("t0002", start_from="b" * 40, base="b" * 40)
        self.assertNotIn("judged the same commit", self.hansa("show", tid))
        follow = self.desk.new_task("Follow-up", parent=tid, lane="a", state="done", head="b" * 40, commits=1)
        self.desk.update("t0002", verdict="holds")
        vid = self.desk.new_task("Verify follow-up", parent=follow, kind="verify", state="done",
                                 start_from="b" * 40, verdict="does not hold")
        self.desk.update(follow, verify=vid)
        self.assertNotIn("judged the same commit", self.hansa("show", follow))

    def test_opposite_verdict_holds_with_notes_is_still_holds(self):
        tid = self.repeated_verdicts("holds", "holds, with notes", "holds")
        for vid in ("t0003", "t0004"):
            self.desk.update(tid, verify=vid)
            self.assertNotIn("judged the same commit", self.hansa("show", tid))

    def test_opposite_verdict_excludes_inconclusive_cancelled_and_blocked(self):
        tid = self.repeated_verdicts("unsure", "holds")
        for state, verdict in (("done", "unsure"), ("done", ""), ("cancelled", "does not hold"),
                               ("blocked", "does not hold"), ("failed", "does not hold")):
            with self.subTest(state=state, verdict=verdict):
                self.desk.update("t0002", state=state, verdict=verdict)
                self.assertNotIn("judged the same commit", self.hansa("show", tid))

    def test_opposite_verdict_survives_a_second_holds(self):
        tid = self.repeated_verdicts("does not hold", "holds", "holds")
        self.assertIn("t0004: holds (t0002 judged the same commit: does not hold)", self.hansa("show", tid))

    def test_opposite_verdict_latest_disagreement_survives_agreement_and_unsure(self):
        tid = self.repeated_verdicts("does not hold", "does not hold", "holds, with notes", "holds", "unsure")
        self.assertIn("verdict: holds, with notes (t0003 judged the same commit: does not hold)",
                      notify.task_line(self.desk, self.desk.meta("t0004")))
        self.assertIn("t0005: holds (t0003 judged the same commit: does not hold); latest: t0006: unsure",
                      self.hansa("show", tid))

    def test_opposite_verdict_from_holding_to_refusal(self):
        tid = self.repeated_verdicts("holds", "does not hold")
        for earlier in ("holds", "holds, with notes"):
            self.desk.update("t0002", verdict=earlier)
            self.assertIn(f"t0003: does not hold (t0002 judged the same commit: {earlier})", self.hansa("show", tid))

    def test_opposite_verdict_waits_for_a_definite_answer(self):
        tid = self.repeated_verdicts("does not hold", "")
        for state in ("queued", "running"):
            self.desk.update("t0003", state=state)
            shown = self.hansa("show", tid)
            self.assertIn(f"t0002: does not hold; latest: t0003 {state}", shown)
            self.assertNotIn("judged the same commit", shown)

    def test_standing_verdict_survives_inconclusive_verifications(self):
        from hansa.run import _latest_verdict, unverified_note
        for outcome in ("cancelled", "failed", "none", "unsure"):
            with self.subTest(later=outcome):
                d, tid, first = self.task_with_verdict("does not hold", name=outcome + ".py")
                later = self.later_verification(d, tid, outcome)
                with self.assertRaises(SystemExit) as refused:
                    self.hansa("merge", tid)
                self.assertIn(first, str(refused.exception))
                self.assertEqual(_latest_verdict(self.desk, self.desk.meta(tid)), "does not hold")
                self.assertIn(first, unverified_note(self.desk, self.desk.meta(tid)))
                shown = self.hansa("show", tid)
                self.assertIn(first + ": does not hold", shown)
                self.assertIn(later, shown)
                self.assertIn("unsure" if outcome == "unsure" else "without a verdict", shown)
                self.assertIn("merged into main", self.hansa("merge", tid, "--despite-check"))
                self.assertTrue(self.events("task_merged")[-1]["despite_check"])

    def test_later_definite_verdict_replaces_the_standing_verdict(self):
        for verdict in ("holds", "holds, with notes", "does not hold"):
            with self.subTest(later=verdict):
                d, tid, first = self.task_with_verdict("does not hold", name=verdict.replace(" ", "_") + ".py")
                later = self.later_verification(d, tid, verdict)
                self.assertIn(later + ": " + verdict, self.hansa("show", tid))
                if verdict == "does not hold":
                    with self.assertRaises(SystemExit) as refused:
                        self.hansa("merge", tid)
                    self.assertIn(later, str(refused.exception))
                    self.hansa("close", tid)
                else:
                    self.assertIn("merged into main", self.hansa("merge", tid))

    def test_standing_verdict_does_not_hide_a_pending_verification(self):
        _, tid, first = self.task_with_verdict("does not hold")
        self.hansa("verify", tid)
        pending = self.desk.meta(tid)["verify"]
        for command in ("merge", "verify"):
            with self.assertRaises(SystemExit) as refused:
                self.hansa(command, tid)
            self.assertIn(pending, str(refused.exception))
        self.assertIn(pending, self.hansa("show", tid))
        self.assertEqual(views.verification(self.desk, self.desk.meta(tid))["state"], "queued")

    def test_verification_scratch_ref_keeps_changed_and_new_files_without_changing_the_stash(self):
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        parent = self.settle(d, tid)
        # A pre-existing stash reflog entry is left alone, as is an older verification's show output.
        legacy = self.desk.new_task("Old verification", kind="verify", parent=tid, lane="a", state="done")
        sh("git", "update-ref", "--create-reflog", "-m", f"hansa: {legacy} scratch changes", "refs/stash",
           parent["head"], cwd=self.repo)
        before = sh_out("git", "stash", "list", cwd=self.repo)
        self.assertIn(f"hansa: {legacy} scratch changes", before)
        v = self.scratch_verification(d, tid)
        ref = f"refs/hansa/scratch/{v['id']}"
        self.assertEqual(sh_out("git", "stash", "list", cwd=self.repo), before)
        self.assertEqual(sh_out("git", "show", f"{ref}:hello.txt", cwd=self.repo), f"hello from {v['id']}")
        self.assertEqual(sh_out("git", "show", f"{ref}:scratch.txt", cwd=self.repo), "scratch evidence")
        wt = Path(v["worktree"])
        self.assertEqual(sh_out("git", "status", "--porcelain", cwd=wt), "")
        self.assertEqual(sh_out("git", "rev-parse", "HEAD", cwd=wt), parent["head"])
        shown = self.hansa("show", v["id"])
        [line] = [x for x in shown.splitlines() if "scratch changes" in x]
        command = shlex.split(line[line.index("hansa git "):])
        self.assertEqual(command, ["hansa", "git", "a", "show", ref])
        patch = self.hansa(*command[1:])
        self.assertIn("diff --git a/hello.txt b/hello.txt", patch)
        self.assertIn("diff --git a/scratch.txt b/scratch.txt", patch)
        self.assertIn(f"+hello from {v['id']}", patch)
        self.assertIn("+scratch evidence", patch)
        self.assertNotIn("scratch changes", self.hansa("show", legacy))

    def test_two_verifications_keep_separate_scratch_refs_and_leave_the_stash_empty(self):
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.settle(d, tid)
        first = self.scratch_verification(d, tid, "first evidence")
        second = self.scratch_verification(d, tid, "second evidence")
        refs = sh_out("git", "for-each-ref", "--format=%(refname)", "refs/hansa/scratch/", cwd=self.repo).splitlines()
        self.assertEqual(refs, [f"refs/hansa/scratch/{v['id']}" for v in (first, second)])
        for v, text in ((first, "first evidence"), (second, "second evidence")):
            self.assertEqual(sh_out("git", "show", f"refs/hansa/scratch/{v['id']}:scratch.txt", cwd=self.repo), text)
        self.assertEqual(sh_out("git", "stash", "list", cwd=self.repo), "")
        self.assertEqual(sh_out("git", "status", "--porcelain", cwd=Path(second["worktree"])), "")

    def test_daily_trim_removes_only_old_verification_scratch_refs(self):
        from hansa import disk
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.settle(d, tid)
        old = self.scratch_verification(d, tid, "old evidence")
        young = self.scratch_verification(d, tid, "young evidence")
        # Seed the refs independently: without the trim change this fails at the removal, not the save.
        for v in (old, young):
            ref = f"refs/hansa/scratch/{v['id']}"
            sh("git", "update-ref", ref, v["head"], cwd=self.repo)
            self.desk.update(v["id"], scratch_ref=ref)
        at = time.time()
        self.desk.update(old["id"], finished=at - disk.TRIM_AFTER - 60)
        self.desk.update(young["id"], finished=at - disk.TRIM_AFTER + 60)
        # The recorded repository still owns the refs if the lane has since been removed.
        s = self.desk.settings()
        s["lanes"].pop("a")
        self.assertEqual(self.desk.save_settings(s), [])
        disk.trim(self.desk, at)
        refs = sh_out("git", "for-each-ref", "--format=%(refname)", "refs/hansa/scratch/", cwd=self.repo).splitlines()
        self.assertEqual(refs, [f"refs/hansa/scratch/{young['id']}"])
        self.assertFalse(self.desk.meta(old["id"]).get("scratch_ref"))
        self.assertEqual(self.desk.meta(young["id"])["scratch_ref"], refs[0])
        disk.trim(self.desk, at + 1)
        self.assertEqual(sh_out("git", "for-each-ref", "--format=%(refname)", "refs/hansa/scratch/", cwd=self.repo), refs[0])

    def test_verify_on_another_lane_runs_there_and_stays_a_verification(self):
        seen = self.tmp / "argv.jsonl"
        d, t1, t2 = self.two_lanes()
        s = self.desk.settings()
        s["providers"]["other"] = {**s["providers"]["claude"]}
        s["lanes"]["b"].update(providers=["other"], check="exit 1",
                               env={"FAKE_VERDICT": "holds", "FAKE_SHOW_ARGV": str(seen)})
        other = self.tmp / "other"  # a lane on another repository cannot reach the change
        shutil.copytree(self.repo, other)
        s["lanes"]["c"] = {**json.loads(json.dumps(s["lanes"]["a"])), "repo": str(other)}
        self.assertEqual(self.desk.save_settings(s), [])
        before = len(self.desk.tasks())
        for lane, said in (("c", f"lane c cannot reach {t1}'s change: it is on {other}"), ("z", "there is no lane z")):
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "verify", t1, "--lane", lane])
            self.assertIn(said, str(e.exception))
            self.assertIn("nothing was queued", str(e.exception))
        self.assertEqual((len(self.desk.tasks()), self.desk.meta(t1).get("verify")), (before, None))
        with contextlib.redirect_stdout(io.StringIO()) as helped, self.assertRaises(SystemExit):
            main(["verify", "--help"])
        self.assertIn("By default it uses a verify lane listing the task's lane", " ".join(helped.getvalue().split()))
        self.assertIn("Without one it runs on the task's own lane", " ".join(helped.getvalue().split()))
        self.assertIn("--lane LANE", helped.getvalue())
        out = self.hansa("verify", t1, "--lane", "b")
        vid = self.desk.meta(t1)["verify"]
        self.assertIn(f"{vid} queued on lane b:", out)
        v = self.settle(d, vid)
        self.assertEqual((v["lane"], v["provider"], v["kind"], v["verdict"], v.get("check")),
                         ("b", "other", "verify", "holds", None))  # b's provider; never checked
        self.assertEqual((v["commits"], v["files"]), (0, []))  # its scratch changes are set aside
        self.assertEqual(sh_out("git", "stash", "list", cwd=Path(v["worktree"])), "")
        self.assertEqual(v["scratch_ref"], f"refs/hansa/scratch/{vid}")
        self.assertEqual(Path(v["worktree"]), self.desk.worktrees_dir / "b")
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assertIn("checking another worker's finished task", argv[argv.index("--append-system-prompt") + 1])
        shown = views.show_text(self.desk, vid)
        self.assertIn(f"{vid} · done · lane b · other", shown)
        self.assertIn(f"hansa git b show refs/hansa/scratch/{vid}", shown)
        self.assertIn(f"it ran on lane b, not {t1}'s own lane a", shown)
        self.assertIn(f"verification (a worker ran the change): {vid}: holds; on lane b", views.show_text(self.desk, t1))
        with self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "merge", vid])  # never merged, on any lane
        with contextlib.redirect_stdout(io.StringIO()):  # verified again on its own lane: the first one is closed
            main(["--desk", str(self.desk.root), "verify", t1])
        v2 = self.desk.meta(t1)["verify"]
        self.assertEqual(self.desk.meta(v2)["lane"], "a")
        self.assertEqual(self.desk.meta(vid)["closed"], f"closed: {v2} verifies {t1} again")
        self.assertNotIn("; on lane", views.show_text(self.desk, t1))
        self.assertNotIn("own lane", views.show_text(self.desk, v2))
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", t2, "--lane", "a"])
        v3 = self.desk.meta(t2)["verify"]
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "close", t2])
        self.assertEqual((self.desk.meta(v3)["lane"], self.desk.meta(v3)["state"], self.desk.meta(v3)["error"]),
                         ("a", "cancelled", f"closed: {t2} was cancelled"))  # stopped with its task, from another lane

    def test_verify_of_a_task_whose_lane_is_gone(self):
        d, t1, t2 = self.two_lanes()
        s = self.desk.settings()
        other = self.tmp / "other"  # a copy of the repository without the task's branch
        subprocess.run(["git", "clone", "-q", str(self.repo), str(other)], check=True)
        s["lanes"]["c"] = {**json.loads(json.dumps(s["lanes"]["a"])), "repo": str(other)}
        del s["lanes"]["a"]  # removed after t1 ran
        self.assertEqual(self.desk.save_settings(s), [])
        before = len(self.desk.tasks())
        for lane, said in (([], f"{t1}'s lane a is no longer on the desk; verify it with --lane L"),
                           (["--lane", "a"], f"{t1}'s lane a is no longer on the desk; verify it with --lane L"),
                           (["--lane", "c"], f"lane c's repository {other} has no branch task/{t1} at {t1}'s change"),
                           (["--lane", "z"], "there is no lane z")):
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "verify", t1, *lane])
            self.assertIsInstance(e.exception.code, str)
            self.assertIn(said, str(e.exception))
            self.assertIn("nothing was queued", str(e.exception))
        self.assertEqual((len(self.desk.tasks()), self.desk.meta(t1).get("verify")), (before, None))
        out = self.hansa("verify", t1, "--lane", "b")  # b is on the repository where t1's branch is
        vid = self.desk.meta(t1)["verify"]
        self.assertIn(f"{vid} queued on lane b:", out)
        v = self.settle(d, vid)
        self.assertEqual((v["lane"], v["state"], v["kind"]), ("b", "done", "verify"))

    def test_a_verification_that_ended_stays_as_it_ended_when_its_task_closes(self):
        d = Dispatcher(self.desk)
        t1, t2, t3 = (self.desk.new_task(f"Add hello.txt {n}") for n in (1, 2, 3))
        for t in (t1, t2, t3):
            self.settle(d, t)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_VERDICT": "holds"}
        self.assertEqual(self.desk.save_settings(s), [])
        with contextlib.redirect_stdout(io.StringIO()):
            for t in (t1, t2):
                main(["--desk", str(self.desk.root), "verify", t])
        v1, v2 = (self.desk.meta(t)["verify"] for t in (t1, t2))
        for v in (v1, v2):
            self.assertEqual(self.settle(d, v)["verdict"], "holds")
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", t3])
        v3 = self.desk.meta(t3)["verify"]
        self.assertEqual(self.desk.meta(v3)["state"], "queued")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main(["--desk", str(self.desk.root), "merge", t1])
            main(["--desk", str(self.desk.root), "close", t2])
            main(["--desk", str(self.desk.root), "close", t3])
        self.assertNotIn("nothing verified", out.getvalue())  # v1 holds, kept after the merge
        self.assertIsNone(self.desk.meta(t1).get("unverified"))
        for v, t, why in ((v1, t1, "merged"), (v2, t2, "cancelled")):
            m = self.desk.meta(v)
            self.assertEqual((m["state"], m["verdict"], m.get("error", ""), m["closed"]),
                             ("done", "holds", "", f"closed: {t} was {why}"))
            self.assertIn(f"verification (a worker ran the change): {v}: holds", views.show_text(self.desk, t))
        m = self.desk.meta(v3)  # still queued: stopped with its task, as before
        self.assertEqual((m["state"], m["error"]), ("cancelled", f"closed: {t3} was cancelled"))
        st = views.status(self.desk)
        self.assertEqual((st["review"], st["queued"], st["running"]), ([], [], []))
        self.assertNotIn("waiting for review", views.status_text(st))
        self.assertIn(f"{v1}, the verification of {t1}, ended: verdict: holds",
                      notify.task_line(self.desk, self.desk.meta(v1)))
        self.assertNotIn("merge or send back", notify.task_line(self.desk, self.desk.meta(v1)))
        t4 = self.desk.new_task("Add hello.txt 4")  # hansa close on an ended verification itself: kept as well
        self.settle(d, t4)
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", t4])
        v4 = self.desk.meta(t4)["verify"]
        self.settle(d, v4)
        for v, why in ((v4, f"closed: {v4} was closed with hansa close"), (v1, f"closed: {t1} was merged")):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                main(["--desk", str(self.desk.root), "close", v])
            self.assertEqual(out.getvalue(), f"{v} closed; it stays done, verdict: holds\n")
            m = self.desk.meta(v)
            self.assertEqual((m["state"], m["verdict"], m.get("error", ""), m["closed"]), ("done", "holds", "", why))
            shown = views.show_text(self.desk, v)
            self.assertIn(f"\n{why}\n", shown)
            self.assertNotIn("error:", shown)
        evs = [e for e in map(json.loads, self.desk.events_path.read_text().splitlines()) if e.get("task") in (v1, v4)]
        self.assertEqual([e["event"] for e in evs if e["event"] in ("task_cancel", "verification_closed")],
                         ["verification_closed"])  # v4, which it closed; v1 was closed already, and neither cancelled
        self.assertEqual(evs[-1]["task"], v4)
        self.assertEqual(self.desk.meta(t4)["state"], "done")  # its task still waits for review, verified
        from hansa.run import unverified_note
        self.assertEqual(unverified_note(self.desk, self.desk.meta(t4)), "")  # v4's verdict still counts
        self.assertEqual([m["id"] for m in views.status(self.desk)["review"]], [t4])

    def test_a_verification_closed_the_old_way_shows_as_the_rule_has_it_now(self):
        d = Dispatcher(self.desk)
        t = self.desk.new_task("Add hello.txt")
        self.settle(d, t)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_VERDICT": "holds"}
        self.assertEqual(self.desk.save_settings(s), [])
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", t])
        v = self.desk.meta(t)["verify"]
        self.settle(d, v)
        # as hansa recorded an ended verification when its task closed, before it kept one as it ended
        self.desk.update(v, state="cancelled", error=f"closed: {t} was merged")
        before = (self.desk.tasks_dir / v / "meta.json").read_text()
        shown = views.show_text(self.desk, v)
        self.assertTrue(shown.startswith(f"{v} · done · "), shown)
        self.assertIn(f"\nclosed: {t} was merged\n", shown)
        self.assertIn("verdict: holds", shown)
        self.assertNotIn("error:", shown)
        self.assertNotIn("cancelled", shown)
        self.assertNotIn("next:", shown)  # nothing is left to do with it
        self.assertIn(f"verification (a worker ran the change): {v}: holds", views.show_text(self.desk, t))
        self.assertEqual((self.desk.tasks_dir / v / "meta.json").read_text(), before)  # the record stays
        t2 = self.desk.new_task("Add hello.txt 2")  # one closed while still queued was never done: as it is
        self.settle(d, t2)
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", t2])
            main(["--desk", str(self.desk.root), "close", t2])
        v2 = self.desk.meta(t2)["verify"]
        shown = views.show_text(self.desk, v2)
        self.assertTrue(shown.startswith(f"{v2} · cancelled · "), shown)
        self.assertIn(f"error: closed: {t2} was cancelled", shown)

    def test_add_after_follows_latest_retry_even_across_lanes(self):
        self.hansa("lane", "add", "b", "--like", "a")
        first = self.desk.new_task("Earlier change", lane="a")
        self.desk.update(first, state="done")
        tid = self.hansa("add", "Needs earlier change", "--lane", "a", "--after", first).split()[0]
        second = self.hansa("retry", first, "Revise", "--lane", "b").split()[0]
        self.desk.update(second, state="done")
        latest = self.hansa("retry", second, "Revise again").split()[0]
        # A verification is a child too, but must not become the prerequisite.
        self.desk.new_task("Verify", kind="verify", parent=latest, lane="b")
        why = waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set())
        self.assertIn(latest, why)
        self.assertIn(first, why)
        self.assertNotIn(second, why)
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, latest)["state"], "done")
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.hansa("merge", latest)
        self.assertEqual(self.settle(d, tid)["base"], self.desk.meta(latest)["merge_commit"])

    def test_add_after_latest_retry_failure_names_original_and_latest(self):
        first = self.desk.new_task("First", lane="a")
        self.desk.update(first, state="failed")
        latest = self.hansa("retry", first, "Fix").split()[0]
        tid = self.hansa("add", "Needs fix", "--after", first).split()[0]
        self.desk.update(latest, state="failed")
        Dispatcher(self.desk).tick()
        [event] = self.events("task_after_held")
        item = notify._item(self.desk, event)
        for text in (item[1], self.hansa("status"), self.hansa("show", tid)):
            for word in (tid, first, latest, "failed", f"hansa retry {latest}"):
                self.assertIn(word, text)

    def test_add_after_cancel_and_retry_keeps_dependencies(self):
        first = self.desk.new_task("Earlier", lane="a")
        self.desk.update(first, state="done")
        tid = self.hansa("add", "Waiting", "--lane", "a", "--after", first).split()[0]
        self.hansa("cancel", tid)
        self.assertEqual(self.desk.meta(tid)["state"], "cancelled")
        latest = self.hansa("retry", tid, "Still needed").split()[0]
        with unittest.mock.patch("hansa.run.start", return_value=None) as start:
            Dispatcher(self.desk).tick()
            start.assert_not_called()
        self.assertIn(first, self.hansa("show", latest))
        self.assertEqual(self.desk.meta(latest)["after"], [first])

    def test_add_after_start_rechecks_latest_retry_before_claiming(self):
        from hansa import run
        first = self.desk.new_task("Earlier", lane="a")
        self.desk.update(first, state="merged")
        tid = self.hansa("add", "Waiting", "--lane", "a", "--after", first).split()[0]
        real_start = run.start
        def start(desk, task, lane, provider):
            # Between dispatch's read and its claim: a follow-up of merged work adds no wait, but a
            # prerequisite whose record now says it merged elsewhere is seen at the claim.
            self.hansa("retry", first, "More work")
            self.desk.update(first, merge_base="elsewhere")
            return real_start(desk, task, lane, provider)
        with unittest.mock.patch("hansa.run.start", side_effect=start), \
                unittest.mock.patch("hansa.run_workers.prepare") as prepare:
            Dispatcher(self.desk).tick()
            prepare.assert_not_called()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")

    def test_all_tasks_keeps_replaced_original_and_followup_and_latest_verdict_only(self):
        original = self.desk.new_task("Original")
        self.desk.update(original, state="done", finished=time.time() - 60)
        self.hansa("retry", original, "--fresh", "Follow-up")
        [followup] = [m for m in self.desk.tasks() if m["id"] != original]
        first = self.desk.new_task("First verification", kind="verify", parent=followup["id"],
                                   state="done", verdict="does not hold")
        later = self.desk.new_task("Second verification", kind="verify", parent=followup["id"],
                                   state="done", verdict="holds")
        self.desk.update(followup["id"], verify=later)
        rep = views.task_list(self.desk)
        self.assertEqual([m["id"] for m in rep["rows"]], [followup["id"], original])
        self.assertEqual([m["state"] for m in rep["rows"]], ["queued", "replaced"])
        self.assertEqual([m["verdict"] for m in rep["rows"]], ["holds", ""])
        self.assertNotIn(first, json.dumps(rep))
        self.assertNotIn(later, json.dumps(rep))

    def test_work_history_counts_task_outcomes_not_tries_and_keeps_followups(self):
        ended = time.time() - 60
        tid = self.desk.new_task("Finish the work")
        self.desk.update(tid, state="done", started=ended - 3600, finished=ended,
                         attempts=[{"kind": "network", "ran_from": ended - 7200, "ended": ended - 3600}])
        rep = cost.report(self.desk)
        self.assertEqual((rep["work"]["finished"], rep["work"]["failed"]), (1, 0))
        self.hansa("retry", tid, "--fresh", "Finish the follow-up")
        [followup] = [m for m in self.desk.tasks() if m["id"] != tid]
        self.desk.update(followup["id"], state="merged", finished=ended, merged=ended)
        for days in (7, None):
            work = cost.report(self.desk, days)["work"]
            self.assertEqual((work["finished"], work["merged"], work["failed"]), (2, 1, 0))
        self.assertEqual(self.desk.meta(tid)["ended_as"], "done")

    def test_work_history_queued_or_failed_verification_with_stale_finish_is_not_completed(self):
        ended = time.time() - 60
        for state in ("queued", "failed"):
            tid = self.desk.new_task("Verify again", kind="verify")
            self.desk.update(tid, state=state, finished=ended, verdict="holds")
        for days in (7, None):
            work = cost.report(self.desk, days)["work"]
            self.assertEqual([work[key] for key in ("verifications", "held", "finished", "failed")], [0, 0, 0, 0])

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_task_box_steps_verification_and_parent_link(self):
        meta = self.task_steps_record(kind="verify", parent="t0001", state="done", verdict="holds, with notes",
                                      check=None, check_started=None, merge_check_result=None, merged=None)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                parent = self.task_steps_record(id="t0001", verify="t0042")
                shown = self.task_steps_page(meta, language, {"t0001": parent}, "t0001")
                self.assertEqual([s["step"] for s in shown["steps"]], ["queued", "run", "verification"])
                self.assertIn("holds, with notes" if language == "en" else "通过，有备注", shown["steps"][-1]["text"])
                self.assertIn("ok", shown["steps"][-1]["tone"].split())
                self.assertIn("Verifies" if language == "en" else "核验任务", shown["text"])
                self.assertIn("/api/task?id=t0001", shown["gets"])
                self.assertIn("Related task t0001", shown["opened"])
                # The work task names its verification; it gets that record's verdict and timing.
                parent["id"] = "t0042"
                parent["verify"] = "t0002"
                related = {**meta, "id": "t0002", "parent": "t0042"}
                shown = self.task_steps_page(parent, language, {"t0002": related}, "t0002")
                self.assertEqual([s["step"] for s in shown["steps"]],
                                 ["queued", "run", "check", "verification", "merge-check", "merged"])
                self.assertIn("ok", shown["steps"][3]["tone"].split())
                self.assertIn("Related task t0002", shown["opened"])
                self.assertIn("/api/task?id=t0002", shown["gets"])

    def test_task_box_steps_follow_up_has_only_its_own_runs(self):
        meta = self.task_steps_record(parent="t0001")
        parent = self.task_steps_record(id="t0001", provider="earlier-provider", replaced_by="t0042")
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.task_steps_page(meta, language, {"t0001": parent}, "t0001")
                self.assertEqual([s["step"] for s in shown["steps"]], ["queued", "run", "check", "merge-check", "merged"])
                self.assertNotIn("earlier-provider", shown["text"])
                self.assertIn("Replaces" if language == "en" else "接替任务", shown["text"])
                self.assertIn("Related task t0001", shown["opened"])

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------

    def test_verify_of_a_task_whose_lane_was_made_again_on_another_repository(self):
        d, t1, t2 = self.two_lanes()
        self.assertEqual(self.desk.meta(t1)["repo"], str(self.repo.resolve()))  # recorded when it was queued
        s = self.desk.settings()
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(other)], check=True)
        del s["lanes"]["a"]  # removed after t1 ran, then made again by the same name elsewhere
        self.assertEqual(self.desk.save_settings(s), [])
        s["lanes"]["a"] = {**json.loads(json.dumps(s["lanes"]["b"])), "repo": str(other)}
        self.assertEqual(self.desk.save_settings(s), [])
        before = len(self.desk.tasks())
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "verify", t1])
        self.assertEqual(str(e.exception), f"hansa: {t1}'s lane a is now on {other}, not on {self.repo.resolve()}, "
                                           f"where {t1} ran and its branch is (the lane was removed and made again); "
                                           f"verify it with --lane L, a lane on {self.repo.resolve()}; nothing was "
                                           f"queued")
        self.assertEqual(len(self.desk.tasks()), before)
        out = self.hansa("verify", t1, "--lane", "b")  # b is on the repository where t1's branch is
        self.assertIn(f"queued on lane b:", out)
