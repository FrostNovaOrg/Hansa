"""The tests of releases and targets (hansa release, release targets, their ticks, watches and codes), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import errno
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import alert, cli, cost, notify, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.desk import now, public_settings, push_record, read_json, validate, write_json  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from hansa.web import start_web  # noqa: E402
from hansa.web import _save_settings as save_from_page  # noqa: E402
from tests.kit import setUpModule, NEED_PROCESSES, processes_refused, skip_in_sandbox, skip_unless_ports, sh  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class ReleaseTest(DeskCase):
    def test_release_ids_refuse_paths_before_looking_up_records(self):
        with unittest.mock.patch("hansa.cli.release.get", side_effect=AssertionError("release was looked up")):
            for rid in ("../releases/1", "/tmp/1", "1/", "./1"):
                for action in ("--show", "--stop", "yes", "no"):
                    with self.subTest(rid=rid, action=action):
                        refused = self.refused("release", action, rid)
                        self.assertIn("release", refused)
                        self.assertIn("number", refused)

    def test_linux_run_command_lines_raise_the_oom_score_but_releases_do_not(self):
        self.assert_oom_launches(linux=True)

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_an_idle_round_reads_the_tasks_once_and_the_releases_once_for_each_of_their_rounds(self):
        from hansa import release
        for i in range(3):  # a desk with a history, and nothing to do
            self.desk.update(self.desk.new_task(f"Task {i}", lane="a"), state="merged", merged=time.time())
        release._write(self.desk, [{"id": 1, "lane": "a", "state": "done", "repo": str(self.repo)}])
        d = Dispatcher(self.desk)
        d.tick()  # the first round also does what a server does once
        with unittest.mock.patch.object(self.desk, "tasks", wraps=self.desk.tasks) as tasks, \
                unittest.mock.patch.object(release, "releases", wraps=release.releases) as releases:
            d.tick()
            self.assertEqual(tasks.call_count, 1)  # not once for each thing the round looks at
            self.assertEqual(releases.call_count, 2)  # the releases' round (release.tick), and the merge checks'
            # a task added by another process is seen in the next round; one this round changes, in the rest of it
            tid = self.desk.new_task("Add hello.txt", lane="a")
            d.tick()
            self.assertEqual(self.desk.meta(tid)["state"], "running")
            self.assertEqual(tasks.call_count, 2)
            self.assertEqual([m["state"] for m in d.tasks() if m["id"] == tid], ["running"])
            self.assertEqual(tasks.call_count, 3)
        self.assertEqual(self.settle(d, tid)["state"], "done")

    def test_a_release_timeout_mark_that_cannot_be_written_holds_back_nothing_else_in_its_round(self):
        from hansa import release, run
        out = self.tmp / "released.txt"
        self.with_release(f"touch {out}")
        self.hansa("release", "a")
        r = release.get(self.desk, 1)
        self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
        # One release at a time per repository: the overdue ones run in repositories of their own, so the approved
        # one waits for neither. The round takes them in the order they were asked: #2's mark fails first.
        d, procs = Dispatcher(self.desk), {}
        for rid in (2, 3):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
            self.addCleanup(lambda p=proc: p.poll() is None and (p.kill(), p.wait()))
            (self.tmp / f"repo-{rid}").mkdir()
            release._write(self.desk, release.releases(self.desk) + [{
                "id": rid, "state": "running", "lane": "a", "repo": str(self.tmp / f"repo-{rid}"), "pid": proc.pid,
                "pid_start": run.proc_start(proc.pid), "launch": f"fixture-{proc.pid}", "started": time.time() - 30000}])
            procs[rid] = d.release_procs[rid] = proc
        left = release.checkout_dir(self.desk, 9)  # one a server that stopped left
        left.mkdir(parents=True)
        write = release.write_json

        def full(path, data, *args, **kwargs):
            if isinstance(data, list) and any(x.get("id") == 2 and x.get("timed_out") for x in data):
                raise OSError(errno.ENOSPC, "disk full")
            return write(path, data, *args, **kwargs)
        with unittest.mock.patch.object(release, "write_json", side_effect=full):
            self.failed_round(d)
        self.assertIsNotNone(procs[2].poll(), "a failed timeout mark prevented its stop")
        self.assertFalse(release.get(self.desk, 2).get("timed_out"))
        self.assertIsNotNone(procs[3].poll(), "a failed timeout mark skipped the other releases' time limits")
        self.assertTrue(release.get(self.desk, 3)["timed_out"])
        self.assertFalse(left.exists(), "a failed timeout mark skipped the checkout sweep")
        self.assertIn(1, d.release_procs, "a failed timeout mark skipped the approved starts")
        self.assertEqual([e["id"] for e in self.events("release_started")], [1])
        r = self.settle_release(d, 1)
        self.assertEqual((r["state"], r["exit"]), ("done", 0), r)
        self.assertTrue(out.exists())
        for rid in (2, 3):
            r = release.get(self.desk, rid)
            self.assertEqual((r["state"], r["timed_out"], r["problem"]),
                             ("failed", True, "stopped at the lane's time limit (240 min)"), r)

    def test_a_release_cancel_still_kills_after_its_grace_when_no_stop_record_can_be_written(self):
        from hansa import release, run
        ready = self.tmp / "ready"
        proc = subprocess.Popen([sys.executable, "-c", "import signal, sys, time; from pathlib import Path; "
                                 "signal.signal(signal.SIGTERM, signal.SIG_IGN); Path(sys.argv[1]).touch(); time.sleep(60)",
                                 str(ready)], start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and (proc.kill(), proc.wait()))
        self.soon(ready.exists)
        release._write(self.desk, [{"id": 1, "state": "running", "lane": "a", "repo": str(self.repo),
                                   "pid": proc.pid, "pid_start": run.proc_start(proc.pid), "launch": "fixture",
                                   "started": time.time(), "stop_asked": time.time()}])
        d = Dispatcher(self.desk)
        d.release_procs[1] = proc
        with self.serve_full_disk(), unittest.mock.patch.object(release, "STOP_GRACE", 0), \
                unittest.mock.patch.object(release, "_record_started", side_effect=OSError(errno.ENOSPC, "disk full")):
            self.failed_round(d)
            self.assertIsNone(proc.poll())  # TERM is ignored, but its unsaved time is kept
            self.failed_round(d)
            proc.wait(timeout=10)
            self.failed_round(d)
        d.tick()
        r = release.get(self.desk, 1)
        self.assertEqual(r["state"], "stopped")
        self.assertTrue(r.get("termed"))
        self.assertTrue(r.get("killed"))
        self.assertIsNone(r["exit"])  # no exit file was written

    def test_an_already_marked_try_or_release_is_stopped_again_if_still_running(self):
        from hansa import release, run
        for kind in ("try", "release"):
            with self.subTest(kind=kind):
                d = Dispatcher(self.desk)
                key, proc = self.serve_other_run(d, kind)
                if kind == "try":
                    run.write_try(self.desk, key, {**run.read_try(self.desk, key), "timed_out": True})
                else:
                    release.change(self.desk, key, lambda x: {"timed_out": True, "limit_min": 240})
                with self.serve_full_disk():
                    self.failed_round(d)
                    self.assertIsNotNone(proc.poll())
                d.tick()
                if kind == "try":
                    t = run.read_try(self.desk, key)
                    self.assertEqual((t["phase"], t["timed_out"], t["note"], t["steps"]["check"]["exit"]),
                                     ("done", True, "stopped at the lane's time ceiling", None), t)
                else:
                    r = release.get(self.desk, key)
                    self.assertEqual((r["state"], r["timed_out"], r["problem"], r["exit"]),
                                     ("failed", True, "stopped at the lane's time limit (240 min)", None), r)

    def test_lane_add_like_omits_release_targets(self):
        for lane, fields in (("copy", {"targets": {"push": {"command": "true"}, "deploy": {"command": "true"}}}),
                             ("legacy", {"release": "true"})):
            with self.subTest(fields=fields):
                s = self.desk.settings()
                s["lanes"]["a"].pop("targets", None)
                s["lanes"]["a"].update(fields)
                write_json(self.desk.settings_path, s)
                source = self.desk.settings()["lanes"]["a"]
                out = self.hansa("lane", "add", lane, "--like", "a")
                self.assertEqual(self.desk.settings()["lanes"][lane],
                                 {k: v for k, v in source.items() if k not in ("targets", "release")})
                self.assertEqual(self.desk.settings()["lanes"]["a"], source)
                self.assertIn("a's release targets were not copied", out)
                self.assertIn(f'hansa lane target {lane} NAME "<command>"', out)

    def test_merge_lane_refuses_target_settings(self):
        self.hansa("lane", "add", "m", "--like", "a")
        for name in ("push", "deploy"):
            self.hansa("lane", "target", "m", name, "true")
        files = (self.desk.settings_path, self.desk.events_path, self.desk.state_dir / "settings-history.jsonl")
        before = [p.read_bytes() for p in files]
        with self.subTest(conversion=True):
            refused = self.refused("lane", "set", "m", "merge_lane", "true")
            for name in ("push", "deploy"):
                self.assertIn(f"hansa lane target m {name} none", refused)
            self.assertEqual([p.read_bytes() for p in files], before)
        s = self.desk.settings()
        s["lanes"]["m"]["merge_lane"] = True  # an older or hand-edited settings file
        self.assertTrue(self.desk.save_settings(s))
        self.assertEqual([p.read_bytes() for p in files], before)
        write_json(self.desk.settings_path, s)
        before = [p.read_bytes() for p in files]
        self.assertIn("hansa lane target m push none", self.refused("lane", "set", "m", "merge_lane", "true"))
        self.assertEqual([p.read_bytes() for p in files], before)
        for args in (("true",), ("--minutes", "7"), ("--after", "push"), ("--fixed",),
                     ("--after-merge", "5"), ("--about", "deploy"), ("--watch", "true"),
                     ("--watch-minutes", "7")):
            with self.subTest(args=args):
                self.assertIn("merge lane", self.refused("lane", "target", "m", "deploy", *args))
                self.assertEqual([p.read_bytes() for p in files], before)
        s["lanes"]["m"]["targets"]["new"] = {"command": "true"}
        self.assertTrue(self.desk.save_settings(s))  # the shared settings path also refuses it
        self.assertEqual([p.read_bytes() for p in files], before)

    def test_merge_lane_legacy_targets_warn_refuse_release_and_can_be_removed(self):
        from hansa import release
        self.hansa("lane", "add", "m", "--like", "a", "--merge-lane", "true")
        s = self.desk.settings()
        s["lanes"]["m"]["targets"] = {"push": {"command": "true"},
                                     "deploy": {"command": "true", "after": "push"}}
        write_json(self.desk.settings_path, s)
        files = (self.desk.settings_path, self.desk.events_path, self.desk.state_dir / "settings-history.jsonl")
        before = [p.read_bytes() for p in files]
        for args in (("status",), ("explain", "lane", "m"), ("release", "m"), ("release", "m", "push")):
            with self.subTest(args=args):
                out = self.refused(*args) if args[0] == "release" else self.hansa(*args)
                lines = [line for line in out.splitlines() if "hansa lane target m push none" in line]
                self.assertEqual(len(lines), 1, out)
                self.assertIn("hansa lane target m deploy none", lines[0])
                self.assertIn("merge lane", lines[0])
                self.assertEqual(release.releases(self.desk), [])
                self.assertEqual([p.read_bytes() for p in files], before)
        self.assertIn("hansa lane target m deploy none", self.refused("lane", "target", "m", "push", "none"))
        self.assertEqual([p.read_bytes() for p in files], before)
        for name in ("deploy", "push"):
            self.hansa("lane", "target", "m", name, "none")
        self.assertNotIn("targets", self.desk.settings()["lanes"]["m"])
        self.assertNotIn("release targets", self.hansa("status"))
        self.assertIn("merge lane", self.refused("release", "m"))
        self.assertIn("merge lane", self.refused("lane", "target", "m", "new", "true"))
        self.hansa("lane", "target", "a", "push", "true")
        self.hansa("release", "a", "push")
        self.assertEqual(len(release.releases(self.desk)), 1)

    def test_git_paths_release_gate(self):
        from hansa.cli import _release_files_touched
        for quote in ("true", "false"):
            self.git_out("config", "core.quotePath", quote)
            for name in ("部署.sh", "发布/run.sh"):
                with self.subTest(quote=quote, name=name):
                    tid = self.done_with(release_files=["部署.sh", "发布/*.sh"],
                                         env={"FAKE_HELLO": name, "FAKE_VERDICT": "holds"})
                    m = self.desk.meta(tid)
                    # The gate also reads git itself: a saved file list must not mask that read.
                    with self.subTest(read="diff"):
                        self.assertEqual(_release_files_touched(self.repo, {**m, "files": []},
                                                               self.desk.settings()), ([name], ["a"]))
                    for flags in ([], ["--despite-check"]):
                        with self.subTest(flags=flags):
                            said = self.refused("merge", tid, *flags)
                            self.assertIn(name, said)
                            self.assertIn("no flag overrides this", said)
                    if self.desk.meta(tid)["state"] == "merged":
                        continue  # the regression already failed above
                    self.hansa("verify", tid)
                    vid = self.desk.meta(tid)["verify"]
                    self.assertEqual(self.settle(Dispatcher(self.desk), vid)["verdict"], "holds")
                    self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))

    def test_git_paths_release_history(self):
        from hansa import release
        names = ("文档/说明.md", "space name.md", '文档/说明 "draft".md', "文档/说明\\copy.md")
        base = self.git_out("rev-parse", "HEAD")
        for name in names:
            head = self.commit_in_repo(name, "find-me\n", "Add notes")
        for quote in ("true", "false"):
            self.git_out("config", "core.quotePath", quote)
            with self.subTest(quote=quote, read="outgoing"):
                self.assertEqual(release.outgoing(self.repo, base, head)[1], sorted(names))
            for name in names:
                with self.subTest(quote=quote, read="filename scan", name=name):
                    hits, _ = release.words_in(self.repo, [f"{base}..{head}", "--"], [name])
                    self.assertTrue(any(h["where"] == "file name" and h["line"] == name for h in hits), hits)
            with self.subTest(quote=quote, read="patch paths"):
                hits, _ = release.words_in(self.repo, [f"{base}..{head}", "--"], ["find-me"])
                self.assertEqual(sorted(h["where"] for h in hits), sorted(names))

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_linux_oom_counts_workers_verifications_tries_and_releases(self):
        # Row 9, plus verification records. Lane tries and releases never retry a kill.
        from hansa import release, run
        with self.oom_counter() as vmstat:
            bump = shlex.join([sys.executable, "-c", f"from pathlib import Path; Path({str(vmstat)!r}).write_text('oom_kill 13\\n')"])
            s = self.desk.settings()
            s["lanes"]["a"]["setup"] = bump
            self.assertEqual(self.desk.save_settings(s), [])
            tid = self.desk.new_task("Add hello.txt")
            m = self.settle(Dispatcher(self.desk), tid)
            self.assertEqual(m["oom_kills"], 3)
            self.assertNotIn("setup_oom_kills", m)
            self.assertFalse((self.desk.state_dir / "runs" / tid).exists())
            self.assertIn("worker: the system's out-of-memory killer killed 3 processes", views.show_text(self.desk, tid))
            self.assertNotIn("HANSA_OOM_VMSTAT", run.base_env())
            self.assertNotIn("HANSA_OOM_VMSTAT", run.worker_env(self.desk, tid, "a", s["lanes"]["a"], "claude", s["providers"]["claude"], str(self.tmp)))
            self.assertIn("out-of-memory killer", notify.task_line(self.desk, m))
            for kind in ("worker", "verify"):
                vmstat.write_text("oom_kill 10\n")
                t = self.desk.new_task("Add hello again", kind=kind) if kind == "verify" else self.desk.new_task("Add hello again")
                p = run.start(self.desk, t, "a", "claude")
                rc = p.wait(timeout=20)
                result = run.finish(self.desk, t, rc)
                self.assertEqual(result["oom_kills"], 3)
                self.assertIn("a count for the whole machine", views.show_text(self.desk, t))
            vmstat.write_text("oom_kill 10\n")
            s = self.desk.settings()
            s["lanes"]["a"].update(setup="", check=self.oom_command(self.tmp, "rise-kill", vmstat))
            self.assertEqual(self.desk.save_settings(s), [])
            run.write_try(self.desk, "a", {"phase": "queued", "id": "one-try"})
            p = run.start_try(self.desk, "a", s["lanes"]["a"])
            p.wait(timeout=20)
            tried = run.finish_try(self.desk, "a")
            self.assertEqual(tried["oom_kills"], 1)
            self.assertNotIn("oom_kills", tried["steps"]["check"])
            self.assertIn("out-of-memory killer", views.try_text("a", tried))
            self.assertEqual((self.tmp / "count").read_text(), "1")
            vmstat.write_text("oom_kill 10\n")
            self.with_release(self.oom_command(self.tmp, "rise-kill", vmstat))
            self.hansa("release", "a")
            r = release.get(self.desk, 1)
            release.answer(self.desk, 1, True, "", r["commit"], r["command"])
            r = self.settle_release(Dispatcher(self.desk), 1)
            self.assertEqual((r["state"], r["oom_kills"]), ("failed", 2))
            self.assertEqual((self.tmp / "count").read_text(), "2")
            self.assertIn("out-of-memory killer", release.list_text(self.desk))
            event = self.events("release_ended")[-1]
            self.assertIn("out-of-memory killer", notify._item(self.desk, event)[1])

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_verify_lane_settings_refuse_invalid_targets_atomically(self):
        self.hansa("lane", "add", "v1", "--like", "a")
        self.hansa("lane", "add", "b", "--like", "a")
        self.add_verify_lane("v2")
        self.merge_lane_for_checks()
        other = self.tmp / "other"
        shutil.copytree(self.repo, other)
        self.hansa("lane", "add", "c", "--repo", str(other))
        before = self.desk.settings_path.read_bytes()
        for target, reason in (("c", "another repository"), ("v1", "itself"), ("m", "merge lane"),
                               ("v2", "verify lane"), ("missing", "no lane missing")):
            with self.subTest(target=target), self.assertRaises(SystemExit) as e:
                self.hansa("lane", "set", "v1", "verify_for", target)
            self.assertIn("lane v1:", str(e.exception))
            self.assertIn(reason, str(e.exception))
            self.assertEqual(self.desk.settings_path.read_bytes(), before)
        for bad in ("a", [1], ["a", {}], None):
            s = self.desk.settings()
            s["lanes"]["v1"]["verify_for"] = bad
            self.assertIn("lane v1: verify_for must be a list of lane names", self.desk.save_settings(s))
            self.assertEqual(self.desk.settings_path.read_bytes(), before)

    def test_add_after_refuses_invalid_tasks_and_targets_without_queueing(self):
        first = self.desk.new_task("Earlier", lane="a")
        self.hansa("lane", "add", "b", "--like", "a")
        unassigned = self.desk.new_task("Unassigned")
        verification = self.desk.new_task("Verification", kind="verify", lane="a", parent=first)
        s = self.desk.settings()
        s["lanes"]["b"]["repo"] = str(self.tmp / "other")
        self.desk.save_settings(s)
        for dependency, lane in (("t9999", "a"), ("../a", "a"), (unassigned, "a"),
                                 (verification, "a"), (first, "b"), (first, "absent")):
            with self.subTest(dependency=dependency, lane=lane):
                before = self.desk.tasks()
                self.assertIn("nothing was queued", self.refused("add", "No", "--lane", lane, "--after", dependency))
                self.assertEqual(self.desk.tasks(), before)
        s["lanes"]["b"].update(repo=str(self.repo), base="other")
        self.desk.save_settings(s)
        before = self.desk.tasks()
        self.assertIn("base branch", self.refused("add", "No", "--lane", "b", "--after", first))
        self.assertIn("nothing was queued", self.refused("add", "No", "--after", first, "--after", "t9999"))
        for options in (("--after",), ("--after", "")):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.hansa("add", "No", *options)
        self.assertEqual(self.desk.tasks(), before)

    def test_add_after_auto_lane_uses_only_matching_target(self):
        self.hansa("lane", "add", "b", "--like", "a")
        first = self.desk.new_task("Earlier", lane="b")
        self.desk.update(first, state="merged")
        tid = self.hansa("add", "Waiting", "--after", first).split()[0]
        s = self.desk.settings()
        s["lanes"]["a"]["base"] = "other"
        self.desk.save_settings(s)
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["lane"], "b")

    def test_add_after_unassigned_prerequisites_with_a_known_target(self):
        first = self.hansa("add", "Earlier").split()[0]
        second = self.hansa("add", "Needs earlier", "--after", first).split()[0]
        self.assertEqual(self.desk.meta(second)["after"], [first])
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, first)["state"], "done")
        self.assertEqual(self.desk.meta(second)["state"], "queued")
        # Another target makes ordinary unassigned work ambiguous, but second already has its target.
        self.hansa("lane", "add", "b", "--like", "a")
        s = self.desk.settings()
        s["lanes"]["b"]["base"] = "other"
        self.desk.save_settings(s)
        third = self.hansa("add", "Needs second", "--after", second).split()[0]
        self.assertEqual(self.desk.meta(third)["after_target"], self.desk.meta(second)["after_target"])
        self.hansa("merge", first)
        self.assertEqual(self.settle(d, second)["state"], "done")
        self.assertEqual(self.desk.meta(third)["state"], "queued")
        self.hansa("cancel", third)

    def test_add_after_saved_target_holds_if_lane_or_merge_target_changes(self):
        from hansa import run
        first = self.desk.new_task("Earlier", lane="a")
        self.desk.update(first, state="merged")
        tid = self.hansa("add", "Waiting", "--lane", "a", "--after", first).split()[0]
        s = self.desk.settings()
        s["lanes"]["a"]["base"] = "other"
        self.desk.save_settings(s)
        self.assertIn("dependency repository and base", self.hansa("show", tid))
        with unittest.mock.patch("hansa.run_workers.prepare") as prepare:
            self.assertIsNone(run.start(self.desk, tid, "a", "claude"))
            prepare.assert_not_called()
        self.hansa("cancel", tid)
        self.assertIn("dependency repository or base branch changed", self.refused("retry", tid))
        s["lanes"]["a"]["base"] = "main"
        self.desk.save_settings(s)
        tid = self.hansa("retry", tid).split()[0]
        self.desk.update(first, merge_base="other")
        Dispatcher(self.desk).tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertIn("merged into another", self.hansa("show", tid))

    def test_waiting_wait_queued_only_ignores_unwatched_active_work(self):
        for case in ("paused", "disk", "memory"):
            with self.subTest(case=case):
                self.desk = init_desk(self.tmp / ("queued-wait-" + case), str(self.repo), "a")
                self.free, self.memory_available = 500 * 10 ** 9, 8 * 10 ** 9
                reason = self.waiting_hold(case)
                queued = [self.desk.new_task("Queued") for _ in range(2)]
                active = self.desk.new_task("Unwatched work")
                self.desk.change(active, lambda m: {"state": "running"})
                with cli.hold_server_lock(self.desk):
                    self.round_at(0)
                    patcher, sleeps = self.patch_sleeps(lambda _: self.fail("waited for unwatched work"))
                    with patcher:
                        out = self.hansa("wait", *queued, "--timeout", "1")
                self.assertEqual(sleeps, [])
                self.assertIn(reason, out)
                self.assertNotIn("no task finished", out)

    def test_waiting_wait_watched_active_work_finishes_under_dispatch_holds(self):
        self.wait_for_active_work_under_hold(explicit=True)

    def test_a_release_without_asking_says_what_its_waiting_text_says_when_the_server_does_not_look(self):
        from hansa import release, run
        self.with_targets(test=f"touch {self.tmp / 'installed.txt'}")
        self.tick_targets("test")
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        for n, quiet, said in ((1, 0, f"serve runs the command in {self.repo.resolve()} within seconds. "),
                               (2, run.STUCK_AFTER + 60, "serve runs the command in "
                                f"{self.repo.resolve()} once it gets through its rounds; `hansa serve` is busy or "
                                "stuck: no round finished for 6 minutes. ")):
            self.round_at(quiet)
            out = self.hansa("release", "a", "test")
            self.assertIn(said, out)
            self.assertEqual("within seconds" in out, not quiet, out)
            release.change(self.desk, n, lambda x: {"state": "stopped"})  # ended: the next may be asked
        held.close()
        out = self.hansa("release", "a", "test")
        self.assertIn("once it gets through its rounds; `hansa serve` is not running. ", out)
        self.assertIn(release.waits_text(self.desk, self.desk.settings(), release.get(self.desk, 3)), out)
        self.assertNotIn("within seconds", out)

    def test_work_history_verdicts_and_release_outcomes(self):
        ended = time.time() - 60
        for verdict in ("holds", "holds, with notes", "does not hold", "unsure"):
            tid = self.desk.new_task("Verify the work", kind="verify")
            self.desk.update(tid, state="done", finished=ended, verdict=verdict, closed="reviewed")
        write_json(self.desk.state_dir / "releases.json", [
            {"id": i, "state": state, "asked": ended - 60, "ended": ended}
            for i, state in enumerate(("refused", "done", "failed"), 1)])
        for days in (7, None):
            work = cost.report(self.desk, days)["work"]
            self.assertEqual((work["verifications"], work["held"], work["did_not_hold"], work["unsure"]), (4, 2, 1, 1))
            self.assertEqual((work["releases_asked"], work["releases_out"]), (3, 1))
            self.assertEqual((work["finished"], work["merged"], work["failed"]), (0, 0, 0))

    def test_lane_and_target_fields_keep_their_keys_and_cli_order(self):
        from hansa.desk import LANE_FIELD_SPECS, TARGET_FIELD_SPECS, TARGET_FIELDS
        fields = ("base", "providers", "allow", "network", "write", "env", "check", "merge_check", "setup",
                  "release_files", "max_turns", "timeout_min", "merge_timeout_min", "merge_batch", "merge_lane",
                  "verify_for", "commit_message", "merge_message", "identity")
        self.assertEqual(cli.LANE_FIELDS, fields)
        self.assertEqual(cli.LANE_LISTS, ("providers", "allow", "network", "write", "release_files", "verify_for"))
        self.assertEqual(cli.LANE_NUMBERS, ("max_turns", "timeout_min", "merge_timeout_min", "merge_batch"))
        self.assertEqual(cli.LANE_UNSET, ("merge_check", "merge_timeout_min", "merge_batch", "merge_lane",
                                          "verify_for", "commit_message", "merge_message", "identity"))
        self.assertEqual(set(LANE_FIELD_SPECS), {"repo", "release", "targets", *fields})
        target_fields = ("command", "timeout_min", "after", "fixed", "after_merge_min", "about", "watch",
                         "watch_timeout_min")
        self.assertEqual(TARGET_FIELDS, target_fields)
        self.assertEqual(set(TARGET_FIELD_SPECS), set(target_fields))

    def test_lane_and_target_number_fields_validate_both_limits(self):
        from hansa.desk import LANE_FIELD_SPECS, TARGET_FIELD_SPECS
        for specs, prefix in ((LANE_FIELD_SPECS, "lane a"), (TARGET_FIELD_SPECS, "lane a: release target push")):
            for name, spec in specs.items():
                if spec.kind is not int:
                    continue
                lo, hi = spec.limits
                for value in (lo, hi, lo - 1, hi + 1):
                    with self.subTest(scope=prefix, field=name, value=value):
                        s = self.desk.settings()
                        entry = s["lanes"]["a"]
                        if specs is TARGET_FIELD_SPECS:
                            entry["targets"] = {"push": {"command": "true", "watch": "true"}}
                            entry = entry["targets"]["push"]
                        entry[name] = value
                        expected = [] if lo <= value <= hi else [f"{prefix}: {name} must be from {lo} to {hi}"]
                        self.assertEqual(validate(s, self.desk.root), expected)

    def test_a_release_command_beside_a_default_target_goes_with_the_command_its_problem_names(self):
        # saved before targets had names, beside a target named default: hansa cannot read it as that target
        for siblings in ({}, {"pub": {"command": "sh pub.sh"}}):
            with self.subTest(siblings=siblings):
                s = read_json(self.desk.settings_path, {})
                s["lanes"]["a"].update(release="sh legacy.sh", targets={"default": {"command": "sh new.sh"}, **siblings})
                write_json(self.desk.settings_path, s)
                problem = next(x for x in validate(self.desk.settings(), self.desk.root) if "release command" in x)
                [fix] = [c for c in re.findall(r"\((hansa lane [^)]*)\)", problem) if "<" not in c]
                before = len(self.events("lane_command_changed"))
                shown = self.hansa(*shlex.split(fix)[1:])
                self.assertIn("target default is taken out (sh new.sh)", shown)
                self.assertIn("the release command saved before targets had names (sh legacy.sh) is now target default",
                              shown)
                self.assertIn('change it with hansa lane target a default "<command>", or take it out the same way',
                              shown)
                [changed] = self.events("lane_command_changed")[before:]
                self.assertEqual((changed["target"], changed["old"], changed["new"]),
                                 ("default", "sh new.sh", "sh legacy.sh"))
                saved = read_json(self.desk.settings_path, {})["lanes"]["a"]
                self.assertNotIn("release", saved)
                self.assertEqual(saved["targets"], {"default": {"command": "sh legacy.sh"}, **siblings})
                self.assertEqual(validate(self.desk.settings(), self.desk.root), [])

    def test_taking_out_a_target_without_a_saved_release_command(self):
        self.with_targets(pub="sh pub.sh")
        self.assertEqual(self.hansa("lane", "target", "a", "pub", "none"),
                         "lane a release target pub is taken out (sh pub.sh); a release asked for it no longer runs. "
                         "Tell the principal, in the conversation, what you changed and why.\n")
        self.assertEqual(self.events("lane_command_changed")[-1]["new"], "")

    def test_watch_none_takes_the_watchs_limit_out_with_it(self):
        self.hansa("lane", "target", "a", "push", "true", "--watch", "true", "--watch-minutes", "17")
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["push"],
                         {"command": "true", "watch": "true", "watch_timeout_min": 17})
        before = self.desk.settings_path.read_bytes()
        self.assertIn("--watch-minutes", self.refused("lane", "target", "a", "push", "--watch", "none",
                                                      "--watch-minutes", "5"))
        self.assertEqual(self.desk.settings_path.read_bytes(), before)
        self.hansa("lane", "target", "a", "push", "--watch", "none")
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["push"], {"command": "true"})

    # -- releases (hansa release; hansa/release.py) --------------------------------------------------------------
    def test_release_listing_direct_preview_and_git_pointer(self):
        from hansa import release
        self.release_listing_history()
        asked = self.hansa("release", "a", "pub")
        r = release.releases(self.desk)[-1]
        for text in (asked, self.hansa("release")):
            with self.subTest(view=text.splitlines()[0]):
                self.assertIn("25 direct commit(s) (the first 10 shown)", text)
                self.assertIn("Old work 23", text)
                self.assertIn("Old work 14", text)
                self.assertNotIn("Old work 13", text)
                self.assertIn("log --oneline", text)
                self.assertIn(r["commit"], text)
        # Run the pointer exactly as printed: it must list the omitted subjects.
        pointer = next(x.strip().removeprefix("all commits in this range (including direct commits): ") for x in asked.splitlines()
                       if x.strip().startswith("all commits in this range (including direct commits): "))
        result = subprocess.run(shlex.split(pointer), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Old work 13", result.stdout)

    def test_release_listing_wait_instruction_follows_head(self):
        self.release_listing_history()
        text = self.hansa("release", "a", "pub")
        self.assertIn("It waits for the principal's yes", text.splitlines()[1])

    def test_release_listing_closed_requests_are_one_line(self):
        from hansa import release
        self.release_listing_history()
        self.hansa("release", "a", "pub")
        self.hansa("release", "a", "pub")  # replaces #1
        release.void(self.desk, 2, "base moved", ("waiting",))
        self.hansa("release", "a", "pub")
        self.hansa("release", "--stop", "3", "hold this back")
        text = self.hansa("release")
        self.assertIn("#1 lane a target pub", text)
        self.assertIn("replaced by release #2", text)
        self.assertIn("base moved", text)
        self.assertIn("hold this back", text)
        self.assertEqual(len(text.splitlines()), 5)  # heading, three requests, log pointer

    def test_release_target_tick_is_shown_for_every_target(self):
        self.with_targets(pub="true", manual="true")
        self.tick_targets("pub")
        for args in (("lane", "target", "a"), ("explain", "lane", "a")):
            text = self.hansa(*args)
            self.assertIn("goes out without asking: yes", text)
            self.assertIn("goes out without asking: no", text)

    def test_release_ask_and_target_views_explain_lapsed_tick(self):
        script = self.tmp / "release.sh"
        script.write_text("true\n")
        self.with_targets(pub=f"sh {script}")
        self.tick_targets("pub")
        script.write_text("true\n# changed\n")
        for args in (("release", "a", "pub"), ("lane", "target", "a"), ("explain", "lane", "a")):
            text = self.hansa(*args)
            self.assertIn("principal's tick lapsed", text)
            self.assertIn(f"outside file {script.resolve()} changed", text)
        self.assertIn("It waits for the principal's yes", self.hansa("release", "a", "pub"))

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_settings_page_shows_a_lapsed_tick_half_ticked_in_its_row(self):
        from hansa import release
        from hansa.desk import listed_key, public_settings
        self.with_targets(pub="true", other="true")
        self.tick_targets("pub", "other")
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"

        def ticks(language="en"):
            r = subprocess.run(["node", str(harness), str(page), "ticks", language],
                               input=json.dumps({"/api/settings": public_settings(self.desk)}),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            return {x["target"]: x for x in out["ticks"]}, out["after"]

        # the command of a ticked target changes: its tick lapses, and a release of it waits for the yes
        self.hansa("lane", "target", "a", "pub", "echo changed")
        stale = next(x for x in self.desk.settings()["releases_without_asking"] if x["target"] == "pub")
        for language, why in (("en", "its release command changed since the list was saved"),
                              ("zh", "保存清单之后它的发布命令变了")):
            rows, after = ticks(language)
            with self.subTest(language=language):
                self.assertEqual((rows["pub"]["ticked"], rows["pub"]["mixed"]), (False, True))
                self.assertIn(why, rows["pub"]["text"])
                self.assertIn("Tick it again and Save" if language == "en" else "重新勾上再保存", rows["pub"]["text"])
                self.assertEqual((rows["other"]["ticked"], rows["other"]["mixed"]), (True, False))
                self.assertNotIn(why, rows["other"]["text"])
                # nothing changes until the principal acts: a click on it ticks it again, as it is now
                self.assertEqual(after[-1], {"lane": "a", "target": "pub"})
                self.assertNotIn(stale, after)
        self.assertIn("waits for the principal's yes", self.hansa("release", "a", "pub"))
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertIn(stale, self.desk.settings()["releases_without_asking"])  # kept until the principal acts
        # a stale entry and one that matches the target as it is: the tick counts, and no lapse is shown
        self.tick_targets("pub", "other")
        s = self.desk.settings()
        s["releases_without_asking"].insert(0, stale)
        self.desk.settings_path.write_text(json.dumps(s))
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "pub"))
        self.assertEqual(public_settings(self.desk)["release_unmatched"], [])
        for language in ("en", "zh"):
            rows, _ = ticks(language)
            with self.subTest(language=language, both=True):
                self.assertEqual((rows["pub"]["ticked"], rows["pub"]["mixed"]), (True, False))
                self.assertNotIn("lapsed" if language == "en" else "已失效", rows["pub"]["text"])
        self.hansa("release", "a", "pub")
        self.assertEqual(release.get(self.desk, 2)["state"], "approved")
        # unticked (the harness clicks the first row, pub) and saved: no entry for it is left
        _, after = ticks()
        self.assertEqual([listed_key(x) for x in after], [("a", "other")])
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=after)), {"ok": True, "problems": []})
        self.assertEqual([listed_key(x) for x in self.desk.settings()["releases_without_asking"]], [("a", "other")])

    def test_release_posted_line_already_omits_commit_subjects(self):
        # The posted completion line already gives no commit subjects; leave that path unchanged.
        from hansa import release
        self.release_listing_history()
        r = release.ask(self.desk, "a", target="pub")
        release.change(self.desk, r["id"], lambda x: {"state": "done", "ended": now(), "exit": 0})
        posted = notify._release_item(self.desk, {"event": "release_ended", "id": r["id"], "ok": True})[1]
        self.assertIn("release #1", posted)
        self.assertNotIn("Old work", posted)
        self.assertEqual(len(posted.splitlines()), 1)

    def test_release_listing_outside_warning_only_while_waiting(self):
        from hansa import release
        script = self.tmp / "release.sh"
        script.write_text("true\n")
        self.with_targets(pub=f"sh {script}")
        self.hansa("release", "a", "pub")
        self.assertIn("outside file:", self.hansa("release"))
        r = release.get(self.desk, 1)
        self.assertTrue(release.answer(self.desk, 1, True, commit=r["commit"])["ok"])
        self.assertNotIn("outside file:", self.hansa("release"))
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        self.assertNotIn("outside file:", self.hansa("release"))
        self.assertIn("outside file:", self.hansa("explain", "lane", "a"))

    def test_release_pointers_for_a_lane_without_targets_use_lane_target_default(self):
        for said in (self.hansa("release"), self.hansa("explain", "lane", "a")):
            with self.subTest(said=said):
                self.assertRegex(said, r'hansa lane target (L|a) default "<command>"')
                self.assertNotRegex(said, r"hansa lane set (L|a) release ")

    def test_a_release_waits_for_the_principals_yes_then_runs_and_the_coordinator_hears_how_it_went(self):
        from hansa import release
        out = self.tmp / "released.txt"
        self.desk.write_key("demo", "sk-demo-release-123456")
        sha = self.commit_in_repo("deploy.sh", "echo deploying\n")
        self.hansa("lane", "target", "a", "default", f"sh ./deploy.sh && echo $HANSA_RELEASE_COMMIT > {out} "
                                                  "&& echo token $DEMO_TOKEN")
        os.environ["DEMO_TOKEN"] = "sk-demo-release-123456"  # hansa's own environment: a push's login, say
        self.assertEqual([e["field"] for e in self.events("lane_command_changed")], ["release"])
        p, sock = self.session()
        with self.in_session(p, sock):
            told = self.hansa("release", "a", "first cut")
        self.assertIn("release #1: lane a's main at", told)
        self.assertIn("2 commit(s) on no remote-tracking branch (no release of it went out before)", told)
        self.assertIn("2 outgoing commit(s) checked for forbidden words", told)
        self.assertIn("The command names changed files: deploy.sh", told)
        self.assertIn("waits for the principal's yes on the web page", told)
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["lane"], r["commit"], r["note"]), ("waiting", "a", sha, "first cut"))
        self.assertEqual([c["subject"] for c in r["commits"]], ["Add deploy.sh", "init"])
        self.assertEqual((r["files"], r["named"]), (["README.md", "deploy.sh"], ["deploy.sh"]))
        d = Dispatcher(self.desk)
        for _ in range(3):  # nothing runs before the yes
            d.tick()
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertFalse(out.exists())
        # the page shows it, in both its languages, with the file the command names
        [row] = views.status(self.desk)["releases"]
        self.assertEqual((row["id"], row["state"], row["named"], row["moved"]), (1, "waiting", ["deploy.sh"], ""))
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        for x in ("releaseYes:", "releaseNo:", "releaseNamed:", "releasesWithoutAsking:", "releaseForbidden:"):
            self.assertEqual(ui.count(x), 2, x)
        self.assertIn('"/api/release/answer"', ui)
        self.assertIn("#1 lane a target default at", views.status_text(views.status(self.desk)))
        # the page's yes: to the release as the page showed it
        self.assertFalse(release.answer(self.desk, 1, True, "", "0" * 40, r["command"])["ok"])
        self.assertEqual(release.answer(self.desk, 1, True, "", sha, r["command"]), {"ok": True})
        self.assertFalse(release.answer(self.desk, 1, True, "", sha, r["command"])["ok"])  # answered already
        r = self.settle_release(d, 1)
        self.assertEqual((r["state"], r["exit"]), ("done", 0), r)
        self.assertEqual(out.read_text().strip(), sha)  # at the commit the principal saw, in the repository
        log = (self.desk.state_dir / "releases" / "1.log").read_text()
        self.assertIn("deploying", log)
        self.assertIn("token [key of demo]", log)  # kept, keys removed
        self.assertNotIn("sk-demo-release", log + json.dumps(r))
        self.assertEqual([e["event"] for e in map(json.loads, self.desk.events_path.read_text().splitlines())
                          if e["event"].startswith("release_")],
                         ["release_asked", "release_answered", "release_started", "release_ended"])
        # the coordinator's session hears the yes and the end
        events = [e for e in map(json.loads, self.desk.events_path.read_text().splitlines())]
        heard = [x["line"] for x in notify.items_for(self.desk, events, {"key": "k", "session": {
            "pid": p.pid, "start": notify.proc_start(p.pid)}})]
        self.assertTrue(any("release #1 of lane a" in x and "the principal said yes" in x for x in heard), heard)
        self.assertTrue(any("release #1 of lane a" in x and "done" in x for x in heard), heard)
        self.assertIn("done", self.hansa("release"))
        told = self.hansa("explain", "lane", "a")
        self.assertIn("release target default: sh ./deploy.sh", told)
        self.assertIn("last release of default: #1 lane a target default at " + sha[:10], told)
        # A repeat script release checks the commits since that target last ran.
        self.commit_in_repo("b.txt", "b\n")
        with self.in_session(p, sock):
            self.assertIn("1 outgoing commit(s) checked", self.hansa("release", "a"))
        self.assertEqual([c["subject"] for c in release.get(self.desk, 2)["commits"]], ["Add b.txt"])

    def test_the_page_answers_a_release_through_its_own_address(self):
        skip_unless_ports(self)
        from hansa import release
        self.with_release("true")
        self.hansa("release", "a")
        r = release.get(self.desk, 1)
        httpd = start_web(self.desk, "127.0.0.1", 0)
        base, tok = f"http://127.0.0.1:{httpd.server_address[1]}", self.desk.web_token()
        try:
            body = json.dumps({"id": 1, "yes": True, "commit": r["commit"], "command": r["command"]}).encode()
            req = urllib.request.Request(f"{base}/api/release/answer", data=body, method="POST",
                                         headers={"Authorization": "Bearer " + tok})
            req.add_header("X-Hansa", "1")
            with urllib.request.urlopen(req) as got:
                self.assertEqual(json.load(got), {"ok": True})
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")

    def test_a_refused_release_runs_nothing_and_the_coordinator_hears_why(self):
        from hansa import release
        out = self.tmp / "ran.txt"
        self.with_release(f"touch {out}")
        self.hansa("release", "a")
        r = release.get(self.desk, 1)
        self.assertEqual(release.answer(self.desk, 1, False, "not before the demo", r["commit"], r["command"]),
                         {"ok": True})
        d = Dispatcher(self.desk)
        for _ in range(3):
            d.tick()
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["reason"]), ("refused", "not before the demo"))
        self.assertFalse(out.exists())
        heard = [x["line"] for x in notify.items_for(self.desk, self.events("release_answered"), {"key": "k", "session": None})]
        self.assertEqual(len(heard), 1)
        self.assertIn("the principal refused it: not before the demo", heard[0])
        self.assertIn("refused by the principal", self.hansa("release"))

    def test_a_waiting_release_that_can_no_longer_go_out_says_so_everywhere_and_gets_no_code(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.with_release("true")
        # still good: every view says it waits, and its alert goes out with a code
        self.hansa("release", "a")
        seen = self.stale_release_views(1)
        self.assertEqual(seen.pop("moved"), "")
        for view, text in seen.items():
            with self.subTest(good=view):
                self.assertIn("waiting for the principal's yes", text)
                self.assertNotIn("can no longer go out", text)
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        make.assert_called_once_with(self.desk, 1)
        self.assertIn("release #1 (lane a, target default) · code ", self.alerted(out)[-1]["text"])
        # the base moved: every view gives stale_both's reason and says to ask again; no alert, no code
        self.hansa("release", "a")  # replaces #1
        self.commit_in_repo("b.txt", "b\n")
        why = release.stale(self.desk, self.desk.settings(), release.get(self.desk, 2))
        self.assertIn("main moved since it was asked", why)
        seen = self.stale_release_views(2)
        self.assertEqual(seen.pop("moved"), why)
        for view, text in seen.items():
            with self.subTest(stale=view):
                self.assertIn(f"can no longer go out: {why}", text)
                self.assertIn("ask again", text)
                self.assertNotIn("waiting for the principal's yes", text)
        sent = len(self.alerted(out))
        self.assertEqual([x["release"] for x in alert.queued(self.desk) if x["kind"] == "release_waiting"], [2])
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            alert.send_due(self.desk, gather=0)
        make.assert_not_called()
        self.assertEqual([x["kind"] for x in self.alerted(out)[sent:]], ["release_ended"])  # #1 replaced; #2 not sent
        r = release.get(self.desk, 2)
        self.assertEqual((r["state"], r.get("code")), ("waiting", None))  # only the principal's answer voids it

    def test_status_asks_for_a_code_only_for_a_waiting_release_that_can_still_go_out(self):
        from hansa import alert, release
        self.alert_fake()
        pass_it = "pass it with hansa release yes|no ID CODE"
        void_only = "no waiting release that can still go out has a live one-time code"
        # one waiting request, its code live, still good: the code answers too
        self.with_release("true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        self.assertTrue(release.code_live(release.get(self.desk, 1)))
        status = self.hansa("status")
        self.assertIn(pass_it, status)
        self.assertNotIn(void_only, status)
        # the base moved since: its code is still live, but a yes only voids it, so the page answers
        self.commit_in_repo("b.txt", "b\n")
        self.assertTrue(release.code_live(release.get(self.desk, 1)))
        status = self.hansa("status")
        self.assertIn("can no longer go out: main moved since it was asked", status)
        self.assertNotIn(pass_it, status)
        self.assertIn(f"the principal answers on the page: {void_only}", status)
        self.assertNotIn("no waiting release has a live one-time code", status)

    def test_status_asks_for_a_code_when_one_of_two_waiting_releases_can_still_go_out(self):
        from hansa import alert, release
        self.alert_fake()
        self.with_targets(staging="true", prod="true")
        self.hansa("release", "a", "staging")
        self.hansa("release", "a", "prod")
        alert.send_due(self.desk, gather=0)
        self.hansa("lane", "target", "a", "staging", "echo changed")  # #1 void, its code still live; #2 good
        self.assertEqual([release.code_live(release.get(self.desk, i)) for i in (1, 2)], [True, True])
        rows = {r["id"]: r for r in views.status(self.desk)["releases"]}
        self.assertNotEqual(rows[1]["moved"], "")
        self.assertEqual(rows[2]["moved"], "")
        status = self.hansa("status")
        self.assertIn("pass it with hansa release yes|no ID CODE", status)
        self.assertNotIn("no waiting release that can still go out", status)

    def test_a_void_release_says_in_chinese_how_to_set_its_target_or_lane_up_again(self):
        self.with_targets(prod="touch pushed.txt")
        self.hansa("release", "a", "prod")
        self.hansa("lane", "target", "a", "prod", "none")
        [row] = views.status(self.desk)["releases"]
        self.assertIn("hansa lane target a prod 'touch pushed.txt'", row["what_zh"])
        self.assertIn("需要先重新设上发布目标：hansa lane target a prod 'touch pushed.txt'", row["what_zh"])
        self.assertNotIn("需要重新请求", row["what_zh"])
        self.assertIn("the target must be set again first: hansa lane target a prod 'touch pushed.txt'", row["what"])
        self.hansa("lane", "remove", "a")
        [row] = views.status(self.desk)["releases"]
        self.assertIn("需要先重新加上工作线 a：hansa lane add a --repo ", row["what_zh"])
        self.assertNotIn("需要重新请求", row["what_zh"])
        self.assertIn("lane a must be added again first: hansa lane add a --repo ", row["what"])

    def test_a_request_that_goes_void_after_the_queue_was_read_gets_no_code(self):
        from hansa import alert, release
        self.alert_fake()
        self.with_release("true")
        self.hansa("release", "a")
        items = alert._pending(self.desk, alert.queued(self.desk))
        self.assertEqual([x["release"] for x in items if x["kind"] == "release_waiting"], [1])
        self.commit_in_repo("b.txt", "b\n")  # void between _pending and _with_codes
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertEqual(alert._with_codes(self.desk, items), [])
        make.assert_not_called()
        self.assertTrue(all("code" not in x for x in items))
        self.assertIsNone(release.get(self.desk, 1).get("code"))

    def test_adding_an_unrelated_allowlist_entry_rescans_and_starts_an_approved_release(self):
        from hansa import release
        self.with_release("true")
        self.commit_in_repo("README.md", "jane@realmail.hansa\n")
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=True,
                                                          release_mailbox_allow=["jane@realmail.hansa"])),
                         {"ok": True, "problems": []})
        with unittest.mock.patch("hansa.release.forbidden_in", wraps=release.forbidden_in) as scan:
            self.hansa("release", "a")
            r = release.get(self.desk, 1)
            self.assertEqual(r["state"], "waiting")
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
            self.assertEqual(self.page_save(lambda s: s["release_mailbox_allow"].append("@other.org")),
                             {"ok": True, "problems": []})
            process = release.start(self.desk, 1)
            self.assertIsNotNone(process)
            process.wait(timeout=20)
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        self.assertEqual(release.get(self.desk, 1)["commit"], r["commit"])
        self.assertEqual(len(self.events("release_started")), 1)

    def test_an_allowlist_change_during_a_release_scan_makes_it_scan_again(self):
        from hansa import release
        self.with_release("true")
        self.commit_in_repo("README.md", "jane@realmail.hansa\n")
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=True)), {"ok": True, "problems": []})
        real_scan = release.forbidden_in
        calls = []

        def changed_during_scan(*args, **kw):
            found = real_scan(*args, **kw)
            calls.append(found)
            if len(calls) == 1:
                self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=["jane@realmail.hansa"])),
                                 {"ok": True, "problems": []})
            return found
        with unittest.mock.patch("hansa.release.forbidden_in", changed_during_scan):
            self.hansa("release", "a")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0][0]["word"], "jane@realmail.hansa")
        self.assertEqual(calls[1][0], [])
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")

    def test_while_the_desk_is_paused_only_a_release_the_principal_said_yes_to_runs(self):
        from hansa import release
        out = self.tmp / "ran.txt"
        self.with_release(f"echo x >> {out}")
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        self.hansa("pause", "a quiet day")
        told = self.hansa("release", "a")
        self.assertIn("the desk is paused (a quiet day)", told)
        self.assertIn("waits until the desk is resumed", told)
        d = Dispatcher(self.desk)
        for _ in range(3):
            d.tick()
        r = release.get(self.desk, 1)
        self.assertEqual(r["state"], "approved")
        self.assertFalse(out.exists())
        self.assertIn("waits until the desk is resumed", self.hansa("release"))
        [row] = views.status(self.desk)["releases"]
        self.assertIn("waits until the desk is resumed", row["what"])
        self.assertIn("等工作台恢复", row["what_zh"])
        # one the principal said yes to runs while paused
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=[])), {"ok": True, "problems": []})
        d.tick()  # off the list: #1 waits for the yes now
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.assertEqual(out.read_text(), "x\n")
        # and a listed lane's release runs once the desk is resumed
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        self.commit_in_repo("b.txt", "b\n")
        self.hansa("release", "a")
        d.tick()
        self.assertEqual(release.get(self.desk, 2)["state"], "approved")
        self.hansa("resume")
        self.assertEqual(self.settle_release(d, 2)["state"], "done")
        self.assertEqual(out.read_text(), "x\nx\n")

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_low_memory_holds_verifications_tries_and_releases(self):
        from hansa import release, run
        out = self.tmp / "released.txt"
        self.with_release(f"echo x >> {out}")
        self.assertTrue(self.page_save(lambda s: s.update(releases_without_asking=["a"]))["ok"])
        self.memory_available = 10 ** 9
        d = Dispatcher(self.desk)
        d.tick()
        self.hansa("release", "a")
        vid = self.desk.new_task("Verify the file", lane="a", kind="verify")
        run.write_try(self.desk, "a", {"phase": "queued", "merge": False})
        for _ in range(3):
            d.tick()
        self.assertEqual(self.desk.meta(vid)["state"], "queued")
        self.assertEqual(run.read_try(self.desk, "a")["phase"], "queued")
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")
        self.assertFalse(out.exists())
        self.assertIn("waits for memory", self.hansa("release"))
        self.assertIn("等可用内存", views.status(self.desk)["releases"][0]["what_zh"])
        run.try_file(self.desk, "a").unlink()
        self.memory_available = 3 * 10 ** 9
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.assertEqual(out.read_text(), "x\n")
        self.assertEqual(self.settle(d, vid)["state"], "done")

    def test_a_release_asked_while_the_disk_is_low_waits_and_goes_once_there_is_space(self):
        from hansa import release
        out = self.tmp / "ran.txt"
        self.with_release(f"echo x >> {out}")
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        d = Dispatcher(self.desk)
        self.free = 2 * 10 ** 9
        d.tick()
        self.hansa("release", "a")
        for _ in range(3):
            d.tick()
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")
        self.assertFalse(out.exists())
        self.assertIn("waits: hansa serve starts nothing new while free space is under the floor", self.hansa("release"))
        [row] = views.status(self.desk)["releases"]
        self.assertIn("等磁盘空出来", row["what_zh"])
        # a try waits too
        from hansa import run
        run.write_try(self.desk, "a", {"phase": "queued", "merge": False})
        d.tick()
        self.assertEqual(run.read_try(self.desk, "a")["phase"], "queued")
        run.try_file(self.desk, "a").unlink()
        self.free = 500 * 10 ** 9
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.assertEqual(out.read_text(), "x\n")

    def test_daily_trim_cuts_only_the_logs_of_releases_ended_over_30_days_ago(self):
        from hansa import disk, release
        at = time.time()
        big = b"release output\n" * 60000
        rs = [{"id": rid, "state": state, "ended": at - age * 86400}
              for rid, state, age in ((1, "done", 31), (2, "failed", 40), (3, "stopped", 35),
                                     (4, "done", 28), (5, "running", 40))]
        write_json(release.releases_file(self.desk), rs)
        folder = release.log_dir(self.desk)
        folder.mkdir()
        for r in rs:
            (folder / f"{r['id']}.log").write_bytes(big)
            (folder / f"{r['id']}.exit").write_bytes(b"0\n")
        (folder / "other.log").write_bytes(big)
        record = release.releases_file(self.desk).read_bytes()
        disk.trim(self.desk, at)
        for r in rs:
            data = (folder / f"{r['id']}.log").read_bytes()
            if r["id"] <= 3:
                header, tail = data.split(b"\n", 1)
                self.assertTrue(header.startswith(b"[hansa trimmed"))
                self.assertLessEqual(len(tail), disk.TRIM_KEEP)
                self.assertTrue(big.endswith(tail))
            else:
                self.assertEqual(data, big)
            self.assertEqual((folder / f"{r['id']}.exit").read_bytes(), b"0\n")
        self.assertEqual((folder / "other.log").read_bytes(), big)
        self.assertEqual(release.releases_file(self.desk).read_bytes(), record)
        [e] = self.events("logs_trimmed")
        self.assertEqual((e["tasks"], e["releases"], e["files"]), ([], [1, 2, 3], 3))
        self.assertEqual(disk.trim(self.desk, at + 86400), [])

    def test_release_unreadable_repository_voids_cleanly(self):
        from hansa import release
        for missing in ("repository", "commit", "tree"):
            with self.subTest(missing=missing):
                self.with_release("true")
                r = release.ask(self.desk, "a")
                oid = self.git_out("rev-parse", r["commit"] + ("^{tree}" if missing == "tree" else ""))
                original = self.repo if missing == "repository" else self.repo / ".git" / "objects" / oid[:2] / oid[2:]
                moved = self.tmp / "unavailable"
                original.rename(moved)
                try:
                    self.assertIn("cannot be read", release.stale(self.desk, self.desk.settings(), r))
                    self.hansa("status")
                    answer = release.answer(self.desk, r["id"], True, commit=r["commit"])
                    self.assertIn("cannot be read", answer["void"])
                    self.assertEqual(release.get(self.desk, r["id"])["state"], "void")
                finally:
                    moved.rename(original)

    def test_release_request_with_unreadable_tree_is_refused_cleanly(self):
        from hansa import release
        self.with_release("true")
        sh("git", "update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.repo)
        oid = self.git_out("rev-parse", "HEAD^{tree}")
        original = self.repo / ".git" / "objects" / oid[:2] / oid[2:]
        moved = self.tmp / "unavailable"
        original.rename(moved)
        try:
            self.assertIn("cannot be read", self.refused("release", "a"))
            self.assertEqual(release.releases(self.desk), [])
        finally:
            moved.rename(original)

    def test_release_output_and_metadata_arguments_are_accepted(self):
        from hansa import release
        self.commit_in_repo("deploy.sh", "echo deployed\n")
        (self.repo / "artefact").write_text("previous output\n")
        (self.repo / "0").touch()
        for command in ("tar -czf artefact deploy.sh", "rm -f artefact && sh ./deploy.sh", "cp deploy.sh artefact",
                        "cc -o artefact source.c", "tee artefact", "sed -i s/a/b/ artefact", "git add artefact",
                        "mytool --output artefact", "git commit -m artefact", "mytool --message 'sh artefact'",
                        "env FOO=bar tar -czf artefact deploy.sh", "env -u UNUSED git commit -m artefact",
                        "command cp deploy.sh artefact", "nice -n 5 cp deploy.sh artefact", "sh deploy.sh 0</dev/null",
                        "touch artefact; test -f artefact; [ -f artefact ]; echo artefact; printf %s artefact"):
            with self.subTest(command=command):
                self.with_release(command)
                self.assertEqual(release.ask(self.desk, "a")["state"], "waiting")

    def test_release_requests_require_named_repository_files_in_the_commit(self):
        from hansa import release
        script = self.repo / "publish.sh"
        (self.repo / ".git" / "info" / "exclude").write_text("publish.sh\n")
        script.write_bytes(b"binary\0input")
        (self.repo / "ops").mkdir()
        (self.repo / "ops" / "nested.sh").write_text("echo publish\n")
        for command in ("/bin/sh ./publish.sh", "bash -c 'sh publish.sh'", f"sh {script}",
                        "0</dev/null sh ./publish.sh", "env -u UNUSED sh publish.sh", "python3.9 publish.sh",
                        "sed -f ./publish.sh", "sed --file=./publish.sh", "awk -fpublish.sh",
                        ". ./publish.sh", "source publish.sh",
                        "touch marker.txt && sh ./publish.sh", "while [ -f marker.txt ]; do sh publish.sh; done",
                        "touch marker.txt\nsh ./publish.sh", "touch marker.txt;\nsh ./publish.sh",
                        "cd not-here; sh ./publish.sh", "(cd ops); sh ./publish.sh", "cd ops && sh nested.sh",
                        "sh -c 'cd ops; sh nested.sh'", 'echo "$(./publish.sh)"', "echo `./publish.sh`",
                        'true > "$(./publish.sh)"', "sh -c 'true;./publish.sh'"):
            with self.subTest(command=command):
                self.with_release(command)
                said = self.refused("release", "a")
                self.assertIn("ops/nested.sh" if "nested.sh" in command else "publish.sh", said)
                self.assertIn("commit", said)
        self.assertEqual(release.releases(self.desk), [])

    def test_release_answers_check_new_repository_inputs(self):
        from hansa import release
        for command in ("sh < ./publish.sh", "sh ./pub*.sh", "echo release <./publish.sh"):
            with self.subTest(command=command):
                self.with_release(command)
                r = release.ask(self.desk, "a")
                script = self.repo / "publish.sh"
                script.write_text("echo publish\n")
                answer = release.answer(self.desk, r["id"], True, commit=r["commit"])
                self.assertFalse(answer["ok"])
                self.assertIn("publish.sh", answer["void"])
                self.assertEqual(release.get(self.desk, r["id"])["state"], "void")
                self.assertTrue(release.stale(self.desk, self.desk.settings(), r, zh=True))
                script.unlink()

    def test_release_start_checks_repository_inputs_again(self):
        from hansa import release
        self.commit_in_repo("ops/inner/keep.txt", "keep directory\n")
        (self.repo / "current").symlink_to("ops/inner", target_is_directory=True)
        sh("git", "add", "current", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add directory link", cwd=self.repo)
        for word, path in (("./publish.sh", "publish.sh"), ("./publis[h].sh", "publish.sh"),
                           ("current/../publish.sh", "ops/publish.sh")):
            with self.subTest(word=word):
                self.with_release(f"sh {word}")
                r = release.ask(self.desk, "a")
                self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
                script = self.repo / path
                script.write_text("echo publish\n")
                with unittest.mock.patch.object(release, "_launch") as launch:
                    self.assertIsNone(release.start(self.desk, r["id"]))
                launch.assert_not_called()
                self.assertEqual(release.get(self.desk, r["id"])["state"], "void")
                script.unlink()
        self.assertEqual(self.events("release_started"), [])

    def test_release_repository_links_require_committed_paths(self):
        from hansa import release
        self.commit_in_repo("publish.sh", "echo publish\n")
        link = self.repo / "current.sh"
        link.symlink_to("publish.sh")
        self.with_release("sh ./current.sh")
        self.assertIn("current.sh", self.refused("release", "a"))
        sh("git", "add", "current.sh", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add link", cwd=self.repo)
        r = release.ask(self.desk, "a")
        self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
        (self.repo / "other.sh").write_text("echo other\n")
        link.unlink()
        link.symlink_to("other.sh")
        self.assertIn("other.sh", release.stale(self.desk, self.desk.settings(), r))
        self.assertIsNone(release.start(self.desk, r["id"]))

    def test_fixed_release_inputs_use_the_commit_rather_than_the_index(self):
        from hansa import release
        self.fixed_target("install", f"sh {self.repo / 'publish.sh'}", tick=False)
        (self.repo / "publish.sh").write_text("echo approved\n")
        sh("git", "add", "publish.sh", cwd=self.repo)
        self.assertIn("publish.sh", self.refused("release", "a", "install"))
        self.commit_in_repo("publish.sh", "echo approved\n")
        self.fixed_target("install", "sh ./publish.sh", tick=False)
        r = release.ask(self.desk, "a", target="install")
        self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
        (self.repo / "publish.sh").write_text("echo local\n")
        (self.repo / "unrelated.txt").write_text("local data\n")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), r["id"])["state"], "done")
        log = (self.desk.state_dir / "releases" / f"{r['id']}.log").read_text()
        self.assertIn("approved", log)
        self.assertNotIn("local", log)
        self.fixed_target("install", f"sh ./publish.sh; sh {self.repo / 'publish.sh'}", tick=False)
        self.assertIn("publish.sh", self.refused("release", "a", "install"))

    def test_release_command_settings_keep_filesystem_bytes(self):
        from hansa import release
        # Exercise settings even on filesystems that require UTF-8 filenames.
        name = os.fsdecode(b"publish-\xff.sh")
        for command in (f"sh {shlex.quote(name)}", f"sh {shlex.quote('./' + name)}",
                        f'sh "{name}"', f"awk -f{shlex.quote(name)}", f"<{shlex.quote(name)} sh"):
            with self.subTest(command=command):
                self.with_release(command)
                saved = self.desk.settings_path.read_text(encoding="utf-8")
                self.assertEqual(json.loads(saved)["lanes"]["a"]["targets"]["default"]["command"], command)
                self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["default"]["command"], command)
                request = release.ask(self.desk, "a")
                self.assertEqual(release.get(self.desk, request["id"])["command"], command)

    def test_release_input_redirections_are_checked_for_every_command(self):
        (self.repo / "input.txt").write_text("release input\n")
        for line in ("echo release <input.txt", "0<input.txt printf release", "touch output.txt <>input.txt",
                     "0<>input.txt test -f README.md", ">output.txt <input.txt [ -f README.md ]",
                     'echo release 0<"input.txt"'):
            with self.subTest(line=line):
                self.with_release(line)
                self.assertIn("input.txt", self.refused("release", "a"))

    def test_release_repository_paths_follow_links_before_parent_components(self):
        from hansa import release
        self.commit_in_repo("publish.sh", "echo approved\n")
        self.commit_in_repo("ops/inner/publish.sh", "echo approved\n")
        (self.repo / "current").symlink_to("ops/inner", target_is_directory=True)
        (self.repo / "latest").symlink_to("current", target_is_directory=True)
        sh("git", "add", "current", "latest", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add directory links", cwd=self.repo)
        (self.repo / "ops" / "publish.sh").write_text("echo publish\n")
        for command in ("sh current/../publish.sh", f"sh {self.repo}/current/../publish.sh",
                        "sh -c 'sh ./current/../publish.sh'", "cd -P current/..; sh publish.sh",
                        "cd -P current; cd ..; sh publish.sh"):
            with self.subTest(command=command):
                self.with_release(command)
                self.assertIn("ops/publish.sh", self.refused("release", "a"))
        for command in ("cd current/..; sh publish.sh", "cd -L current/..; sh publish.sh",
                        "cd current; cd ..; sh publish.sh"):
            with self.subTest(command=command):
                self.with_release(command)
                self.assertEqual(release.ask(self.desk, "a")["state"], "waiting")
        for fixed in (False, True):
            with self.subTest(fixed=fixed):
                if fixed:
                    self.fixed_target("install", "sh latest/publish.sh", tick=False)
                else:
                    self.with_release("sh latest/publish.sh")
                r = release.ask(self.desk, "a", target="install" if fixed else "default")
                self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
                self.assertEqual(self.settle_release(Dispatcher(self.desk), r["id"])["state"], "done")

    def test_release_submodule_inputs_use_the_recorded_commit(self):
        from hansa import release
        submodule = self.repo / "vendor"
        submodule.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=submodule)
        (submodule / "publish.sh").write_text("echo approved\n")
        sh("git", "add", "publish.sh", cwd=submodule)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add script", cwd=submodule)
        sh("git", "add", "vendor", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add gitlink", cwd=self.repo)
        self.with_release("sh vendor/publish.sh")
        r = release.ask(self.desk, "a")
        self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
        self.assertEqual(self.settle_release(Dispatcher(self.desk), r["id"])["state"], "done")
        submodule.rename(self.tmp / "submodule")
        self.assertEqual(release.ask(self.desk, "a")["state"], "waiting")
        (self.tmp / "submodule").rename(submodule)
        (submodule / "local.sh").write_text("echo local\n")
        self.with_release("sh vendor/local.sh")
        self.assertIn("vendor/local.sh", self.refused("release", "a"))
        (submodule / "publish.sh").write_text("echo local\n")
        self.fixed_target("install", f"sh {submodule}/publish.sh", tick=False)
        self.assertIn("vendor/publish.sh", self.refused("release", "a", "install"))

    def test_fixed_release_relative_inputs_ignore_current_checkout_links(self):
        from hansa import release
        self.commit_in_repo("publish.sh", "echo approved\n")
        self.commit_in_repo("ops/other.sh", "echo approved\n")
        (self.repo / "local.sh").write_text("echo local\n")
        (self.repo / "publish.sh").unlink()
        (self.repo / "publish.sh").symlink_to("local.sh")
        (self.repo / "ops" / "other.sh").write_text("echo local\n")
        (self.repo / "ops" / "extra.sh").write_text("echo local\n")
        self.fixed_target("install", "sh publish.sh; sh ops/*.sh", tick=False)
        r = release.ask(self.desk, "a", target="install")
        self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
        self.assertEqual(self.settle_release(Dispatcher(self.desk), r["id"])["state"], "done")
        log = (self.desk.state_dir / "releases" / f"{r['id']}.log").read_text()
        self.assertIn("approved", log)
        self.assertNotIn("local", log)
        self.fixed_target("install", f"sh {self.repo}/ops/*.sh", tick=False)
        self.assertIn("ops/", self.refused("release", "a", "install"))
        (self.repo / "ops" / "other.sh").unlink()
        (self.repo / "ops" / "extra.sh").unlink()
        (self.repo / "ops").rmdir()
        (self.repo / "other.sh").write_text("echo local\n")
        self.fixed_target("install", "cd ops && sh other.sh", tick=False)
        r = release.ask(self.desk, "a", target="install")
        self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
        self.assertEqual(self.settle_release(Dispatcher(self.desk), r["id"])["state"], "done")

    def test_fixed_release_links_are_checked_in_the_execution_directory(self):
        from hansa import release
        self.commit_in_repo("ops/publish.sh", "echo approved\n")
        (self.repo / "current").symlink_to(self.repo / "ops", target_is_directory=True)
        sh("git", "add", "current", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add directory link", cwd=self.repo)
        self.fixed_target("install", "sh current/*.sh", tick=False)
        r = release.ask(self.desk, "a", target="install")
        self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
        self.assertEqual(self.settle_release(Dispatcher(self.desk), r["id"])["state"], "done")
        for name in ("publish.sh", "local.sh"):
            with self.subTest(name=name):
                r = release.ask(self.desk, "a", target="install")
                self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
                script = self.repo / "ops" / name
                script.write_text("echo local\n")
                with unittest.mock.patch.object(release, "_launch") as launch:
                    self.assertIsNone(release.start(self.desk, r["id"]))
                launch.assert_not_called()
                record = release.get(self.desk, r["id"])
                self.assertEqual(record["state"], "void")
                self.assertIn(name, record["void"])
                self.assertEqual(self.checkouts(), [])
                if name == "publish.sh":
                    script.write_text("echo approved\n")

    def test_fixed_release_checkout_inside_repository_uses_its_own_commit(self):
        from hansa import release
        self.desk = init_desk(self.repo / "desk", str(self.repo), "a")
        self.commit_in_repo("ops/publish.sh", "echo approved\n")
        (self.repo / "current").symlink_to(self.repo / "ops", target_is_directory=True)
        sh("git", "add", "current", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add directory link", cwd=self.repo)
        self.fixed_target("install", "sh ops/publish.sh; sh current/*.sh", tick=False)
        r = release.ask(self.desk, "a", target="install")
        self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
        self.assertEqual(self.settle_release(Dispatcher(self.desk), r["id"])["state"], "done")
        for name in ("publish.sh", "local.sh"):
            with self.subTest(name=name):
                r = release.ask(self.desk, "a", target="install")
                self.assertEqual(release.answer(self.desk, r["id"], True, commit=r["commit"]), {"ok": True})
                script = self.repo / "ops" / name
                script.write_text("echo local\n")
                with unittest.mock.patch.object(release, "_launch") as launch:
                    self.assertIsNone(release.start(self.desk, r["id"]))
                launch.assert_not_called()
                record = release.get(self.desk, r["id"])
                self.assertEqual(record["state"], "void")
                self.assertIn(name, record["void"])
                self.assertEqual(self.checkouts(), [])
                if name == "publish.sh":
                    script.write_text("echo approved\n")

    def test_release_inputs_use_the_current_shell_directory(self):
        from hansa import release
        self.commit_in_repo("ops/publish.sh", "echo approved\n")
        (self.repo / "publish.sh").write_text("echo unrelated\n")
        self.with_release("cd ops && sh publish.sh")
        self.assertEqual(release.ask(self.desk, "a")["state"], "waiting")
        # A subshell's directory does not carry into the next command.
        for command in ("(cd ops); sh publish.sh", "cd ops | cat; sh publish.sh", "true | cd ops; sh publish.sh",
                        "if false; then cd ops; fi; sh publish.sh", "false && cd ops; sh publish.sh",
                        "if false; then cd ops; fi; sh -c 'sh publish.sh'",
                        "cd ops extra; sh publish.sh", "cd -x ops; sh publish.sh",
                        "cd ops >missing/output; sh publish.sh", ">missing/output cd ops; sh publish.sh"):
            with self.subTest(command=command):
                self.with_release(command)
                self.assertIn("publish.sh", self.refused("release", "a"))

    @unittest.skipUnless(shutil.which("node"), "needs node to check outside files on the page")
    def test_outside_release_files_cases(self):
        from hansa import outside, release
        import hashlib

        def page(c, tab, language="en"):
            harness = c.tmp / "outside-page.js"
            harness.write_text(c.PAGE_HARNESS.replace("  const ticks = [];", r"""
  if (ask === "take-back") {
    let take = null, save = null;
    walk(ids["#tab-settings"], el => {
      if (el.tag === "button" && el.textContent.startsWith("Take them back in")) take = el;
      if (el.tag === "button" && el.className === "primary" && el.textContent === "Save settings") save = el;
    });
    if (!take || !save) throw new Error("take-back or save button missing");
    take.on.click({target:take}); await save.on.click();
    console.log(JSON.stringify(posted)); return;
  }
  const ticks = [];
"""))
            replies = {"/api/status": views.status(c.desk), "/api/settings": public_settings(c.desk)}
            got = subprocess.run(["node", str(harness), str(Path(cli.__file__).with_name("ui.html")), tab, language],
                                 input=json.dumps(replies), capture_output=True, text=True, timeout=60)
            c.assertEqual(got.returncode, 0, got.stderr)
            return json.loads(got.stdout)

        def tick(c):
            c.assertEqual(c.page_save(lambda s: s.update(releases_without_asking=[{"lane": "a", "target": "prod"}])),
                          {"ok": True, "problems": []})

        def settings_once(c):
            with unittest.mock.patch.object(outside, "inspect", wraps=outside.inspect) as inspected:
                shown = public_settings(c.desk)
            c.assertEqual(sum(call.kwargs.get("fingerprint", True) for call in inspected.call_args_list), 1)
            return shown

        def warning(c, command, file):
            told = c.hansa("lane", "target", "a", "prod", command)
            c.assertIn("outside file: " + str(file.resolve()), told)
            for point in ("No worker can change", "no verification covers", "voids a waiting release",
                          "unticks the target", "move the files into the repository", "release_files",
                          "More: hansa help release-files"):
                c.assertIn(point, told)
            c.assertEqual(c.desk.settings()["lanes"]["a"]["targets"]["prod"]["command"], command)
            return told

        cases = [(1, "warn on set"), (2, "path spellings and quotes"), (3, "excluded paths"),
                 (4, "folder only"), (5, "record and show request"), (6, "change before answer"),
                 (7, "change before start"), (8, "removed file"), (9, "tick and take back in"),
                 (10, "old tick with file"), (11, "old tick without file"), (12, "cannot fingerprint"),
                 (13, "explain and target list"), (14, "alert setting"), (15, "idle reads no file"),
                 (16, "output redirections"), (17, "input redirection"),
                 (18, "recorded fingerprint becomes unavailable"), (19, "new unfingerprintable file"),
                 (20, "tee outputs"), (21, "remote paths and PATH"), (22, "equals paths"),
                 (23, "comments and shell input text"), (24, "relative outside link"),
                 (25, "old request with file"), (26, "shlex fallback after bash quoting"),
                 (27, "bare outside link"), (28, "paths after tee across newline"),
                 (29, "tee process substitution"), (30, "assignment name is not an outside link"),
                 (31, "path with equals is taken whole"), (32, "assignment and option paths unchanged")]
        for row, label in cases:
            with self.subTest(row=row, case=label):
                c = type(self)(self._testMethodName)
                c.setUp()
                try:
                    os.environ["HOME"] = str(c.tmp)
                    ops = c.tmp / "ops"
                    ops.mkdir()
                    script = ops / "deploy.sh"
                    script.write_text("#!/bin/sh\ntrue\n")
                    script.chmod(0o755)
                    path = str(script.resolve())
                    folder = str(ops.resolve())
                    command = "~/ops/deploy.sh prod"
                    digest = hashlib.sha256(script.read_bytes()).hexdigest()
                    if row == 1:
                        warning(c, command, script)
                        c.assertIn(path, c.hansa("lane", "target", "a", "default", command))
                        out = c.hansa("lane", "add", "b", "--like", "a")
                        c.assertNotIn("Warning: lane b's release target", out)
                        c.assertNotIn("targets", c.desk.settings()["lanes"]["b"])
                        c.assertIn(path, c.hansa("lane", "target", "b", "default", command))
                    elif row == 2:
                        for cmd in (path + " prod", "$HOME/ops/deploy.sh prod", "${HOME}/ops/deploy.sh prod",
                                    "../ops/deploy.sh prod", "bash -c '~/ops/deploy.sh'",
                                    "bash -c 'sh ~/ops/deploy.sh prod'"):
                            warning(c, cmd, script)
                        link = c.repo / "link.sh"
                        link.symlink_to(script)
                        warning(c, str(link), script)
                        spaced = ops / "deploy space.sh"
                        spaced.write_text("true\n")
                        warning(c, shlex.quote(str(spaced)), spaced)
                        punctuated = ops / "deploy:prod=live.sh"
                        punctuated.write_text("true\n")
                        warning(c, shlex.quote(str(punctuated)), punctuated)
                    elif row == 3:
                        (c.repo / "deploy.sh").write_text("true\n")
                        binary = ops / "binary"
                        binary.write_bytes(b"tool\0bytes")
                        for cmd in ("./deploy.sh", "git push origin main", "/usr/bin/env bash ./x.sh", "> /dev/null",
                                    "ssh remote.example /not-here/deploy.sh", str(binary), "$OPS/deploy.sh",
                                    "deploy.sh", str(c.repo / "deploy.sh")):
                            told = c.hansa("lane", "target", "a", "prod", cmd)
                            c.assertNotIn("outside file:", told)
                            c.assertNotIn("outside folder", told)
                        inside = ops / "inside.sh"
                        inside.symlink_to(c.repo / "deploy.sh")
                        c.assertNotIn("outside file:", c.hansa("lane", "target", "a", "prod", str(inside)))
                    elif row == 4:
                        told = c.hansa("lane", "target", "a", "prod", "cd ~/ops && ./deploy.sh")
                        c.assertIn("outside folder the command runs in: " + folder, told)
                        c.assertIn("no fingerprint", told)
                        tick(c)
                        r = release.ask(c.desk, "a", target="prod")
                        c.assertEqual((r["outside"], r["outside_folders"]), ([], [folder]))
                        script.write_text("changed\n")
                        c.assertEqual(release.stale(c.desk, c.desk.settings(), r), "")
                        c.assertTrue(release.lane_listed(c.desk.settings(), "a", "prod"))
                        c.assertIn(folder, page(c, "release-hits"))
                    elif row == 13:
                        c.with_targets(prod=command, ops="cd ~/ops && ./deploy.sh")
                        for told in (c.hansa("explain", "lane", "a"), c.hansa("lane", "target", "a")):
                            c.assertIn("outside file: " + path, told)
                            c.assertIn("outside folder the command runs in: " + folder, told)
                    elif row == 14:
                        for cmd, expect in (("~/ops/deploy.sh", [path]),
                                            (str(c.desk.root / "secrets" / "alert.sh"), [])):
                            (c.desk.root / "secrets" / "alert.sh").write_text("true\n")
                            c.assertEqual(c.page_save(lambda s: s.update(alert={"command": cmd})),
                                          {"ok": True, "problems": []})
                            c.assertEqual([f["path"] for f in public_settings(c.desk)["alert_outside"]], expect)
                            text = page(c, "settings-problems")
                            if expect:
                                for point in (path, "coordinator can change", "one-time release codes pass through",
                                              "keep it under secrets/"):
                                    c.assertIn(point, text)
                                c.assertIn(path, page(c, "settings-problems", "zh"))
                            else:
                                c.assertNotIn("coordinator can change it", text)
                    elif row == 16:
                        log = ops / "deploy.log"
                        log.write_text("before\n")
                        for redirect in (">", ">>", ">|", "&>", "&>>", "2>", "2>>", "2>|"):
                            for cmd in (f"./deploy.sh {redirect} ~/ops/deploy.log 2>&1",
                                        f"bash -c './deploy.sh {redirect}\"~/ops/deploy.log\" 2>&1'"):
                                told = c.hansa("lane", "target", "a", "prod", cmd)
                                c.assertNotIn("outside file:", told)
                                r = release.ask(c.desk, "a", target="prod")
                                tick(c)
                                c.assertEqual(r["outside"], [])
                                log.write_text(log.read_text() + "after\n")
                                c.assertEqual(release.stale(c.desk, c.desk.settings(), r), "")
                                c.assertTrue(release.lane_listed(c.desk.settings(), "a", "prod"))
                                c.assertEqual(release.answer(c.desk, r["id"], True, commit=r["commit"]), {"ok": True})
                                release.void(c.desk, r["id"], "end this fixture", ("approved",))
                        for literal in ("'>'", '\">>\"', r"\>"):
                            warning(c, f"./deploy.sh {literal} ~/ops/deploy.sh", script)
                    elif row == 17:
                        script.rename(ops / "input.txt")
                        script = ops / "input.txt"
                        path = str(script.resolve())
                        warning(c, "cat < ~/ops/input.txt", script)
                        r = release.ask(c.desk, "a", target="prod")
                        c.assertEqual(r["outside"], [{"path": path, "sha256": digest}])
                        script.write_text("changed input\n")
                        answer = release.answer(c.desk, r["id"], True, commit=r["commit"])
                        c.assertFalse(answer["ok"])
                        c.assertIn(path, answer["void"])
                    elif row == 20:
                        log = ops / "x.log"
                        log.write_text("before\n")
                        for cmd in ("./d | tee -a ~/ops/x.log", "./d | /usr/bin/tee -- ~/ops/x.log"):
                            warning(c, cmd, log)
                            r = release.ask(c.desk, "a", target="prod")
                            c.assertEqual(r["outside"], [{"path": str(log.resolve()),
                                                        "sha256": hashlib.sha256(log.read_bytes()).hexdigest()}])
                            log.write_text("after ask\n")
                            answer = release.answer(c.desk, r["id"], True, commit=r["commit"])
                            c.assertFalse(answer["ok"])
                            c.assertIn(str(log.resolve()), answer["void"])
                            tick(c)
                            log.write_text("after tick\n")
                            c.assertFalse(release.lane_listed(c.desk.settings(), "a", "prod"))
                            c.assertIn(str(log.resolve()), str(public_settings(c.desk)["release_unmatched"]))
                        c.assertEqual([f["path"] for f in outside.inspect(
                            "tee -a ~/ops/x.log < ~/ops/deploy.sh", c.repo)["outside"]], [str(log.resolve()), path])
                    elif row == 21:
                        local = ops / "x"
                        local.write_text("local input\n")
                        for cmd, expect in (("scp ~/ops/x host:/etc/hosts", [str(local.resolve())]),
                                            ("rsync . host:/tmp", []), ("PATH=/usr/bin:/bin ./d", [])):
                            found = outside.inspect(cmd, c.repo)
                            c.assertEqual([f["path"] for f in found["outside"]], expect)
                            c.assertEqual(found["outside_folders"], [])
                    elif row == 22:
                        config = ops / "c.txt"
                        config.write_text("config\n")
                        for cmd in ("./d --config=~/ops/c.txt", "env V=~/ops/c.txt ./d"):
                            warning(c, cmd, config)
                            c.assertEqual([f["path"] for f in outside.inspect(cmd, c.repo)["outside"]],
                                          [str(config.resolve())])
                    elif row in (30, 32):
                        (c.repo / "deploy.sh").symlink_to(script)
                        config = ops / "c.txt"
                        config.write_text("config\n")
                        c.assertEqual(outside.inspect("./d deploy.sh=1", c.repo)["outside"], [])
                        told = c.hansa("lane", "target", "a", "prod", "./d deploy.sh=1")
                        c.assertNotIn("outside file:", told)
                        warning(c, "./d --config=~/ops/c.txt", config)
                        c.assertEqual([f["path"] for f in outside.inspect(
                            "./d --config=~/ops/c.txt", c.repo)["outside"]], [str(config.resolve())])
                    elif row == 31:
                        local = ops / "deploy=v2.sh"
                        local.write_text("#!/bin/sh\ntrue\n")
                        cmd = "bash ~/ops/deploy=v2.sh"
                        warning(c, cmd, local)
                        found = [{"path": str(local.resolve()),
                                  "sha256": hashlib.sha256(local.read_bytes()).hexdigest()}]
                        c.assertEqual(outside.inspect(cmd, c.repo)["outside"], found)
                        r = release.ask(c.desk, "a", target="prod")
                        c.assertEqual(r["outside"], found)
                    elif row == 23:
                        local = ops / "x"
                        local.write_text("shell input text\n")
                        for cmd in ("./d # ~/ops/x", "./d # unmatched ' ~/ops/x", "cat <<< ~/ops/x",
                                    "cat <<EOF\n~/ops/x\nEOF\n", "cat <<'EOF'\n~/ops/x ' >\nEOF\n",
                                    "cat <<-EOF\n\t~/ops/x\n\tEOF\n",
                                    "cat <<A <<B\n~/ops/x\nA\n~/ops/x\nB\n"):
                            found = outside.inspect(cmd, c.repo)
                            c.assertEqual([f["path"] for f in found["outside"]], [str(local.resolve())], cmd)
                            c.assertEqual(found["outside_folders"], [], cmd)
                        # Quoted and interior # characters are words too, as are commands after a marker.
                        for cmd, expect in (("./d '#' ~/ops/x", [str(local.resolve())]),
                                            ("./d word#literal ~/ops/x", [str(local.resolve())]),
                                            ("cat <<EOF\nignored\nEOF\ncat ~/ops/x", [str(local.resolve())]),
                                            ("./d # ~/ops/deploy.sh\ncat ~/ops/x", [path, str(local.resolve())])):
                            c.assertEqual([f["path"] for f in outside.inspect(cmd, c.repo)["outside"]],
                                          expect, cmd)
                    elif row == 24:
                        (c.repo / "deploy.sh").symlink_to(script)
                        warning(c, "./deploy.sh", script)
                        (c.repo / "ops").symlink_to(ops, target_is_directory=True)
                        c.assertEqual(outside.inspect("cd ./ops", c.repo)["outside_folders"], [folder])
                        r = release.ask(c.desk, "a", target="prod")
                        c.assertEqual(r["outside"], [{"path": path, "sha256": digest}])
                        script.write_text("changed linked script\n")
                        answer = release.answer(c.desk, r["id"], True, commit=r["commit"])
                        c.assertFalse(answer["ok"])
                        c.assertIn(path, answer["void"])
                        c.assertEqual(release.get(c.desk, r["id"])["state"], "void")
                    elif row == 25:
                        c.with_targets(prod=command)
                        r = release.ask(c.desk, "a", target="prod")
                        r.pop("outside")
                        release._write(c.desk, [r])
                        c.assertIn("请求没有记录", release.stale(c.desk, c.desk.settings(), r, True))
                        answer = release.answer(c.desk, r["id"], True, commit=r["commit"])
                        c.assertFalse(answer["ok"])
                        c.assertIn("request did not record the outside file " + path, answer["void"])
                        c.assertNotIn("changed", answer["void"])
                        c.assertEqual(release.get(c.desk, r["id"])["state"], "void")
                    elif row == 26:
                        local = ops / "x"
                        local.write_text("after bash quoting\n")
                        cmd = r"echo $'it\'s' ; cat ~/ops/x"
                        warning(c, cmd, local)
                        c.assertEqual([f["path"] for f in outside.inspect(cmd, c.repo)["outside"]],
                                      [str(local.resolve())])
                    elif row == 27:
                        (c.repo / "deploy.sh").symlink_to(script)
                        warning(c, "bash deploy.sh", script)
                        c.assertEqual([f["path"] for f in outside.inspect("bash deploy.sh", c.repo)["outside"]],
                                      [path])
                        (c.repo / "ops").symlink_to(ops, target_is_directory=True)
                        c.assertEqual(outside.inspect("cd ops", c.repo)["outside_folders"], [folder])
                    elif row in (28, 29):
                        log, local = ops / "log", ops / "x"
                        log.write_text("log\n")
                        local.write_text("input\n")
                        cmd = "./d | tee -a ~/ops/log\n./d2 ~/ops/x" if row == 28 else "tee >(cat ~/ops/x) ~/ops/log"
                        expected = [str(log.resolve()), str(local.resolve())] if row == 28 else [str(local.resolve()), str(log.resolve())]
                        found = outside.inspect(cmd, c.repo)
                        c.assertEqual([f["path"] for f in found["outside"]], expected)
                        c.assertEqual(found["outside_folders"], [])
                    else:
                        c.with_targets(prod=command)
                        if row == 5:
                            told = c.hansa("release", "a", "prod")
                            r = release.get(c.desk, 1)
                            c.assertEqual(r["outside"], [{"path": path, "sha256": digest}])
                            c.assertEqual(r["outside_folders"], [])
                            c.assertEqual(views.status(c.desk)["releases"][0]["outside"], r["outside"])
                            for text in (told, c.hansa("release"), page(c, "release-hits"),
                                         page(c, "release-hits", "zh")):
                                c.assertIn(path, text)
                                c.assertIn(digest, text)
                        elif row in (6, 7, 8):
                            r = release.ask(c.desk, "a", target="prod")
                            if row == 7:
                                c.assertEqual(release.answer(c.desk, r["id"], True, commit=r["commit"]), {"ok": True})
                            if row == 8:
                                script.unlink()
                            else:
                                script.write_text("#!/bin/sh\necho changed\n")
                            if row == 7:
                                c.assertIsNone(release.start(c.desk, r["id"]))
                                c.assertEqual(c.events("release_started"), [])
                            else:
                                c.assertIn(path, views.status(c.desk)["releases"][0]["moved"])
                                answer = release.answer(c.desk, r["id"], True, commit=r["commit"])
                                c.assertFalse(answer["ok"])
                                c.assertIn(path, answer["void"])
                                c.assertIn("asks again", " ".join(answer["problems"]))
                            ended = release.get(c.desk, r["id"])
                            c.assertEqual(ended["state"], "void")
                            c.assertIn(path, ended["void"])
                            # A new file explicitly named by an unchanged command also invalidates the ask.
                            if row == 6:
                                script.unlink()
                                r = release.ask(c.desk, "a", target="prod")
                                script.write_text("true\n")
                                c.assertIn(path, release.answer(c.desk, r["id"], True, commit=r["commit"])["void"])
                        elif row in (9, 10, 11):
                            if row == 11:
                                c.with_targets(prod="git push origin main")
                            tick(c)
                            if row == 9:
                                c.assertEqual(c.desk.settings()["releases_without_asking"][0]["outside"],
                                              [{"path": path, "sha256": digest}])
                                script.write_text("true\n# new content\n")
                            else:
                                s = c.desk.settings()
                                s["releases_without_asking"][0].pop("outside", None)
                                write_json(c.desk.settings_path, s)
                            c.assertEqual(release.lane_listed(c.desk.settings(), "a", "prod"), row == 11)
                            if row == 11:
                                c.assertEqual(public_settings(c.desk)["release_unmatched"], [])
                            else:
                                [mismatch] = settings_once(c)["release_unmatched"]
                                c.assertIn(path, mismatch["why"])
                                c.assertIn(path, page(c, "settings-problems"))
                                c.assertIn(path, page(c, "settings-problems", "zh"))
                                if row == 10:
                                    c.assertIn("list did not record", mismatch["why"])
                                # Plain Save preserves the old tick; the page's button explicitly renews it.
                                c.assertTrue(c.page_save(lambda s: None)["ok"])
                                c.assertFalse(release.lane_listed(c.desk.settings(), "a", "prod"))
                                c.assertEqual(save_from_page(c.desk, page(c, "take-back")), {"ok": True, "problems": []})
                                c.assertTrue(release.lane_listed(c.desk.settings(), "a", "prod"))
                                c.assertEqual(c.desk.settings()["releases_without_asking"][0]["outside"][0]["sha256"],
                                              hashlib.sha256(script.read_bytes()).hexdigest())
                        elif row == 12:
                            real_open = Path.open

                            def unreadable(p, *args, **kwargs):
                                if p.resolve() == script.resolve():
                                    raise PermissionError("unreadable fixture")
                                return real_open(p, *args, **kwargs)

                            for kind in ("over 16 MB", "unreadable"):
                                script.write_text("true\n")
                                if kind == "over 16 MB":
                                    script.write_bytes(b"x" * (outside.MAX_BYTES + 1))
                                patch = unittest.mock.patch.object(Path, "open", unreadable) if kind == "unreadable" else contextlib.nullcontext()
                                with patch:
                                    c.assertIn("not fingerprinted: " + kind, warning(c, command, script))
                                    tick(c)
                                    r = release.ask(c.desk, "a", target="prod")
                                    c.assertNotIn("sha256", r["outside"][0])
                                    c.assertIn("not fingerprinted", page(c, "release-hits"))
                                    c.assertEqual(release.stale(c.desk, c.desk.settings(), r), "")
                                script.unlink()
                                c.assertEqual(release.stale(c.desk, c.desk.settings(), r), "")
                                c.assertTrue(release.lane_listed(c.desk.settings(), "a", "prod"))
                                # A file recorded without a fingerprint remains exempt if it becomes readable.
                                script.write_text("true\n")
                                c.assertEqual(release.stale(c.desk, c.desk.settings(), r), "")
                                c.assertTrue(release.lane_listed(c.desk.settings(), "a", "prod"))
                                release.void(c.desk, r["id"], "end this fixture", ("waiting", "approved"))
                        elif row == 15:
                            tick(c)
                            release._write(c.desk, [{"id": 1, "lane": "a", "state": "done", "repo": str(c.repo)}])
                            d = Dispatcher(c.desk)
                            with unittest.mock.patch.object(outside, "inspect", side_effect=AssertionError("idle fingerprint")):
                                d.tick()
                                d.tick()
                        elif row in (18, 19):
                            real_open = Path.open

                            def unreadable(p, *args, **kwargs):
                                if p.resolve() == script.resolve():
                                    raise PermissionError("unreadable fixture")
                                return real_open(p, *args, **kwargs)

                            kinds = ("over 16 MB", "unreadable", "binary") if row == 18 else ("over 16 MB", "unreadable")
                            for kind in kinds:
                                with c.subTest(kind=kind):
                                    script.write_text("true\n")
                                    if row == 19:
                                        script.unlink()
                                    c.assertTrue(c.page_save(lambda s: s.update(releases_without_asking=[]))["ok"])
                                    r = release.ask(c.desk, "a", target="prod")
                                    tick(c)
                                    recorded = [{"path": path, "sha256": hashlib.sha256(b"true\n").hexdigest()}] if row == 18 else []
                                    c.assertEqual(r["outside"], recorded)
                                    c.assertEqual(c.desk.settings()["releases_without_asking"][0].get("outside", []), recorded)
                                    script.write_bytes(b"x" * (outside.MAX_BYTES + 1) if kind == "over 16 MB" else
                                                       b"now\0binary" if kind == "binary" else b"true\n")
                                    patch = unittest.mock.patch.object(Path, "open", unreadable) if kind == "unreadable" else contextlib.nullcontext()
                                    with patch:
                                        c.assertFalse(release.lane_listed(c.desk.settings(), "a", "prod"))
                                        [mismatch] = settings_once(c)["release_unmatched"]
                                        c.assertIn(path, mismatch["why"])
                                        c.assertIn(path, page(c, "settings-problems"))
                                        c.assertIn(path, views.status(c.desk)["releases"][0]["moved"])
                                        answer = release.answer(c.desk, r["id"], True, commit=r["commit"])
                                        c.assertFalse(answer["ok"])
                                        c.assertIn(path, answer["void"])
                                        c.assertEqual(release.get(c.desk, r["id"])["state"], "void")
                finally:
                    c.doCleanups()

    def test_direct_release_commits_cases(self):
        from hansa import alert, release

        def page(c, tab="release-hits", language="en"):
            if not shutil.which("node"):
                c.skipTest("node is needed for this case's page checks")
            harness = c.tmp / "direct-page.js"
            harness.write_text(c.PAGE_HARNESS.replace("  const ticks = [];", r"""
  if (ask === "direct-setting") {
    let input = null, save = null;
    walk(ids["#tab-settings"], el => {
      if (el.tag === "select" && el.kids.some(k => k.value === "hold")) input = el;
      if (el.tag === "button" && el.className === "primary" &&
          (el.textContent === "Save settings" || el.textContent === "保存设置")) save = el;
    });
    if (!input || !save) throw new Error("direct setting or save button missing");
    const before = input.kids.find(k => "selected" in k.attrs).value;
    input.value = "hold"; input.on.change({target:input}); await save.on.click();
    console.log(JSON.stringify({before, text:input.textContent, posted})); return;
  }
  const ticks = [];
"""))
            replies = {"/api/status": views.status(c.desk), "/api/settings": public_settings(c.desk)}
            got = subprocess.run(["node", str(harness), str(Path(cli.__file__).with_name("ui.html")), tab, language],
                                 input=json.dumps(replies), capture_output=True, text=True, timeout=60)
            c.assertEqual(got.returncode, 0, got.stderr)
            return json.loads(got.stdout)

        def task(c, name):
            s = c.desk.settings()
            s["lanes"]["a"]["env"] = {"FAKE_HELLO": name}
            c.assertEqual(c.desk.save_settings(s), [])
            d = Dispatcher(c.desk)
            tid = c.desk.new_task("Add " + name, lane="a")
            c.assertEqual(c.settle(d, tid)["state"], "done")
            return d, tid

        def ask(c, expected):
            c.hansa("release", "a", "prod")
            r = release.releases(c.desk)[-1]
            c.assertEqual(r["direct_count"], len(expected))
            c.assertEqual({x["sha"] for x in r["direct"]}, set(expected))
            subjects = {x["sha"]: x["subject"] for x in r["commits"]}
            c.assertEqual(r["direct"], [x for x in r["commits"] if x["sha"] in expected])
            for x in r["direct"]:
                c.assertEqual(x["subject"], subjects[x["sha"]])
            return r

        cases = [(1, "base checkout commit recorded and shown"), (2, "later hansa merge preserves direct commit"),
                 (3, "all three hansa landings excluded"), (4, "hand merges include task and other branches"),
                 (5, "pull merge excludes remote-tracking commits"), (6, "first release excludes pre-hansa history"),
                 (7, "hold refuses without a reason"), (8, "hold overrides tick and alert has count only"),
                 (9, "record keeps ticked target automatic"), (10, "reason refused without direct commits"),
                 (11, "only principal saves setting on page"), (12, "older request displays unchanged"),
                 (13, "first release with remote preserves direct commit before hansa merge"),
                 (14, "missing last release with remote preserves direct commit before hansa merge"),
                 (15, "unknown direct policy holds release")]
        for row, label in cases:
            with self.subTest(row=row, case=label):
                c = type(self)(self._testMethodName)
                c.setUp()
                try:
                    command = "git push origin main"
                    c.with_targets(prod=command)
                    initial = c.git_out("rev-parse", "HEAD")
                    if row not in (6, 13, 14):
                        # These rows have a previous release; the others test an empty outgoing boundary.
                        if row != 5:  # its pull below sets up the remote
                            c.add_release_remote("origin")
                            c.git_out("push", "-q", "origin", "main")
                        release._write(c.desk, [{"id": 1, "lane": "a", "target": "prod", "state": "done",
                                                "repo": str(c.repo.resolve()), "base": "main", "commit": initial,
                                                "command": command, "count": 0, "commits": []}])
                    expected = []
                    if row in (1, 2, 7, 8, 9, 12):
                        subject = "Direct checkout correction"
                        direct = c.commit_in_repo("direct.txt", "direct\n", subject)
                        expected.append(direct)
                    if row == 1:
                        r = ask(c, expected)
                        c.assertEqual(views.status(c.desk)["releases"][-1]["direct"], r["direct"])
                        for text in (c.hansa("release"), page(c), page(c, language="zh")):
                            c.assertIn(direct[:10], text)
                            c.assertIn(subject, text)
                        # The count covers all direct commits even when the recorded list is capped.
                        for i in range(3):
                            c.commit_in_repo(f"extra-{i}.txt", "extra\n", f"Direct extra {i}")
                        with unittest.mock.patch.object(release, "MOST_COMMITS", 2):
                            r = release.ask(c.desk, "a", target="prod")
                        c.assertEqual((r["direct_count"], len(r["direct"])), (4, 2))
                        c.assertIn("4 direct commit(s) (the first 2 shown)", c.hansa("release"))
                        c.assertIn("4 direct commit(s) (the first 2 shown)", page(c))
                    elif row == 2:
                        ask(c, expected)  # the earlier waiting request must not become the outgoing boundary
                        d, tid = task(c, "task.txt")
                        c.hansa("merge", tid, "--despite-check")
                        m = c.desk.meta(tid)
                        c.assertEqual(m["state"], "merged")
                        r = ask(c, expected)
                        c.assertTrue({m["head"], m["merge_commit"]} <= {x["sha"] for x in r["commits"]})
                    elif row == 3:
                        d, tid = task(c, "plain.txt")
                        c.hansa("merge", tid)
                        plain = c.desk.meta(tid)
                        d, t1, t2 = c.two_lanes(check="true")
                        c.merge_lane_for_checks("true")
                        c.hansa("merge", t1, "--recheck")
                        c.hansa("merge", t2, "--despite-check")
                        c.assertTrue(c.desk.meta(t2)["merge_check"]["plain"])
                        checked, waited = c.settle_merge(d, t1), c.settle_merge(d, t2)
                        c.assertEqual(checked["merge_check_result"]["lane"], "m")
                        c.assertIsNone(waited.get("merge_check_result"))
                        c.assertTrue(any(e.get("waited") and e["task"] == t2 for e in c.events("task_merged")))
                        landings = [plain, checked, waited]
                        c.assertTrue(all(m["state"] == "merged" for m in landings))
                        c.assertTrue(all((m["merge_repo"], m["merge_base"]) == (str(c.repo.resolve()), "main")
                                         for m in landings))
                        # Lane settings can move later; the recorded landing still belongs to main.
                        c.hansa("lane", "set", "b", "base", "other")
                        r = ask(c, [])
                        c.assertTrue({m[k] for m in landings for k in ("head", "merge_commit")} <=
                                     {x["sha"] for x in r["commits"]})
                    elif row == 4:
                        d, tid = task(c, "hand-task.txt")
                        m = c.desk.meta(tid)
                        c.git_out("-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-m",
                                  "Hand merge of task", m["head"])
                        expected.extend([m["head"], c.git_out("rev-parse", "HEAD")])
                        c.assertFalse(c.desk.meta(tid).get("merge_commit"))
                        c.git_out("checkout", "-q", "-b", "hand-other", initial)
                        expected.append(c.commit_in_repo("hand-other.txt", "other\n", "Other branch work"))
                        c.git_out("checkout", "-q", "main")
                        c.git_out("-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-m",
                                  "Hand merge of other branch", "hand-other")
                        expected.append(c.git_out("rev-parse", "HEAD"))
                        # A merge record for a different base or repository cannot bless a hand merge here.
                        for fields in ({"merge_repo": str(c.repo), "merge_base": "other"},
                                       {"merge_repo": str(c.tmp / "elsewhere"), "merge_base": "main"}):
                            fake = c.desk.new_task("Another landing", lane="a")
                            c.desk.update(fake, state="merged", merge_commit=expected[-1], **fields)
                        ask(c, expected)
                    elif row == 5:
                        remote = c.tmp / "remote"
                        c.git_out("clone", "-q", str(c.repo), str(remote))
                        (remote / "remote.txt").write_text("pulled\n")
                        c.git_out("add", ".", cwd=remote)
                        c.git_out("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m",
                                  "Pulled remote work", cwd=remote)
                        pulled = c.git_out("rev-parse", "HEAD", cwd=remote)
                        expected.append(c.commit_in_repo("local.txt", "local\n", "Local before pull"))
                        c.git_out("remote", "add", "origin", str(remote))
                        c.git_out("-c", "user.name=t", "-c", "user.email=t@t", "pull", "--no-rebase", "--no-ff",
                                  "--no-edit", "origin", "main")
                        expected.append(c.git_out("rev-parse", "HEAD"))
                        c.assertEqual(c.git_out("rev-parse", "refs/remotes/origin/main"), pulled)
                        r = ask(c, expected)
                        c.assertNotIn(pulled, {x["sha"] for x in r["commits"]})
                    elif row == 6:
                        before = c.commit_in_repo("before.txt", "old\n", "Before hansa")
                        d, tid = task(c, "first-task.txt")
                        c.hansa("merge", tid)
                        expected.append(c.commit_in_repo("between.txt", "direct\n", "Between hansa merges"))
                        d, tid = task(c, "second-task.txt")
                        c.hansa("merge", tid)
                        c.assertEqual(c.git_out("for-each-ref", "refs/remotes"), "")
                        r = ask(c, expected)
                        c.assertIsNone(r["since_release"])
                        c.assertTrue({initial, before} <= {x["sha"] for x in r["commits"]})
                    elif row == 7:
                        c.assertTrue(c.page_save(lambda s: s.update(release_direct="hold"))["ok"])
                        before = release.releases_file(c.desk).read_bytes()
                        events = c.desk.events_path.read_bytes()
                        told = c.refused("release", "a", "prod")
                        c.assertIn("1 direct commit(s)", told)
                        c.assertIn(direct[:10], told)
                        c.assertIn(subject, told)
                        c.assertIn('--direct "<why>"', told)
                        c.assertEqual(release.releases_file(c.desk).read_bytes(), before)
                        c.assertEqual(c.desk.events_path.read_bytes(), events)
                        for i in range(11):
                            c.commit_in_repo(f"hold-{i}.txt", "hold\n", f"Held correction {i}")
                        told = c.refused("release", "a", "prod")
                        c.assertIn("12 direct commit(s)", told)
                        outgoing, _ = release.outgoing(c.repo, initial, c.git_out("rev-parse", "HEAD"))
                        for x in outgoing[:10]:
                            c.assertIn(x["sha"][:10], told)
                            c.assertIn(x["subject"], told)
                        for x in outgoing[10:]:
                            c.assertNotIn(x["subject"], told)
                        c.assertIn('--direct "<why>"', told)
                        c.assertEqual(release.releases_file(c.desk).read_bytes(), before)
                        c.assertEqual(c.desk.events_path.read_bytes(), events)
                    elif row in (8, 9):
                        policy = "hold" if row == 8 else "record"
                        c.assertEqual(c.desk.settings()["release_direct"], "record")
                        c.assertTrue(c.page_save(lambda s: s.update(release_direct=policy,
                            alert={"command": "true"}, releases_without_asking=[{"lane": "a", "target": "prod"}]))["ok"])
                        c.hansa("release", "a", "prod", *(["--direct", "fix"] if row == 8 else []))
                        r = release.releases(c.desk)[-1]
                        c.assertEqual(r["direct"], [{"sha": direct, "subject": subject}])
                        c.assertEqual(r["direct_count"], 1)
                        if row == 8:
                            c.assertEqual((r["state"], r["direct_reason"], r["direct_hold"]), ("waiting", "fix", True))
                            c.assertFalse(r.get("without_asking"))
                            c.assertTrue(release.lane_listed(c.desk.settings(), "a", "prod"))
                            d = Dispatcher(c.desk)
                            d.tick()
                            c.assertEqual(release.get(c.desk, r["id"])["state"], "waiting")
                            for language, wait in (("en", "Direct commits require your yes even when the target is ticked"),
                                                   ("zh", "这些直接提交须等你点头，即使发布目标已勾选")):
                                text = page(c, language=language)
                                c.assertIn("fix", text)
                                c.assertIn(wait, text)
                            c.assertIn("reason for direct commits: fix", c.hansa("release"))
                            waiting = [x for x in alert.queued(c.desk) if x["kind"] == "release_waiting"]
                            c.assertTrue(waiting)
                            text = alert.text_of(c.desk, waiting)
                            c.assertIn("1 direct commit(s)", text)
                            c.assertNotIn(subject, text)
                            c.assertEqual(release.answer(c.desk, r["id"], True, commit=r["commit"]), {"ok": True})
                        else:
                            c.assertEqual((r["state"], r["without_asking"]), ("approved", True))
                            c.assertFalse(any(x["kind"] == "release_waiting" for x in alert.queued(c.desk)))
                            d = Dispatcher(c.desk)
                        c.assertEqual(c.settle_release(d, r["id"])["state"], "done")
                        for text in (c.hansa("release"), page(c)):
                            c.assertIn(subject, text)  # also shown after the release goes out
                    elif row == 10:
                        d, tid = task(c, "only-task.txt")
                        c.hansa("merge", tid)
                        before = release.releases_file(c.desk).read_bytes()
                        for policy in ("record", "hold"):
                            c.assertTrue(c.page_save(lambda s: s.update(release_direct=policy))["ok"])
                            told = c.refused("release", "a", "prod", "--direct", "fix")
                            c.assertIn("no direct commits", told)
                            c.assertEqual(release.releases_file(c.desk).read_bytes(), before)
                    elif row == 11:
                        before = c.desk.settings_path.read_bytes()
                        s = c.desk.settings()
                        s["release_direct"] = "hold"
                        with c.assertRaises(SystemExit) as refused:
                            cli._save(c.desk, s, "hansa lane set")
                        c.assertIn("release_direct is the principal's", str(refused.exception))
                        c.assertIn("release_direct is the principal's", " ".join(c.desk.save_settings(s)))
                        c.assertEqual(c.desk.settings_path.read_bytes(), before)
                        for language in ("en", "zh"):
                            shown = page(c, "direct-setting", language)
                            c.assertEqual(shown["before"], "record")
                            c.assertIn("record", shown["text"])
                            c.assertIn("hold", shown["text"])
                            c.assertEqual(shown["posted"]["settings"]["release_direct"], "hold")
                            c.assertEqual(save_from_page(c.desk, shown["posted"]), {"ok": True, "problems": []})
                            c.assertTrue(c.page_save(lambda s: s.update(release_direct="record"))["ok"])
                        bad = c.page_save(lambda s: s.update(release_direct="skip"))
                        c.assertFalse(bad["ok"])
                        c.assertIn("release_direct must be record or hold", bad["problems"])
                    elif row == 12:
                        r = release.ask(c.desk, "a", target="prod")
                        for key in ("direct", "direct_count", "direct_reason", "direct_hold"):
                            r.pop(key, None)
                        release._write(c.desk, [r])  # as the older version saved the request
                        before = release.releases_file(c.desk).read_bytes()
                        c.assertTrue(c.page_save(lambda s: s.update(release_direct="hold"))["ok"])
                        for state in ("waiting", "done"):
                            r["state"] = state
                            release._write(c.desk, [r])
                            shown = views.status(c.desk)["releases"][0]
                            c.assertNotIn("direct_count", shown)
                            c.assertNotIn("direct commit", c.hansa("release"))
                            c.assertNotIn("direct commit", page(c))
                            c.assertNotIn("直接提交", page(c, language="zh"))
                        r["state"] = "waiting"
                        release._write(c.desk, [r])
                        c.assertEqual(release.releases_file(c.desk).read_bytes(), before)
                        c.assertEqual(release.answer(c.desk, r["id"], True, commit=r["commit"]), {"ok": True})
                    elif row in (13, 14):
                        if row == 14:
                            gone = c.commit_in_repo("gone.txt", "gone\n", "Discarded last release")
                            release._write(c.desk, [{"id": 1, "lane": "a", "target": "prod", "state": "done",
                                                    "repo": str(c.repo.resolve()), "base": "main", "commit": gone,
                                                    "command": command, "count": 1, "commits": []}])
                            c.git_out("reset", "--hard", initial)
                            c.git_out("reflog", "expire", "--expire=now", "--all")
                            c.git_out("prune", "--expire", "now")
                            c.assertFalse(release._has_commit(c.repo, gone))
                            c.assertEqual(release.last_out(c.desk, "a", str(c.repo), "main", "prod")["commit"], gone)
                        remote = c.tmp / "remote.git"
                        c.git_out("init", "--bare", "-q", str(remote))
                        c.git_out("remote", "add", "origin", str(remote))
                        c.git_out("push", "-q", "origin", "main")
                        c.assertEqual(c.git_out("rev-parse", "refs/remotes/origin/main"), initial)
                        direct = c.commit_in_repo("direct.txt", "direct\n", "D0 before hansa merge")
                        d, tid = task(c, "task.txt")
                        c.hansa("merge", tid)
                        m = c.desk.meta(tid)
                        c.assertEqual(m["state"], "merged")
                        r = ask(c, [direct])
                        c.assertEqual(r["since"], "")
                        c.assertIsNone(r["since_release"])
                        c.assertEqual({x["sha"] for x in r["commits"]}, {direct, m["head"], m["merge_commit"]})
                    elif row == 15:
                        direct = c.commit_in_repo("direct.txt", "direct\n", "Direct under unknown policy")
                        s = c.desk.settings()
                        s["release_direct"] = "bogus"
                        write_json(c.desk.settings_path, s)  # hand edit bypasses save validation
                        c.assertEqual(c.desk.settings()["release_direct"], "bogus")
                        before = release.releases_file(c.desk).read_bytes()
                        events = c.desk.events_path.read_bytes()
                        told = c.refused("release", "a", "prod")
                        c.assertIn("1 direct commit(s)", told)
                        c.assertIn(direct[:10], told)
                        c.assertIn("Direct under unknown policy", told)
                        c.assertIn('--direct "<why>"', told)
                        c.assertEqual(release.releases_file(c.desk).read_bytes(), before)
                        c.assertEqual(c.desk.events_path.read_bytes(), events)
                finally:
                    c.doCleanups()

    def test_after_merge_waiting_status_tracks_merges_and_the_release_taking_over(self):
        from hansa import release
        at = time.time() - 300
        clock = [at + 300]
        with unittest.mock.patch.object(release, "now", side_effect=lambda: clock[0]):
            self.assertEqual(views.status(self.desk)["after_merge_waiting"], [])
            self.hansa("lane", "target", "a", "linux", "echo checked", "--after-merge", "20")
            self.tick_targets("linux")
            self.assertEqual(views.status(self.desk)["after_merge_waiting"], [])
            first = self.recorded_after_merge(at)
            st = views.status(self.desk)
            [row] = st["after_merge_waiting"]
            self.assertEqual((row["lane"], row["target"], row["commit"], row["starts_at"]),
                             ("a", "linux", first, at + 1200))
            for word in ("linux on lane a", first[:10], "starts at " + release.when(at + 1200),
                         "20 minutes after the last merge"):
                self.assertIn(word, self.hansa("status"))
            self.assertEqual(release.releases(self.desk), [])
            self.assertIsNone(release._after_merge_ready(self.desk.settings(), "a", "linux", self.desk.tasks(), []))

            second = self.recorded_after_merge(at + 300, "next.txt")
            [row] = views.status(self.desk)["after_merge_waiting"]
            self.assertEqual((row["commit"], row["starts_at"]), (second, at + 1500))
            # Even a direct commit on the base is what the ordinary ask will run.
            direct = self.commit_in_repo("direct.txt", "correction\n")
            self.assertEqual(views.status(self.desk)["after_merge_waiting"][0]["commit"], direct)
            self.hansa("pause", "reviewing")
            self.assertIn("waits until the desk is resumed", self.hansa("status"))
            self.assertIn("reviewing", views.status(self.desk)["after_merge_waiting"][0]["what_zh"])

            clock[0] = at + 1499
            d = Dispatcher(self.desk)
            d.tick()
            self.assertEqual(release.releases(self.desk), [])
            clock[0] += 1
            d.tick()
            self.assertEqual(views.status(self.desk)["after_merge_waiting"], [])
            [row] = views.status(self.desk)["releases"]
            self.assertEqual((row["state"], row["commit"]), ("approved", direct))
            self.assertIn("waits until the desk is resumed", row["what"])
            self.hansa("resume")
            self.assertEqual(self.settle_release(d, row["id"])["state"], "done")
            self.assertEqual(views.status(self.desk)["after_merge_waiting"], [])

    def test_after_merge_waiting_needs_the_principals_tick(self):
        from hansa import release
        self.hansa("lane", "target", "a", "linux", "true", "--after-merge", "1")
        commit = self.recorded_after_merge(time.time() - 120)
        self.assertIn("waits for the principal's tick", self.hansa("status"))
        self.assertNotIn("starts at", self.hansa("status"))
        Dispatcher(self.desk).tick()
        self.assertEqual(release.releases(self.desk), [])
        self.assertEqual(views.status(self.desk)["after_merge_waiting"][0]["commit"], commit)

    def test_after_merge_waiting_tick_no_longer_counts(self):
        from hansa import release
        self.hansa("lane", "target", "a", "linux", "true", "--after-merge", "1")
        self.tick_targets("linux")
        self.recorded_after_merge(time.time() - 120)
        self.hansa("lane", "target", "a", "linux", "echo changed")
        for word in ("waits for the principal's tick", "tick no longer counts"):
            self.assertIn(word, self.hansa("status"))
        self.assertNotIn("starts at", self.hansa("status"))
        Dispatcher(self.desk).tick()
        self.assertEqual(release.releases(self.desk), [])

    def test_after_merge_release_cases(self):
        from hansa import alert, release
        from hansa.desk import validate

        cases = [(1, "two merges settle into one run"), (2, "the principal's tick gates the setting"),
                 (3, "idle rounds consume no new work"), (4, "merges during a run make one more run"),
                 (5, "failure reaches the coordinator and principal"), (6, "success sends no principal alert"),
                 (7, "paused requests wait for resume"), (8, "a changed command invalidates the tick"),
                 (9, "all hansa landings from other lanes count"), (10, "ordered targets refuse the setting"),
                 (11, "none turns it off"), (12, "direct hold needs a human reason"),
                 (13, "completed manual runs cover earlier merges"), (14, "manual direct runs cover their batch"),
                 (15, "only ten newest merges are named with full counts"), (16, "held ticks wait for a change"),
                 (17, "invalid hand-edited delays are off"), (18, "invalid target limits use the lane's"),
                 (19, "paused automatic requests fingerprint once a round"),
                 (20, "a tick lost during the ask holds until a change"),
                 (21, "wait notices name ten merges and count the rest"),
                 (22, "none refuses an after-merge option")]
        for row, label in cases:
            with self.subTest(row=row, case=label):
                c = type(self)(self._testMethodName)
                c.setUp()
                clock = [time.time()]
                gate = c.repo / "proceed"
                d = None
                try:
                    with unittest.mock.patch.object(release, "now", side_effect=lambda: clock[0]):
                        command = ('while [ ! -f "$HANSA_RELEASE_REPO/proceed" ]; do sleep 0.02; done; echo checked'
                                   if row in (4, 18) else 'test -f fixed.txt || { echo broken; exit 7; }'
                                   if row == 5 else "echo broken; exit 7" if row == 15 else "echo checked")
                        if row in (16, 19, 20):
                            script = c.tmp / "check.sh"
                            script.write_text("echo checked\n")
                            command = "sh " + shlex.quote(str(script))
                        c.hansa("lane", "target", "a", "linux", command, *(["--fixed"] if row == 4 else []))
                        if row not in (2, 21):
                            c.tick_targets("linux")
                        def enable():
                            said = c.hansa("lane", "target", "a", "linux", "--after-merge", "1")
                            c.assertEqual(c.desk.settings()["lanes"]["a"]["targets"]["linux"]["after_merge_min"], 1)
                            c.assertIn("needs the principal's tick" if row in (2, 21) else "ticked by the principal", said)
                            for shown in (c.hansa("lane", "target", "a"), c.hansa("explain", "lane", "a")):
                                c.assertIn("after merges: 1 min", shown)

                        if row not in (13, 15):
                            enable()
                        d = Dispatcher(c.desk)

                        if row == 22:
                            before = c.desk.settings_path.read_bytes()
                            events = c.desk.events_path.read_bytes()
                            told = c.refused("lane", "target", "a", "linux", "none", "--after-merge", "5")
                            for word in ("none", "--after-merge", "Nothing was changed"):
                                c.assertIn(word, told)
                            c.assertEqual(c.desk.settings_path.read_bytes(), before)
                            c.assertEqual(c.desk.events_path.read_bytes(), events)
                            continue

                        def land(name="work.txt", lane="a"):
                            clock[0] += 3
                            s = c.desk.settings()
                            s["lanes"][lane]["env"] = {"FAKE_HELLO": name}
                            c.assertEqual(c.desk.save_settings(s), [])
                            tid = c.desk.new_task("Add " + name, lane=lane)
                            c.assertEqual(c.settle(d, tid)["state"], "done")
                            c.hansa("merge", tid)
                            c.assertEqual(c.desk.meta(tid)["state"], "merged")
                            c.desk.update(tid, merged=clock[0])
                            return tid

                        if row >= 13:
                            landing = release.git("rev-parse", "HEAD", cwd=c.repo)

                        def recorded_land():
                            clock[0] += 3
                            tid = c.desk.new_task("Recorded landing " + str(clock[0]), lane="a")
                            c.desk.update(tid, state="merged", merged=clock[0], merge_commit=landing,
                                          merge_repo=str(c.repo), merge_base="main")
                            return tid

                        def ready():
                            clock[0] += 60
                            d.tick()

                        def heard(kind):
                            return "\n".join(x["line"] for x in notify.items_for(
                                c.desk, c.events(kind), {"key": "k", "session": None}))

                        def ran(ids):
                            rs = release.releases(c.desk)
                            c.assertTrue(rs, "no automatic release was asked")
                            r = rs[-1]
                            c.assertEqual(r["by"], "hansa")
                            c.assertIn("Asked by hansa after merges", r["note"])
                            c.assertEqual([m["id"] for m in r["after_merge"]["merges"]], ids)
                            for tid in ids:
                                c.assertIn(tid, r["note"])
                                c.assertIn(c.desk.meta(tid)["title"], r["note"])
                            r = c.settle_release(d, r["id"], timeout=30)
                            c.assertEqual(r["state"], "done", r)
                            if row != 5:
                                c.assertIn("checked", " ".join(r["tail"]))
                            return r

                        if row == 10:
                            c.hansa("lane", "target", "a", "parent", "true")
                            c.hansa("lane", "target", "a", "ordered", "true", "--after", "parent")
                            before = c.desk.settings_path.read_bytes()
                            c.assertIn("--after", c.refused("lane", "target", "a", "ordered", "--after-merge", "1"))
                            c.assertIn("--after-merge", c.refused("lane", "target", "a", "linux", "--after", "parent"))
                            c.assertEqual(c.desk.settings_path.read_bytes(), before)
                            continue

                        if row in (12, 14):
                            c.assertTrue(c.page_save(lambda s: s.update(release_direct="hold"))["ok"])
                        if row in (5, 6, 8):
                            alerts = c.alert_fake()
                        first = recorded_land() if row >= 13 else land()
                        if row in (12, 14):
                            # A direct commit between hansa merges is in the outgoing range even on a first release.
                            c.commit_in_repo("direct.txt", "direct\n", "Direct base correction")
                            recorded_land() if row == 14 else land("second.txt")

                        if row in (1, 3):
                            first_time = clock[0]
                            second = land("second.txt")
                            clock[0] = first_time + 61  # a minute after the first, but not after the second
                            d.tick()
                            c.assertEqual(release.releases(c.desk), [])
                            clock[0] = first_time + 63
                            d.tick()
                            ran([first, second])
                            c.assertEqual(len(c.events("release_asked")), 1)
                            if row == 3:
                                # Include the scheduler in the existing idle-read contract, without altering its test.
                                clock[0] += 600
                                with unittest.mock.patch.object(c.desk, "tasks", wraps=c.desk.tasks) as tasks, \
                                        unittest.mock.patch.object(release, "releases", wraps=release.releases) as rs, \
                                        unittest.mock.patch.object(release, "git", side_effect=AssertionError("idle git")), \
                                        unittest.mock.patch.object(release, "_git_bytes", side_effect=AssertionError("idle scan")), \
                                        unittest.mock.patch.object(release.outside, "inspect", side_effect=AssertionError("idle files")):
                                    d.tick()
                                    c.assertEqual(tasks.call_count, 1)
                                    c.assertEqual(rs.call_count, 2)
                                # A restarted dispatcher must also remember which merges were consumed.
                                Dispatcher(c.desk).tick()
                                c.assertEqual(len(c.events("release_asked")), 1)
                        elif row == 2:
                            ready()
                            c.assertEqual(release.releases(c.desk), [])
                            c.assertIn("needs the principal's tick", heard("release_after_merge_waits"))
                            for value in ("0", "1441", "1.5", "bad"):
                                before = c.desk.settings_path.read_bytes()
                                c.assertIn("1 to 1440", c.refused("lane", "target", "a", "linux", "--after-merge", value))
                                c.assertEqual(c.desk.settings_path.read_bytes(), before)
                            c.tick_targets("linux")
                            d.tick()
                            ran([first])
                        elif row == 4:
                            ready()
                            c.assertEqual(release.releases(c.desk)[0]["state"], "running")
                            # The fixed checkout permits real hansa merges while the command waits for its gate.
                            second, third = land("second.txt"), land("third.txt")
                            ready()
                            c.assertEqual(len(release.releases(c.desk)), 1)
                            gate.touch()
                            c.assertEqual(c.settle_release(d, 1, timeout=30)["state"], "done")
                            ran([second, third])
                            c.assertEqual(len(c.events("release_asked")), 2)
                            c.assertFalse(d.release_procs)
                        elif row == 5:
                            ready()
                            c.assertEqual(c.settle_release(d, 1, timeout=30)["state"], "failed")
                            told = heard("release_ended")
                            for word in ("linux", "check FAILED", first, "broken", "task to fix", "after", "merge"):
                                c.assertIn(word, told)
                            c.assertTrue(alert.send_due(c.desk, gather=0)["ok"])
                            c.assertIn("failed", c.alerted(alerts)[-1]["text"].lower())
                            clock[0] += 600
                            d.tick()
                            c.assertEqual(len(release.releases(c.desk)), 1)  # failures do not loop without a new merge
                            second = land("second.txt")
                            ready()
                            c.assertEqual(c.settle_release(d, 2, timeout=30)["state"], "failed")
                            r = release.get(c.desk, 2)
                            c.assertEqual([m["id"] for m in r["after_merge"]["since_pass"]], [first, second])
                            latest = notify.items_for(c.desk, [c.events("release_ended")[-1]],
                                                      {"key": "k", "session": None})[0]["line"]
                            for tid in (first, second):
                                c.assertIn(tid, latest)
                                c.assertIn(c.desk.meta(tid)["title"], latest)
                            fixed = land("fixed.txt")
                            ready()
                            ran([fixed])
                            next_task = land("next.txt")
                            ready()
                            r = ran([next_task])
                            c.assertEqual([m["id"] for m in r["after_merge"]["since_pass"]], [next_task])
                        elif row == 6:
                            ready()
                            ran([first])
                            c.assertEqual(alert.queued(c.desk), [])
                            c.assertIsNone(alert.send_due(c.desk, gather=0))
                            c.assertEqual(c.alerted(alerts), [])
                            # The automatic ask uses the same word gate and must report its refusal without a CLI.
                            c.hansa("lane", "target", "a", "linux", "echo keptword")
                            c.assertTrue(c.page_save(lambda s: s.update(release_forbidden=["keptword"]))["ok"])
                            c.tick_targets("linux")
                            land("blocked.txt")
                            ready()
                            c.assertEqual(release.releases(c.desk)[-1]["state"], "forbidden")
                            c.assertEqual(len(c.events("release_started")), 1)
                            c.assertIn("linux", heard("release_forbidden"))
                            c.assertIn("refused", heard("release_forbidden"))
                        elif row == 7:
                            c.hansa("pause", "reviewing")
                            ready()
                            c.assertEqual(release.releases(c.desk)[0]["state"], "approved")
                            c.assertEqual(c.events("release_started"), [])
                            d.tick()
                            c.assertEqual(len(release.releases(c.desk)), 1)
                            c.hansa("resume")
                            c.free = 0
                            d.tick()
                            c.assertEqual(c.events("release_started"), [])
                            c.free = 500 * 10 ** 9
                            d.tick()
                            ran([first])
                        elif row == 8:
                            c.hansa("lane", "target", "a", "linux", "echo changed")
                            ready()
                            c.assertEqual(release.releases(c.desk), [])
                            c.assertIn("tick no longer counts", heard("release_after_merge_waits"))
                            c.tick_targets("linux")
                            c.hansa("pause", "reviewing")
                            d.tick()
                            c.assertEqual(release.releases(c.desk)[0]["state"], "approved")
                            c.hansa("lane", "target", "a", "linux", "echo changed again")
                            d.tick()
                            c.assertEqual(release.releases(c.desk)[0]["state"], "void")
                            c.assertIn("tick no longer counts", heard("release_void"))
                            c.assertEqual(c.events("release_started"), [])
                            c.assertEqual(alert.queued(c.desk), [])
                        elif row == 9:
                            d, checked, waited = c.two_lanes(check="true")
                            c.merge_lane_for_checks("true")
                            c.hansa("merge", checked, "--recheck")
                            c.hansa("merge", waited, "--despite-check")
                            c.assertTrue(c.desk.meta(waited)["merge_check"]["plain"])
                            for tid in (checked, waited):
                                c.assertEqual(c.settle_merge(d, tid, timeout=30)["state"], "merged")
                                clock[0] += 3
                                c.desk.update(tid, merged=clock[0])
                            c.assertEqual(c.desk.meta(checked)["merge_check_result"]["lane"], "m")
                            c.hansa("lane", "set", "b", "base", "other")  # recorded destination still counts
                            for repo, base in ((str(c.repo), "elsewhere"), (str(c.tmp / "other"), "main")):
                                ignored = c.desk.new_task("Unrelated landing", lane="a")
                                c.desk.update(ignored, state="merged", merged=clock[0], merge_commit="other",
                                              merge_repo=repo, merge_base=base)
                            # Even a queued merge of another base in this repository holds the ask back.
                            blocker = c.desk.new_task("Merge on another base", lane="b")
                            c.desk.update(blocker, state="merging", merge_check={"phase": "queued"})
                            ready()
                            c.assertEqual(release.releases(c.desk), [])
                            c.desk.update(blocker, state="cancelled", merge_check=None)
                            d.tick()
                            ran([first, checked, waited])
                        elif row == 11:
                            c.hansa("pause", "reviewing")
                            ready()
                            c.assertEqual(release.releases(c.desk)[0]["state"], "approved")
                            c.hansa("lane", "target", "a", "linux", "--after-merge", "none")
                            c.assertNotIn("after_merge_min", c.desk.settings()["lanes"]["a"]["targets"]["linux"])
                            c.assertNotIn("after merges", c.hansa("lane", "target", "a"))
                            d.tick()
                            c.assertEqual(release.releases(c.desk)[0]["state"], "void")
                            c.hansa("resume")
                            land("second.txt")
                            ready()
                            c.assertEqual(len(release.releases(c.desk)), 1)
                            c.assertEqual(c.events("release_started"), [])
                        elif row in (12, 14):
                            ready()
                            c.assertEqual(release.releases(c.desk), [])
                            told = heard("release_after_merge_waits")
                            for word in ("linux", first, "direct", '--direct "<why>"', "hansa release a linux"):
                                c.assertIn(word, told)
                            with unittest.mock.patch.object(release, "ask", wraps=release.ask) as asks:
                                d.tick()
                                c.assertEqual(asks.call_count, 0)  # the unchanged hold does not scan every round
                            c.hansa("release", "a", "linux", "--direct", "Reviewed the direct correction")
                            c.assertEqual(release.releases(c.desk)[0]["state"], "waiting")
                            if row == 14:
                                r = release.get(c.desk, 1)
                                c.assertTrue(release.answer(c.desk, 1, True, commit=r["commit"], command=r["command"])["ok"])
                                c.assertEqual(c.settle_release(d, 1, timeout=30)["state"], "done")
                                ready()
                                c.assertEqual(len(release.releases(c.desk)), 1)
                                c.assertEqual(len(c.events("release_asked")), 1)
                        elif row == 13:
                            recorded_land()
                            c.hansa("release", "a", "linux", "Check these merges by hand")
                            c.assertEqual(c.settle_release(d, 1, timeout=30)["state"], "done")
                            enable()
                            ready()
                            c.assertEqual(len(release.releases(c.desk)), 1)
                            next_task = recorded_land()
                            ready()
                            r = ran([next_task])
                            c.assertEqual([m["id"] for m in r["after_merge"]["since_pass"]], [next_task])
                            c.assertEqual(len(release.releases(c.desk)), 2)
                            # A completed failing manual run also covers its pre-ask merges.
                            c.hansa("lane", "target", "a", "linux", "echo broken; exit 7", "--after-merge", "none")
                            c.tick_targets("linux")
                            recorded_land()
                            c.hansa("release", "a", "linux", "Check by hand again")
                            c.assertEqual(c.settle_release(d, 3, timeout=30)["state"], "failed")
                            enable()
                            ready()
                            c.assertEqual(len(release.releases(c.desk)), 3)
                        elif row == 15:
                            ids = [first] + [recorded_land() for _ in range(24)]
                            enable()
                            ready()
                            r = c.settle_release(d, 1, timeout=30)
                            c.assertEqual(r["state"], "failed")
                            c.assertEqual(len(release.releases(c.desk)), 1)
                            for field in ("merges", "since_pass"):
                                c.assertEqual([m["id"] for m in r["after_merge"][field]], ids[-10:])
                                c.assertEqual(r["after_merge"][field + "_count"], 25)
                            c.assertEqual(r["after_merge"]["through"], c.desk.meta(ids[-1])["merged"])
                            told = heard("release_ended")
                            for text in (r["note"], told):
                                c.assertIn("and 15 more", text)
                                for tid in ids[-10:]:
                                    c.assertIn(tid, text)
                                    c.assertIn(c.desk.meta(tid)["title"], text)
                                for tid in ids[:-10]:
                                    c.assertNotIn(tid, text)
                            ready()
                            c.assertEqual(len(release.releases(c.desk)), 1)
                            next_task = recorded_land()
                            ready()
                            r = c.settle_release(d, 2, timeout=30)
                            c.assertEqual(r["state"], "failed")
                            c.assertEqual([m["id"] for m in r["after_merge"]["merges"]], [next_task])
                            c.assertEqual(r["after_merge"]["merges_count"], 1)
                            c.assertEqual([m["id"] for m in r["after_merge"]["since_pass"]], (ids + [next_task])[-10:])
                            c.assertEqual(r["after_merge"]["since_pass_count"], 26)
                            c.assertIn("and 16 more", heard("release_ended"))
                        elif row == 16:
                            script.write_text("echo checked # changed after the tick\n")
                            ready()
                            c.assertEqual(release.releases(c.desk), [])
                            c.assertEqual(len(c.events("release_after_merge_waits")), 1)
                            c.assertIn("tick no longer counts", heard("release_after_merge_waits"))
                            # Each round reads the tick again (its outside file: once), so that a file put back
                            # counts at once; it scans nothing and tells nothing more.
                            with unittest.mock.patch.object(release, "git", side_effect=AssertionError("held git")), \
                                    unittest.mock.patch.object(release, "_git_bytes", side_effect=AssertionError("held scan")), \
                                    unittest.mock.patch.object(release.outside, "inspect",
                                                              wraps=release.outside.inspect) as looked:
                                for _ in range(3):
                                    ready()
                                c.assertEqual(looked.call_count, 3)
                            c.assertEqual(len(c.events("release_after_merge_waits")), 1)
                            # A fresh merge rechecks the gate, even while settings stay the same.
                            second = recorded_land()
                            ready()
                            c.assertEqual(len(c.events("release_after_merge_waits")), 2)
                            c.assertEqual(release.releases(c.desk), [])
                            c.tick_targets("linux")
                            d.tick()
                            ran([first, second])
                            c.assertEqual(len(c.events("release_asked")), 1)
                        elif row == 17:
                            c.hansa("lane", "target", "a", "other", "echo checked")
                            c.tick_targets("linux", "other")
                            for value in ("5", [5], True, 0.5):
                                with self.subTest(after_merge_min=value):
                                    r = release.ask(c.desk, "a", target="other")
                                    c.assertEqual(r["state"], "approved")
                                    s = c.desk.settings()
                                    s["lanes"]["a"]["targets"]["linux"]["after_merge_min"] = value
                                    c.assertTrue(any("after_merge_min" in p for p in validate(s)))
                                    write_json(c.desk.settings_path, s)  # bypass save validation
                                    ready()
                                    c.assertEqual(release.get(c.desk, r["id"])["state"], "running")
                                    c.assertEqual(c.settle_release(d, r["id"], timeout=30)["state"], "done")
                                    c.assertTrue(all(x["target"] == "other" for x in release.releases(c.desk)))
                                    c.assertEqual(c.events("release_after_merge_waits"), [])
                        elif row == 18:
                            c.hansa("lane", "set", "a", "timeout_min", "1")
                            c.hansa("lane", "target", "a", "linux", "--minutes", "2")
                            ready()
                            c.assertEqual(release.get(c.desk, 1)["state"], "running")
                            s = c.desk.settings()
                            s["lanes"]["a"]["targets"]["linux"]["timeout_min"] = "5"
                            c.assertTrue(any("timeout_min" in p for p in validate(s)))
                            write_json(c.desk.settings_path, s)
                            # Between the lane's limit and the valid target limit: only the lane's stops it.
                            release.change(c.desk, 1, lambda r: {"started": time.time() - 90})
                            d.tick()
                            r = release.get(c.desk, 1)
                            c.assertTrue(r["timed_out"])
                            c.assertEqual((r["limit_min"], r["limit_of"]), (1, "the lane's"))
                            c.assertEqual(c.settle_release(d, 1, timeout=30)["state"], "failed")
                        elif row == 19:
                            c.hansa("pause", "reviewing")
                            ready()
                            r = release.get(c.desk, 1)
                            c.assertEqual(r["state"], "approved")
                            c.assertTrue(r["after_merge"])
                            c.assertTrue(r["without_asking"])
                            c.assertEqual(r["outside"][0]["path"], str(script.resolve()))
                            for _ in range(3):
                                with unittest.mock.patch.object(release.outside, "inspect",
                                                                wraps=release.outside.inspect) as inspected:
                                    d.tick()
                                c.assertEqual(sum(call.kwargs.get("fingerprint", True)
                                                  for call in inspected.call_args_list), 1)
                                c.assertEqual(release.get(c.desk, 1)["state"], "approved")
                            c.assertEqual(c.events("release_started"), [])
                        elif row == 20:
                            ask = release.ask

                            def lose_tick(*args, **kwargs):
                                script.write_text("echo checked # changed between check and ask\n")
                                return ask(*args, **kwargs)

                            with unittest.mock.patch.object(release, "ask", side_effect=lose_tick) as asks:
                                ready()
                                c.assertEqual(asks.call_count, 1)
                            c.assertEqual(release.releases(c.desk), [])
                            c.assertEqual(c.events("release_asked"), [])
                            c.assertEqual(len(c.events("release_after_merge_waits")), 1)
                            for word in ("tick no longer counts", first):
                                c.assertIn(word, heard("release_after_merge_waits"))
                            with unittest.mock.patch.object(release, "ask", wraps=ask) as asks, \
                                    unittest.mock.patch.object(release.outside, "inspect",
                                                              wraps=release.outside.inspect) as looked:
                                for _ in range(3):
                                    ready()
                                c.assertEqual(asks.call_count, 0)
                                c.assertEqual(looked.call_count, 3)  # the tick read again each round, not ask
                            c.assertEqual(len(c.events("release_after_merge_waits")), 1)
                            second = recorded_land()
                            ready()
                            c.assertEqual(len(c.events("release_after_merge_waits")), 2)
                            c.hansa("lane", "set", "a", "max_turns", "50")
                            d.tick()
                            c.assertEqual(len(c.events("release_after_merge_waits")), 3)
                            c.assertEqual(release.releases(c.desk), [])
                            c.tick_targets("linux")
                            d.tick()
                            ran([first, second])
                        elif row == 21:
                            ids = [first] + [recorded_land() for _ in range(11)]
                            ready()
                            c.assertEqual(release.releases(c.desk), [])
                            c.assertEqual(len(c.events("release_after_merge_waits")), 1)
                            told = heard("release_after_merge_waits")
                            for word in ("linux", "needs the principal's tick", "and 2 more"):
                                c.assertIn(word, told)
                            for tid in ids[-10:]:
                                c.assertIn(tid, told)
                                c.assertIn(c.desk.meta(tid)["title"], told)
                            for tid in ids[:-10]:
                                c.assertNotIn(tid, told)
                                c.assertNotIn(c.desk.meta(tid)["title"], told)
                finally:
                    gate.touch()  # release a gated command even if an assertion failed; cleanups wait for it
                    c.doCleanups()
                    if d:
                        for proc in d.release_procs.values():
                            proc.wait(timeout=30)

    def test_release_files_globs_match_nested_poms_and_are_kept_relative(self):
        from hansa.desk import release_files_in, validate
        files = ["pom.xml", "core/pom.xml", "a/b/c/pom.xml", "pom.xml.bak", "core/src/Main.java", "build.sh",
                 "x/build.sh", "tools/release.sh"]
        self.assertEqual(release_files_in(files, ["pom.xml", "**/pom.xml", "build.sh", "tools/release.sh"]),
                         ["pom.xml", "core/pom.xml", "a/b/c/pom.xml", "build.sh", "tools/release.sh"])
        self.assertEqual(release_files_in(files, ["**/pom.xml"]), ["pom.xml", "core/pom.xml", "a/b/c/pom.xml"])
        self.assertEqual(release_files_in(files, ["core/**"]), ["core/pom.xml", "core/src/Main.java"])
        self.assertEqual(release_files_in(files, ["*.sh"]), ["build.sh"])
        s = self.desk.settings()
        for bad in (["/etc/pom.xml"], ["../pom.xml"], ["a b"], [""], "pom.xml"):
            s["lanes"]["a"]["release_files"] = bad
            self.assertTrue(any("release_files" in x for x in validate(s)), bad)
        s["lanes"]["a"]["release_files"] = ["pom.xml", "**/pom.xml"]
        self.assertEqual(validate(s), [])

    def test_a_merge_touching_a_release_file_waits_for_a_verification_that_holds(self):
        d = Dispatcher(self.desk)
        out = self.hansa("lane", "set", "a", "release_files", "pom.xml **/pom.xml build.sh tools/release.sh")
        self.assertIn('["pom.xml", "**/pom.xml", "build.sh", "tools/release.sh"]', out)

        def done(name, verdict):
            s = self.desk.settings()
            s["lanes"]["a"]["env"] = {"FAKE_HELLO": name, "FAKE_VERDICT": verdict}
            self.assertEqual(self.desk.save_settings(s), [])
            return self.settle(d, self.desk.new_task("Change a file"))["id"]

        plain = done("src/App.java", "holds")  # touches none of them: merged as before
        self.assertIn(f"{plain} merged into main", self.hansa("merge", plain))
        tid = done("core/sub/pom.xml", "does not hold")
        self.hansa("ask", "Review the release change", "--holds", "--task", tid)
        self.assertIn('#1 "Review the release change"', self.refused("merge", tid, "--despite-check"))
        self.hansa("ask", "--close", "1", "Reviewed the release change")
        for extra in ([], ["--despite-check"]):
            said = self.refused("merge", tid, *extra)
            self.assertIn("core/sub/pom.xml", said)
            self.assertIn("release_files", said)
            self.assertIn("Nothing has verified it", said)
            self.assertIn(f"hansa verify {tid}", said)
            self.assertIn("no flag overrides this", said)
        self.hansa("verify", tid)
        self.assertEqual(self.settle(d, self.desk.meta(tid)["verify"])["verdict"], "does not hold")
        for extra in ([], ["--despite-check"]):
            said = self.refused("merge", tid, *extra)
            self.assertIn("core/sub/pom.xml", said)
            self.assertIn("found that it does not hold", said)
        self.assertEqual(self.desk.meta(tid)["state"], "done")
        s = self.desk.settings()
        s["lanes"]["a"]["env"]["FAKE_VERDICT"] = "holds"
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("verify", tid)
        self.assertEqual(self.settle(d, self.desk.meta(tid)["verify"])["verdict"], "holds")
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
        self.assertEqual(self.desk.meta(tid)["state"], "merged")

    def test_show_and_posts_require_verification_for_a_sibling_lanes_release_text(self):
        tid = self.sibling_lane_task("README.md")
        self.hansa("lane", "set", "a", "release_files", "README.md")
        m = self.desk.meta(tid)
        self.desk.update(tid, files=[])  # git still finds the release file if the recorded list is incomplete
        said = self.refused("merge", tid)
        self.assertIn("lane a's", said)
        self.assertIn("README.md", said)
        self.assertIn(f"hansa verify {tid}", said)

        event = {"event": "task_finished", "task": tid, "state": "done"}
        old_merge = {"event": "merge_check_ended", "task": tid, "note": "an earlier merge stopped", "ok": False}
        post, merge_post = notify.items_for(self.desk, [event, old_merge], {})
        for source, step in (("show", self.hansa("show", tid).splitlines()[-1]),
                             ("task page", views.task_page(self.desk, tid)["text_parts"][-1]),
                             ("post", post["line"].partition(" · next: ")[2]),
                             ("merge post", merge_post["line"].partition(" · next: ")[2])):
            with self.subTest(source=source):
                self.assertIn(f"then hansa verify {tid}", step)
                self.assertNotIn(f"hansa merge {tid}", step)

        self.desk.update(tid, files=m["files"])
        self.repo.rename(self.tmp / "repo-moved")
        step = self.hansa("show", tid).splitlines()[-1]
        self.assertIn(f"then hansa verify {tid}", step)
        self.assertNotIn(f"hansa merge {tid}", step)

    def test_show_and_posts_do_not_offer_refused_merges_for_release_files(self):
        self.hansa("lane", "add", "b", "--like", "a")
        release_file = "build.sh"
        self.hansa("lane", "set", "a", "release_files", release_file)

        def done(name=release_file, **fields):
            tid = self.desk.new_task("Change a file", lane="b")
            base = self.git_out("rev-parse", "main")
            branch = f"task/{tid}"
            self.git_out("checkout", "-qb", branch, base)
            head = self.commit_in_repo(name, f"change by {tid}\n")
            self.git_out("checkout", "-q", "main")
            # The advice and the guard both need to find the release file even when it wasn't recorded.
            self.desk.update(tid, state="done", base=base, head=head, branch=branch, commits=1, files=[], markers={},
                             **fields)
            return tid

        def steps_for(tid, event="task_finished"):
            [post] = notify.items_for(self.desk, [{"event": event, "task": tid, "state": "done"}], {})
            return {"show": self.hansa("show", tid).splitlines()[-1],
                    "task page": views.task_page(self.desk, tid)["text_parts"][-1],
                    "post": post["line"].partition(" · next: ")[2]}

        failed = {"ok": False, "exit": 1, "seconds": 1, "command": "false", "tail": ["assertion failed"]}
        machine = {"ok": None, "could_not_run": True, "note": "missing runner", "command": "true"}
        despite, recheck, plain = ("--despite-check",), ("--recheck",), ()
        cases = (
            ("failed check", {"check": failed}, "", False, (despite,)),
            ("machine check failure", {"check": machine}, "", False, (recheck, despite)),
            ("failed merge check", {"merge_check_result": failed}, "", False, (plain, despite)),
            ("machine merge check failure", {"merge_check_result": machine}, "", False, (recheck, despite)),
            ("earlier round did not hold", {}, "", False, (despite,)),
            ("does not hold", {}, "does not hold", False, (despite,)),
            ("unsure", {}, "unsure", False, (plain,)),
            ("verification of a change that does not hold", {}, "does not hold", True, (despite,)),
            ("verification of a change that may hold", {}, "unsure", True, (plain,)),
        )
        for case, fields, verdict, show_verification, old_flags in cases:
            with self.subTest(case=case):
                if case == "earlier round did not hold":
                    earlier = self.desk.new_task("Earlier change", lane="b")
                    earlier_verify = self.ended(earlier, "done", "Earlier report", "does not hold")
                    fields = {"parent": earlier}
                tid = done(**fields)
                vid = self.ended(tid, "done", "Changed the release script", verdict) if verdict else None
                event = ("merge_check_ended" if "merge_check_result" in fields else
                         "task_checked" if "check" in fields else "task_finished")
                steps = steps_for(vid if show_verification else tid, event)
                for flags in old_flags:
                    refused = self.refused("merge", tid, *flags)
                    for part in (release_file, "release_files", "no flag overrides this", f"hansa verify {tid}"):
                        self.assertIn(part, refused)
                self.assertFalse({source: step for source, step in steps.items() if f"hansa merge {tid}" in step})
                for step in steps.values():
                    if verdict:
                        self.assertIn(f"hansa show {vid} --report", step)
                        self.assertIn(f'hansa retry {tid} "fix what {vid} found: ..." --verify', step)
                    elif "check" in fields:
                        self.assertIn(f'hansa retry {tid} "make the check pass: ..."', step)
                        if fields["check"] is failed:
                            self.assertIn(f"hansa diff {tid}", step)
                    elif "merge_check_result" in fields:
                        retry = '"..."' if fields["merge_check_result"] is machine else '--update "make it work'
                        self.assertIn(f"hansa retry {tid} {retry}", step)
                    else:
                        self.assertIn(f"{earlier_verify} found that {earlier}", step)
                        self.assertIn(f'hansa retry {tid} "what to change"', step)
                    self.assertEqual(step.count(f"hansa verify {tid}"), int(verdict != "does not hold"), step)
                    if verdict != "does not hold":
                        self.assertIn("verification that holds", step)
                        if not fields.get("parent"):
                            self.assertIn("release files", step)

        with self.subTest(case="no release file"):
            tid = done("notes.txt", check=failed)
            for step in steps_for(tid, "task_checked").values():
                for part in (f'hansa retry {tid} "make the check pass: ..."', f"hansa diff {tid}",
                             f"hansa merge {tid} --despite-check"):
                    self.assertIn(part, step)
            self.assertIn(f"{tid} merged into main", self.hansa("merge", tid, *despite))

        with self.subTest(case="release file with a standing verification that holds"):
            tid = done(merge_check_result=machine)
            self.ended(tid, "done", "Changed the release script", "holds, with notes")
            vid = self.ended(tid, "done", "Changed the release script", "unsure")
            for step in steps_for(tid, "merge_check_ended").values():
                for part in (f"hansa merge {tid} --recheck", f'hansa retry {tid} "..."',
                             f"hansa merge {tid} --despite-check"):
                    self.assertIn(part, step)
            for step in steps_for(vid).values():
                self.assertIn(f'hansa retry {tid} "fix what {vid} found: ..." --verify --verify-lane a', step)
                self.assertTrue(step.endswith(f" · hansa merge {tid}"), step)
            self.assertIn(f"{tid} merged into main", self.hansa("merge", tid, *despite))

    def test_another_lanes_release_files_on_another_base_do_not_hold_a_merge(self):
        from hansa.cli import _release_files_touched
        self.hansa("lane", "set", "a", "release_files", "tools/release.sh")
        self.git_out("branch", "other")
        self.git_out("checkout", "-q", "other")
        tid = self.sibling_lane_task("tools/release.sh", base="other")
        self.assertEqual(_release_files_touched(self.repo, self.desk.meta(tid), self.desk.settings()), ([], []))
        said = self.hansa("merge", tid)
        self.assertIn(f"{tid} merged into other", said)
        self.assertEqual(self.desk.meta(tid)["state"], "merged")

    def test_a_change_of_release_files_is_recorded_and_shown_on_the_page(self):
        from hansa.web import _events
        out = self.hansa("lane", "set", "a", "release_files", "build.sh tools/release.sh")
        self.assertIn("release_files", out)
        self.assertIn("Tell the principal, in the conversation", out)
        out = self.hansa("lane", "set", "a", "release_files", "tools/release.sh build.sh")  # another order
        self.assertNotIn("Tell the principal", out)
        self.assertEqual([e["new"] for e in self.events("lane_command_changed")], [["build.sh", "tools/release.sh"]])
        out = self.hansa("lane", "set", "a", "release_files", "none")
        self.assertIn("Tell the principal, in the conversation", out)
        self.assertNotIn("stops the principal's ticks", out)  # nothing was ticked
        # as the page asks for its recent lane changes, newest first
        shown = _events(self.desk, 20, "lane_command_changed,lane_network_changed,lane_write_changed,lane_allow_changed")
        self.assertEqual([(e["lane"], e["field"], e["old"], e["new"]) for e in shown],
                         [("a", "release_files", ["tools/release.sh", "build.sh"], []),
                          ("a", "release_files", [], ["build.sh", "tools/release.sh"])])
        self.assertIn("release_files:T.f_release_files",
                      (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text())
        # a new lane with a list is recorded as well
        self.hansa("lane", "add", "b", "--like", "a", "--release-files", "deploy.sh")
        self.assertEqual([(e["lane"], e["field"], e["old"], e["new"]) for e in self.events("lane_command_changed")][-1],
                         ("b", "release_files", [], ["deploy.sh"]))

    def test_a_tick_lapses_when_an_entry_leaves_the_release_files_of_its_repository_and_base(self):
        from hansa import release
        self.with_targets(ship="true")
        self.hansa("lane", "add", "b", "--like", "a")
        self.hansa("lane", "set", "b", "release_files", "build.sh tools/release.sh")
        self.tick_targets("ship")
        [entry] = self.desk.settings()["releases_without_asking"]
        self.assertEqual(entry["release_files"], "build.sh tools/release.sh")  # lane b's list, on lane a's base
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))
        self.hansa("lane", "set", "b", "release_files", "tools/release.sh build.sh")  # another order
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))
        self.hansa("lane", "set", "a", "release_files", "deploy.sh tools/release.sh")  # added, on the other lane
        self.hansa("lane", "set", "b", "release_files", "tools/release.sh build.sh pom.xml")  # one added
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))
        out = self.hansa("lane", "set", "b", "release_files", "build.sh pom.xml")  # lane a still lists it
        self.assertNotIn("stops the principal's ticks", out)
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))
        out = self.hansa("lane", "set", "b", "release_files", "none")
        self.assertIn("stops the principal's ticks of a/ship counting", out)
        s = self.desk.settings()
        self.assertFalse(release.lane_listed(s, "a", "ship"))
        self.assertEqual(release.tick_lapsed(s, "a", "ship"),
                         "the principal's tick lapsed: its release files changed since the list was saved")
        self.tick_targets("ship")  # ticked again, it counts
        self.assertEqual(self.desk.settings()["releases_without_asking"][0]["release_files"],
                         "deploy.sh tools/release.sh")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))
        # a tick saved before ticks recorded release files stops counting once, while the base has some
        s = self.desk.settings()
        s["releases_without_asking"][0].pop("release_files")
        self.desk.settings_path.write_text(json.dumps(s))
        self.assertEqual(release.tick_lapsed(self.desk.settings(), "a", "ship"),
                         "the principal's tick lapsed: the list did not record the release files of its repository "
                         "and base branch; tick the target again")

    def test_a_release_files_change_names_only_the_ticks_it_stops(self):
        from hansa import release
        self.ticked_with_lane_b_release_files()
        self.hansa("lane", "target", "a", "ship", "false")  # the tick lapses for its command first
        self.assertIn("release command", release.tick_lapsed(self.desk.settings(), "a", "ship"))
        out = self.hansa("lane", "set", "b", "release_files", "none")
        self.assertIn("Tell the principal, in the conversation", out)
        self.assertNotIn("stops the principal's ticks", out)  # it had stopped counting already

    def test_a_base_move_that_takes_release_files_off_a_base_is_recorded_and_names_the_ticks_it_stops(self):
        from hansa import release
        self.ticked_with_lane_b_release_files()
        self.git_out("branch", "public")
        out = self.hansa("lane", "set", "b", "base", "public")
        self.assertFalse(release.lane_listed(self.desk.settings(), "a", "ship"))
        self.assertIn("so this change is recorded. Tell the principal, in the conversation", out)
        self.assertIn("build.sh", out)
        self.assertIn("stops the principal's ticks of a/ship counting", out)
        [e] = self.events("lane_command_changed")[-1:]
        self.assertEqual((e["lane"], e["field"], e["old"], e["new"], e["repo"], e["base"]),
                         ("b", "release_files", ["build.sh"], [], str(self.repo.resolve()), "main"))
        out = self.hansa("lane", "set", "b", "base", "main")  # back: taken off public, where nothing is ticked
        self.assertIn(f"release files on {self.repo.resolve()} public", out)
        self.assertNotIn("stops the principal's ticks", out)
        self.assertEqual(self.events("lane_command_changed")[-1]["base"], "public")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))  # main lists build.sh again
        out = self.hansa("lane", "set", "a", "base", "public")  # a lane without release files: nothing to say
        self.assertNotIn("Tell the principal", out)

    def test_a_lane_removed_with_release_files_on_a_base_is_recorded_and_names_the_ticks_it_stops(self):
        from hansa import release
        self.ticked_with_lane_b_release_files()
        out = self.hansa("lane", "remove", "b")
        self.assertFalse(release.lane_listed(self.desk.settings(), "a", "ship"))
        self.assertIn("so this change is recorded. Tell the principal, in the conversation", out)
        self.assertIn("stops the principal's ticks of a/ship counting", out)
        e = self.events("lane_command_changed")[-1]
        self.assertEqual((e["lane"], e["field"], e["old"], e["new"]), ("b", "release_files", ["build.sh"], []))

    def test_release_files_are_copied_by_like_and_shown_by_explain_with_advice_when_missing(self):
        out = self.hansa("lane", "add", "b", "--like", "a", "--release-files", "pom.xml **/pom.xml")
        self.assertEqual(self.desk.settings()["lanes"]["b"]["release_files"], ["pom.xml", "**/pom.xml"])
        self.assertIn("release_files", out)
        self.hansa("lane", "add", "c", "--like", "b")
        self.assertEqual(self.desk.settings()["lanes"]["c"]["release_files"], ["pom.xml", "**/pom.xml"])
        shown = views.explain_text(self.desk, "lane", "c")
        self.assertIn("release files (built and run by its releases outside the sandbox", shown)
        self.assertIn("pom.xml **/pom.xml", shown)
        self.assertNotIn("advised", views.explain_text(self.desk, "lane", "a"))  # no release targets: no advice
        self.with_release("./deploy.sh")
        shown = views.explain_text(self.desk, "lane", "a")
        self.assertIn("release files: none; advised", shown)
        self.assertIn('hansa lane set a release_files "pom.xml **/pom.xml build.sh tools/release.sh"', shown)
        self.hansa("lane", "set", "a", "release_files", "none")
        self.assertNotIn("release_files", self.desk.settings()["lanes"]["a"].get("release_files", []))

    def test_repeat_release_counts_and_scans_commits_sent_to_the_mirror_only(self):
        from hansa import release
        self.add_release_remote("mirror")
        self.add_release_remote("public")
        self.with_targets(mirror="git push mirror main", public=("git push public main", {"after": "mirror"}))
        self.tick_targets("mirror", "public")
        d = Dispatcher(self.desk)
        for rid, target in enumerate(("mirror", "public"), 1):
            self.hansa("release", "a", target)
            self.assertEqual(self.settle_release(d, rid)["state"], "done")
        initial = self.git_out("rev-parse", "HEAD")
        landing = self.commit_in_repo("screen.txt", "page update\n")
        task = self.desk.new_task("Show the updated page", lane="a")
        self.desk.update(task, state="merged", merged=now(), merge_commit=landing,
                         pictures=[{"name": "screen.png", "kind": "png", "bytes": 10, "run": 1}])
        head = self.commit_in_repo("notice.txt", "private falcon\n")
        self.hansa("release", "a", "mirror")
        self.assertEqual(self.settle_release(d, 3)["state"], "done")
        self.assertEqual(self.git_out("rev-parse", "mirror/main", "public/main").splitlines(), [head, initial])

        asked = self.hansa("release", "a", "public")
        self.assertIn("2 commit(s) since release #2", asked)
        self.assertIn("2 file(s) changed", asked)
        self.assertIn("2 outgoing commit(s) checked", asked)
        row = next(row for row in views.status(self.desk)["releases"] if row["id"] == 4)
        self.assertEqual((row["id"], row["count"], row["checked"], row["files_count"]), (4, 2, 2, 2))
        self.assertEqual([c["sha"] for c in row["commits"]], [head, landing])
        self.assertEqual(row["files"], ["notice.txt", "screen.txt"])
        self.assertEqual([c["sha"] for c in row["direct"]], [head])
        self.assertEqual(row["picture_tasks_count"], 1)
        self.assertEqual([t["id"] for t in row["picture_tasks"]], [task])
        self.hansa("release", "--stop", "4")

        self.assertTrue(self.page_save(lambda s: s.update(release_direct="hold"))["ok"])
        self.assertIn(head[:10], self.refused("release", "a", "public"))
        asked = self.hansa("release", "a", "public", "--direct", "Explain the correction")
        self.assertIn("direct commits require the principal's yes", asked)
        self.assertEqual(release.get(self.desk, 5)["state"], "waiting")
        self.forbid("falcon")
        refused = self.refused("release", "a", "public", "--direct", "Explain the correction")
        self.assertIn(f"{head[:10]} notice.txt: private falcon", refused)
        r = release.get(self.desk, 6)
        self.assertEqual((r["state"], r["checked"], r["since"]), ("forbidden", 2, initial))
        self.assertEqual([(h["commit"], h["where"]) for h in r["hits"]], [(head, "notice.txt")])

        # A scan when starting an approved request uses the same target range.
        self.assertTrue(release.answer(self.desk, 5, True, commit=head, command=r["command"])["ok"])
        self.assertIsNone(release.start(self.desk, 5))
        self.assertEqual(release.get(self.desk, 5)["hits"], r["hits"])
        self.assertEqual(self.git_out("rev-parse", "public/main"), initial)

    def test_changed_release_command_counts_for_its_new_remote_or_branch(self):
        from hansa import release
        for remote, branch in (("mirror", "main"), ("public", "preview")):
            with self.subTest(remote=remote, branch=branch):
                c = type(self)(self._testMethodName)
                c.setUp()
                try:
                    c.add_release_remote("mirror")
                    c.add_release_remote("public")
                    c.git_out("push", "-q", remote, f"main:refs/heads/{branch}")
                    head = c.commit_in_repo("change.txt", "new destination\n")
                    c.with_targets(ship="git push public main")
                    c.tick_targets("ship")
                    c.hansa("release", "a", "ship")
                    c.assertEqual(c.settle_release(Dispatcher(c.desk), 1)["state"], "done")
                    c.hansa("lane", "target", "a", "ship", f"git push --repo={remote} main:refs/heads/{branch}")
                    asked = c.hansa("release", "a", "ship")
                    c.assertNotIn("Nothing new", asked)
                    c.assertIn(f"1 commit(s) going to {remote}:{branch}", asked)
                    c.assertIn("1 outgoing commit(s) checked", asked)
                    r = release.get(c.desk, 2)
                    c.assertEqual((r["since_release"], r["since"], r["count"], r["checked"]), (None, "", 1, 1))
                    c.assertEqual([commit["sha"] for commit in r["commits"]], [head])
                    c.assertEqual([commit["sha"] for commit in r["direct"]], [head])
                    c.assertEqual(r["files"], ["change.txt"])
                finally:
                    c.doCleanups()

    def test_script_release_asked_again_at_the_same_commit_has_nothing_new(self):
        from hansa import release
        head = self.commit_in_repo("publish.sh", "echo released\n")
        self.with_targets(ship="sh ./publish.sh")
        self.tick_targets("ship")
        self.hansa("release", "a", "ship")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")

        asked = self.hansa("release", "a", "ship")
        self.assertIn("Nothing new", asked.splitlines()[0])
        self.assertIn("same commit as release #1", asked)
        r = release.get(self.desk, 2)
        self.assertEqual((r["since"], r["since_release"]), (head, 1))
        self.assertEqual((r["count"], r["files_count"], r["direct_count"], r["checked"]), (0, 0, 0, 0))
        self.assertEqual(r["commits"], [])

    def test_repeat_script_release_counts_and_scans_a_mirror_only_commit(self):
        from hansa import release
        self.add_release_remote("mirror")
        self.add_release_remote("public")
        first = self.commit_in_repo("publish.sh", "git push public main\n")
        self.with_targets(ship="sh ./publish.sh")
        self.tick_targets("ship")
        self.hansa("release", "a", "ship")
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.tick_targets()

        head = self.commit_in_repo("note.txt", "private falcon\n")
        self.git_out("push", "-q", "mirror", "main")
        self.assertEqual(self.git_out("rev-parse", "mirror/main"), head)
        self.assertIn("1 commit(s) since release #1", self.hansa("release", "a", "ship"))
        requested = release.get(self.desk, 2)
        self.assertEqual((requested["since"], requested["since_release"]), (first, 1))
        self.assertEqual((requested["count"], requested["checked"], requested["files_count"]), (1, 1, 1))
        self.assertEqual([c["sha"] for c in requested["commits"]], [head])
        self.assertEqual([c["sha"] for c in requested["direct"]], [head])
        self.assertEqual(requested["files"], ["note.txt"])
        self.assertNotIn("remote_counts", requested)

        self.forbid("falcon")
        self.assertIn(f"{head[:10]} note.txt: private falcon", self.refused("release", "a", "ship"))
        r = release.get(self.desk, 3)
        self.assertEqual((r["state"], r["count"], r["checked"]), ("forbidden", 1, 1))
        self.assertEqual([(h["commit"], h["where"]) for h in r["hits"]], [(head, "note.txt")])

        # Approval-time scanning uses the same range after the forbidden list changes.
        self.assertTrue(release.answer(self.desk, 2, True, commit=head, command=requested["command"])["ok"])
        self.assertEqual(self.settle_release(d, 2)["state"], "forbidden")
        self.assertEqual(release.get(self.desk, 2)["hits"], r["hits"])
        self.assertEqual(self.git_out("rev-parse", "public/main"), first)

    def test_changed_script_release_uses_the_same_range_as_a_first_release(self):
        from hansa import release
        self.add_release_remote("mirror")
        self.add_release_remote("public")
        self.git_out("push", "-q", "public", "main")
        script = self.commit_in_repo("publish.sh", 'git push "$1" main\n')
        head = self.commit_in_repo("note.txt", "private falcon\n")
        self.with_targets(ship="sh ./publish.sh mirror")
        self.tick_targets("ship")
        self.hansa("release", "a", "ship")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        self.assertEqual(self.git_out("rev-parse", "mirror/main"), head)

        command = "sh ./publish.sh public"
        self.with_targets(ship=command, new=command)
        self.forbid("falcon")
        for rid, target, previous in ((2, "ship", 1), (3, "new", None)):
            with self.subTest(target=target):
                said = self.refused("release", "a", target)
                self.assertIn(f"{head[:10]} note.txt: private falcon", said)
                self.assertNotIn("Nothing new", said)
                r = release.get(self.desk, rid)
                self.assertEqual(r.get("previous_release"), previous)
                self.assertEqual((r["since"], r["since_release"]), ("", None))
                self.assertEqual((r["state"], r["count"], r["checked"], r["remote_counts"]),
                                 ("forbidden", 2, 2, {"mirror": 0, "public": 2}))
                self.assertEqual([c["sha"] for c in r["commits"]], [head, script])

    def test_repeat_release_excludes_commits_fetched_from_its_destination_branch(self):
        from hansa import release
        public = self.add_release_remote("public")
        self.add_release_remote("mirror")
        self.hansa("lane", "target", "a", "ship", 'git push public "$HANSA_RELEASE_COMMIT:refs/heads/main"', "--fixed")
        self.tick_targets("ship")
        self.hansa("release", "a", "ship")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        head = self.commit_in_repo("note.txt", "already public falcon\n")
        other = self.tmp / "other-checkout"
        self.git_out("clone", "-q", str(self.repo), str(other))
        self.git_out("push", "-q", str(public), "main", cwd=other)
        self.forbid("falcon")
        self.assertIn(f"{head[:10]} note.txt: already public falcon", self.refused("release", "a", "ship"))
        self.git_out("fetch", "-q", "public")
        self.assertEqual(self.git_out("rev-parse", "public/main"), head)
        self.assertIn("0 outgoing commit(s) checked", self.hansa("release", "a", "ship"))
        r = release.get(self.desk, 3)
        self.assertEqual((r["count"], r["checked"], r["files_count"], r["direct_count"]), (0, 0, 0, 0))

    def test_release_checks_commits_when_the_tracking_ref_is_for_another_destination(self):
        from hansa import release
        self.add_release_remote("public")
        mirror = self.add_release_remote("mirror")
        self.git_out("push", "-q", "mirror", "main")
        self.with_targets(ship="git push public main")
        self.tick_targets("ship")
        self.hansa("release", "a", "ship")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        head = self.commit_in_repo("note.txt", "private falcon\n")
        self.forbid("falcon")
        self.git_out("push", "-q", "public", "main:refs/heads/preview")
        self.git_out("config", "--replace-all", "remote.public.fetch", "+refs/heads/preview:refs/remotes/public/main")
        self.git_out("fetch", "-q", "public")
        self.assertEqual(self.git_out("rev-parse", "public/main"), head)
        self.assertIn("note.txt: private falcon", self.refused("release", "a", "ship"))

        self.git_out("config", "--replace-all", "remote.public.fetch", "+refs/heads/*:refs/remotes/public/*")
        self.git_out("push", "-q", "public", "main")
        self.git_out("remote", "set-url", "--push", "public", str(mirror))
        self.git_out("fetch", "-q", "public")
        self.assertEqual(self.git_out("rev-parse", "public/main"), head)
        self.assertNotEqual(self.git_out("rev-parse", "mirror/main"), head)
        self.assertIn("note.txt: private falcon", self.refused("release", "a", "ship"))
        # public now pushes to the mirror's address, not the one release #1 recorded: neither release #1 nor the
        # tracking ref is a starting point, so both commits on main are checked
        self.assertEqual([release.get(self.desk, rid)["checked"] for rid in (2, 3)], [1, 2])

    def test_a_tick_stops_counting_when_its_remote_gets_another_address(self):
        from hansa import release
        self.add_release_remote("origin")
        other = self.other_server()
        self.with_targets(ship="git push origin main")
        self.tick_targets("ship")
        self.hansa("release", "a", "ship")
        r = release.releases(self.desk)[-1]
        self.assertEqual(r["state"], "approved")
        self.git_out("remote", "set-url", "origin", str(other))
        s = self.desk.settings()
        self.assertFalse(release.lane_listed(s, "a", "ship"))
        lapsed = release.tick_lapsed(s, "a", "ship")
        self.assertIn("where it sends changed since the list was saved", lapsed)
        self.assertIn(f"origin {other}", lapsed)
        [u] = public_settings(self.desk)["release_unmatched"]
        self.assertIn("where it sends changed since the list was saved", u["why"])
        self.assertIn(f"origin {other}", u["why_zh"])
        Dispatcher(self.desk).tick()  # the approved request goes back to waiting for the principal's yes
        self.assertEqual(release.get(self.desk, r["id"])["state"], "waiting")
        self.assertEqual(self.git_out("--git-dir", str(other), "for-each-ref"), "")  # nothing was pushed
        self.hansa("release", "a", "ship")
        self.assertEqual(release.releases(self.desk)[-1]["state"], "waiting")
        self.tick_targets("ship")  # ticked again: it counts, with the new address
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))

    def test_the_release_commands_run_without_git_variables(self):
        from hansa import release
        seen = self.tmp / "env.txt"
        self.with_targets(ship=f"env > {seen}", watched="true")
        self.hansa("lane", "target", "a", "watched", "--watch", f"env > {seen}.watch")
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "url.x.insteadOf", "GIT_CONFIG_VALUE_0": "y",
                 "GIT_CONFIG_PARAMETERS": "'core.x'='y'", "GIT_SSH_COMMAND": "ssh -i nowhere", "GIT_EDITOR": "true"}
        with unittest.mock.patch.dict(os.environ, given):
            env = release.command_env({"id": 1, "commit": "c", "repo": str(self.repo)})
            self.assertEqual([k for k in env if k.startswith("GIT_")], [])
            self.assertEqual(env["HANSA_RELEASE"], "1")
            d = Dispatcher(self.desk)
            for rid, target in ((1, "ship"), (2, "watched")):
                self.hansa("release", "a", target)
                r = release.get(self.desk, rid)
                self.assertTrue(release.answer(self.desk, rid, True, "", r["commit"], r["command"])["ok"])
                self.assertEqual(self.settle_release(d, rid)["state"], "done")
            end = time.time() + 60
            while time.time() < end and release.watch_open(release.get(self.desk, 2)):
                d.tick()
                time.sleep(0.1)
            self.assertEqual(release.get(self.desk, 2)["watch_run"]["state"], "passed")
        for path in (seen, Path(f"{seen}.watch")):
            names = [x.split("=", 1)[0] for x in path.read_text().splitlines() if "=" in x]
            self.assertIn("HANSA_RELEASE", names)
            self.assertEqual([n for n in names if n.startswith("GIT_")], [])
        docs = (Path(__file__).resolve().parent.parent / "docs" / "releases.md").read_text()
        self.assertIn("core.sshCommand", docs)

    def test_a_tick_or_request_without_where_it_sends_stops_counting_once(self):
        from hansa import release
        from hansa.desk import listed_as
        self.add_release_remote("origin")
        self.with_targets(ship="git push origin main")
        s = self.desk.settings()
        older = {k: v for k, v in listed_as(s["lanes"]["a"], "ship").items() if k not in ("push_to", "push_config")}
        s["releases_without_asking"] = [{"lane": "a", "target": "ship", **older}]  # as an older hansa saved it
        self.desk.settings_path.write_text(json.dumps(s))
        s = self.desk.settings()
        self.assertFalse(release.lane_listed(s, "a", "ship"))
        self.assertEqual(release.tick_lapsed(s, "a", "ship"),
                         "the principal's tick lapsed: the list did not record where it sends; tick the target again")
        self.hansa("release", "a", "ship")
        r = release.releases(self.desk)[-1]
        self.assertEqual(r["state"], "waiting")
        rs = release.releases(self.desk)  # a request an older hansa recorded: without where it sends
        for x in rs:
            x.pop("push_to"), x.pop("push_config")
        release._write(self.desk, rs)
        said = release.answer(self.desk, r["id"], True, "", r["commit"], r["command"])
        self.assertFalse(said["ok"])
        self.assertIn("the request did not record where it sends; ask again", release.get(self.desk, r["id"])["void"])
        self.tick_targets("ship")  # ticked again, it records where it sends and counts
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))
        self.hansa("release", "a", "ship")
        self.assertEqual(release.releases(self.desk)[-1]["state"], "approved")

    def test_release_direct_commit_pointer_uses_the_destination_range(self):
        from hansa import release
        self.add_release_remote("public")
        self.with_targets(ship="git push public main")
        self.tick_targets("ship")
        self.hansa("release", "a", "ship")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        tip = self.commit_in_repo("already.txt", "published separately\n", "Published separately")
        self.git_out("push", "-q", "public", "main")
        for i in range(11):
            tip = self.changelog_commit(f"New work {i}", tip)
        self.git_out("update-ref", "refs/heads/main", tip)
        self.git_out("reset", "--hard", tip)
        asked = self.hansa("release", "a", "ship")
        pointer = next(line.split(": ", 1)[1] for line in asked.splitlines() if "git" in line and "log --oneline" in line)
        shown = subprocess.check_output(shlex.split(pointer), text=True)
        self.assertEqual(len(shown.splitlines()), 11)
        self.assertIn("New work 0", shown)
        self.assertNotIn("Published separately", shown)

    def test_first_release_with_multiple_remotes_counts_and_scans_what_any_remote_lacks(self):
        from hansa import release
        for fixed in (False, True):
            for public_at in ("empty", "initial", "head"):
                with self.subTest(fixed=fixed, public_at=public_at):
                    c = type(self)(self._testMethodName)
                    c.setUp()
                    try:
                        initial = c.git_out("rev-parse", "HEAD")
                        first = c.commit_in_repo("b.txt", "private falcon\n")
                        head = c.commit_in_repo("c.txt", "clean\n")
                        for remote in ("mirror", "public"):
                            c.add_release_remote(remote)
                        c.git_out("push", "-q", "mirror", "main")
                        if public_at != "empty":
                            c.git_out("push", "-q", "public", f"{initial if public_at == 'initial' else head}:refs/heads/main")
                        c.hansa("lane", "target", "a", "public", "git push public HEAD:main",
                                *(["--fixed"] if fixed else []))
                        expected = {initial, first, head} if public_at == "empty" else (
                            {first, head} if public_at == "initial" else set())
                        told = c.hansa("release", "a", "public")
                        r = release.releases(c.desk)[-1]
                        c.assertEqual((r["count"], r["checked"], r["direct_count"]), (len(expected),) * 3)
                        c.assertEqual({x["sha"] for x in r["commits"]}, expected)
                        c.assertEqual({x["sha"] for x in r["direct"]}, expected)
                        c.assertEqual(r["files"], sorted((["README.md"] if initial in expected else [])
                                                        + (["b.txt", "c.txt"] if first in expected else [])))
                        c.assertIn(f"{len(expected)} not on remote public", told)
                        c.assertIn("0 not on remote mirror", told)
                        c.assertEqual(views.status(c.desk)["releases"][-1]["remote_counts"],
                                      {"mirror": 0, "public": len(expected)})
                        c.assertTrue(c.page_save(lambda s: s.update(release_forbidden=["Falcon"]))["ok"])
                        if expected:
                            refused = c.refused("release", "a", "public")
                            c.assertIn(f"{first[:10]} b.txt: private falcon", refused)
                            c.assertEqual(release.releases(c.desk)[-1]["checked"], len(expected))
                        else:
                            c.hansa("release", "a", "public")
                            c.assertEqual(release.releases(c.desk)[-1]["checked"], 0)
                    finally:
                        c.doCleanups()

    def test_first_release_remote_ranges_preserve_single_remote_and_previous_release_rules(self):
        from hansa import release
        self.with_release("git push mirror main")
        initial = self.git_out("rev-parse", "HEAD")
        first = self.commit_in_repo("b.txt", "clean\n")
        head = self.commit_in_repo("c.txt", "clean too\n")
        for remotes, expected in (((), {initial, first, head}), (("mirror",), {head}),
                                  (("mirror", "public"), {initial, first, head})):
            with self.subTest(remotes=remotes):
                for remote in remotes:
                    if remote not in self.git_out("remote").splitlines():
                        self.add_release_remote(remote)
                if remotes:
                    self.git_out("push", "-q", "mirror", f"{first}:refs/heads/main")
                self.hansa("release", "a")
                r = release.releases(self.desk)[-1]
                self.assertEqual({x["sha"] for x in r["commits"]}, expected)
                self.assertEqual((r["count"], r["checked"]), (len(expected),) * 2)
        # The repeat push leaves out the commits mirror received even with public still empty.
        self.assertTrue(release.answer(self.desk, r["id"], True, commit=head, command=r["command"])["ok"])
        self.assertEqual(self.settle_release(Dispatcher(self.desk), r["id"])["state"], "done")
        fresh = self.commit_in_repo("d.txt", "new\n")
        told = self.hansa("release", "a")
        r2 = release.releases(self.desk)[-1]
        self.assertIn(f"1 commit(s) since release #{r['id']}", told)
        self.assertEqual([x["sha"] for x in r2["commits"]], [fresh])
        self.assertNotIn("not on remote", told)

    def test_first_release_unions_missing_commits_across_remote_branches(self):
        from hansa import release
        initial = self.git_out("rev-parse", "HEAD")
        left = self.commit_in_repo("left.txt", "falcon left\n")
        self.git_out("checkout", "-q", "-b", "other", initial)
        right = self.commit_in_repo("right.txt", "falcon right\n")
        self.git_out("checkout", "-q", "main")
        self.git_out("-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-m", "Join", "other")
        head = self.git_out("rev-parse", "HEAD")
        for remote, sha in (("mirror", left), ("public", right)):
            self.git_out("remote", "add", remote, str(self.tmp / remote))
            self.git_out("update-ref", f"refs/remotes/{remote}/topic", sha)
        self.with_release("true")
        self.assertTrue(self.page_save(lambda s: s.update(release_forbidden=["Falcon"]))["ok"])
        said = self.refused("release", "a")
        r = release.releases(self.desk)[-1]
        self.assertEqual({x["sha"] for x in r["commits"]}, {left, right, head})
        self.assertEqual((r["count"], r["checked"], r["direct_count"]), (3, 3, 3))
        self.assertEqual({h["where"] for h in r["hits"]}, {"left.txt", "right.txt"})
        for remote in ("mirror", "public"):
            self.assertIn(f"2 not on remote {remote}", said)
        # Tracking branches of the same remote are taken together.
        self.git_out("update-ref", "refs/remotes/mirror/other", right)
        self.refused("release", "a")
        self.assertEqual(release.releases(self.desk)[-1]["remote_counts"], {"mirror": 1, "public": 2})

    def test_adding_an_empty_remote_invalidates_a_first_release_scan(self):
        from hansa import release
        self.with_release("true")
        head = self.commit_in_repo("b.txt", "private falcon\n")
        self.git_out("remote", "add", "mirror", str(self.tmp / "mirror"))
        self.git_out("update-ref", "refs/remotes/mirror/main", head)
        self.assertTrue(self.page_save(lambda s: s.update(release_forbidden=["Falcon"]))["ok"])
        self.hansa("release", "a")
        r = release.releases(self.desk)[-1]
        self.assertEqual(r["checked"], 0)
        self.assertTrue(release.answer(self.desk, r["id"], True, commit=r["commit"], command=r["command"])["ok"])
        self.git_out("remote", "add", "public", str(self.tmp / "public"))
        proc = release.start(self.desk, r["id"])
        if proc is not None:
            proc.wait(timeout=30)
            release.finish(self.desk, r["id"])
        self.assertIsNone(proc)
        # a new remote is a change in where it sends: the yes is void, and asked again it is scanned anew
        r = release.get(self.desk, r["id"])
        self.assertEqual((r["state"], r["checked"]), ("void", 0))
        self.assertIn(f"where it sends changed since it was asked: now mirror {self.tmp / 'mirror'}; "
                      f"public {self.tmp / 'public'}", r["void"])
        self.refused("release", "a")
        r = release.releases(self.desk)[-1]
        self.assertEqual((r["state"], r["checked"]), ("forbidden", 2))
        self.assertEqual(r["hits"][0]["where"], "b.txt")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_first_release_page_explains_each_remote_count(self):
        self.with_release("true")
        head = self.git_out("rev-parse", "HEAD")
        for remote in ("mirror", "public"):
            self.git_out("remote", "add", remote, str(self.tmp / remote))
        self.git_out("update-ref", "refs/remotes/mirror/main", head)
        self.hansa("release", "a")
        harness = self.tmp / "release-remotes.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                got = subprocess.run(["node", str(harness), str(Path(cli.__file__).with_name("ui.html")),
                                      "release-hits", language], input=json.dumps({"/api/status": views.status(self.desk)}),
                                     capture_output=True, text=True, timeout=60)
                self.assertEqual(got.returncode, 0, got.stderr)
                shown = json.loads(got.stdout)
                for label in (("1 not on remote public", "0 not on remote mirror") if language == "en" else
                              ("1 个不在远程 public 上", "0 个不在远程 mirror 上")):
                    self.assertIn(label, shown)

    def test_the_page_looks_once_at_whether_a_waiting_release_still_applies_for_both_languages(self):
        from hansa import release
        self.with_release("true")
        self.hansa("release", "a")
        self.commit_in_repo("b.txt", "b\n")
        asked = []
        real = release.git

        def git(*a, **k):
            asked.append(a)
            return real(*a, **k)
        with unittest.mock.patch("hansa.release.git", git):
            [row] = views.status(self.desk)["releases"]
        self.assertEqual(len([a for a in asked if a[0] == "rev-parse"]), 1)
        r = release.get(self.desk, 1)
        self.assertEqual((row["moved"], row["moved_zh"]),
                         (release.stale(self.desk, self.desk.settings(), r), release.stale(self.desk, self.desk.settings(), r, zh=True)))
        self.assertIn("main moved since it was asked", row["moved"])

    def test_the_chinese_page_has_a_releases_state_and_why_it_no_longer_applies_in_chinese(self):
        from hansa import release
        self.with_release("true")
        self.hansa("release", "a")
        self.commit_in_repo("b.txt", "b\n")
        [row] = views.status(self.desk)["releases"]
        self.assertIn("main moved since it was asked", row["moved"])
        self.assertIn("main 在请求之后动了", row["moved_zh"])
        self.assertEqual(row["what_zh"], f"已不能发出：{row['moved_zh']}；现在点头只会让它作废，需要重新请求")
        r = release.get(self.desk, 1)
        release.answer(self.desk, 1, True, "", r["commit"], r["command"])
        [row] = views.status(self.desk)["releases"]
        self.assertIn("作废：main 在请求之后动了", row["what_zh"])
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        self.assertIn("r.what_zh", ui)
        self.assertIn("r.moved_zh", ui)
        for x in ("releaseChecked:", "releaseUnmatched:", "releaseTakeBack:"):
            self.assertEqual(ui.count(x), 2, x)

    def test_a_worker_cannot_ask_for_a_release(self):
        from hansa import release
        self.with_release("true")
        with unittest.mock.patch.dict(os.environ, {"HANSA_TASK": "t0001"}):
            self.assertIn("only the coordinator asks for a release", self.refused("release", "a"))
        self.assertEqual(release.releases(self.desk), [])
        self.hansa("lane", "target", "a", "default", "none")
        self.assertIn("lane a has no release target", self.refused("release", "a"))
        self.assertIn("no releases yet", self.hansa("release"))

    def test_a_release_stops_at_the_lanes_time_limit(self):
        from hansa import release
        self.with_release("echo started; sleep 60", timeout_min=1)
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        self.hansa("release", "a")
        d = Dispatcher(self.desk)
        d.tick()
        r = release.get(self.desk, 1)
        self.assertEqual(r["state"], "running")
        self.soon(lambda: "started" in (self.desk.state_dir / "releases" / "1.log").read_text())
        release.change(self.desk, 1, lambda x: {"started": x["started"] - 61})  # a minute and more went by
        start = time.time()
        r = self.settle_release(d, 1, timeout=20)
        self.assertLess(time.time() - start, 45)  # waiting for the sixty-second release to finish
        self.assertEqual(r["state"], "failed", r)
        self.assertEqual(r["problem"], "stopped at the lane's time limit (1 min)")
        self.assertIn("started", r["tail"])
        heard = [x["line"] for x in notify.items_for(self.desk, self.events("release_ended"), {"key": "k", "session": None})]
        self.assertIn("FAILED: stopped at the lane's time limit (1 min)", heard[0])

    def test_a_release_runs_with_hansas_environment_not_the_lanes(self):
        from hansa import release
        env = self.tmp / "env.txt"
        self.with_release(f"env > {env}", env={"LANE_ONLY_VAR": "from-the-lane"})
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        self.hansa("release", "a")
        with unittest.mock.patch.dict(os.environ, {"HANSA_OWN_VAR": "from-hansa"}):
            r = self.settle_release(Dispatcher(self.desk), 1)
        self.assertEqual(r["state"], "done", r)
        seen = dict(x.split("=", 1) for x in env.read_text().splitlines() if "=" in x)
        self.assertNotIn("LANE_ONLY_VAR", seen)
        self.assertEqual((seen.get("HANSA_OWN_VAR"), seen.get("HANSA_RELEASE")), ("from-hansa", "1"))
        self.assertEqual(seen.get("HANSA_RELEASE_COMMIT"), r["commit"])

    def test_a_release_waiting_for_a_merge_check_names_the_merge_lane(self):
        from hansa import release
        go = self.tmp / "go"
        d, tid = self.merge_lane_task(f"while [ ! -f {go} ]; do sleep 0.1; done")
        self.hansa("merge", tid)
        d.tick()
        m = self.desk.meta(tid)
        self.assertEqual((m["lane"], m["merge_check"]["lane"], m["merge_check"]["phase"]), ("a", "m", "running"))
        try:
            self.with_release("true")
            self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
            self.hansa("release", "a")
            d.tick()
            self.assertEqual(release.get(self.desk, 1)["state"], "approved")
            self.assert_release_waits_for_merge_check_on_lane(1, tid, "m")
        finally:
            go.write_text("")
            self.settle_merge(d, tid)

    def test_a_release_and_a_merge_on_one_repository_wait_for_each_other(self):
        from hansa import release
        go = self.repo / "go"
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.with_release(f"while [ ! -f {go} ]; do sleep 0.1; done")
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        self.hansa("release", "a")
        d.tick()
        self.assertEqual(release.get(self.desk, 1)["state"], "running")
        # a merge asked while it runs waits for it
        told = self.hansa("merge", tid)
        self.assertIn(f"{tid} is not merged yet", told)
        self.assertIn("release #1 of lane a", told)
        self.assertEqual(self.desk.meta(tid)["state"], "merging")
        for _ in range(3):
            d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "merging")
        self.assertIn("release #1 of lane a", views.merge_check_text(self.desk, self.desk.meta(tid)))
        go.write_text("")
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.assertEqual(self.settle_merge(d, tid)["state"], "merged")
        # a release approved while a merge check runs there waits for it; the merge moves the base, so it is void
        s = self.desk.settings()
        s["lanes"]["a"].update(check=f"while [ ! -f {go}2 ]; do sleep 0.1; done")
        self.assertEqual(self.desk.save_settings(s), [])
        t2 = self.desk.new_task("Add more.txt")
        self.desk.update(t2, lane="a")
        os.environ["FAKE_HELLO"] = "more.txt"
        (self.repo / (go.name + "2")).write_text("")
        self.assertEqual(self.settle(d, t2)["state"], "done")
        (self.repo / (go.name + "2")).unlink()
        self.commit_in_repo("base.txt", "moved\n")  # the base moved: the merge is checked first
        self.hansa("merge", t2)
        d.tick()
        self.assertEqual((self.desk.meta(t2).get("merge_check") or {}).get("phase"), "running")
        self.hansa("release", "a")
        rid = release.releases(self.desk)[-1]["id"]
        for _ in range(3):
            d.tick()
        self.assertEqual(release.get(self.desk, rid)["state"], "approved")
        self.assert_release_waits_for_merge_check_on_lane(rid, t2, "a")
        (self.repo / (go.name + "2")).write_text("")
        self.assertEqual(self.settle_merge(d, t2)["state"], "merged")
        d.tick()
        self.assertIn("main moved since it was asked", release.get(self.desk, rid)["void"])

    # -- the repository's git hooks never run in hansa's own git, in the lane's own checkout too ------------------
    def test_a_fixed_releases_checkout_runs_no_hook_with_core_hookspath(self):
        self.fixed_release_runs_no_hook("tracked")

    def test_a_fixed_releases_checkout_runs_no_hook_of_the_repositorys_hooks_folder(self):
        self.fixed_release_runs_no_hook("own")

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_a_fixed_target_runs_in_its_own_checkout_and_merges_go_through_while_it_runs(self):
        from hansa import release
        go, seen = self.tmp / "go", self.tmp / "seen.txt"
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.fixed_target("install", f"pwd -P > {seen}; git rev-parse HEAD >> {seen}; echo $HANSA_RELEASE_COMMIT "
                                     f">> {seen}; echo $HANSA_RELEASE_TARGET $HANSA_RELEASE_REPO >> {seen}; "
                                     f"while [ ! -f {go} ]; do sleep 0.1; done")
        self.assertIn("fixed checkout", self.hansa("lane", "target", "a"))
        told = self.hansa("release", "a", "install")
        self.assertIn("runs from a fixed checkout of the commit, holding nothing", told)
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["fixed"]), ("approved", True))
        d.tick()
        self.assertEqual(release.get(self.desk, 1)["state"], "running")
        self.soon(lambda: seen.exists() and len(seen.read_text().splitlines()) == 4)
        where, head, commit, names = seen.read_text().splitlines()
        self.assertEqual(Path(where), (self.desk.state_dir / "release-checkouts" / "1").resolve())
        self.assertEqual((head, commit, names), (r["commit"], r["commit"], f"install {self.repo.resolve()}"))
        self.assertIn("fixed checkout", self.hansa("release"))
        [row] = views.status(self.desk)["releases"]
        self.assertEqual((row["fixed"], row["runs"]), (True, "runs from a fixed checkout of the commit, holding nothing"))
        # a merge on the base goes through while it runs: the release holds nothing
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
        self.assertEqual(self.desk.meta(tid)["state"], "merged")
        self.assertNotEqual(self.git_out("rev-parse", "main"), r["commit"])
        self.assertEqual(release.get(self.desk, 1)["state"], "running")
        go.write_text("")
        r = self.settle_release(d, 1)
        self.assertEqual(r["state"], "done", r)
        self.assertEqual(self.checkouts(), [])
        self.assertNotIn("release-checkouts", self.git_out("worktree", "list"))

    def test_a_fixed_target_whose_command_names_the_base_branch_is_refused(self):
        said = self.refused("lane", "target", "a", "push", "git push origin main", "--fixed")
        self.assertIn("names the base branch (main)", said)
        self.assertIn("$HANSA_RELEASE_COMMIT", said)
        self.assertNotIn("targets", self.desk.settings()["lanes"]["a"])
        self.hansa("lane", "target", "a", "push", "git push origin main")  # in the repository, it may
        self.assertIn("names the base branch", self.refused("lane", "target", "a", "push", "--fixed"))
        told = self.hansa("lane", "target", "a", "push", 'git push origin "$HANSA_RELEASE_COMMIT:refs/heads/main"',
                          "--fixed")
        self.assertIn("$HANSA_RELEASE_COMMIT", told)
        self.assertTrue(self.desk.settings()["lanes"]["a"]["targets"]["push"]["fixed"])
        # nor can the base branch become one the command names
        self.hansa("lane", "target", "a", "push", "git push origin dev")
        sh("git", "branch", "dev", cwd=self.repo)
        self.assertIn("names the base branch (dev)", self.refused("lane", "set", "a", "base", "dev"))
        self.assertEqual(self.desk.settings()["lanes"]["a"].get("base", "main"), "main")

    def test_a_fixed_target_naming_the_base_branch_with_a_revision_suffix_is_refused(self):
        for word in ("main~0", "main^{commit}", "main^{}", "main@{0}", "refs/heads/main~1",
                     "main~0:refs/heads/prod", "main^{commit}:refs/heads/prod", "main@{0}:refs/heads/prod"):
            said = self.refused("lane", "target", "a", "push", f"git push origin {word}", "--fixed")
            self.assertIn(f"names the base branch ({word})", said)
            self.assertNotIn("targets", self.desk.settings()["lanes"]["a"])
        # the base only as where to send is still allowed, as is a branch whose name merely begins with it
        for cmd in ("git push origin HEAD:main", 'git push origin "$HANSA_RELEASE_COMMIT:refs/heads/main"',
                    "git push origin mainline~0"):
            self.hansa("lane", "target", "a", "push", cmd, "--fixed")
            self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["push"]["command"], cmd)

    def test_the_tick_for_going_out_without_asking_stops_counting_when_fixed_changes(self):
        from hansa import release
        from hansa.desk import public_settings
        self.with_targets(install="true")
        self.tick_targets("install")
        self.hansa("lane", "target", "a", "install", "--fixed")
        self.hansa("release", "a", "install")
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        [u] = public_settings(self.desk)["release_unmatched"]
        self.assertEqual(u["why"], "its way it runs (--fixed) changed since the list was saved")
        self.tick_targets("install")
        self.assertEqual(self.desk.settings()["releases_without_asking"][0]["fixed"], "yes")
        self.hansa("release", "a", "install")
        self.assertEqual(release.get(self.desk, 2)["state"], "approved")
        self.hansa("lane", "target", "a", "install", "--fixed", "none")
        Dispatcher(self.desk).tick()
        self.assertEqual(release.get(self.desk, 2)["state"], "waiting")
        # a yes given to it as it was does not run it the other way
        r = release.get(self.desk, 2)
        self.assertIn("how lane a target install runs", release.answer(self.desk, 2, True, "", r["commit"],
                                                                         r["command"])["void"])

    def test_an_old_bare_lane_entry_is_taken_back_in_only_by_a_tick_as_a_recorded_one_is(self):
        from hansa import release
        from hansa.desk import public_settings
        self.with_release("true")
        s = self.desk.settings()
        s["releases_without_asking"] = ["a"]  # as a page saved it before hansa recorded what it listed
        self.desk.settings_path.write_text(json.dumps(s))
        [u] = public_settings(self.desk)["release_unmatched"]
        self.assertEqual(u["why"], "an old tick for lane a's unnamed release: it covers no target now; "
                         "tick default again if it should go out without asking")
        # a save of something else keeps it as it was, as it keeps a recorded entry that no longer matches
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["nowhere"])), {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["releases_without_asking"], ["a"])
        self.hansa("release", "a")
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        # the page's tick (its button to take them back in sends one) records it as the lane is now
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=[{"lane": "a", "target": "default"}])),
                         {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["releases_without_asking"][0]["command"], "true")
        self.hansa("release", "a")
        self.assertEqual(release.get(self.desk, 2)["state"], "approved")

    def test_page_release_answer_and_failure_messages(self):
        from hansa import release
        self.with_release("true")
        self.commit_in_repo("release.txt", "ready\n")
        self.hansa("release", "a")
        reply = release.answer(self.desk, 1, True, commit="stale")
        self.assertFalse(reply["ok"])
        with self.subTest(answer=True):
            page = self.message_page(reply=reply)
            self.assertIn("重新加载", page["answer"])
            self.assertNotIn("reload the page", page["answer"])
        cases = [("it could not start: [Errno 2] /example/tool <&>", "无法启动"),
                 ("it was interrupted before it could end (no exit code)", "中断"),
                 ("stopped at the lane's time limit (30 min)", "30 分钟"),
                 ("stopped at target preview's time limit (12 min)", "preview 的运行时限（12 分钟）")]
        for problem, zh in cases:
            with self.subTest(problem=problem):
                release.change(self.desk, 1, lambda r: {"state":"failed", "problem":problem, "ended":time.time()})
                r = release.get(self.desk, 1)
                self.assertIn(zh, release.state_text(self.desk, r, zh=True))
                self.assertIn(problem, release.state_text(self.desk, r))
                self.assertIn(zh, self.message_page()["status"])

    def test_page_at_work_release(self):
        st = self.picture_status()
        st["at_work"] = [self.work_fixture("release")]
        for language, [page] in self.picture_pages(st):
            self.assert_work_row(page, language, "release", ("#7", "a", "github", "Release" if language == "en" else "发布"))
            self.assertIn("Running" if language == "en" else "进行中", page["work"][0]["text"])

    def test_page_at_work_watch_and_recent_state(self):
        st = self.picture_status()
        st["at_work"] = [self.work_fixture("watch")]
        # Supply the server's sentences ourselves, including its pre-existing done text.
        st["releases"] = [{"id": 7, "lane": "a", "target": "github", "state": "done", "command": "fixture push",
                           "what": "done (exit 0)", "what_zh": "已完成（退出码 0）", "watch": "fixture watch",
                           "watch_what": "watch running", "watch_what_zh": "发布监测运行中"}]
        for state in ("starting", "running", "passed", "failed", "timed_out", "stopped"):
            st["releases"][0]["watch_run"] = {"state": state}
            st["at_work"] = [self.work_fixture("watch")] if state in ("starting", "running") else []
            for language, [page] in self.picture_pages(st):
                with self.subTest(state=state, language=language):
                    recent = page["releaseStates"][0]
                    if st["at_work"]:
                        words = ("#7", "a", "github", "check after the push" if language == "en" else "发布监测")
                        self.assert_work_row(page, language, "watch", words)
                        for word in (("sent", "check after the push", "running") if language == "en" else ("已发出", "发布监测", "进行中")):
                            self.assertIn(word, recent["text"])
                        self.assertNotIn("done" if language == "en" else "已完成", recent["text"])
                        self.assertEqual(recent["tone"], "muted")
                    else:
                        self.assertFalse(page["work"])
                        self.assertIn("done" if language == "en" else "已完成", recent["text"])
                        self.assertEqual(recent["tone"], "ok")

    def test_timeline_records_cover_live_checks_merge_tries_and_releases(self):
        at = 200000
        tasks = [{"id": "check", "lane": "a", "state": "running", "phase": "checking", "check_started": at - 120},
                 {"id": "merge", "lane": "a", "state": "merging",
                  "merge_check": {"lane": "m", "phase": "running", "started": at - 180}},
                 {"id": "older", "lane": "a", "state": "done", "attempts": [{"ran_from": at - 90000, "ended": at - 86000}],
                  "merge_check_result": {"lane": "m", "at": at - 600, "seconds": 60, "ok": True}}]
        trials = {"t": {"phase": "running", "started": at - 60}}
        releases = [{"id": 1, "lane": "r", "target": "preview", "state": "running", "started": at - 240}]
        data = views.timeline_data(["a", "m", "t", "r"], tasks, [], releases, trials, at)
        rows = {row["lane"]: row["segments"] for row in data["lanes"]}
        self.assertEqual([s["kind"] for s in rows["a"]], ["worker", "check"])
        self.assertEqual(rows["a"][0]["start"], at - 86400)
        self.assertTrue(rows["a"][0]["failed"])
        self.assertEqual([(s["kind"], s["running"]) for s in rows["m"]], [("merge", False), ("merge", True)])
        for lane in ("a", "m", "t", "r"):
            self.assertTrue(rows[lane][-1]["running"])
            self.assertEqual(rows[lane][-1]["end"], at)

    def test_timeline_check_retries_and_release_results(self):
        at, tasks, events, releases = self.timeline_fixture()
        extra = [
            {"ts": at - 2800, "event": "check_started", "task": "t0001", "lane": "a"},
            {"ts": at - 2700, "event": "check_killed", "task": "t0001", "exit": 137},
            {"ts": at - 2600, "event": "check_started", "task": "t0001", "lane": "a"},
            {"ts": at - 2500, "event": "task_checked", "task": "t0001", "ok": True},
            {"ts": at - 2400, "event": "release_started", "id": 8, "lane": "a", "target": "live"},
            {"ts": at - 2300, "event": "release_ended", "id": 8, "ok": True},
            {"ts": at - 2200, "event": "release_started", "id": 9, "lane": "a", "target": "live"},
            {"ts": at - 2100, "event": "release_ended", "id": 9, "ok": False},
            {"ts": at - 2000, "event": "lane_try_started", "lane": "a"},
            {"ts": at - 1900, "event": "lane_tried", "lane": "a", "ok": True, "setup": {"exit": 1}},
            {"ts": at + 1, "event": "task_started", "task": "future", "lane": "a"}]
        data = views.timeline_data(["a", "v", "m"], tasks, events + extra, releases, {}, at)
        segments = data["lanes"][0]["segments"]
        checks = [s for s in segments if s["kind"] == "check"]
        self.assertEqual([s["failed"] for s in checks], [True, False, True, False])
        self.assertEqual([s["failed"] for s in segments if s["kind"] == "release"], [True, False, True])
        self.assertTrue([s for s in segments if s["kind"] == "try"][-1]["failed"])
        self.assertFalse(any(t["id"] == "future" for s in segments for t in s["tasks"]))

    def test_timeline_stopped_release_is_red_from_record_alone(self):
        at = 200000
        records = [{"id": 7, "lane": "a", "target": "preview", "state": "stopped",
                    "started": at - 120, "ended": at - 60}]
        segment = views.timeline_data(["a"], [], [], records, {}, at)["lanes"][0]["segments"][0]
        self.assertTrue(segment["failed"])
        self.assertFalse(segment["running"])
        self.assertEqual((segment["kind"], segment["result"]), ("release", "stopped"))

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_status_of_a_lapsed_tick_on_a_paused_desk_says_it_waits_for_the_resume(self):
        from hansa import release
        self.with_targets(web="true")
        self.tick_targets("web")
        self.hansa("release", "a", "web")
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")
        self.hansa("pause", "reviewing")
        self.hansa("lane", "target", "a", "web", "echo changed")
        [row] = views.status(self.desk)["releases"]
        self.assertTrue(row["tick_lapsed"])
        for said, words in ((row["what"], ("will be looked at again", "waits until the desk is resumed", "reviewing")),
                            (row["what_zh"], ("重新检查这次批准", "等工作台恢复", "reviewing")),
                            (self.hansa("status"), ("will be looked at again", "waits until the desk is resumed"))):
            for word in words:
                self.assertIn(word, said)
        harness = self.tmp / "status-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            shown = subprocess.run(["node", str(harness), str(Path(cli.__file__).with_name("ui.html")), "status", language],
                                   input=json.dumps({"/api/status": views.status(self.desk)}),
                                   capture_output=True, text=True, timeout=60)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            text = json.loads(shown.stdout)
            with self.subTest(language=language):
                self.assertIn("will be looked at again" if language == "en" else "重新检查这次批准", text)
                self.assertIn("waits until the desk is resumed" if language == "en" else "等工作台恢复", text)
        # resumed: the clause goes, the lapse is still said
        self.hansa("resume")
        [row] = views.status(self.desk)["releases"]
        self.assertIn("will be looked at again", row["what"])
        self.assertNotIn("waits until the desk is resumed", row["what"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_status_recent_events_release_waits_for_principals_answer_again(self):
        from hansa import release
        self.with_targets(web="true")
        self.tick_targets("web")
        self.hansa("release", "a", "web")
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")
        [row] = views.status(self.desk)["releases"]
        self.assertIn("released without asking", row["what"])
        self.assertFalse(row["tick_lapsed"])
        # the tick lapses (its command changed) before the dispatcher looks: it is not said to go out without asking
        self.hansa("lane", "target", "a", "web", "echo changed")
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")
        [row] = views.status(self.desk)["releases"]
        self.assertTrue(row["tick_lapsed"])
        for said, words in ((row["what"], ("will be looked at again before it goes out", "release command changed",
                                           "waits for the principal's yes")),
                            (row["what_zh"], ("发出之前会重新检查这次批准", "发布命令变了", "等你点头")),
                            (self.hansa("status"), ("will be looked at again before it goes out",))):
            for word in words:
                self.assertIn(word, said)
            self.assertNotIn("released without asking", said)
            self.assertNotIn("不用问你就发布（", said)
        harness = self.tmp / "status-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            shown = subprocess.run(["node", str(harness), str(Path(cli.__file__).with_name("ui.html")), "status", language],
                                   input=json.dumps({"/api/status": views.status(self.desk)}),
                                   capture_output=True, text=True, timeout=60)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            text = json.loads(shown.stdout)
            with self.subTest(language=language, before_round=True):
                self.assertIn("will be looked at again" if language == "en" else "重新检查这次批准", text)
                self.assertNotIn("this target is ticked in Settings" if language == "en" else "设置里勾了这个发布目标", text)
        self.tick_targets()
        Dispatcher(self.desk).tick()
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r.get("without_asking")), ("waiting", None))
        [row] = views.status(self.desk)["releases"]
        self.assertNotIn("looked at again", row["what"])
        self.assertIn("release command changed since it was asked", row["what"])  # back with the principal
        self.assertNotIn("looked at again", self.hansa("status"))
        [event] = self.events("release_waits")
        self.assertIn("no longer on the principal's list", event["why"])
        for language in ("en", "zh"):
            [page] = self.page_header("status-picture", self.picture_status(), language, events=[event])
            with self.subTest(language=language):
                text = page["events"][0]["text"]
                self.assertIn("Release #1" if language == "en" else "发布 #1", text)
                # The release needs a fresh answer because its exemption ceased to count; the lane is not busy.
                self.assertIn("waits for the principal's answer again" if language == "en" else "再次等待负责人答复", text)
                self.assertIn("lane a, target web" if language == "en" else "工作线 a，发布目标 web", text)
                self.assertIn("target is no longer on their list of releases without asking" if language == "en"
                              else "此发布目标已不在免询问发布列表中", text)
                self.assertIn("or no longer matches what the list recorded" if language == "en"
                              else "或已与列表记录不符", text)
                self.assertNotIn("waits for lane" if language == "en" else "等待工作线", text)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_page_title_counts_waiting_releases_and_open_requests_on_each_refresh(self):
        status = views.status(self.desk)
        status.update(desk="/home/work/desk", desk_name=None, asks=[], releases=[], asks_closed=[{"id":3, "text":"closed"}])
        for language in ("en", "zh"):
            pages = self.page_header("desk-count", status, language)
            self.assertEqual([p["title"] for p in pages], [
                "Hansa · work/desk", "(3) Hansa · work/desk", "(1) Hansa · work/desk", "Hansa · work/desk"])

    def test_principal_waiting_release_controls_precede_folded_details(self):
        for page in self.principal_layout_page(releases=[{}]):
            [card] = self.assert_principal_layout(page, 1)
            self.assertIn("#17", card["kids"][0]["text"])
            self.assertIn("push", card["kids"][0]["text"])
            # The command stays outside every disclosure, immediately after the controls and label.
            self.assertEqual(card["kids"][3]["tag"], "pre")
            self.assertEqual(card["kids"][3]["text"], "git push origin alpha")
            folds = [n for n in self.page_nodes(card) if n["tag"] == "details"]
            self.assertEqual(len(folds), 2)
            for text in ("Change 39", "file-5.txt"):
                self.assertTrue(any(text in n["text"] for n in folds), text)
            self.assertIn("Changelog line 7", card["text"])
            self.assertFalse(any("Changelog line 7" in n["text"] for n in folds))

    def test_phone_release_stop_sits_beside_the_release_number(self):
        # At 390 px the releases table is 680-1024 px wide in a 317 px box; Stop in its last column was out of view.
        releases = [{"state": "approved", "what": "approved"},
                    {"id": 18, "state": "done", "what": "done", "watch": "./watch.sh", "watch_run": {"state": "running"}}]
        for phone in (True, False):
            for language, page in zip(("en", "zh"), self.principal_layout_page(releases=releases, options={"phone": phone})):
                with self.subTest(phone=phone, language=language):
                    rows = [n for n in self.page_nodes(page["root"]) if n["tag"] == "tr"
                            and any(k["tag"] == "td" and k["text"].startswith("#") for k in n["kids"])]
                    self.assertEqual(len(rows), 2)
                    for row, rid in zip(rows, (17, 18)):
                        cells = [k for k in row["kids"] if k["tag"] == "td"]
                        holding = [i for i, c in enumerate(cells) for n in self.page_nodes(c)
                                   if n["attrs"].get("data-status-focus") == f"release:{rid}:stop"]
                        self.assertEqual(holding, [0] if phone else [len(cells) - 1])
                        note = [i for i, c in enumerate(cells) for n in self.page_nodes(c)
                                if n["attrs"].get("data-principal-fold") == f"release-stop:{rid}:note"]
                        self.assertEqual(note, holding)
                        self.assertTrue(cells[0]["text"].startswith(f"#{rid}"))

    def test_phone_release_refusal_keeps_its_reason_with_refuse(self):
        for page in self.principal_layout_page(releases=[{}]):
            [card] = self.assert_principal_layout(page, 1)
            actions = card["kids"][1]
            self.assertEqual([n["tag"] for n in actions["kids"]], ["button", "div"])
            self.assertEqual(actions["kids"][0]["attrs"]["data-status-focus"], "release:17:yes")
            refusal = actions["kids"][1]
            self.assertEqual(refusal["className"], "release-refusal")
            self.assertEqual([n["tag"] for n in refusal["kids"]], ["input", "button"])
            self.assertEqual(refusal["kids"][1]["attrs"]["data-status-focus"], "release:17:no")
            self.assertRegex(page["css"], r"\.release-refusal\s*\{[^}]*display:flex;[^}]*flex-wrap:nowrap")
            self.assertRegex(page["css"], r"\.release-refusal > input\s*\{[^}]*min-width:0")

    def test_principal_release_and_two_requests_come_before_other_sections(self):
        asks = [{"id": 7, "text": "Review <b>x</b>\n" + "\n".join(f"Request detail {i}" for i in range(20)),
                 "note": "Ready now", "why": "<i>Only you</i>", "holds": True, "created": 1700000000}, {"id": 8, "text": "Review access\nSecond request detail"}]
        for page in self.principal_layout_page(releases=[{}, {"id": 18, "state": "done", "what": "done"}], asks=asks):
            cards = self.assert_principal_layout(page, 3)
            self.assertEqual([c["kids"][0]["kids"][0]["text"] for c in cards], ["#17", "#7", "#8"])
            for card, ask in zip(cards[1:], asks):
                self.assertEqual(card["kids"][0]["text"], f'#{ask["id"]}' + ask["text"].splitlines()[0])
                self.assertEqual(card["kids"][2]["tag"], "details" if len(ask["text"].splitlines()) > 6 else "pre")
                self.assertIn(ask["text"].splitlines()[1], card["kids"][2]["text"])
            first, second = cards[1:]
            self.assertIn("<i>Only you</i>", first["text"])
            metadata = first["kids"][1]["text"]
            self.assertIn("2023", metadata)
            self.assertTrue("Work waits" in metadata or "工作等待此事" in metadata)
            self.assertTrue("Work goes on" in second["text"] or "工作继续" in second["text"])
            markup = next(n for n in self.page_nodes(first) if n["tag"] == "pre" and n["text"] == "<i>Only you</i>")
            self.assertEqual(markup["kids"], [])
            self.assertNotIn("#18", page["root"]["kids"][1]["text"])
            self.assertIn("#18", page["root"]["text"])
            # The harness has no layout engine; check the rules applied to these rendered controls.
            self.assertRegex(page["css"], r"\.principal-actions\s*\{[^}]*flex-wrap:wrap")
            self.assertRegex(page["css"], r"\.principal-actions > input\s*\{[^}]*min-width:0")
            self.assertRegex(page["css"], r"\.principal-actions > button\s*\{[^}]*max-width:100%")

    def test_principal_requests_without_a_release_precede_the_status_picture(self):
        for page in self.principal_layout_page(asks=[{"id": 7, "text": "Review account"}]):
            [card] = self.assert_principal_layout(page, 1)
            self.assertEqual(len(card["kids"]), 2)
            self.assertEqual(card["kids"][0]["text"], "#7Review account")

    def test_principal_release_lists_of_five_lines_need_no_extra_disclosure(self):
        release = {"note": "\n".join(f"Note {i}" for i in range(5)),
                   "commits": [{"sha": "a" * 40, "subject": f"Commit {i}"} for i in range(5)],
                   "files": [f"file-{i}.txt" for i in range(5)]}
        for page in self.principal_layout_page(releases=[release]):
            [card] = self.assert_principal_layout(page, 1)
            self.assertEqual(sum(n["tag"] == "details" for n in self.page_nodes(card)), 0)
            for text in ("Note 4", "Commit 4", "file-4.txt"):
                self.assertIn(text, card["text"])

    def test_status_refresh_keeps_drafts_with_their_release(self):
        self.status_refresh_page("status-drafts")

    def test_status_release_yes_refreshes_immediately_then_keeps_background_updates(self):
        self.status_refresh_page("status-action-yes")

    def test_status_release_no_refreshes_immediately_then_keeps_background_updates(self):
        self.status_refresh_page("status-action-no")

    def test_old_entries_for_targets_no_lane_has_are_said_as_such(self):
        self.long_command_release_desk()
        shown = public_settings(self.desk)
        self.assertEqual(shown["problems"], [])
        self.assertEqual([(u["lane"], u["target"], u["gone"], u["was"], u["why"]) for u in shown["release_unmatched"]],
                         [(lane, "", True, was, f"an old tick for lane {lane}'s unnamed release: it covers no target now; "
                           "tick default again if it should go out without asking")
                          for lane, was in (("a", ""), ("b", "make deploy"), ("c", ""))])
        # they can be taken off the list: a save without them keeps only what is ticked
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=[{"lane": "a", "target": "github"}])),
                         {"ok": True, "problems": []})
        self.assertEqual([(x["lane"], x["target"]) for x in self.desk.settings()["releases_without_asking"]],
                         [("a", "github")])
        self.assertEqual(public_settings(self.desk)["release_unmatched"], [])

    def test_the_list_explains_an_old_unnamed_tick_in_both_languages_with_default_present(self):
        self.with_targets(default="true", prod="false")
        for target in ({}, {"target": ""}):
            with self.subTest(target=target):
                s = self.desk.settings()
                s["releases_without_asking"] = [{"lane": "a", "repo": str(self.repo.resolve()), "base": "main",
                                                 "command": "true", **target}]
                self.desk.settings_path.write_text(json.dumps(s))
                [u] = public_settings(self.desk)["release_unmatched"]
                self.assertEqual((u["lane"], u["target"], u["gone"], u["was"]), ("a", "", True, "true"))
                self.assertEqual(u["why"], "an old tick for lane a's unnamed release: it covers no target now; "
                                 "tick default again if it should go out without asking")
                self.assertEqual(u["why_zh"], "这是工作线 a 未命名发布的旧勾选：现在不涵盖任何发布目标；若要无需询问就发布，请重新勾选 default")

    def test_the_list_keeps_the_reason_for_a_missing_named_target_in_both_languages(self):
        self.with_targets(default="true", prod="false")
        s = self.desk.settings()
        s["releases_without_asking"] = [{"lane": "a", "target": "test", "repo": str(self.repo.resolve()),
                                         "base": "main", "command": "true"}]
        self.desk.settings_path.write_text(json.dumps(s))
        [u] = public_settings(self.desk)["release_unmatched"]
        self.assertEqual((u["lane"], u["target"], u["gone"], u["was"]), ("a", "test", True, "true"))
        self.assertEqual(u["why"], "lane a has no release target test now")
        self.assertEqual(u["why_zh"], "工作线 a 现在没有发布目标 test")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_settings_page_keeps_an_old_unnamed_tick_separate_from_default(self):
        from hansa import release
        self.with_targets(default="true", prod="false")
        tick = {"lane": "a", "repo": str(self.repo.resolve()), "base": "main", "command": "true"}
        s = self.desk.settings()
        s["releases_without_asking"] = [tick]
        self.desk.settings_path.write_text(json.dumps(s))
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        r = subprocess.run(["node", str(harness), str(page), "ticks"], input=json.dumps({"/api/settings": public_settings(self.desk)}),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual([(x["lane"], x["target"], x["ticked"]) for x in out["ticks"]],
                         [("a", "default", False), ("a", "prod", False), ("a", "", True)])
        # an old unnamed entry is not a lapsed tick of default: no row is half-ticked
        self.assertEqual([x["mixed"] for x in out["ticks"]], [False, False, False])
        self.assertIn("no lane has this release target now", out["ticks"][-1]["text"])
        self.assertIn("its command then: true", out["ticks"][-1]["text"])
        # The harness clicks default: only this explicit new tick lets it go out without asking.
        self.assertEqual(out["after"], [tick, {"lane": "a", "target": "default"}])
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=out["after"])),
                         {"ok": True, "problems": []})
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "default"))
        self.assertFalse(release.lane_listed(self.desk.settings(), "a", ""))
        self.assertEqual(len(public_settings(self.desk)["release_unmatched"]), 1)

    def test_the_coordinator_cannot_change_the_principals_release_settings(self):
        s = self.desk.settings()
        self.assertEqual((s["releases_without_asking"], s["release_forbidden"]), ([], []))
        for k, v in (("releases_without_asking", ["a"]), ("release_forbidden", ["secret"])):
            s = self.desk.settings()
            s[k] = v
            said = self.desk.save_settings(s, by="coordinator")
            self.assertTrue(any(k in x and "principal's" in x for x in said), said)
            self.assertEqual(self.desk.settings()[k], [])
        for field in ("releases_without_asking", "release_forbidden"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["--desk", str(self.desk.root), "lane", "set", "a", field, "a"])
        # the page sets them, and the coordinator's own changes leave them as they are
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"], release_forbidden=["secret"])),
                         {"ok": True, "problems": []})
        self.hansa("lane", "target", "a", "default", "git push origin main")
        self.hansa("concurrency", "2")
        s = self.desk.settings()
        self.assertEqual(([x["lane"] for x in s["releases_without_asking"]], s["release_forbidden"],
                          s["lanes"]["a"]["targets"]["default"]["command"]), (["a"], ["secret"], "git push origin main"))
        self.assertFalse(self.page_save(lambda s: s.update(release_forbidden=["two\nlines"]))["ok"])
        self.assertFalse(self.page_save(lambda s: s.update(releases_without_asking=["Not A Lane"]))["ok"])
        told = self.hansa("explain")
        self.assertIn("you cannot set them", told)
        # its release command changed since the page saved the list: it waits for the yes until the list is saved again
        self.assertIn("lane a target default is on that list, but waits for the yes, as the principal's tick lapsed: "
                      "its release command changed since the list was saved", told)
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        self.assertIn("for lanes a target default, which the principal lets go out without asking", self.hansa("explain"))

    # -- release targets (hansa lane target; hansa release L TARGET) ---------------------------------------------

    def test_release_quoted_note(self):
        from hansa import release
        self.with_targets(public="true")
        said = self.hansa("release", "a", "ship the login fix")
        self.assertIn("waits for the principal's yes", said)
        r = release.get(self.desk, 1)
        self.assertEqual((r["target"], r["note"], r["state"]), ("public", "ship the login fix", "waiting"))

    def test_release_without_target_or_note(self):
        from hansa import release
        self.with_targets(public="true")
        said = self.hansa("release", "a")
        self.assertIn("waits for the principal's yes", said)
        r = release.get(self.desk, 1)
        self.assertEqual((r["target"], r["note"], r["state"]), ("public", "", "waiting"))

    def test_release_no_or_several_targets_keeps_argument_rules(self):
        from hansa import release
        for args in ((), ("staging",), ("staging", "ship the fix"), ("ship the login fix",)):
            with self.subTest(targets=0, args=args):
                self.assertIn("lane a has no release target; set it first", self.refused("release", "a", *args))
        self.with_targets(public="true", preview="true")
        for args in ((), ("staging",), ("staging", "ship the fix"), ("ship the login fix",)):
            with self.subTest(targets=2, args=args):
                self.assertIn("2 release targets (preview, public); say which", self.refused("release", "a", *args))
        self.assertEqual(release.releases(self.desk), [])
        self.hansa("release", "a", "public", "hotfix")
        r = release.get(self.desk, 1)
        self.assertEqual((r["target"], r["note"]), ("public", "hotfix"))

    def test_release_help_explains_remote_ranges_and_both_commands(self):
        with contextlib.redirect_stdout(out := io.StringIO()), self.assertRaises(SystemExit) as ended:
            main(["release", "--help"])
        self.assertEqual(ended.exception.code, 0)
        for shown in (out.getvalue(), self.hansa("help", "release")):
            shown = " ".join(shown.split())
            for part in ("one remote or none", "on no remote-tracking branch", "two or more remotes",
                         "first release", "missing from at least one remote", "each remote",
                         "no tracking branches", "whole history", "--fixed",
                         "after the target's last released commit", "changed command with an unknown destination",
                         "in the release or watch command line"):
                self.assertIn(part, shown)

    def test_release_help_lists_the_same_scan_inputs_as_the_docs(self):
        def scan_inputs(text):
            match = re.search(r"hansa serve checks again at the start only when (.*?) changed\b", " ".join(text.split()))
            self.assertIsNotNone(match)
            return re.split(r", (?:or )?", match[1])

        docs = Path(__file__).resolve().parent.parent / "docs" / "releases.md"
        self.assertEqual(scan_inputs(self.hansa("help", "release")), scan_inputs(docs.read_text(encoding="utf-8")))

    def test_release_reply_names_replaced_request_without_claiming_a_code_existed(self):
        from hansa import alert, release
        self.with_targets(public="true")
        self.assertFalse(alert.release_codes(self.desk))
        for channel in ("none", "queued"):
            with self.subTest(channel=channel):
                if channel == "queued":
                    self.alert_fake()
                self.hansa("release", "a", "public")
                old = release.releases(self.desk)[-1]
                self.assertNotIn("code", old)
                if channel == "queued":
                    self.assertTrue(alert.queued(self.desk))
                said = self.hansa("release", "a", "public")
                self.assertIn(f"Replaces waiting release #{old['id']}", said)
                self.assertNotIn("code no longer works", said)
                self.assertEqual(release.get(self.desk, old["id"])["state"], "void")
                self.assertNotIn("code", release.get(self.desk, old["id"]))

    def test_release_reply_names_replaced_request_and_invalid_code(self):
        from hansa import alert, release
        sent = self.alert_fake()
        self.with_targets(public="true", preview="true")
        for ticked in (False, True):
            with self.subTest(ticked=ticked):
                self.hansa("release", "a", "public")
                old = release.releases(self.desk)[-1]
                alert.send_due(self.desk, gather=0, capped=False)
                code = self.sent_code(old["id"])
                self.hansa("release", "a", "preview")
                if ticked:
                    self.tick_targets("public")
                said = self.hansa("release", "a", "public")
                self.assertIn(f"Replaces waiting release #{old['id']}", said)
                self.assertIn("one-time code no longer works", said)
                self.assertEqual(release.get(self.desk, old["id"])["state"], "void")
                self.assertIn("it is void", self.code_answer("yes", str(old["id"]), code)[1])
                current = release.releases(self.desk)[-1]
                alert.send_due(self.desk, gather=0, capped=False)
                self.assertNotIn("Replaces waiting", self.alerted(sent)[-1]["text"])
                self.hansa("release", "--stop", str(current["id"]))

    def test_release_reply_starts_with_same_commit_notice(self):
        from hansa import alert, release
        sent = self.alert_fake()
        self.add_release_remote("public")
        self.add_release_remote("preview")
        self.with_targets(public="git push public main", preview="git push preview main")
        self.tick_targets("public")
        said = self.hansa("release", "a", "public")
        self.assertNotIn("Nothing new", said)
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        for ticked in (False, True):
            with self.subTest(ticked=ticked):
                self.tick_targets(*(["public"] if ticked else []))
                said = self.hansa("release", "a", "public")
                r = release.releases(self.desk)[-1]
                alert.send_due(self.desk, gather=0, capped=False)
                alert_text = self.alerted(sent)[-1]["text"]
                self.hansa("release", "--stop", str(r["id"]))
                first = said.splitlines()[0]
                self.assertTrue(first.startswith("Nothing new"), said)
                self.assertIn("same commit as release #1", first)
                self.assertIn("asked to run again", first)
                self.assertEqual(r["state"], "approved" if ticked else "waiting")
                self.assertNotIn("asked to run again", alert_text)
        # The notice belongs to the target's successful release at this exact commit.
        self.assertNotIn("Nothing new", self.hansa("release", "a", "preview"))
        self.commit_in_repo("new.txt", "new\n")
        self.assertNotIn("Nothing new", self.hansa("release", "a", "public"))

    def test_release_same_commit_refusal_does_not_claim_it_will_run_again(self):
        from hansa import release
        self.add_release_remote("zebra")
        self.with_targets(public="git push zebra main")
        self.tick_targets("public")
        self.hansa("release", "a", "public")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        self.forbid("zebra")
        for ticked in (False, True):
            with self.subTest(ticked=ticked):
                self.tick_targets(*(["public"] if ticked else []))
                said = self.refused("release", "a", "public")
                self.assertNotIn("Nothing new", said)
                self.assertNotIn("asked to run again", said)
                self.assertIn("0 commit(s) since release #1", said)
                self.assertIn("refused", said)
                self.assertIn("release command: git push zebra main", said)
                r = release.releases(self.desk)[-1]
                self.assertEqual((r["state"], r["since"], r["since_release"]), ("forbidden", r["commit"], 1))
                self.assertEqual([h["where"] for h in r["hits"]], ["release command"])

    def test_release_show_failed_keeps_all_retained_lines_and_request(self):
        from hansa import release
        self.desk.write_key("demo", "sk-demo-release-show")
        os.environ["SHOW_KEY"] = "sk-demo-release-show"
        signature = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        os.environ["SHOW_URL"] = f"GET https://store.invalid/a?X-Amz-Signature={signature}&X-Amz-Credential=DEMO"
        self.with_targets(push='echo principal-only; seq 1 20; echo "ERROR: disk full $SHOW_KEY"; '
                               'seq 1 6 | sed "s/^/cleanup /"; echo "$SHOW_URL"; exit 3')
        self.tick_targets("push")
        self.hansa("release", "a", "push", "repair disk")
        r = self.settle_release(Dispatcher(self.desk), 1)
        shown = self.hansa("release", "--show", "1")
        for text in ("lane a target push", r["commit"], "repair disk", "FAILED", "exit 3", *r["tail"]):
            self.assertIn(text, shown)
        self.assertEqual(len(r["tail"]), release.TAIL)
        self.assertNotIn("| principal-only", shown)
        self.assertNotIn("sk-demo-release-show", shown)
        self.assertIn("[key of demo]", shown)
        self.assertEqual(shown, self.hansa("release", "--show", "#1"))
        # A signed address the command printed is replaced in the finished log, the saved last lines, the shown
        # output and the post; a record kept before this change is replaced in the page's rows too.
        replaced = "GET https://store.invalid/a?X-Amz-Signature=[redacted]&X-Amz-Credential=DEMO"
        self.assertEqual(r["tail"][-1], replaced)
        self.assertIn(replaced, (release.log_dir(self.desk) / "1.log").read_text())
        self.assertIn(replaced, shown)
        [heard] = notify.items_for(self.desk, self.events("release_ended"), {"key": "k", "session": None})
        self.assertIn(replaced, heard["line"])
        for text in (shown, heard["line"], (release.log_dir(self.desk) / "1.log").read_text()):
            self.assertNotIn(signature, text)
        release.change(self.desk, 1, lambda x: {"tail": [replaced.replace("[redacted]", signature)],
                                                "watch": "echo watch", "watch_run": {
                                                    "state": "failed", "exit": 1,
                                                    "tail": [replaced.replace("[redacted]", signature)]}})
        [row] = release.page_rows(self.desk, self.desk.settings())
        self.assertEqual(row["tail"], [replaced])
        self.assertEqual(row["watch_run"]["tail"], [replaced])
        shown_old = self.hansa("release", "--show", "1")
        self.assertIn(replaced, shown_old)
        self.assertNotIn(signature, shown_old)

    def test_release_show_void_and_stopped_keep_details_and_output(self):
        from hansa import release
        self.with_targets(push="echo release-output")
        for state in ("void", "stopped"):
            with self.subTest(state=state):
                self.hansa("release", "a", "push", "show closed request")
                r = release.releases(self.desk)[-1]
                if state == "void":
                    release.void(self.desk, r["id"], "commit moved")
                else:
                    self.hansa("release", "--stop", str(r["id"]), "hold this back")
                release.change(self.desk, r["id"], lambda x: {"tail": ["retained output"]})
                shown = self.hansa("release", "--show", str(r["id"]))
                for text in (r["commit"], "command: echo release-output", "show closed request",
                             "| retained output", "commit moved" if state == "void" else "hold this back"):
                    self.assertIn(text, shown)
                listed = self.hansa("release")
                self.assertNotIn("command:", listed)
                self.assertNotIn("retained output", listed)

    def test_release_show_and_list_write_output_escapes_as_text(self):
        self.with_targets(push="printf 'start\\033[31mred\\033[0m end\\n'")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        for text in (self.hansa("release", "--show", "1"), self.hansa("release")):
            self.assertIn("| start\\x1b[31mred\\x1b[0m end", text)
            self.assertNotIn("\x1b", text)

    def test_release_show_and_list_keep_a_middle_dot_in_output_tails_as_written(self):
        self.with_targets(push="printf 'a · b\\n'")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        for text in (self.hansa("release", "--show", "1"), self.hansa("release")):
            self.assertIn("| a · b", text)
            self.assertNotIn('| "a - b"', text)

    def test_release_show_and_list_write_a_watch_tail_as_written(self):
        self.hansa("lane", "target", "a", "push", "true", "--watch",
                   "printf 'watch · \\033[31mred\\033[0m\\n'")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.assertEqual(self.settle_watch(d, 1)["state"], "passed")
        for text in (self.hansa("release", "--show", "1"), self.hansa("release")):
            self.assertIn("| watch · \\x1b[31mred\\x1b[0m", text)
            self.assertNotIn("\x1b", text)

    def test_release_direct_commit_subject_writes_escapes_as_text(self):
        self.with_targets(push="true")
        direct = self.changelog_commit("Direct \x1b[31mred\x1b[0m change", self.git_out("rev-parse", "HEAD"))
        self.git_out("update-ref", "refs/heads/main", direct)
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        for text in (self.hansa("release", "--show", "1"), self.hansa("release")):
            self.assertIn(f"  {direct[:10]} Direct \\x1b[31mred\\x1b[0m change", text)
            self.assertNotIn("\x1b", text)

    def test_release_show_and_list_outside_warning_only_while_waiting(self):
        from hansa import release
        script = self.tmp / "release.sh"
        script.write_text("true\n")
        self.with_targets(push=f"sh {script}")
        self.hansa("release", "a", "push")
        for state in ("waiting", "approved", "starting", "running", "done", "failed", "void", "stopped", "forbidden"):
            with self.subTest(state=state):
                release.change(self.desk, 1, lambda x: {"state": state})
                shown = self.hansa("release", "--show", "1")
                self.assertIn(f"command: sh {script}", shown)
                listed = self.hansa("release")
                for text in (shown, listed):
                    if state == "waiting":
                        self.assertIn("outside file:", text)
                    else:
                        self.assertNotIn("outside file:", text)

    def test_failed_release_list_and_post_point_to_show_and_keep_five_lines(self):
        self.with_targets(push='seq 1 20; echo "ERROR: disk full"; seq 1 6 | sed "s/^/cleanup /"; exit 3')
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        self.settle_release(Dispatcher(self.desk), 1)
        [heard] = notify.items_for(self.desk, self.events("release_ended"), {"key": "k", "session": None})
        self.assertIn(' · last lines "cleanup 2" | "cleanup 3" | "cleanup 4" | "cleanup 5" | "cleanup 6" · ',
                      heard["line"])
        for shown in (self.hansa("release"), heard["line"]):
            self.assertIn("cleanup 2", shown)
            self.assertIn("cleanup 6", shown)
            self.assertNotIn("| ERROR: disk full", shown)
            self.assertIn("hansa release --show 1", shown)

    def test_release_show_waiting_void_and_running_with_output_so_far(self):
        from hansa import release
        go, ready = self.tmp / "show-go", self.tmp / "show-ready"
        self.with_targets(push=f'echo principal-only; seq 1 20; touch {ready}; '
                               f'while [ ! -f {go} ]; do sleep 0.1; done')
        self.hansa("release", "a", "push", "show progress")
        for state in ("waiting", "void"):
            if state == "void":
                release.void(self.desk, 1, "commit moved")
            r = release.get(self.desk, 1)
            shown = self.hansa("release", "--show", "1")
            self.assertIn(release.line(self.desk, r), shown)
            self.assertIn("show progress", shown)
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        d = Dispatcher(self.desk)
        try:
            d.tick()
            self.soon(ready.exists, timeout=30)
            shown = self.hansa("release", "--show", "2")
            self.assertIn(release.line(self.desk, release.get(self.desk, 2)), shown)
            self.assertEqual([x.strip() for x in shown.splitlines() if x.strip().startswith("|")],
                             [f"| {i}" for i in range(6, 21)])
            self.assertNotIn("| principal-only", shown)
        finally:
            go.touch()
            self.settle_release(d, 2)

    def test_release_show_done_with_running_then_ended_watch_keeps_both_tails(self):
        from hansa import release
        go, ready = self.tmp / "show-go", self.tmp / "show-ready"
        self.desk.write_key("demo", "sk-demo-show-watch")
        os.environ["SHOW_KEY"] = "sk-demo-show-watch"
        self.hansa("lane", "target", "a", "push", "echo release-output", "--watch",
                   f'echo principal-only; seq 1 20; echo "$SHOW_KEY"; touch {ready}; '
                   f'while [ ! -f {go} ]; do sleep 0.1; done; exit 7')
        self.tick_targets("push")
        self.hansa("release", "a", "push", "watch progress")
        d = Dispatcher(self.desk)
        try:
            r = self.settle_release(d, 1)
            self.soon(ready.exists, timeout=30)
            shown = self.hansa("release", "--show", "1")
            for text in ("done", "exit 0", r["commit"], "release-output", "watch running", "[key of demo]"):
                self.assertIn(text, shown)
            self.assertNotIn("| principal-only", shown)
            self.assertNotIn("sk-demo-show-watch", shown)
        finally:
            go.touch()
            w = self.settle_watch(d, 1)
        shown = self.hansa("release", "--show", "1")
        for text in ("release-output", "watch failed", "exit 7", *w["tail"]):
            self.assertIn(text, shown)
        self.assertNotIn("| principal-only", shown)
        self.assertNotIn("sk-demo-show-watch", shown)

    def test_release_show_refuses_unknown_id_and_invalid_forms(self):
        self.assertIn("there is no release #9", self.refused("release", "--show", "9"))
        for args in (("--show", "wrong"), ("--show", "1", "a"), ("--show", "1", "--stop", "1"),
                     ("--show", "1", "--direct", "why")):
            with self.subTest(args=args):
                self.refused("release", *args)

    def test_release_stop_refuses_ended_watch_or_no_watch(self):
        self.hansa("lane", "target", "a", "push", "true", "--watch", "true")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        self.settle_watch(Dispatcher(self.desk), 1)
        self.assertIn("already ended: it is done", self.refused("release", "--stop", "1"))
        self.hansa("lane", "target", "a", "push", "--watch", "none")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        self.settle_release(Dispatcher(self.desk), 2)
        self.assertIn("already ended: it is done", self.refused("release", "--stop", "2"))

    def test_release_stop_open_watch_before_launch_never_starts_it(self):
        from hansa import release
        self.hansa("lane", "target", "a", "push", "true", "--watch", "echo watched")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(release, "_watch_tick"):
            self.settle_release(d, 1)
        self.hansa("release", "--stop", "1", "CI is stuck")
        with unittest.mock.patch.object(release, "_start_watch") as start, \
                unittest.mock.patch.object(release, "pids_with_arg") as lookup:
            Dispatcher(self.desk).tick()
        start.assert_not_called()
        lookup.assert_not_called()
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["watch_run"]["state"]), ("done", "stopped"))

    def test_release_watch_stop_after_command_ended_records_its_real_end(self):
        from hansa import release
        for rid, (code, restarted) in enumerate(((0, False), (7, False), (0, True), (7, True)), 1):
            with self.subTest(code=code, restarted=restarted):
                self.hansa("lane", "target", "a", "push", "true", "--watch", f"echo watched; exit {code}")
                self.tick_targets("push")
                self.hansa("release", "a", "push")
                old = Dispatcher(self.desk)
                try:
                    self.settle_release(old, rid)
                    self.soon(lambda: (release.log_dir(self.desk) / f"{rid}.watch.exit").exists(), timeout=30)
                    with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}):
                        self.hansa("release", "--stop", str(rid), "too late")
                    d = Dispatcher(self.desk) if restarted else old
                    w = self.settle_watch(d, rid)
                    self.assertEqual((w["state"], w["exit"]), ("passed" if code == 0 else "failed", code))
                    self.assertTrue(w.get("stop_late"))
                    self.assertEqual((w["stopped_by"], w["stop_reason"], w["tail"]),
                                     ("coordinator", "too late", ["watched"]))
                    self.assertEqual(release.get(self.desk, rid)["state"], "done")
                    self.assertIsNone(w.get("termed"))
                    for shown in (self.hansa("release"), self.hansa("release", "--show", str(rid))):
                        self.assertIn("watch passed" if code == 0 else "watch failed (exit 7)", shown)
                        self.assertIn("came after its command had ended", shown)
                        self.assertNotIn("watch stopping", shown)
                    row = next(r for r in views.status(self.desk)["releases"] if r["id"] == rid)
                    self.assertIn("came after its command had ended", row["watch_what"])
                    self.assertIn("命令已经结束", row["watch_what_zh"])
                    ev = next(e for e in self.events("release_watch_ended") if e["id"] == rid)
                    self.assertTrue(ev.get("stop_late"))
                    [heard] = notify.items_for(self.desk, [ev], {"key": "k", "session": None})
                    self.assertIn("came after its command had ended", heard["line"])
                    self.assertNotIn("watch stopping", heard["line"])
                    Dispatcher(self.desk).tick()
                    self.assertEqual(release.get(self.desk, rid)["watch_run"], w)
                finally:
                    for proc in old.release_watch_procs.values():
                        proc.wait(timeout=30)

    def test_release_watch_passes_and_posts_its_own_result(self):
        from hansa import release
        self.hansa("lane", "target", "a", "push", "true", "--watch", "echo watching; exit 0")
        self.tick_targets("push")
        p, sock = self.session()
        with self.in_session(p, sock):
            self.hansa("release", "a", "push")
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        watch = self.settle_watch(d, 1)
        self.assertEqual((watch["state"], watch["exit"]), ("passed", 0))
        self.assertIn("watch passed", self.hansa("release"))
        [row] = views.status(self.desk)["releases"]
        self.assertEqual(row["watch"], "echo watching; exit 0")
        self.assertIn("passed", row["watch_what"])
        [heard] = notify.items_for(self.desk, self.events("release_watch_ended"), {"key": "k", "session": {
            "pid": p.pid, "start": notify.proc_start(p.pid)}})
        self.assertIn("release #1", heard["line"])
        self.assertIn("watch passed", heard["line"])

    def test_release_without_watch_keeps_its_command_result(self):
        from hansa import release
        self.with_targets(push="true")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        d = Dispatcher(self.desk)
        r = self.settle_release(d, 1)
        self.assertEqual((r["state"], r["exit"]), ("done", 0))
        self.assertNotIn("watch_run", r)
        self.assertEqual(d.release_watch_procs, {})
        self.assertEqual(self.events("release_watch_ended"), [])

    def test_release_watch_failure_redacts_keys_and_limits_last_lines(self):
        from hansa import release
        key = "sk-demo-watch-123456"
        self.desk.write_key("demo", key)
        os.environ["WATCH_KEY"] = key
        signature = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        os.environ["WATCH_URL"] = f"GET https://s.invalid/a?X-Amz-Signature={signature}&X-Amz-Credential=DEMO"
        self.hansa("lane", "target", "a", "push", "true", "--watch",
                   'i=0; while [ "$i" -lt 30 ]; do echo line-$i; i=$((i+1)); done; '
                   'echo "$WATCH_KEY"; echo "$WATCH_URL"; exit 7')
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        w = self.settle_watch(Dispatcher(self.desk), 1)
        self.assertEqual((w["state"], w["exit"], len(w["tail"])), ("failed", 7, release.TAIL))
        replaced = "GET https://s.invalid/a?X-Amz-Signature=[redacted]&X-Amz-Credential=DEMO"
        self.assertEqual(w["tail"][-2:], ["[key of demo]", replaced])
        self.assertIn(replaced, (release.log_dir(self.desk) / "1.watch.log").read_text())
        self.assertIn(replaced, self.hansa("release", "--show", "1"))
        [heard] = notify.items_for(self.desk, self.events("release_watch_ended"), {"key": "k", "session": None})
        [row] = views.status(self.desk)["releases"]
        log = (release.log_dir(self.desk) / "1.watch.log").read_text()
        shown = heard["line"] + self.hansa("release") + self.hansa("release", "--show", "1") + json.dumps(row) + log
        self.assertNotIn(key, shown)
        self.assertNotIn(signature, shown)
        self.assertIn(replaced, heard["line"])
        self.assertIn("watch failed (exit 7)", heard["line"])
        self.assertTrue(heard["line"].endswith(' · last lines "line-27" | "line-28" | "line-29" | "[key of demo]" | '
                                               f'"{replaced}"'))
        self.assertNotIn("line-25", heard["line"])
        self.assertIn("[key of demo]", shown)

    def test_unsuccessful_void_and_stopped_releases_never_watch(self):
        from hansa import release
        out, go = self.tmp / "watched", self.tmp / "release-go"
        d = Dispatcher(self.desk)
        for rid, ending in enumerate(("failed", "void", "stopped"), 1):
            with self.subTest(ending=ending):
                command = "exit 9" if ending == "failed" else f"while [ ! -f {go} ]; do sleep 0.1; done"
                self.hansa("lane", "target", "a", "push", command, "--watch", f"echo watched >> {out}")
                self.tick_targets("push")
                self.hansa("release", "a", "push")
                if ending == "void":
                    self.hansa("lane", "target", "a", "push", "false")
                    self.tick_targets("push")
                elif ending == "stopped":
                    d.tick()
                    release.stop_release(self.desk, rid, by="page")
                r = self.settle_release(d, rid)
                self.assertEqual(r["state"], ending)
                self.assertNotIn("watch_run", r)
                self.assertFalse(out.exists())
        self.assertEqual(self.events("release_watch_ended"), [])

    def test_release_watch_timeout_stops_its_process_group_at_its_own_limit(self):
        from hansa import release, run
        child = self.tmp / "watch-child"
        self.hansa("lane", "target", "a", "push", "true", "--minutes", "1", "--watch",
                   f"sleep 120 & echo $! > {child}; wait")
        d = Dispatcher(self.desk)
        for rid, limit in ((1, 90), (2, 1)):
            with self.subTest(limit=limit):
                if rid == 2:
                    child.unlink()
                    self.hansa("lane", "target", "a", "push", "--watch-minutes", "1")
                self.tick_targets("push")
                self.hansa("release", "a", "push")
                self.settle_release(d, rid)
                self.soon(lambda: child.exists() and child.read_text().strip())
                pid = int(child.read_text())
                group = release.get(self.desk, rid)["watch_run"]["pid"]
                # The release's one-minute limit must not govern the watch's default 90 minutes.
                release._watch_change(self.desk, rid, {"started": time.time() - 61})
                if limit == 90:
                    d.tick()
                    self.assertEqual(release.get(self.desk, rid)["watch_run"]["state"], "running")
                release._watch_change(self.desk, rid, {"started": time.time() - limit * 60 - 1})
                w = self.settle_watch(d, rid)
                self.assertEqual(w["state"], "timed_out")
                self.assertFalse(run.group_running(group))
                self.assertTrue(not run.alive(pid) or run._state(pid) == "Z")
                self.assertIn("watch timed out", self.hansa("release"))
                [row] = [r for r in views.status(self.desk)["releases"] if r["id"] == rid]
                self.assertIn("timed out", row["watch_what"])
        heard = notify.items_for(self.desk, self.events("release_watch_ended"), {"key": "k", "session": None})
        self.assertEqual(len(heard), 2)
        self.assertTrue(all("watch timed out" in x["line"] for x in heard))
        self.assertEqual(self.checkouts(), [])

    def test_release_watches_leave_merges_and_later_releases_free_and_keep_their_own_commits(self):
        from hansa import release
        go, seen = self.tmp / "watch-go", self.tmp / "watch-seen"
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.hansa("lane", "target", "a", "push", "true", "--watch",
                   f'echo "$HANSA_RELEASE:$HANSA_RELEASE_COMMIT:$(git rev-parse HEAD)" >> {seen}; '
                   f'while [ ! -f {go} ]; do sleep 0.1; done')
        self.tick_targets("push")
        try:
            self.hansa("release", "a", "push")
            self.settle_release(d, 1)
            self.soon(lambda: seen.exists() and len(seen.read_text().splitlines()) == 1)
            self.assertIsNone(release.running_on(self.desk, self.repo))
            self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
            self.hansa("release", "a", "push")
            self.assertEqual(self.settle_release(d, 2)["state"], "done")
            self.soon(lambda: len(seen.read_text().splitlines()) == 2)
            for rid in (1, 2):
                r = release.get(self.desk, rid)
                self.assertEqual(r["watch_run"]["state"], "running")
                self.assertIn(f"{rid}:{r['commit']}:{r['commit']}", seen.read_text())
            self.assertNotEqual(release.get(self.desk, 1)["commit"], release.get(self.desk, 2)["commit"])
        finally:
            go.touch()
            for r in release.releases(self.desk):
                if release.watch_open(r):
                    self.settle_watch(d, r["id"])
        heard = notify.items_for(self.desk, self.events("release_watch_ended"), {"key": "k", "session": None})
        self.assertCountEqual([x["key"] for x in heard], [["release-watch", 1], ["release-watch", 2]])
        self.assertTrue(all("watch passed" in x["line"] for x in heard))
        self.assertEqual(self.checkouts(), [])

    def test_release_watch_recovers_an_unrecorded_launch_in_the_same_working_folder(self):
        from hansa import release
        go, attempts = self.tmp / "watch-go", self.tmp / "attempts"
        self.fixed_target("push", "echo built > built.txt")
        self.hansa("lane", "target", "a", "push", "--watch",
                   f"test -f built.txt || exit 8; echo start >> {attempts}; while [ ! -f {go} ]; do sleep 0.1; done")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        # restarted.tick() below (and settle_watch's ticks in the finally) look for the unrecorded watch through
        # the process list (release._watch_tick), which raises CannotLook out of the tick: skip before anything starts.
        why = processes_refused()
        if why:
            skip_in_sandbox(self, why, *NEED_PROCESSES)
        old, restarted = Dispatcher(self.desk), Dispatcher(self.desk)
        try:
            self.settle_release(old, 1)
            self.soon(lambda: attempts.exists() and len(attempts.read_text().splitlines()) == 1)
            release._watch_change(self.desk, 1, {"state": "starting", "pid": None, "pid_start": ""})
            restarted.tick()
            self.soon(lambda: len(attempts.read_text().splitlines()) == 2)
        finally:
            go.touch()
            w = self.settle_watch(restarted, 1)
            for proc in old.release_watch_procs.values():
                proc.wait(timeout=30)
        self.assertEqual(w["state"], "passed")
        self.assertEqual(len(self.events("release_watch_ended")), 1)

    def test_release_watch_start_failure_does_not_hold_another_release(self):
        from hansa import release
        self.hansa("lane", "target", "a", "push", "true", "--watch", "true")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(release, "_start_watch", side_effect=OSError("cannot launch watch")):
            self.assertEqual(self.settle_watch(d, 1)["state"], "failed")
        self.hansa("release", "a", "push")
        self.assertEqual(self.settle_watch(d, 2)["state"], "passed")
        [heard] = notify.items_for(self.desk, self.events("release_watch_ended")[:1], {"key": "k", "session": None})
        self.assertIn("watch could not start", heard["line"])
        self.assertEqual(self.checkouts(), [])

    def test_release_watch_logs_use_release_retention_limits(self):
        from hansa import disk, release
        at = time.time()
        big = b"watch output\n" * 60000
        folder = release.log_dir(self.desk)
        folder.mkdir()
        rs = [{"id": rid, "state": "done", "ended": at - 40 * 86400,
               "watch_run": {"state": state, "ended": at - days * 86400}}
              for rid, state, days in ((1, "passed", 31), (2, "failed", 31), (3, "timed_out", 31),
                                       (4, "passed", 29), (5, "running", 31),
                                       (6, "stopped", 31), (7, "stopped", 29))]
        release._write(self.desk, rs)
        for r in rs:
            (folder / f"{r['id']}.watch.log").write_bytes(big)
        disk.trim(self.desk, at)
        for r in rs:
            data = (folder / f"{r['id']}.watch.log").read_bytes()
            if r["id"] in (1, 2, 3, 6):
                header, tail = data.split(b"\n", 1)
                self.assertTrue(header.startswith(b"[hansa trimmed"))
                self.assertLessEqual(len(tail), disk.TRIM_KEEP)
                self.assertTrue(big.endswith(tail))
            else:
                self.assertEqual(data, big)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_release_watch_page_shows_the_approved_command_and_result_in_both_languages(self):
        from hansa import release, web
        command = "echo 'CI <&> result'; exit 7"
        self.hansa("lane", "target", "a", "push", "true", "--watch", command)
        self.hansa("release", "a", "push")
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        for state in ("waiting", "failed"):
            if state == "failed":
                r = release.get(self.desk, 1)
                self.assertTrue(release.answer(self.desk, 1, True, commit=r["commit"], command=r["command"])["ok"])
                self.settle_watch(Dispatcher(self.desk), 1)
            given = {"/api/settings": public_settings(self.desk), "/api/status": views.status(self.desk), "/api/events": []}
            for language in ("en", "zh"):
                with self.subTest(state=state, language=language):
                    result = subprocess.run(["node", str(harness), str(web.UI), "release-tick-details", language],
                                            input=json.dumps(given), capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    page = json.loads(result.stdout)
                    self.assertIn(command, page["status"])
                    self.assertIn("--watch: " + command, page["rows"][0]["text"])
                    if state == "failed":
                        self.assertIn("watch failed (exit 7)" if language == "en" else "发布监测失败 (exit 7)", page["status"])
                        self.assertIn("CI <&> result", page["status"])

    def test_release_watch_changes_void_waiting_releases_and_invalidate_ticks(self):
        from hansa import release
        self.with_targets(push="true")
        for rid, watch in enumerate(("echo first", "echo second", "none"), 1):
            with self.subTest(watch=watch):
                self.hansa("release", "a", "push")
                r = release.get(self.desk, rid)
                self.assertEqual(r["state"], "waiting")
                self.tick_targets("push")
                self.hansa("lane", "target", "a", "push", "--watch", watch)
                self.assertFalse(release.lane_listed(self.desk.settings(), "a", "push"))
                [row] = views.status(self.desk)["releases"][:1]
                self.assertIn("watch command changed", row["moved"])
                self.assertFalse(release.answer(self.desk, rid, True, commit=r["commit"], command=r["command"])["ok"])
                self.assertEqual(release.get(self.desk, rid)["state"], "void")
                self.assertIn("watch command changed", release.get(self.desk, rid)["void"])
                self.page_save(lambda s: s.update(releases_without_asking=[]))
        self.assertNotIn("watch", self.desk.settings()["lanes"]["a"]["targets"]["push"])

    def test_release_watch_settings_limits_keys_and_environment(self):
        from hansa import release
        env = self.tmp / "watch-env"
        self.fixed_target("push", 'echo built > built.txt')
        self.hansa("lane", "target", "a", "push", "--watch", f"test -f built.txt && env > {env}")
        self.tick_targets("push")
        self.hansa("lane", "target", "a", "push", "--watch-minutes", "17")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "push"))
        self.assertIn("watch:", self.hansa("lane", "target", "a"))
        self.assertIn("17 min", self.hansa("explain", "lane", "a"))
        key = "sk-watch-settings-123456"
        self.desk.write_key("demo", key)
        before = self.desk.settings_path.read_bytes()
        for args in (("--watch", "echo " + key), ("--watch", " "), ("--watch", "x" * 1001),
                     ("--watch-minutes", "0"), ("--watch-minutes", "1441"), ("--watch-minutes", "nope")):
            with self.subTest(args=args):
                self.assertIn("hansa:", self.refused("lane", "target", "a", "push", *args))
                self.assertEqual(self.desk.settings_path.read_bytes(), before)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"LANE_ONLY_VAR": "from-lane"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("release", "a", "push")
        with unittest.mock.patch.dict(os.environ, {"HANSA_OWN_VAR": "from-hansa", "HANSA_TASK": "t99"}):
            w = self.settle_watch(Dispatcher(self.desk), 1)
        self.assertEqual(w["state"], "passed")
        seen = dict(x.split("=", 1) for x in env.read_text().splitlines() if "=" in x)
        self.assertEqual(seen["HANSA_OWN_VAR"], "from-hansa")
        self.assertEqual(seen["HANSA_RELEASE_COMMIT"], release.get(self.desk, 1)["commit"])
        self.assertNotIn("LANE_ONLY_VAR", seen)
        self.assertNotIn("HANSA_TASK", seen)
        self.assertEqual(Path(seen["PWD"]).resolve(), release.checkout_dir(self.desk, 1).resolve())
        self.assertEqual(self.checkouts(), [])

    def test_target_about_changes_only_the_description_and_keeps_the_tick(self):
        from hansa import release
        about = "install on the test server; nothing goes outside"
        self.hansa("lane", "target", "a", "test", "true", "--minutes", "17", "--fixed", "--about", about)
        self.assertIn(about, self.hansa("lane", "target", "a"))
        self.tick_targets("test")
        before = self.desk.settings()
        target = before["lanes"]["a"]["targets"]["test"]
        for description in ("仅安装到测试服务器；不发到外面", "x" * 120, "none"):
            with self.subTest(description=description):
                count = len(self.events("lane_set"))
                self.hansa("lane", "target", "a", "test", "--about", description)
                saved = self.desk.settings()
                expected = {k: v for k, v in target.items() if k != "about"}
                if description != "none":
                    expected["about"] = description
                    self.assertIn(description, self.hansa("lane", "target", "a"))
                self.assertEqual(saved["lanes"]["a"]["targets"]["test"], expected)
                self.assertEqual(saved["releases_without_asking"], before["releases_without_asking"])
                self.assertTrue(release.lane_listed(saved, "a", "test"))
                self.assertEqual(len(self.events("lane_set")), count + 1)
                self.assertEqual(self.events("lane_set")[-1]["target"], "test")
        self.hansa("release", "a", "test")
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")
        self.assertIn("--about", self.hansa("help", "release-flow"))
        helped = io.StringIO()
        with contextlib.redirect_stdout(helped), self.assertRaises(SystemExit) as exited:
            main(["lane", "target", "--help"])
        self.assertEqual(exited.exception.code, 0)
        help_text = " ".join(helped.getvalue().split())
        for words in ("--about", "120 characters", "keeps the principal's tick", "none"):
            self.assertIn(words, help_text)

    def test_target_about_refuses_long_or_multiline_text_without_changes(self):
        self.with_targets(test="true")
        self.tick_targets("test")
        before, events = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
        for bad in ("x" * 121, "one\ntwo", "one\rtwo", "one\u2028two", "one\u2029two"):
            with self.subTest(bad=bad):
                said = self.refused("lane", "target", "a", "test", "false", "--minutes", "19", "--about", bad)
                self.assertIn("about must be one line", said)
                self.assertIn("120 characters", said)
                self.assertEqual(self.desk.settings_path.read_bytes(), before)
                self.assertEqual(self.desk.events_path.read_bytes(), events)
        self.assertIn("--about", self.refused("lane", "target", "a", "test", "none", "--about", "words"))
        for bad in (None, 12, [], {}):
            with self.subTest(bad=bad):
                s = self.desk.settings()
                s["lanes"]["a"]["targets"]["test"]["about"] = bad
                self.assertTrue(any("about must be one line" in p for p in self.desk.save_settings(s)))
                self.assertEqual(self.desk.settings_path.read_bytes(), before)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_release_ticks_say_a_missing_description_and_the_last_release_in_both_languages(self):
        from hansa import web
        told = self.hansa("lane", "target", "a", "push", "true")
        self.assertIn("hansa lane target a push --about", told)
        told = self.hansa("lane", "target", "a", "test", "true", "--about", "install on the test server")
        self.assertNotIn("--about \"<text>\"", told)
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        given = {"/api/settings": public_settings(self.desk), "/api/status": views.status(self.desk), "/api/events": []}
        for language, missing, last, never in (
                ("en", "No description yet: the coordinator can add one with hansa lane target a push --about",
                 "Last release: ", "Never released"),
                ("zh", "还没有说明：协调员可以用 hansa lane target a push --about 加上", "上次发布：", "还没发布过")):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(web.UI), "release-tick-details", language],
                                        input=json.dumps(given), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                rows = {r["target"]: r["lines"] for r in json.loads(result.stdout)["rows"]}
                self.assertEqual(rows["push"][1], missing)
                self.assertTrue(rows["push"][2].startswith(last), rows["push"])
                self.assertTrue(rows["push"][2].endswith("done" if language == "en" else "已完成"), rows["push"])
                self.assertEqual(rows["test"][1:3], ["install on the test server", never])

    def test_an_old_settings_file_with_one_release_command_and_an_old_entry_works_unchanged(self):
        from hansa import release
        out = self.tmp / "ran.txt"
        s = self.desk.settings()
        s["lanes"]["a"]["release"] = f"echo x >> {out}"
        # as a page before targets saved it, with where it sends (a tick without it lapses for that alone)
        s["releases_without_asking"] = [{"lane": "a", "repo": str(self.repo.resolve()), "base": "main",
                                         "release": f"echo x >> {out}", **push_record(self.repo, "main")}]
        self.desk.settings_path.write_text(json.dumps(s))
        saved = self.desk.settings_path.read_bytes()
        events = self.desk.events_path.read_bytes()
        self.assertEqual(public_settings(self.desk)["problems"], [])
        self.assertEqual(public_settings(self.desk)["release_unmatched"], [])
        self.assertEqual(self.desk.settings_path.read_bytes(), saved)
        self.assertEqual(self.desk.events_path.read_bytes(), events)
        told = self.hansa("release", "a", "first cut")
        self.assertIn("lane a target default is on the principal's list of releases without asking", told)
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["target"], r["note"]), ("approved", "default", "first cut"))
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        self.assertEqual(out.read_text(), "x\n")
        self.assertIn("#1 lane a target default at", self.hansa("release"))
        self.assertIn("default: echo x", self.hansa("explain", "lane", "a"))
        self.assertIn("default: echo x", self.hansa("lane", "target", "a"))
        # A successful request recorded before targets had names still sets the starting commit.
        release.change(self.desk, 1, lambda x: {"target": None})
        self.commit_in_repo("b.txt", "b\n")
        self.hansa("release", "a")
        request = release.get(self.desk, 2)
        self.assertEqual((request["previous_release"], request["since_release"], request["count"]), (1, 1, 1))
        # the entry is left as it was saved
        self.assertEqual(self.desk.settings()["releases_without_asking"][0].get("release"), f"echo x >> {out}")

    def test_release_migration_moves_the_unnamed_tick_and_keeps_old_requests_working(self):
        from hansa import release
        from hansa.desk import listed_key
        s = self.desk.settings()
        command = "true"
        s["lanes"]["a"].update(release=command, max_turns=300)
        # with where it sends, as hansa records it now: a tick without it lapses for that reason alone
        old_tick = {"lane": "a", "target": "", "repo": str(self.repo.resolve()), "base": "main",
                    "command": command, "after": "", **push_record(self.repo, "main")}
        s["releases_without_asking"] = [old_tick]
        self.desk.settings_path.write_text(json.dumps(s))
        before = self.desk.settings_path.read_bytes()
        migrated = self.desk.settings()
        self.assertEqual(migrated["lanes"]["a"]["targets"], {"default": {"command": command}})
        self.assertNotIn("release", migrated["lanes"]["a"])
        [tick] = migrated["releases_without_asking"]
        self.assertEqual(tick, {**old_tick, "target": "default"})
        self.assertEqual(listed_key(tick), ("a", "default"))
        self.assertTrue(release.lane_listed(migrated, "a", "default"))
        self.assertEqual(self.desk.settings_path.read_bytes(), before)
        self.hansa("release", "a")
        # A release already waiting in an older desk has no target name. It must still apply and run.
        release.change(self.desk, 1, lambda r: {"target": ""})
        self.assertEqual(release.stale(self.desk, self.desk.settings(), release.get(self.desk, 1)), "")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        self.hansa("lane", "target", "a", "prod", "true")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "default"))
        self.assertEqual(self.desk.settings()["lanes"]["a"]["max_turns"], 300)

    def test_an_old_unnamed_tick_never_covers_an_existing_default_target(self):
        from hansa import release
        for target in ({}, {"target": ""}):
            with self.subTest(target=target):
                s = self.desk.settings()
                s["lanes"]["a"]["targets"] = {"default": {"command": "true"}, "prod": {"command": "false"}}
                tick = {"lane": "a", "repo": str(self.repo.resolve()), "base": "main", "command": "true", **target}
                s["releases_without_asking"] = [tick]
                self.desk.settings_path.write_text(json.dumps(s))
                before = self.desk.settings_path.read_bytes()
                loaded = self.desk.settings()
                self.assertFalse(release.lane_listed(loaded, "a", "default"))
                self.assertEqual(loaded["releases_without_asking"], [tick])
                [unmatched] = public_settings(self.desk)["release_unmatched"]
                self.assertEqual((unmatched["lane"], unmatched["target"], unmatched["gone"], unmatched["was"]),
                                 ("a", "", True, "true"))
                self.assertEqual(self.desk.settings_path.read_bytes(), before)
                self.assertIn("waits for the principal's yes", self.hansa("release", "a", "default"))
                self.assertEqual(release.releases(self.desk)[-1]["state"], "waiting")
                self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["nowhere"])),
                                 {"ok": True, "problems": []})
                self.assertFalse(release.lane_listed(self.desk.settings(), "a", "default"))

    def test_release_migration_moves_only_a_tick_for_its_own_command(self):
        from hansa import release
        for entry in ({"command": "false"}, {"release": "false"}, {}):
            with self.subTest(entry=entry):
                s = self.desk.settings()
                s["lanes"]["a"].pop("targets", None)
                s["lanes"]["a"]["release"] = "true"
                tick = {"lane": "a", "repo": str(self.repo.resolve()), "base": "main", **entry}
                s["releases_without_asking"] = [tick]
                self.desk.settings_path.write_text(json.dumps(s))
                loaded = self.desk.settings()
                self.assertEqual(loaded["lanes"]["a"]["targets"], {"default": {"command": "true"}})
                self.assertEqual(loaded["releases_without_asking"], [tick])
                self.assertFalse(release.lane_listed(loaded, "a", "default"))
                self.assertEqual(len(public_settings(self.desk)["release_unmatched"]), 1)
                # A later matching command does not turn this unmatched old entry into a new tick.
                self.hansa("lane", "target", "a", "default", "false")
                self.assertFalse(release.lane_listed(self.desk.settings(), "a", "default"))

    def test_release_migration_keeps_other_named_targets_and_their_ticks(self):
        from hansa import release
        s = self.desk.settings()
        s["lanes"]["a"].update(release="true", targets={"prod": {"command": "false"}})
        # with where it sends, as hansa records it now: a tick without it lapses for that reason alone
        old_tick = {"lane": "a", "repo": str(self.repo.resolve()), "base": "main", "command": "true",
                    **push_record(self.repo, "main")}
        named_tick = {**old_tick, "target": "prod", "command": "false"}
        s["releases_without_asking"] = [old_tick, named_tick]
        self.desk.settings_path.write_text(json.dumps(s))
        before = self.desk.settings_path.read_bytes()
        loaded = self.desk.settings()
        self.assertEqual(loaded["lanes"]["a"]["targets"], {"prod": {"command": "false"}, "default": {"command": "true"}})
        self.assertNotIn("release", loaded["lanes"]["a"])
        self.assertEqual(loaded["releases_without_asking"], [{**old_tick, "target": "default"}, named_tick])
        self.assertTrue(release.lane_listed(loaded, "a", "default"))
        self.assertTrue(release.lane_listed(loaded, "a", "prod"))
        self.assertEqual(public_settings(self.desk)["problems"], [])
        self.assertEqual(self.desk.settings_path.read_bytes(), before)

    def test_the_page_taking_entries_back_in_does_not_turn_an_unnamed_tick_into_default(self):
        from hansa import release
        self.with_targets(default="true", prod="false")
        old_tick = {"lane": "a", "repo": str(self.repo.resolve()), "base": "main", "command": "true"}
        named_tick = {**old_tick, "target": "prod"}  # its command has changed, so the page offers the button
        s = self.desk.settings()
        s["releases_without_asking"] = [old_tick, named_tick]
        self.desk.settings_path.write_text(json.dumps(s))
        self.assertEqual(len(public_settings(self.desk)["release_unmatched"]), 2)
        # The button sends each entry as a fresh {lane, target}, keeping the old unnamed entry unnamed.
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=[
            {"lane": "a", "target": ""}, {"lane": "a", "target": "prod"}])), {"ok": True, "problems": []})
        loaded = self.desk.settings()
        self.assertFalse(release.lane_listed(loaded, "a", "default"))
        self.assertTrue(release.lane_listed(loaded, "a", "prod"))
        [unmatched] = public_settings(self.desk)["release_unmatched"]
        self.assertEqual((unmatched["lane"], unmatched["target"], unmatched["gone"]), ("a", "", True))

    def test_an_old_unnamed_tick_does_not_cover_default_when_both_release_forms_are_saved(self):
        from hansa import release
        for target in ({}, {"target": ""}):
            with self.subTest(target=target):
                s = self.desk.settings()
                s["lanes"]["a"].update(release="true", targets={"default": {"command": "true"}})
                tick = {"lane": "a", "repo": str(self.repo.resolve()), "base": "main", "command": "true", **target}
                s["releases_without_asking"] = [tick]
                self.desk.settings_path.write_text(json.dumps(s))
                loaded = self.desk.settings()
                self.assertFalse(release.lane_listed(loaded, "a", "default"))
                self.assertEqual(loaded["releases_without_asking"], [tick])
                self.assertEqual(len(public_settings(self.desk)["release_unmatched"]), 1)

    def test_adding_default_does_not_revive_an_old_unnamed_tick_without_a_release(self):
        from hansa import release
        for target in ({}, {"target": ""}):
            with self.subTest(target=target):
                s = self.desk.settings()
                s["lanes"]["a"].pop("targets", None)
                tick = {"lane": "a", "repo": str(self.repo.resolve()), "base": "main", "command": "true", **target}
                s["releases_without_asking"] = [tick]
                self.desk.settings_path.write_text(json.dumps(s))
                self.hansa("lane", "target", "a", "default", "true")
                loaded = self.desk.settings()
                self.assertFalse(release.lane_listed(loaded, "a", "default"))
                self.assertEqual(loaded["releases_without_asking"], [tick])
                self.assertEqual(len(public_settings(self.desk)["release_unmatched"]), 1)
                self.assertIn("waits for the principal's yes", self.hansa("release", "a", "default"))
                self.assertEqual(release.releases(self.desk)[-1]["state"], "waiting")

    def test_two_targets_one_listed_and_one_not(self):
        from hansa import release
        push, test = self.repo / "pushed.txt", self.repo / "installed.txt"
        self.with_targets(push=f"touch {push}", test=f"touch {test}")
        self.assertEqual(sorted(self.desk.settings()["lanes"]["a"]["targets"]), ["push", "test"])
        self.assertEqual([(e["field"], e["target"]) for e in self.events("lane_command_changed")],
                         [("release", "push"), ("release", "test")])
        listed = self.hansa("lane", "target", "a")
        self.assertIn(f"push: touch {push}", listed)
        self.tick_targets("test")
        [entry] = self.desk.settings()["releases_without_asking"]
        self.assertEqual(entry, {"lane": "a", "target": "test", "repo": str(self.repo.resolve()), "base": "main",
                                 "command": f"touch {test}", "after": "", "push_to": {},
                                 "push_config": push_record(self.repo, "main")["push_config"], "release_files": ""})
        said = self.refused("release", "a", "now")
        self.assertIn("lane a has 2 release targets (push, test); say which: hansa release a TARGET", said)
        told = self.hansa("release", "a", "test", "for", "the", "demo")
        self.assertIn("by target test", told)
        self.assertIn("lane a target test is on the principal's list of releases without asking", told)
        self.assertIn("waits for the principal's yes", self.hansa("release", "a", "push", "public"))
        t1, p2 = release.get(self.desk, 1), release.get(self.desk, 2)
        self.assertEqual((t1["target"], t1["state"], t1["note"]), ("test", "approved", "for the demo"))
        self.assertEqual((p2["target"], p2["state"], p2["note"], p2["command"]), ("push", "waiting", "public",
                                                                                  f"touch {push}"))
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        for _ in range(3):  # a tick for one target never covers another
            d.tick()
        self.assertEqual(release.get(self.desk, 2)["state"], "waiting")
        self.assertTrue(test.exists())
        self.assertFalse(push.exists())
        s = self.desk.settings()
        self.assertEqual((release.lane_listed(s, "a", "test"), release.lane_listed(s, "a", "push"),
                          release.lane_listed(s, "a")), (True, False, False))
        # everywhere a release is named, so is its target
        self.assertIn("#2 lane a target push at", self.hansa("release"))
        self.assertIn("#1 lane a target test at", self.hansa("release"))
        self.assertIn("#2 lane a target push at", views.status_text(views.status(self.desk)))
        rows = {r["id"]: r for r in views.status(self.desk)["releases"]}
        self.assertEqual((rows[1]["target"], rows[2]["target"]), ("test", "push"))
        self.assertEqual({e["target"] for e in self.events("release_asked")}, {"test", "push"})
        self.assertEqual([e["target"] for e in self.events("release_ended")], ["test"])
        heard = [x["line"] for x in notify.items_for(self.desk, self.events("release_ended"), {"key": "k", "session": None})]
        self.assertIn("release #1 of lane a target test", heard[0])
        explained = self.hansa("explain", "lane", "a")
        self.assertIn("release target push: touch", explained)
        self.assertIn("asks for it: hansa release a push", explained)
        self.assertIn("goes out without asking: yes", explained)
        self.assertIn("last release of test: #1 lane a target test", explained)
        self.assertIn("lanes a target test, which the principal lets go out without asking", self.hansa("explain"))
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        for x in ("releaseTarget:", "laneTargets:"):
            self.assertEqual(ui.count(x), 2, x)
        # the principal's yes on the page, to the push
        self.assertEqual(release.answer(self.desk, 2, True, "", p2["commit"], p2["command"]), {"ok": True})
        self.assertEqual(self.settle_release(d, 2)["state"], "done")
        self.assertTrue(push.exists())
        # a target changed after it was ticked waits for the yes; taking one out voids what was asked for it
        self.hansa("lane", "target", "a", "test", f"touch {test}; true")
        self.commit_in_repo("b.txt", "b\n")
        self.hansa("release", "a", "test")
        self.assertEqual(release.get(self.desk, 3)["state"], "waiting")
        self.assertIn("release command changed", public_settings(self.desk)["release_unmatched"][0]["why"])
        self.assertEqual(public_settings(self.desk)["release_unmatched"][0]["target"], "test")
        self.hansa("lane", "target", "a", "test", "none")
        self.assertEqual(sorted(self.desk.settings()["lanes"]["a"]["targets"]), ["push"])
        self.assertIn("has no release target test any more", {r["id"]: r for r in views.status(self.desk)["releases"]}[3]["moved"])
        self.assertIn("has no release target test now", public_settings(self.desk)["release_unmatched"][0]["why"])
        # with one target left, hansa release L [note] asks for it
        self.hansa("release", "a", "the rest")
        r = release.releases(self.desk)[-1]
        self.assertEqual((r["target"], r["note"]), ("push", "the rest"))

    def test_a_target_that_must_follow_another_waits_for_its_commit(self):
        from hansa import release
        self.with_targets(test="true", prod=("true", {"after": "test"}))
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["prod"], {"command": "true", "after": "test"})
        self.tick_targets("test")
        d = Dispatcher(self.desk)
        # refused before the earlier target sent the commit out, in one line that says which release goes first
        said = self.refused("release", "a", "prod")
        self.assertEqual(len(said.splitlines()), 1, said)
        self.assertIn("lane a target prod goes out only after target test sent out the same commit", said)
        self.assertIn("release test first (hansa release a test)", said)
        self.assertIn("Nothing was asked", said)
        self.assertEqual(release.releases(self.desk), [])
        # allowed after it
        self.hansa("release", "a", "test")
        self.assertIn("goes out only after target test", self.refused("release", "a", "prod"))  # not done yet
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.hansa("release", "a", "prod")
        r = release.get(self.desk, 2)
        self.assertEqual((r["target"], r["state"], r["commit"]), ("prod", "waiting", release.get(self.desk, 1)["commit"]))
        # refused again once the base moved
        self.commit_in_repo("b.txt", "b\n")
        said = self.refused("release", "a", "prod")
        self.assertIn(f"test's last release that went out (#1) was {r['commit'][:10]}", said)
        self.assertEqual(release.get(self.desk, 2)["state"], "waiting")  # nothing replaced it
        # and looked at again when it is about to start: prod must now follow a target that sent nothing out
        sh("git", "reset", "-q", "--hard", r["commit"], cwd=self.repo)
        self.assertEqual(release.answer(self.desk, 2, True, "", r["commit"], r["command"]), {"ok": True})
        self.with_targets(stage="true")
        self.hansa("lane", "target", "a", "prod", "--after", "stage")
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["prod"], {"command": "true", "after": "stage"})
        d.tick()
        r = release.get(self.desk, 2)
        self.assertEqual(r["state"], "void", r)
        self.assertIn("goes out only after target stage", r["void"])
        self.assertIn("工作线 a 的发布目标 prod 要等发布目标 stage 先发出同一个提交才能发出", r["void_zh"])
        self.assertNotIn("goes out only", r["void_zh"])  # its own Chinese, not the English line
        # the order is checked as the lane is set
        self.assertIn("after must name another release target", self.refused("lane", "target", "a", "prod", "--after", "nope"))
        self.assertIn("goes round in a circle", self.refused("lane", "target", "a", "stage", "--after", "prod"))
        self.assertIn("goes out only after stage", self.refused("lane", "target", "a", "stage", "none"))
        self.hansa("lane", "target", "a", "prod", "--after", "none")
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["prod"], {"command": "true"})
        self.hansa("release", "a", "prod")  # no order now
        self.assertEqual(release.releases(self.desk)[-1]["state"], "waiting")

    def test_passing_release_notice_names_the_target_that_can_be_asked_next(self):
        from hansa import release
        self.with_targets(linux="true", github=("true", {"after": "linux"}))
        self.hansa("lane", "target", "a", "linux", "--after-merge", "1")
        self.tick_targets("linux", "github")
        self.recorded_after_merge(time.time() - 120)
        d = Dispatcher(self.desk)
        d.tick()
        r = self.settle_release(d, 1)
        self.assertEqual(r["state"], "done")
        self.assertTrue(r["after_merge"])
        before = release.releases_file(self.desk).read_bytes()
        [item] = notify.items_for(self.desk, self.events("release_ended"), {"key": "k", "session": None})
        self.assertIn("next: hansa release a github", item["line"])
        self.assertNotIn("next:", self.hansa("release"))
        d.tick()
        self.assertEqual(release.releases_file(self.desk).read_bytes(), before)
        self.assertEqual([r["target"] for r in release.releases(self.desk)], ["linux"])

    def test_release_notice_omits_a_successor_that_already_sent_the_commit(self):
        from hansa import release
        r, event = self.release_notice_fixture()
        sent = {**r, "id": 2, "target": "github"}
        for changed, omitted in (({}, True), ({"commit": "other"}, False), ({"repo": "other"}, True),
                                 ({"base": "other"}, True), ({"lane": "other"}, False),
                                 ({"state": "failed"}, False), ({"state": "stopped"}, False)):
            with self.subTest(changed=changed):
                # A later successful release of another commit must not hide the earlier matching one.
                write_json(release.releases_file(self.desk), [r, {**sent, **changed},
                                                           {**sent, "id": 3, "commit": "newer"}])
                line = notify._item(self.desk, event)[1]
                self.assertEqual("next: hansa release a github" not in line, omitted)

    def test_release_notice_omits_a_successor_with_an_open_release(self):
        from hansa import release
        r, event = self.release_notice_fixture()
        for state in ("waiting", "approved", "starting", "running", "failed", "void", "stopped", "refused"):
            with self.subTest(state=state):
                write_json(release.releases_file(self.desk), [r, {**r, "id": 2, "target": "github",
                                                                "state": state, "commit": "other"}])
                line = notify._item(self.desk, event)[1]
                self.assertEqual("next: hansa release a github" not in line, state in release.OPEN)

    def test_release_notice_keeps_failed_void_and_stopped_next_steps(self):
        from hansa import release
        r, event = self.release_notice_fixture()
        for state, fields, words, next_step in (
                ("failed", {"ok": False, "exit": 7}, "FAILED (exit 7)",
                 "hansa release; fix what failed, then ask again: hansa release a linux"),
                ("void", {"event": "release_void", "why": "base changed"}, "is void",
                 "ask again, hansa release a linux"),
                ("stopped", {"event": "release_stopped", "by": "page", "ran": True}, "was stopped",
                 "ask again when it should go out, hansa release a linux")):
            with self.subTest(state=state):
                write_json(release.releases_file(self.desk), [{**r, "state": state}])
                line = notify._item(self.desk, {**event, **fields})[1]
                self.assertIn(words, line)
                self.assertIn("next: " + next_step, line)
                self.assertNotIn("hansa release a github", line)

    def test_release_and_watch_posts_keep_five_quoted_capped_lines(self):
        from hansa import release
        r, event = self.release_notice_fixture()
        key = "sk-example-release-tail"
        self.desk.write_key("demo", key)
        tail = ["earlier", "first · next: output", 'second "line"\x1b[0m', key, "c" * 1000, "last"]
        long_line = '"' + 'c' * 77 + '…"'
        excerpt = (r'last lines "first - next\x3a output" | "second \"line\"\x1b[0m" | "[key of demo]" | '
                   + long_line + ' | "last"')
        write_json(release.releases_file(self.desk), [{**r, "state": "failed", "tail": tail,
                                                      "watch_run": {"state": "failed", "tail": tail, "exit": 7}}])
        for ending in ({**event, "ok": False, "exit": 7}, {**event, "event": "release_watch_ended"}):
            with self.subTest(event=ending["event"]):
                [post] = notify.items_for(self.desk, [ending], {})
                segments = post["line"].split(" · ")
                self.assertEqual(segments[1], excerpt)
                self.assertLessEqual(len(segments[1]), len("last lines ") + 5 * 80 + 4 * len(" | "))
                self.assertNotIn("earlier", post["line"])
                self.assertNotIn(key, post["line"])
                self.assertNotIn("\x1b", post["line"])
                if ending["event"] == "release_ended":
                    self.assertEqual(segments[2:], ["more: hansa release --show 1",
                                                    "next: hansa release; fix what failed, then ask again: hansa release a linux"])
                else:
                    self.assertEqual(len(segments), 2)

    def test_release_notice_names_each_direct_successor_in_its_own_lane(self):
        r, event = self.release_notice_fixture()
        self.with_targets(mirror=("true", {"after": "linux"}), prod=("true", {"after": "github"}))
        settings = self.desk.settings()
        settings["lanes"]["b"] = {**settings["lanes"]["a"], "targets": {
            "linux": {"command": "true"}, "elsewhere": {"command": "true", "after": "linux"}}}
        self.assertEqual(self.desk.save_settings(settings), [])
        line = notify._item(self.desk, event)[1]
        for target in ("github", "mirror"):
            self.assertIn("next: hansa release a " + target, line)
        self.assertNotIn("hansa release a prod", line)
        self.assertNotIn("elsewhere", line)
        self.hansa("lane", "target", "a", "github", "--after", "none")
        self.hansa("lane", "target", "a", "mirror", "--after", "none")
        self.assertNotIn("next:", notify._item(self.desk, event)[1])

    def test_each_target_counts_what_goes_out_from_its_own_last_release(self):
        from hansa import release
        self.add_release_remote("preview")
        self.add_release_remote("public")
        self.with_targets(test="git push preview main", push="git push public main")
        self.tick_targets("test", "push")
        d = Dispatcher(self.desk)
        self.hansa("release", "a", "test")
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.commit_in_repo("b.txt", "b\n")
        told = self.hansa("release", "a", "test")
        self.assertIn("1 commit(s) since release #1", told)
        t2 = release.get(self.desk, 2)
        self.assertEqual((t2["since_release"], t2["since"], [c["subject"] for c in t2["commits"]]),
                         (1, release.get(self.desk, 1)["commit"], ["Add b.txt"]))
        self.assertEqual(self.settle_release(d, 2)["state"], "done")
        # the push never went out: all of it goes out by the push
        told = self.hansa("release", "a", "push")
        self.assertIn("2 commit(s) missing from at least one remote", told)
        p3 = release.get(self.desk, 3)
        self.assertEqual((p3["since_release"], p3["since"], p3["count"]), (None, "", 2))
        self.assertEqual(p3["files"], ["README.md", "b.txt"])
        self.assertEqual(self.settle_release(d, 3)["state"], "done")
        self.commit_in_repo("c.txt", "c\n")
        self.hansa("release", "a", "push")
        self.assertEqual((release.get(self.desk, 4)["since_release"], release.get(self.desk, 4)["count"]), (3, 1))
        # the forbidden words are checked for every target
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["internal-only"])),
                         {"ok": True, "problems": []})
        self.commit_in_repo("d.txt", "internal-only\n", "Add d")
        said = self.refused("release", "a", "test")
        self.assertIn("words the principal keeps from going out", said)
        self.assertEqual(release.releases(self.desk)[-1]["target"], "test")

    def test_a_release_stops_at_its_targets_own_time_limit(self):
        from hansa import release
        self.with_targets(install=("echo started; sleep 60", {"timeout_min": 1}), push="true")
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["install"]["timeout_min"], 1)
        self.assertIn("timeout_min must be from 1 to 1440", self.refused("lane", "target", "a", "push", "--minutes", "0"))
        self.assertIn("timeout_min must be from 1 to 1440",
                      self.refused("lane", "target", "a", "push", "--minutes", "1441"))
        s = self.desk.settings()
        self.assertEqual(release.minutes(s, {"lane": "a", "target": "push"}), (240, "the lane's"))
        self.assertEqual(release.minutes(s, {"lane": "a", "target": "install"}), (1, "target install's"))
        self.tick_targets("install")
        self.hansa("release", "a", "install")
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(release.get(self.desk, 1)["state"], "running")
        self.soon(lambda: "started" in (self.desk.state_dir / "releases" / "1.log").read_text())
        release.change(self.desk, 1, lambda x: {"started": x["started"] - 61})  # a minute and more went by
        r = self.settle_release(d, 1, timeout=20)
        self.assertEqual((r["state"], r["problem"]), ("failed", "stopped at target install's time limit (1 min)"))
        # unset, the lane's timeout_min again
        self.hansa("lane", "target", "a", "install", "--minutes", "none")
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["install"], {"command": "echo started; sleep 60"})
        self.assertIn("[240 min, the lane's]", self.hansa("lane", "target", "a"))

    def test_the_page_refuses_a_malformed_target_entry(self):
        self.with_targets(test="true")
        for bad in ({"lane": "a", "target": "Not A Target"}, {"lane": "a", "target": 5},
                    {"lane": "a", "target": 0}, {"lane": "a", "target": False}, {"lane": "a", "target": None},
                    {"lane": "a", "target": "test", "when": "always"}, {"lane": "Not A Lane", "target": "test"},
                    {"target": "test"}):
            said = self.page_save(lambda s: s.update(releases_without_asking=[bad]))
            self.assertFalse(said["ok"], bad)
            self.assertTrue(any("releases without asking" in x for x in said["problems"]), said)
            self.assertEqual(self.desk.settings()["releases_without_asking"], [])
        # and a lane whose targets are malformed is refused like any other field of a lane
        s = self.desk.settings()
        s["lanes"]["a"]["targets"] = {"test": {"command": "true", "timeout_min": 0, "after": "test", "x": 1}}
        said = self.desk.save_settings(s)
        for x in ("timeout_min must be from 1 to 1440", "after must name another release target", "unknown field(s): x"):
            self.assertTrue(any(x in p for p in said), (x, said))
        self.tick_targets("test")
        self.assertEqual(self.desk.settings()["releases_without_asking"][0]["target"], "test")

    # -- a tick counts only while the target's order (after) is what the principal ticked ----------------------------
    def test_changing_after_unticks_a_target(self):
        from hansa import release
        self.with_targets(test="true", stage="true", prod=("true", {"after": "test"}))
        self.tick_targets("prod", "test")
        self.hansa("lane", "target", "a", "prod", "--after", "stage")
        s = self.desk.settings()
        self.assertEqual((release.lane_listed(s, "a", "prod"), release.lane_listed(s, "a", "test")), (False, True))
        # nor does an approved release of it start once its order changed
        self.hansa("lane", "target", "a", "prod", "--after", "test")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "prod"))
        d = Dispatcher(self.desk)
        self.hansa("release", "a", "test")
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        self.hansa("release", "a", "prod")
        self.assertEqual(release.get(self.desk, 2)["state"], "approved")
        self.hansa("lane", "target", "a", "prod", "--after", "none")
        d.tick()
        self.assertEqual(release.get(self.desk, 2)["state"], "waiting")
        # --minutes alone leaves the tick as it was
        self.hansa("lane", "target", "a", "test", "--minutes", "5")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "test"))

    def test_a_target_removed_and_added_again_keeps_its_tick_only_when_nothing_differs(self):
        from hansa import release
        self.with_targets(test="true", prod=("true", {"after": "test"}))
        self.tick_targets("prod", "test")
        # prod taken out and set again with the same command but no order: what the principal saw differs
        self.hansa("lane", "target", "a", "prod", "none")
        self.assertFalse(release.lane_listed(self.desk.settings(), "a", "prod"))
        self.hansa("lane", "target", "a", "prod", "true")
        self.assertFalse(release.lane_listed(self.desk.settings(), "a", "prod"))
        # with the same command and after again, it is what the principal ticked
        self.hansa("lane", "target", "a", "prod", "--after", "test")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "prod"))
        # another command voids it, as does an order the new target has and the ticked one had not
        self.hansa("lane", "target", "a", "prod", "none")
        self.hansa("lane", "target", "a", "prod", "true; true", "--after", "test")
        self.assertFalse(release.lane_listed(self.desk.settings(), "a", "prod"))
        self.hansa("lane", "target", "a", "prod", "none")
        self.hansa("lane", "target", "a", "test", "none")
        self.hansa("lane", "target", "a", "push", "true")
        self.hansa("lane", "target", "a", "test", "true", "--after", "push")
        self.assertFalse(release.lane_listed(self.desk.settings(), "a", "test"))

    def test_an_entry_saved_without_after_counts_only_for_a_target_that_follows_none(self):
        from hansa import release
        self.with_targets(test="true", prod=("true", {"after": "test"}))
        s = self.desk.settings()
        at = {"repo": str(self.repo.resolve()), "base": "main", "command": "true", **push_record(self.repo, "main")}
        s["releases_without_asking"] = [{"lane": "a", "target": "test", **at}, {"lane": "a", "target": "prod", **at}]
        self.desk.settings_path.write_text(json.dumps(s))  # as the page saved it before it recorded after
        self.assertEqual(public_settings(self.desk)["problems"], [])
        s = self.desk.settings()
        self.assertEqual((release.lane_listed(s, "a", "test"), release.lane_listed(s, "a", "prod")), (True, False))
        self.assertEqual([u["target"] for u in public_settings(self.desk)["release_unmatched"]], ["prod"])

    # -- stopping a release (hansa release --stop; Stop on the page) ----------------------------------------------
    def test_a_release_not_started_yet_is_stopped_at_once_and_never_runs(self):
        from hansa import release
        ran, go = self.tmp / "quick-ran", self.tmp / "go"
        os.environ["HANSA_ROLE"] = "coordinator"
        self.with_targets(slow=f"while [ ! -f {go} ]; do sleep 0.1; done", quick=f"touch {ran}")
        self.hansa("release", "a", "quick")  # waits for the principal's yes
        told = self.hansa("release", "--stop", "1", "wrong", "commit")
        self.assertIn("release #1 of lane a target quick is stopped; nothing was run", told)
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["stopped_by"], r["stop_reason"]), ("stopped", "coordinator", "wrong commit"))
        [ev] = self.events("release_stopped")
        self.assertEqual((ev["id"], ev["by"], ev["reason"], ev["ran"]), (1, "coordinator", "wrong commit", False))
        self.assertIn("already ended: it is stopped", self.refused("release", "--stop", "1"))
        self.assertIn("there is no release #9", self.refused("release", "--stop", "9"))
        # approved and waiting its turn behind another release of the same repository
        self.tick_targets("slow", "quick")
        d = Dispatcher(self.desk)
        self.hansa("release", "a", "slow")
        d.tick()
        self.assertEqual(release.get(self.desk, 2)["state"], "running")
        self.hansa("release", "a", "quick")
        d.tick()
        self.assertEqual(release.get(self.desk, 3)["state"], "approved")
        self.assertIn("is stopped; nothing was run", self.hansa("release", "--stop", "#3", "server", "must", "stay"))
        go.write_text("")
        self.assertEqual(self.settle_release(d, 2)["state"], "done")
        for _ in range(3):
            d.tick()
        r = release.get(self.desk, 3)
        self.assertEqual((r["state"], r["stop_reason"], r.get("started")), ("stopped", "server must stay", None))
        self.assertFalse(ran.exists())
        self.assertIn("stopped by the coordinator", release.state_text(self.desk, r))
        self.assertIn("nothing was run", release.state_text(self.desk, r))
        with unittest.mock.patch.dict(os.environ, {"HANSA_TASK": "t0001"}):
            self.assertIn("only the coordinator stops a release", self.refused("release", "--stop", "2"))
        with contextlib.redirect_stdout(out := io.StringIO()), self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "release", "--help"])
        help_text = " ".join(out.getvalue().split())
        self.assertIn("then KILL 30 seconds later", help_text)
        self.assertIn("should handle TERM (finish or undo the step it is in)", help_text)

    def test_a_running_release_that_traps_term_is_stopped_its_output_kept_and_its_checkout_gone(self):
        from hansa import alert, release
        out, mark = self.alert_fake(), self.tmp / "undone"
        os.environ["HANSA_ROLE"] = "coordinator"
        self.fixed_target("install", f"trap 'echo undoing; echo undone > {mark}; exit 5' TERM; echo switching; "
                                     "while :; do sleep 0.1; done")
        self.hansa("release", "a", "install")
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual((release.get(self.desk, 1)["state"], self.checkouts()), ("running", ["1"]))
        self.soon(lambda: "switching" in (self.desk.state_dir / "releases" / "1.log").read_text())
        told = self.hansa("release", "--stop", "1", "a", "problem", "found")
        self.assertIn("is being stopped", told)
        self.assertIn("its checkout removed", told)
        self.assertIn("being stopped by the coordinator", self.hansa("release"))
        r = self.settle_release(d, 1)
        self.assertEqual((r["state"], r["stopped_by"], r["stop_reason"]), ("stopped", "coordinator", "a problem found"), r)
        self.assertTrue(r.get("termed"))
        self.assertFalse(r.get("killed"))
        self.assertEqual(mark.read_text().strip(), "undone")  # it had its TERM, and undid its step
        self.assertIn("switching", r["tail"])
        self.assertIn("undoing", (self.desk.state_dir / "releases" / "1.log").read_text())
        self.assertEqual(self.checkouts(), [])
        self.assertNotIn("release-checkouts", self.git_out("worktree", "list"))
        [ev] = self.events("release_stopped")
        self.assertEqual((ev["by"], ev["reason"], ev["ran"]), ("coordinator", "a problem found", True))
        self.assertEqual(self.events("release_ended"), [])
        self.assertIn("half-switched", release.state_text(self.desk, r))
        alert.send_due(self.desk, gather=0)
        self.assertIn("release_stopped", self.alerted(out)[-1]["kind"])
        self.assertIn("stopped by the coordinator", self.alerted(out)[-1]["text"])
        self.assertIn("a problem found", self.alerted(out)[-1]["text"])
        heard = [x["line"] for x in notify.items_for(self.desk, self.events("release_stopped"), {"key": "k", "session": None})]
        self.assertTrue(any("was stopped by coordinator: a problem found" in x for x in heard), heard)

    def test_a_running_release_that_ignores_term_is_killed_after_the_grace(self):
        from hansa import alert, release
        from hansa.run import group_running
        out = self.alert_fake()
        self.fixed_target("install", "trap '' TERM; echo started; sleep 60")
        self.hansa("release", "a", "install")
        d = Dispatcher(self.desk)
        d.tick()
        pid = release.get(self.desk, 1)["pid"]
        self.soon(lambda: "started" in (self.desk.state_dir / "releases" / "1.log").read_text())
        self.assertEqual(release.stop_release(self.desk, 1, "not tonight", by="page"), {"ok": True, "state": "stopping"})
        self.assertFalse(release.stop_release(self.desk, 1, "again", by="page")["ok"])  # once
        with unittest.mock.patch("hansa.release.STOP_GRACE", 3600):  # a grace no tick outlasts
            d.tick()  # TERM
            self.assertTrue(release.get(self.desk, 1).get("termed"))
            d.tick()  # within the grace: what ignores TERM still runs
            self.assertEqual(release.get(self.desk, 1)["state"], "running")
            self.assertFalse(release.get(self.desk, 1).get("killed"))
            self.assertTrue(group_running(pid))
        with unittest.mock.patch("hansa.release.STOP_GRACE", 0):  # the grace is over
            r = self.settle_release(d, 1, timeout=20)
        self.assertEqual((r["state"], r["stopped_by"], r["stop_reason"]), ("stopped", "page", "not tonight"), r)
        self.assertTrue(r.get("killed"))
        self.assertFalse(group_running(pid))
        self.assertEqual(self.checkouts(), [])
        self.assertIn("stopped by the principal", release.state_text(self.desk, r))
        [row] = views.status(self.desk)["releases"]
        self.assertEqual((row["state"], row["stopped_by"], row["stop_reason"]), ("stopped", "page", "not tonight"))
        alert.send_due(self.desk, gather=0)  # the principal's own Stop: no alert for it
        self.assertFalse(any("release_stopped" in a["kind"] for a in self.alerted(out)))

    def test_a_target_after_a_stopped_release_is_not_let_through(self):
        from hansa import release
        go = self.tmp / "go"
        self.with_targets(test=f"while [ ! -f {go} ]; do sleep 0.1; done", prod=("true", {"after": "test"}))
        self.tick_targets("test")
        d = Dispatcher(self.desk)
        self.hansa("release", "a", "test")
        d.tick()
        self.assertEqual(release.get(self.desk, 1)["state"], "running")
        self.hansa("release", "--stop", "1")
        self.assertEqual(self.settle_release(d, 1)["state"], "stopped")
        said = self.refused("release", "a", "prod")
        self.assertIn("goes out only after target test sent out the same commit", said)
        self.assertIn("no release of test went out", said)
        self.assertIsNone(release.last_out(self.desk, "a", self.repo, "main", "test"))
        self.assertEqual(len(release.releases(self.desk)), 1)

    def test_what_a_release_started_outside_its_group_is_stopped_at_its_end(self):
        from hansa import release
        script = self.tmp / "away.py"
        script.write_text("import os, signal, sys, time\nos.setsid()\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                          "open(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(600)\n")  # past soon's limit

        def away(n):
            pidf = self.tmp / f"away{n}.pid"
            return pidf, (f"{shlex.quote(sys.executable)} {script} {pidf} & while [ ! -f {pidf} ]; do sleep 0.1; done; "
                          "echo started; sleep 1")

        def gone(pidf):
            from hansa.run import _state, alive, proc_start
            pid = int(pidf.read_text())
            start = proc_start(pid)
            self.addCleanup(lambda: alive(pid, start) and os.kill(pid, signal.SIGKILL))
            return lambda: not alive(pid, start) or _state(pid) == "Z"
        # stopped: TERM, then KILL after the grace, to what left the group too
        stopped, cmd = away(1)
        self.fixed_target("install", cmd.replace("sleep 1", "sleep 60"))
        self.hansa("release", "a", "install")
        d = Dispatcher(self.desk)
        d.tick()
        self.soon(lambda: stopped.exists() and stopped.read_text().strip())  # away.py makes it empty, then writes
        ended = gone(stopped)
        d.tick()  # its round records what the command started
        self.assertTrue(release.get(self.desk, 1).get("started_procs"))
        release.stop_release(self.desk, 1, "not tonight", by="page")
        with unittest.mock.patch("hansa.release.STOP_GRACE", 1):
            r = self.settle_release(d, 1, timeout=20)
        self.assertEqual((r["state"], bool(r.get("killed"))), ("stopped", True), r)
        self.soon(ended)
        # done: what it left running is stopped as it ends
        done, cmd = away(2)
        self.fixed_target("install", cmd)
        self.hansa("release", "a", "install")
        with unittest.mock.patch("hansa.release.SWEEP_GRACE", 1):
            self.soon(lambda: d.tick() or (done.exists() and done.read_text().strip()))
            ended = gone(done)
            r = self.settle_release(d, 2, timeout=20)
        self.assertEqual(r["state"], "done", r)
        self.soon(ended)
        self.assertTrue(self.events("release_left_running_stopped"))

    def test_the_pages_stop_button_for_a_running_watch(self):
        from hansa import release
        skip_unless_ports(self)
        go, ready = self.tmp / "watch-go", self.tmp / "watch-ready"
        self.hansa("lane", "target", "a", "push", "true", "--watch",
                   f'echo watching; touch {ready}; while [ ! -f {go} ]; do sleep 0.1; done')
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        d = Dispatcher(self.desk)
        httpd = start_web(self.desk, "127.0.0.1", 0)
        try:
            self.settle_release(d, 1)
            self.soon(ready.exists, timeout=30)
            req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/api/release/stop",
                                         data=json.dumps({"id": 1, "reason": "CI is stuck"}).encode(),
                                         headers={"Content-Type": "application/json", "X-Hansa": "1",
                                                  "Authorization": "Bearer " + self.desk.web_token()})
            with urllib.request.urlopen(req) as resp:
                self.assertTrue(json.load(resp)["ok"])
            self.soon(lambda: (d.tick() or True) and
                      release.get(self.desk, 1)["watch_run"]["state"] == "stopped", timeout=30)
            r = release.get(self.desk, 1)
            self.assertEqual(r["state"], "done")
            self.assertEqual((r["watch_run"]["stopped_by"], r["watch_run"]["stop_reason"]), ("page", "CI is stuck"))
            [row] = views.status(self.desk)["releases"]
            self.assertIn("watch stopped", row["watch_what"])
            self.assertIn("principal", row["watch_what"])
            self.assertIn("CI is stuck", row["watch_what"])
            self.assertIn("你", row["watch_what_zh"])
        finally:
            go.touch()
            self.soon(lambda: (d.tick() or True) and not release.watch_open(release.get(self.desk, 1)), timeout=30)
            httpd.shutdown()
            httpd.server_close()

    def test_the_page_offers_stop_for_a_running_watch(self):
        for result in self.principal_layout_page(
                releases=[{"state": "done", "watch": "watch CI", "watch_run": {"state": "running"}}],
                scenario="stop-watch"):
            self.assertTrue(result["ok"])

    # -- the principal's alert command (hansa/alert.py) ------------------------------------------------------------
    def test_release_description_follows_request_code_action_and_result(self):
        from hansa import alert, release
        out = self.alert_fake()
        about = ("install the new build on the test server; " + "office only " * 6).strip()
        self.assertTrue(self.page_save(lambda s: s.update(desk_name="Shop"))["ok"])
        for language in ("en", "zh"):
            with self.subTest(language=language):
                self.assertTrue(self.page_save(lambda s: s.update(alert_language=language))["ok"])
                self.hansa("lane", "target", "a", "default", "true", "--about", about)
                self.hansa("release", "a")
                rid = release.releases(self.desk)[-1]["id"]
                self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                text = self.alerted(out)[-1]["text"]
                marker = "一次性码 " if language == "zh" else "code "
                action = "要发布" if language == "zh" else "to release it"
                plain = alert._release_text(self.desk, rid, True, zh=language == "zh")
                r = release.get(self.desk, rid)
                self.assertTrue(release.answer(self.desk, rid, True, commit=r["commit"], command=r["command"])["ok"])
                self.settle_release(Dispatcher(self.desk), rid)
                self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                ended = self.alerted(out)[-1]["text"]
                result = "完成" if language == "zh" else "done"
                self.assertIn(marker, text[:100])
                self.assertIn(action, text[:100])
                self.assertLess(text.index(action), text.index(about))
                self.assertLess(plain.index("网页" if language == "zh" else "on the page"), plain.index(about))
                self.assertIn(result, ended[:100])
                self.assertLess(ended.index(result), ended.index(about))

    def test_status_release_summary_follows_the_waiting_releases_live_codes(self):
        from hansa import alert, release
        self.alert_fake()
        self.with_targets(staging="true", prod="true")
        self.hansa("release", "a", "staging")
        self.hansa("release", "a", "prod")
        said = "or says the one-time code of their alert in the conversation"
        self.assertTrue(alert.release_codes(self.desk))
        # No code made yet: the page answers.
        self.assertNotIn(said, self.hansa("status"))
        self.assertIn("answers on the page", self.hansa("status"))
        queued = alert.queued(self.desk)
        with unittest.mock.patch.object(release, "new_code", side_effect=OSError("fixture releases write failed")):
            alert.send_due(self.desk, gather=0)
        status = self.hansa("status")
        self.assertNotIn(said, status)
        self.assertIn("the principal answers on the page: no waiting release has a live one-time code", status)
        # A code made then voided (it did not go out) is no live code either.
        new_code = release.new_code
        made = []

        def second_fails(desk, rid):
            if made:
                raise OSError("fixture releases write failed")
            made.append(new_code(desk, rid))
            return made[-1]
        write_json(alert.queue_file(self.desk), queued)
        with unittest.mock.patch.object(release, "new_code", side_effect=second_fails):
            alert.send_due(self.desk, gather=0)
        self.assertIn("did not go out", release.get(self.desk, 1)["code"]["void"])
        self.assertNotIn(said, self.hansa("status"))
        # One live code: the conversation answers too.
        write_json(alert.queue_file(self.desk), queued)
        alert.send_due(self.desk, gather=0)
        self.assertTrue(release.code_live(release.get(self.desk, 1)))
        self.assertIn(said, self.hansa("status"))

    # -- the one-time code of a release's alert --
    def test_a_waiting_release_queues_no_code_and_makes_it_only_when_sent(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a", "default", "first")
        queued_bytes = alert.queue_file(self.desk).read_bytes()
        [q] = json.loads(queued_bytes)
        self.assertNotIn("code", q)
        self.assertEqual((q["kind"], q["release"]), ("release_waiting", 1))
        self.assertIn("waits for your yes on the page", q["text"])
        self.assertNotIn("code", release.get(self.desk, 1))
        self.assertFalse(release.code_key_file(self.desk).exists())
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        make.assert_called_once_with(self.desk, 1)
        code = self.sent_code(1)
        self.assertRegex(code, "^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{6}$")
        self.assertNotIn(code.encode(), queued_bytes)
        text = self.alerted(out)[-1]["text"]
        name = f"{self.desk.root.parent.name}/{self.desk.root.name}"
        self.assertTrue(text.startswith(f"[hansa] desk {name}: release #1 (lane a, target default) · code {code}:"))
        self.assertIn("to release it, give this code to the coordinator in the conversation (this "
                      "release only, once, 24 hours; send it nowhere else), or answer on the page · main at", text)
        self.assertIn("; note: first", text)
        r = release.get(self.desk, 1)
        self.assertNotIn(code, json.dumps(r))
        self.assertEqual(r["code"]["hash"], release._code_hash(self.desk, 1, code))
        key = release.code_key_file(self.desk)
        self.assertEqual((key.parent, key.stat().st_mode & 0o777), (self.desk.secrets_dir, 0o600))
        self.assertEqual(self.desk.keys(), {"release codes": key.read_text().strip()})
        row = release.page_rows(self.desk, self.desk.settings())[0]
        self.assertTrue(row["code_sent"])
        self.assertIn("went out in the principal's alert", row["code"])
        self.assertIn("one-time code of their alert", self.hansa("status"))
        self.assertIn("hansa release yes ID CODE", self.hansa("explain"))
        # A code goes first, so a long gathered text does not cut it.
        self.desk.add_ask("x" * 2000)
        self.hansa("release", "a", "default", "again")
        alert.send_due(self.desk, gather=0)
        self.assertIn(self.sent_code(2), self.alerted(out)[-1]["text"])

    def test_a_release_code_appears_nowhere_else_hansa_writes(self):
        from hansa import alert, release, web
        # a command that fails, writing back what it read: what is kept of its run has the code taken out
        self.alert_fake("print(text); sys.exit(1)\n")
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a", "the note")
        result = alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["tail"], [])  # none of what it printed is kept
        self.assertNotIn(code, json.dumps(result))
        self.assertEqual(alert.queued(self.desk), [])
        self.assertTrue(release.page_rows(self.desk, self.desk.settings())[0]["code_sent"])
        tid = self.desk.new_task("Add hello.txt")
        said = "\n".join([self.hansa("status"), self.hansa("show", tid), self.hansa("release"), self.hansa("explain"),
                          json.dumps(views.status(self.desk)), json.dumps(public_settings(self.desk)),
                          json.dumps(web._events(self.desk, 200, ""))])  # the page's data
        self.assertNotIn(code, said)
        for f in self.desk.root.rglob("*"):
            if f.is_file() and self.desk.secrets_dir not in f.parents:
                self.assertNotIn(code.encode(), f.read_bytes(), f)
        # the same with an alert that goes out
        out = self.alert_fake()
        self.hansa("release", "a", "default", "again")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(2)
        self.assertIn(code, self.alerted(out)[-1]["text"])
        for f in self.desk.root.rglob("*"):
            if f.is_file() and self.desk.secrets_dir not in f.parents:
                self.assertNotIn(code.encode(), f.read_bytes(), f)

    def test_the_right_release_code_approves_recorded_as_through_the_code(self):
        from hansa import alert, release
        self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        said, refused = self.code_answer("yes", "1", f"{code[:3].lower()}-{code[3:]}")  # any case, optional dashes
        self.assertEqual(refused, "")
        self.assertIn("release #1 of lane a target default is approved", said)
        self.assertNotIn(code, said)
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["answered_by"], r["channel"]), ("approved", "coordinator", "code"))
        self.assertNotIn("hash", r["code"])
        e = self.events("release_answered")[-1]
        self.assertEqual((e["yes"], e["by"], e["channel"]), (True, "coordinator", "code"))
        row = release.page_rows(self.desk, self.desk.settings())[0]
        self.assertEqual(row["channel"], "code")
        self.assertIn("through the coordinator, with the one-time code", row["what"])
        # it works once
        self.assertIn("not waiting", self.code_answer("yes", "1", code)[1])

    def test_a_wrong_release_code_is_refused_and_three_void_it(self):
        from hansa import alert, release
        self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        wrong = "ABCDEF" if code != "ABCDEF" else "ABCDEG"
        for n in (1, 2):
            refused = self.code_answer("yes", "1", wrong)[1]
            self.assertIn(f"not the code of release #1 ({n} of 3 wrong", refused)
            self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        refused = self.code_answer("yes", "1", wrong)[1]
        self.assertIn("after 3 wrong codes it is void, so only the page answers it now", refused)
        self.assertEqual([e["wrong"] for e in self.events("release_code_wrong")], [1, 2, 3])
        refused = self.code_answer("yes", "1", code)[1]  # the right code no longer answers
        self.assertIn("approval is on the page", refused)
        self.assertIn("3 wrong codes", refused)
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertIn("void (3 wrong codes)", release.page_rows(self.desk, self.desk.settings())[0]["code"])
        r = release.get(self.desk, 1)
        self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})

    def test_a_release_code_does_not_answer_another_release(self):
        from hansa import alert, release
        self.alert_fake()
        self.with_targets(test="true", prod="true")
        self.hansa("release", "a", "test")
        self.hansa("release", "a", "prod")
        alert.send_due(self.desk, gather=0)
        first, second = self.sent_code(1), self.sent_code(2)
        self.assertNotEqual(first, second)
        self.assertIn("not the code of release #2", self.code_answer("yes", "2", first)[1])
        self.assertEqual(release.get(self.desk, 2)["state"], "waiting")
        self.assertEqual(self.code_answer("yes", "1", first)[1], "")
        self.assertEqual(self.code_answer("yes", "2", second)[1], "")
        self.assertEqual([release.get(self.desk, n)["state"] for n in (1, 2)], ["approved", "approved"])

    def test_a_release_code_lapses_after_the_page_a_stop_a_re_ask_a_change_and_a_day(self):
        from hansa import alert, release
        self.alert_fake()
        self.with_targets(one="true", two="true", three="true", four="true", five="true")
        for n, t in enumerate(("one", "two", "three", "four", "five"), 1):
            self.hansa("release", "a", t)
        alert.send_due(self.desk, gather=0)
        codes = {n: self.sent_code(n) for n in range(1, 6)}
        # the page answers
        r = release.get(self.desk, 1)
        self.assertEqual(release.answer(self.desk, 1, False, "not now", r["commit"], r["command"]), {"ok": True})
        self.assertIn("not waiting for an answer: it is refused", self.code_answer("yes", "1", codes[1])[1])
        # a stop
        self.hansa("release", "--stop", "2", "later")
        self.assertIn("it is stopped", self.code_answer("yes", "2", codes[2])[1])
        # a re-ask: a new waiting alert for the same release gives a new code, and voids the old one
        self.desk.event("release_waits", id=3, lane="a", target="three", why="asked again")
        alert.send_due(self.desk, gather=0)
        new = self.sent_code(3)
        self.assertNotEqual(new, codes[3])
        self.assertIn("not the code of release #3", self.code_answer("yes", "3", codes[3])[1])
        self.assertEqual(self.code_answer("yes", "3", new)[1], "")
        # after 24 hours
        later = time.time() + release.CODE_LIFE + 1
        with unittest.mock.patch.object(release.time, "time", return_value=later):
            self.assertIn("lapsed (it is older than 24 hours)", self.code_answer("yes", "4", codes[4])[1])
            self.assertIn("older than 24 hours", self.code_answer("yes", "4", codes[4])[1])
        self.assertEqual(release.get(self.desk, 4)["state"], "waiting")
        # a changed command: the release no longer waits as it was asked
        self.hansa("lane", "target", "a", "five", "echo changed")
        refused = self.code_answer("yes", "5", codes[5])[1]
        self.assertIn("is void", refused)
        self.assertEqual(release.get(self.desk, 5)["state"], "void")

    def test_hansa_release_no_with_the_code_refuses_the_release(self):
        from hansa import alert, release
        self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        said, refused = self.code_answer("no", "1", code, "not", "this", "week")
        self.assertEqual(refused, "")
        self.assertIn("is refused, as the principal said with the code", said)
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["reason"], r["channel"]), ("refused", "not this week", "code"))
        e = self.events("release_answered")[-1]
        self.assertEqual((e["yes"], e["channel"]), (False, "code"))
        self.assertIn("refused by the principal", release.state_text(self.desk, r))
        self.assertIn("with the one-time code", release.state_text(self.desk, r))

    def test_release_fixed_is_a_target_option_not_a_request_option(self):
        from hansa import release
        self.with_targets(prod="true")
        said = self.refused("release", "a", "prod", "--fixed")
        self.assertIn("--fixed is set on the target", said)
        self.assertIn("hansa lane target a prod '<command>' --fixed", said)
        self.assertEqual(len(said.splitlines()), 1, said)
        self.assertEqual(release.releases(self.desk), [])
        # --fixed none asks for the other direction, and says so
        self.assertIn("hansa lane target a prod '<command>' --fixed none",
                      self.refused("release", "a", "prod", "--fixed", "none"))

    def test_a_void_release_code_names_a_removed_target_to_set_again(self):
        from hansa import alert, release
        self.alert_fake()
        self.with_targets(prod="touch pushed.txt")
        self.hansa("release", "a", "prod")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        self.hansa("lane", "target", "a", "prod", "none")
        refused = self.code_answer("yes", "1", code)[1]
        self.assertIn("has no release target prod any more", refused)
        self.assertIn("the target must be set again first", refused)
        self.assertIn("hansa lane target a prod 'touch pushed.txt'", refused)
        self.assertNotIn("ask again", refused)
        self.assertEqual(release.get(self.desk, 1)["state"], "void")

    def test_a_void_release_code_names_a_removed_fixed_target_with_fixed(self):
        from hansa import release
        self.hansa("lane", "target", "a", "prod", "true", "--fixed")
        self.hansa("release", "a", "prod")
        code = release.new_code(self.desk, 1)
        self.hansa("lane", "target", "a", "prod", "none")
        refused = self.code_answer("no", "1", code)[1]
        self.assertIn("the target must be set again first", refused)
        self.assertIn("hansa lane target a prod true --fixed", refused)
        self.assertNotIn("ask again", refused)

    def test_a_void_release_code_names_a_removed_lane_to_add_again(self):
        from hansa import release
        self.with_release("true")
        self.hansa("release", "a")
        code = release.new_code(self.desk, 1)
        self.hansa("lane", "remove", "a")
        refused = self.code_answer("yes", "1", code)[1]
        self.assertIn("lane a must be added again first", refused)
        self.assertIn("hansa lane add a --repo", refused)
        self.assertNotIn("ask again", refused)

    def test_a_void_release_code_still_says_ask_again_when_a_new_request_works(self):
        from hansa import alert, release
        self.alert_fake()
        self.with_release("true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        self.commit_in_repo("b.txt", "b\n")
        refused = self.code_answer("yes", "1", code)[1]
        self.assertIn("main moved since it was asked", refused)
        self.assertIn("ask again", refused)
        self.assertEqual(release.get(self.desk, 1)["state"], "void")
