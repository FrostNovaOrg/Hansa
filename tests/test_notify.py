"""The tests of the coordinator's session, notifying and posts (hansa coordinator, hansa notify, the posts to a session), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import copy
import io
import json
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import textwrap
import time
import types
import unittest
import unittest.mock
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

import hansa  # noqa: E402
from hansa import account, alert, cli, cost, notify, plugin, up, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.desk import Desk, now, public_settings, read_json, validate, write_json  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from tests.kit import setUpModule, skip_in_sandbox, unix_sockets_refused, NEED_UNIX_SOCKETS, until, sh, sh_out, FAKEHOME, ROOT_ABOVE, as_home, root_above, helper_as_shipped  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class NotifyTest(DeskCase):
    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_hansas_commit_holds_what_the_files_hold_and_clears_the_index_marks(self):
        from hansa import run
        tid, wt, base = self.protected_worktree()
        (wt / "kept.txt").write_text("unchanged\n")
        sh("git", "add", "kept.txt", cwd=wt)
        sh("git", "update-index", "--skip-worktree", "--", "kept.txt", cwd=wt)
        sh("git", "update-index", "--assume-unchanged", "--", "README.md", cwd=wt)
        (wt / "ordinary.txt").write_text("work\n")
        m = run.finish(self.desk, tid, 0)
        self.assertEqual((m["state"], sorted(m["files"])), ("done", ["kept.txt", "ordinary.txt"]), m)
        self.assertEqual(self.git_out("rev-parse", f"{m['head']}^{{tree}}", cwd=wt),
                         run.snapshot_tree(self.desk, wt, base))
        self.assertEqual(sorted(self.git_out("ls-files", "-v", cwd=wt).splitlines()),
                         ["H README.md", "H kept.txt", "H ordinary.txt"])

    def test_empty_first_commit_does_not_run_hooks_or_request_signing(self):
        for mode in ("init", "add"):
            with self.subTest(mode=mode):
                name = f"{mode}-no-hooks"
                repo = self.tmp / name
                repo.mkdir()
                sh("git", "init", "-q", "-b", "main", cwd=repo)
                sh("git", "config", "commit.gpgSign", "true", cwd=repo)
                hook = repo / ".git" / "hooks" / "pre-commit"
                hook.write_text("#!/bin/sh\necho should-not-be-committed > from-hook\ngit add from-hook\n")
                hook.chmod(0o755)
                lane, said = self.start_empty_project(mode, repo, name)
                self.assert_empty_first_commit(repo, lane, said, "main")
                self.assertFalse((repo / "from-hook").exists())

    def test_what_a_worker_leaves_running_in_a_session_of_its_own_is_stopped_and_listed(self):
        from hansa.run import alive
        pidfile = self.leave_detached()
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid, timeout=20)
        self.assertEqual(m["state"], "done", m)
        child = int(pidfile.read_text())
        self.assertFalse(alive(child))  # stopped before the task was recorded as ended
        [x] = m["left_running"]
        self.assertEqual(x["pid"], child)
        self.assertIn("python", x["command"].lower())
        self.assertLessEqual(len(x["command"]), 120)
        self.assertIn(f"pid {child}: ", views.show_text(self.desk, tid))
        [e] = [e for e in map(json.loads, self.desk.events_path.read_text().splitlines())
               if e["event"] == "left_running_stopped"]
        self.assertEqual((e["task"], len(e["processes"])), (tid, 1))

    def test_a_merge_runs_no_hook_and_hansa_run_by_git_in_a_merge_stops_at_once(self):
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        hansa = str(Path(__file__).resolve().parent.parent / "bin" / "hansa")
        hook = self.repo / ".git" / "hooks" / "post-merge"
        hook.write_text(f'#!/bin/sh\ntouch {self.tmp / "hook-ran"}\n'
                        f'"{hansa}" --desk "{self.desk.root}" add "queued by a hook" >/dev/null\n')
        hook.chmod(0o755)
        r = subprocess.run([hansa, "--desk", str(self.desk.root), "merge", tid], capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.desk.meta(tid)["state"], "merged")
        self.assertFalse((self.tmp / "hook-ran").exists())  # hansa's git runs none of the repository's hooks
        self.assertEqual(len(self.desk.tasks()), 1)
        r = subprocess.run([hansa, "--desk", str(self.desk.root), "add", "x"], capture_output=True, text=True, timeout=15,
                           env={**os.environ, "HANSA_MERGING": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("hook of a hansa merge", r.stderr)

    def test_a_check_retry_sweeps_its_detached_process_after_clearing_the_checks_start(self):
        from hansa import run, run_checks
        [pid] = self.unmarked_worktree_process(self.repo)
        when = run.process_table()[pid][2]
        tid = self.desk.new_task("A killed check", lane="a")
        self.desk.update(tid, state="running", phase="checking", worktree=str(self.repo),
                         started=when - 20, check_started=when - 10)
        (self.desk.raw_dir(tid) / "check.exit").write_text("137\n")
        with unittest.mock.patch.object(run_checks, "check_killed", return_value=True):
            m = run.finish_check(self.desk, tid)
        self.assertIsNone(m["check_started"])
        self.assertTrue(m["check_retry"])
        self.assertFalse(run.alive(pid))
        self.assertEqual([x["pid"] for x in m["left_running"]], [pid])

    def test_merge_batch_row_4_cancelling_a_follower_stops_the_check(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        tip = self.git_out("rev-parse", "main")
        self.hansa("cancel", tasks[1])
        self.assertEqual(self.desk.meta(tasks[1])["state"], "done")
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        for task in (tasks[0], tasks[2]):
            self.assertTrue(self.desk.meta(task)["merge_check"].get("alone"))
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged", "done", "merged"])
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], tasks[0], tasks[2]])

    def test_merge_batch_stopped_by_the_ceiling_returns_every_member_alone(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        mc = self.desk.meta(tasks[0])["merge_check"]
        self.desk.update(tasks[0], merge_check={**mc, "started": now() - 241 * 60})
        d.merge_checks(self.desk.settings(), starting=False)
        self.soon(lambda: (d.merge_checks(self.desk.settings(), starting=False) or True)
                  and all((self.desk.meta(t).get("merge_check") or {}).get("alone") for t in tasks))
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged"] * 3)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], *tasks])

    def test_merge_batch_a_system_kill_returns_every_member_alone(self):
        from hansa import run
        d, tasks, gates, runs, blocker = self.batch_queue()
        proc = d.merge_procs[tasks[0]]
        run.stop(proc.pid, "", proc)
        proc.wait(timeout=20)
        d.merge_checks(self.desk.settings(), starting=False)
        self.assertTrue(all(self.desk.meta(t)["merge_check"].get("alone") for t in tasks))
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged"] * 3)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], *tasks])

    def test_merge_lane_conflict_returns_for_review_without_running_the_check(self):
        d, tid = self.merge_lane_task()
        (self.repo / "hello.txt").write_text("different greeting\n")
        self.git_out("add", "hello.txt")
        self.git_out("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "different")
        tip, calls = self.git_out("rev-parse", "main"), len(self.srt_calls())
        self.hansa("merge", tid)
        m = self.settle_merge(d, tid)
        self.assertEqual((m["state"], m["merge_check_result"]["files"], m["merge_check_result"]["lane"]), ("done", ["hello.txt"], "m"))
        self.assertEqual((self.git_out("rev-parse", "main"), len(self.srt_calls())), (tip, calls))
        self.assertFalse(Path(self.git_out("rev-parse", "--git-path", "MERGE_HEAD", cwd=self.desk.worktrees_dir / "m")).exists())
        shown = self.hansa("show", tid)
        self.assertIn(f"{tid} conflicts with main", shown)
        self.assertEqual(shown.count("nothing was merged"), 1)

    def test_a_merge_needing_no_check_waits_its_turn_behind_a_merge_check(self):
        d, t1, t2 = self.two_lanes(check="sleep 1; test -f README.md")
        s = self.desk.settings()
        s["lanes"]["b"]["check"] = ""  # t2 needs no check
        s["concurrency"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        self.move_main()  # so t1 needs a merge check
        self.hansa("merge", t1)
        d.tick()
        self.assertEqual(self.desk.meta(t1)["merge_check"]["phase"], "running")
        out = self.hansa("merge", t2)
        self.assertIn(f"{t2} is not merged yet", out)
        self.assertIn(f"so it waits for {t1}'s merge check on lane a", out)
        self.assertIn(f"hansa wait {t2}", out)
        m2 = self.desk.meta(t2)
        self.assertEqual((m2["state"], m2["merge_check"]["phase"], m2["merge_check"]["plain"]), ("merging", "queued", True))
        waits = f"merge queued, to go in without a check if main has still not moved: waits for {t1}'s merge check on lane a"
        self.assertIn(f"{t2} b: Add b.txt\n      {waits}", views.status_text(views.status(self.desk)))
        self.assertIn(waits, views.show_text(self.desk, t2))
        self.assertIn(f"its merge is queued and waits for {t1}'s merge check", notify.task_line(self.desk, m2))
        d.tick()
        self.assertEqual(self.desk.meta(t2)["state"], "merging")  # t1's check still runs
        self.assertFalse((self.repo / "b.txt").exists())
        m1 = self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m1["state"], m2["state"]), ("merged", "merged"), (m1, m2))
        self.assertEqual(self.git_out("rev-parse", "main"), m2["merge_commit"])
        self.assertEqual(self.git_out("rev-list", "--parents", "-n", "1", "main").split()[1:], [m1["merge_commit"], m2["head"]])
        self.assertEqual(self.events("merge_check_base_moved"), [])  # t1's check was not run again
        self.assertEqual([e["task"] for e in self.events("merge_check_started")], [t1])
        merged = [e for e in self.events("task_merged") if e["task"] == t2]
        self.assertTrue(merged[0]["waited"])
        self.assertIn(f"{t2} merged into main in its turn", notify._item(self.desk, merged[0])[1])

    def test_a_merge_that_waited_its_turn_goes_in_without_a_check_with_its_lanes_merge_message(self):
        d, t1, t2 = self.two_lanes(check="sleep 1; test -f README.md")
        s = self.desk.settings()
        s["lanes"]["b"]["check"] = ""  # t2 needs no check
        s["concurrency"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("lane", "set", "b", "merge_message", "Merge {task} ({lane}): {title}")
        self.hansa("lane", "set", "b", "identity", "Bo Lane <bo@example.org>")
        self.move_main()  # so t1 needs a merge check
        self.hansa("merge", t1)
        d.tick()
        self.hansa("merge", t2)
        self.assertTrue(self.desk.meta(t2)["merge_check"]["plain"])
        m1 = self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m1["state"], m2["state"]), ("merged", "merged"), (m1, m2))
        self.assertEqual([e["task"] for e in self.events("merge_check_started")], [t1])  # none ran for t2
        self.assertEqual(self.git_out("log", "-1", "--format=%s", m2["merge_commit"]), f"Merge {t2} (b): Add b.txt")
        self.assertEqual(self.git_out("log", "-1", "--format=%an <%ae>|%cn <%ce>", m2["merge_commit"]),
                         "Bo Lane <bo@example.org>|Bo Lane <bo@example.org>")  # the lane's identity, plain merge too
        self.assertEqual(self.git_out("log", "-1", "--format=%s", m1["merge_commit"]), f"Merge {t1}: Add a.txt")
        self.assertEqual(self.git_out("rev-parse", "main"), m2["merge_commit"])

    def test_a_merge_that_waited_its_turn_and_was_refused_says_no_check_ran(self):
        d, t1, t2 = self.two_lanes(check="sleep 1; test -f README.md")
        s = self.desk.settings()
        s["lanes"]["b"]["check"] = ""  # t2 needs no check, and its lane has none
        s["concurrency"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        self.move_main()  # so t1 needs a merge check
        self.hansa("merge", t1)
        d.tick()
        self.hansa("merge", t2)
        sh("git", "checkout", "-q", "-b", "elsewhere", cwd=self.repo)  # the principal switched the checkout meanwhile
        self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m2["state"], m2["merge_check_result"]["waited"]), ("done", True), m2)
        says = "it waited its turn (it needed no check, and none ran), then was not merged: the checkout at"
        shown = views.show_text(self.desk, t2)
        self.assertIn(f"merge: {says}", shown)
        self.assertIn("is on elsewhere, not main", shown)
        self.assertNotIn("ran the lane's check there", shown)
        self.assertNotIn("FAILED", shown)
        self.assertNotIn("it checks the merge again", shown)
        self.assertIn(f"hansa merge {t2} again", shown)
        status = views.status_text(views.status(self.desk))
        self.assertIn(f"merge: {says}", status)
        self.assertNotIn("merge check FAILED", status.split(f"{t2} b:")[1].splitlines()[0])
        ended = [e for e in self.events("merge_check_ended") if e["task"] == t2]
        post = notify._item(self.desk, ended[0])[1]
        self.assertIn(f'''{t2}'s merge: it waited its turn (it needed no check, and none ran), then was not merged: '''
                      '''reason "the checkout at''', post)
        self.assertIn(f"hansa merge {t2} again", post)

    def test_a_merge_check_tells_a_session_that_hears_from_hansa_that_it_will_be_told(self):
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "true"
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.settle(Dispatcher(self.desk), tid)
        p, sock = self.session()
        with self.in_session(p, sock):  # no follower: it waits, as before
            out = self.hansa("merge", tid, "--recheck")
            self.assertIn(f"Wait for it: hansa wait {tid} (hansa show {tid} says where it is", out)
            self.assertIn(f"next: hansa wait {tid}: it merges by itself", views.show_text(self.desk, tid))
            self.assertIn("hansa wait <id>", views.status_text(views.status(self.desk)))
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "merge", tid])
            self.assertIn(f"Wait for it: hansa wait {tid}", str(e.exception.code))
        self.hansa("cancel", tid)
        self.hearing(p)
        with self.in_session(p, sock):
            out = self.hansa("merge", tid, "--recheck")
            self.assertIn(f"hansa tells this session when {tid} ends (hansa show {tid} says where it is", out)
            self.assertNotIn("hansa wait", out)
            shown = views.show_text(self.desk, tid)
            self.assertIn(f"next: hansa tells this session when {tid} ends: it merges by itself", shown)
            self.assertNotIn("hansa wait", shown)
            self.assertIn("hansa tells this session when each ends", views.status_text(views.status(self.desk)))
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "merge", tid])
            self.assertIn(f"hansa tells this session when {tid} ends", str(e.exception.code))
            self.assertNotIn("hansa wait", str(e.exception.code))

    def test_lane_remove_clears_the_worktree_of_a_lane_already_gone(self):
        self.hansa("lane", "add", "b", "--like", "a")
        wt = self.run_on("b")
        s = self.desk.settings()  # removed as lane remove did before it removed worktrees
        del s["lanes"]["b"]
        self.assertEqual(self.desk.save_settings(s), [])
        (wt / "new.txt").write_text("new\n")
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "remove", "b"])
        self.assertIn("the worktree of lane b was not removed", str(e.exception.code))
        self.assertIn("not committed: new.txt", str(e.exception.code))
        self.assertTrue(wt.exists())
        tid = self.desk.new_task("Something for b", lane="b")
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "remove", "b", "--discard"])
        self.assertIn(f"lane b, which is gone, still has {tid} queued", str(e.exception.code))
        self.desk.update(tid, state="cancelled")
        out = self.hansa("lane", "remove", "b", "--discard")
        self.assertNotIn("lane b removed", out)
        self.assertIn("what it held that no branch kept is dropped", out)
        self.assertFalse(wt.exists())
        self.assertNotIn(str(wt.resolve()), self.worktrees())
        self.assertIn("a", self.desk.settings()["lanes"])
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "remove", "b"])
        self.assertIn("there is no lane b, and no worktree of one", str(e.exception.code))

    def test_lane_try_shows_the_last_fifteen_carriage_return_updates_at_preview_width(self):
        from hansa import run

        self.hansa("lane", "set", "a", "check", "true")
        trial_dir = self.desk.state_dir / "tries" / "a"
        trial_dir.mkdir(parents=True)
        (trial_dir / "check.exit").write_text("0 1\n")
        progress = [f"update {n}\x07 " + "x" * 220 for n in range(3000)]
        (trial_dir / "check.log").write_bytes(("\r".join(progress) + "\r").encode("utf-8"))
        tip = self.git_out("rev-parse", "HEAD")
        run.ready_worktree(self.desk, self.repo, self.desk.worktrees_dir / "a", "try-a", tip)
        run.write_try(self.desk, "a", {"phase": "running", "id": "try", "check": "true", "onto": tip})
        with unittest.mock.patch.object(cli, "_await_try", side_effect=lambda desk, a, _id: run.finish_try(desk, a.name)):
            shown = self.hansa("lane", "try", "a")

        excerpt = shown.partition(", last lines:\n")[2].partition("\neach step's whole output")[0]
        tail = excerpt.split("\n")
        self.assertNotRegex(shown, r"[\r\x07]")
        self.assertLessEqual(max(map(len, tail)), 4 + 200)  # indentation plus the preview width
        self.assertEqual([line.split(r"\x07", 1)[0] for line in tail],
                         [f"    update {n}" for n in range(2985, 3000)])

    def test_the_web_command_with_no_input_prints_the_address_and_returns_as_its_help_says(self):
        env = {k: v for k, v in os.environ.items() if k not in ("HANSA_ROLE", "HANSA_TASK")}
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                            "web"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("/#t=", r.stdout)  # the key after #, which a browser sends to no server
        self.assertIn("hansa serve is not running, so the page will not open", r.stdout)  # no server here
        self.assertRegex(r.stdout, r"start it with hansa( --desk \S+)? up")
        self.assertNotIn("?t=", r.stdout)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["web", "--help"])
        self.assertIn("hansa web </dev/null", " ".join(out.getvalue().split()))

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_a_claude_code_sessions_variables_are_named_in_one_place_by_name_and_by_rule(self):
        import hansa
        for k in self.SESSION_ENV:
            self.assertTrue(hansa.session_var(k), k)
        for k in ("CLAUDE_CODE_SESSION_ANYTHING", "CLAUDE_CODE_CHILD_ANYTHING"):
            self.assertTrue(hansa.session_var(k), k)
        # how Claude Code runs, which hansa sets or passes on itself (the lane's env reaches a worker's commands
        # through CLAUDE_ENV_FILE): not a session's identity
        for k in ("CLAUDE_ENV_FILE", "CLAUDE_CODE_TMPDIR", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_MAX_RETRIES", "ANTHROPIC_BASE_URL",
                  "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "CLAUDE_CODE_SUBAGENT_MODEL", "HANSA_ROLE", "PATH"):
            self.assertFalse(hansa.session_var(k), k)
        self.assertEqual(hansa.without_session({**self.SESSION_ENV, "PATH": "/bin"}), {"PATH": "/bin"})

    def test_hansa_takes_a_claude_code_sessions_identity_out_of_its_environment_as_it_starts(self):
        code = str(Path(__file__).resolve().parent.parent)
        out = subprocess.run([sys.executable, "-c", "import hansa, json, os, subprocess; print(json.dumps("
                              "[hansa.SESSION, hansa.session_vars(), subprocess.run(['env'], capture_output=True, "
                              "text=True).stdout]))"],
                             env={**os.environ, **self.SESSION_ENV, "PYTHONPATH": code}, capture_output=True, text=True,
                             timeout=30)
        kept, names, child = json.loads(out.stdout)
        self.assertEqual(kept, self.SESSION_ENV)  # for what notifying needs (notify.session_here, notify on)
        self.assertEqual(names, sorted(self.SESSION_ENV))
        for k in self.SESSION_ENV:
            self.assertNotIn(f"\n{k}=", "\n" + child)  # nothing it starts gets them

    def test_the_desks_account_is_given_only_the_sessions_pid(self):
        with unittest.mock.patch.object(account, "runuser_bin", lambda: "/usr/sbin/runuser"), \
                unittest.mock.patch.dict(os.environ, self.SESSION_ENV):
            env = account._as("someone", ["add", "x"], self.desk.root)[1]
        self.assertEqual({k for k in env if k in self.SESSION_ENV}, {"CLAUDE_PID"})  # which session asked
        self.assertEqual(env["CLAUDE_PID"], "4242")
        import hansa
        with unittest.mock.patch.object(account, "runuser_bin", lambda: "/usr/sbin/runuser"), \
                unittest.mock.patch.dict(hansa.SESSION, {"CLAUDE_PID": "77", "CLAUDE_CODE_MESSAGING_TOKEN": "t"}):
            env = account._as("someone", ["add", "x"], self.desk.root)[1]  # as hansa took them out at its start
        self.assertEqual((env.get("CLAUDE_PID"), "CLAUDE_CODE_MESSAGING_TOKEN" in env), ("77", False))

    def test_notify_reads_the_session_hansa_took_out_of_its_environment(self):
        import hansa
        p, sock = self.session()
        with unittest.mock.patch.dict(hansa.SESSION, {"CLAUDE_PID": str(p.pid), "CLAUDE_CODE_MESSAGING_SOCKET": sock}):
            self.assertEqual(notify.session_here(), {"pid": p.pid, "start": notify.proc_start(p.pid)})

    def test_hansa_serve_started_in_a_claude_code_session_says_what_it_dropped(self):
        import hansa.run as run
        self.assertEqual(run.record_serve_session(self.desk), [])  # from a plain shell: nothing to say
        self.serving()
        pid = run.server_holder(self.desk)[0]
        write_json(self.desk.state_dir / "serve-session", {"pid": pid, "dropped": []})
        self.assertEqual(run.serve_session(self.desk), "")
        self.assertNotIn("Claude Code session", views.status_text(views.status(self.desk)))
        with unittest.mock.patch.dict(os.environ, self.SESSION_ENV):
            names = run.record_serve_session(self.desk)
            self.assertEqual({k for k in os.environ if k in self.SESSION_ENV}, set())  # out of its environment
        self.assertEqual(names, sorted(self.SESSION_ENV))
        rec = json.loads((self.desk.state_dir / "serve-session").read_text())
        self.assertEqual(rec, {"pid": os.getpid(), "dropped": names})
        self.assertEqual(run.serve_session(self.desk), "")  # another server's record (this process is not serving)
        write_json(self.desk.state_dir / "serve-session", {"pid": pid, "dropped": names})
        said = run.serve_session(self.desk)
        self.assertIn("hansa serve was started inside a Claude Code session", said)
        self.assertIn("CLAUDE_CODE_MESSAGING_TOKEN", said)
        self.assertIn("plain shell", said)
        self.assertIn(said, views.status_text(views.status(self.desk)).splitlines())
        explained = views.explain_text(self.desk, "server")
        self.assertIn(f"  now: {said}", explained)
        self.assertIn("CLAUDE_CODE_MESSAGING_*", explained)

    def test_hansa_serve_says_once_at_start_that_it_runs_in_a_claude_code_session(self):
        import hansa.web as web

        class Once:  # one round, then Ctrl+C
            def __init__(self, desk):
                pass

            def tick(self):
                raise KeyboardInterrupt
        err = io.StringIO()
        with unittest.mock.patch.dict(os.environ, self.SESSION_ENV), \
                unittest.mock.patch.object(web, "start_web", lambda *a: types.SimpleNamespace(server_address=("h", 1))), \
                unittest.mock.patch.object(cli, "Dispatcher", Once), \
                unittest.mock.patch.object(cli, "try_srt_at_start", lambda d: {}), \
                unittest.mock.patch.object(cli.alert, "start_thread", lambda d: None), \
                unittest.mock.patch.object(cli.signal, "signal"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            main(["--desk", str(self.desk.root), "serve", "--port", "0"])
        said = [x for x in err.getvalue().splitlines() if "Claude Code session" in x]
        self.assertEqual(len(said), 1, err.getvalue())
        self.assertTrue(said[0].startswith("hansa serve: hansa serve was started inside a Claude Code session"))
        self.assertIn("CLAUDE_CODE_SESSION_ID", said[0])
        self.assertEqual(json.loads((self.desk.state_dir / "serve-session").read_text())["dropped"],
                         sorted(self.SESSION_ENV))

    def test_the_web_command_refuses_in_a_claude_code_session_and_says_how_the_principal_opens_the_page(self):
        from hansa.desk import account_web_token
        bin_ = str(Path(__file__).resolve().parent.parent / "bin" / "hansa")
        env = {k: v for k, v in os.environ.items() if k not in ("HANSA_ROLE", "HANSA_TASK")}
        keys = (self.desk.web_token(), account_web_token())
        for given in ({"CLAUDE_CODE_SESSION_ID": "s"}, {"CLAUDECODE": "1"}, {"CLAUDE_CODE_MESSAGING_TOKEN": "t"},
                      self.SESSION_ENV):  # a session's Bash tool, its ! prefix, a tmux it opened: any of them set
            r = subprocess.run([bin_, "--desk", str(self.desk.root), "web"], input="", capture_output=True, text=True,
                               env={**env, **given}, timeout=30)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "")
            for key in keys:
                self.assertNotIn(key, r.stderr)
            self.assertNotIn("?t=", r.stdout + r.stderr)
            self.assertNotIn("#t=", r.stdout + r.stderr)
            self.assertIn("inside a Claude Code session", r.stderr)
            self.assertIn("ssh -L 8765:127.0.0.1:8765 HOST ", r.stderr)
            self.assertIn(f"--desk {self.desk.root} web", r.stderr)

    def test_what_the_setup_changes_is_set_aside_without_the_repositorys_hooks(self):
        ran = self.husky_hooks()
        s = self.desk.settings()
        s["lanes"]["a"]["setup"] = "echo 'lock v2' >> README.md"
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["files"]), ("done", ["hello.txt"]), m)
        stashes = sh_out("git", "-c", "core.hooksPath=/dev/null", "stash", "list", cwd=m["worktree"])
        self.assertIn("hansa: what the lane's setup changed", stashes)
        self.assert_no_hook_ran(ran)

    def test_retry_update_merges_the_base_in_without_the_repositorys_hooks(self):
        ran = self.husky_hooks()
        seen = self.tmp / "seen.txt"
        s = self.desk.settings()
        s["lanes"]["a"]["setup"] = "echo 'lock v2' >> README.md"
        s["lanes"]["a"]["env"] = {"FAKE_SEE": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        t1, t2 = self.desk.new_task("Add hello.txt"), self.desk.new_task("Add hello.txt too")
        for t in (t1, t2):
            self.settle(d, t)
        self.hansa("merge", t1)
        self.hansa("retry", t2, "--update", "keep", "the", "newer", "greeting")
        m = self.settle(d, self.desk.meta(t2)["replaced_by"])
        self.assertEqual(m["state"], "done", m)
        self.assertIn("<<<<<<<", seen.read_text())  # the markers were in the file when the worker started
        self.assertEqual(m["update_conflicts"], ["hello.txt"])
        self.assert_no_hook_ran(ran)

    def test_a_merge_checks_setup_runs_without_the_merged_trees_hooks(self):
        ran = self.husky_hooks()
        d, t1, t2 = self.two_lanes()
        s = self.desk.settings()
        s["lanes"]["b"].update(setup="echo 'lock v2' >> README.md", check="true")
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("merge", t1)
        calls = len(self.srt_calls())
        self.hansa("merge", t2)
        m = self.settle_merge(d, t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("merged", True), m)
        self.assertEqual(len(self.srt_calls()) - calls, 2)  # the merge check's setup and check ran
        self.assertIn("set aside", (self.desk.tasks_dir / t2 / "merge-setup.log").read_text())
        self.assert_no_hook_ran(ran)

    def test_failed_page_check_records_check_before_posting_waiting_tasks(self):
        why = unix_sockets_refused()
        if why:
            skip_in_sandbox(self, why, *NEED_UNIX_SOCKETS)
        self.failed_check_posts_waiting_tasks(page=True)

    def test_no_run_has_claude_codes_auto_memory_even_when_the_repository_turns_it_on(self):
        from hansa import cli, run
        (self.repo / ".claude").mkdir(exist_ok=True)
        (self.repo / ".claude" / "settings.json").write_text(json.dumps({"autoMemoryEnabled": True}))
        subprocess.run(["git", "add", ".claude/settings.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "memory on"],
                       cwd=self.repo, check=True)  # a host with no git identity (the Linux run) refuses a bare commit
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        s["lanes"]["a"]["env"] = {"FAKE_VERDICT": "holds"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-memory-0001")
        popen = run.subprocess.Popen
        for prov in ("claude", "mimo"):
            with self.subTest(provider=prov):
                s = self.desk.settings()
                s["lanes"]["a"]["providers"] = [prov]
                self.assertEqual(self.desk.save_settings(s), [])
                seen = {}

                def started(argv, **kwargs):
                    env = kwargs.get("env") or {}
                    if "HANSA_TASK" in env and "--settings" in argv:
                        seen[env["HANSA_TASK"]] = (env.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY"),
                                                   json.loads(argv[argv.index("--settings") + 1]).get("autoMemoryEnabled"))
                    return popen(argv, **kwargs)
                d = Dispatcher(self.desk)
                tid = self.desk.new_task(f"Add hello.txt on {prov}")
                with unittest.mock.patch.object(run.subprocess, "Popen", started):
                    self.settle(d, tid)
                    self.hansa("verify", tid, "the file's contents")
                    vid = self.desk.meta(tid)["verify"]
                    self.assertEqual(self.settle(d, vid)["verdict"], "holds")
                self.assertEqual(seen, {tid: ("1", False), vid: ("1", False)})  # a task and a verification
        self.assertNotIn("CLAUDE_CODE_DISABLE_AUTO_MEMORY", cli.coordinator_desk(self.desk, os.getuid())["env"])

    def test_the_coordinator_starts_on_an_entry_with_connection(self):
        from hansa import cli
        s = self.connection_settings()
        s["coordinator"]["provider"] = "kimi-two"
        self.assertEqual(self.desk.save_settings(s), [])
        started = cli.coordinator_desk(self.desk, os.getuid(), talk=False)
        self.assertEqual(started["model"], s["coordinator"].get("model") or "k3")
        self.assertEqual((started["env"]["ANTHROPIC_BASE_URL"], started["env"]["ANTHROPIC_AUTH_TOKEN"]),
                         ("https://api.example.test/anthropic", "sk-kimi-connection-key"))

    def test_wait_returns_when_a_task_ends(self):
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        tid = self.desk.new_task("Add hello.txt")
        d, stop, broke = Dispatcher(self.desk), threading.Event(), []

        def ticker():  # what stops it is raised here, not left to show as a task that never finished
            try:
                while not stop.is_set():
                    d.tick()
                    time.sleep(0.1)
            except BaseException as e:  # noqa: BLE001
                broke.append(e)
        th = threading.Thread(target=ticker)
        th.start()
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                main(["--desk", str(self.desk.root), "wait", "--timeout", "2", "--every", "0.1"])
        finally:
            stop.set()
            th.join()
        if broke:
            raise broke[0]
        self.assertIn(f"{tid} done", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--desk", str(self.desk.root), "wait"])
        self.assertIn("nothing to wait for", out.getvalue())

    def test_wait_with_only_open_todos_returns_without_waiting(self):
        self.desk.add_ask("Review access", holds=True)
        patcher, sleeps = self.patch_sleeps(lambda _: self.fail("waited on a to-do"))
        with patcher:
            out = self.hansa_out("wait")
        self.assertEqual(sleeps, [])
        self.assertIn("nothing to wait for", out)
        self.assertNotIn("no task finished", out)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["wait", "--help"])
        self.assertIn("nothing to wait for", " ".join(out.getvalue().split()))
        ids = re.search(r"tasks to watch \(default: ([^)]*)\)", " ".join(out.getvalue().split())).group(1)
        self.assertIn("merging", ids)  # the code waits for merging tasks too

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_startup_does_not_repeat_posted_ends_before_an_older_repaired_event(self):
        at = now() - 4000
        repaired = self.desk.new_task("Needs its end repaired")
        earlier = self.desk.new_task("End already posted before the repair")
        self.desk.update(repaired, state="done", finished=at, error="")
        self.desk.update(earlier, state="done", finished=at + 100, error="")
        self.desk.events_path.write_bytes(b"")
        self.desk.event("task_finished", ts=at + 100, task=earlier, state="done")
        Dispatcher(self.desk).recover_ends()
        self.assertEqual([e["task"] for e in self.events("task_finished")], [earlier, repaired])
        with unittest.mock.patch("hansa.desk.now", return_value=at + 3650):
            newer = self.desk.new_task("End posted after the repair")
        self.desk.update(newer, state="done", finished=at + 3650, error="")
        self.desk.event("task_finished", ts=at + 3650, task=newer, state="done")
        sock = "inbox-posted-ends"
        items = notify.items_for(self.desk, notify.read_log(self.desk, 0)[0],
                                 {"key": "probe", "session": None})
        self.assertEqual({item["key"][1] for item in items}, {earlier, repaired, newer})
        for item in items:
            notify.post(sock, notify.message(str(self.desk.root), [item["line"]]))
        before = self.desk.events_path.read_bytes()
        pos = notify.log_end(self.desk)
        Dispatcher(self.desk).recover_ends()
        Dispatcher(self.desk).recover_ends()
        self.assertEqual(self.desk.events_path.read_bytes(), before)
        self.assertEqual(notify.items_for(self.desk, notify.read_log(self.desk, pos)[0],
                                        {"key": "probe", "session": None}), [])
        self.assertEqual(len(self.posts(sock)), 3)

    def test_startup_repairs_an_end_lost_by_process_exit_and_a_follower_posts_it(self):
        from hansa import run
        p, sock = self.session()
        sess = {"pid": p.pid, "start": notify.proc_start(p.pid)}
        with self.in_session(p, sock):
            self.hansa_out("notify", "on")
            self.hansa_out("add", "Add hello.txt")
        tid = "t0001"
        proc = run.start(self.desk, tid, "a", "claude")
        self.assertIsNotNone(proc)
        self.assertEqual(proc.wait(timeout=30), 0)
        pos = notify.log_end(self.desk)
        self.stop_before_end_event(tid, "task_finished", "run.finish(desk, tid, 0)\n")
        saved = self.desk.meta(tid)
        self.assertEqual(saved["state"], "done")
        self.assertEqual(self.events("task_finished"), [])
        d = Dispatcher(self.desk)
        d.tick()
        feed = notify.handle(self.desk, {"op": "feed", "me": {"key": "5252-0123abcd", "session": sess},
                                         "pos": pos, "done": pos})
        self.assertEqual([x["key"] for x in feed["items"]], [["task", tid]])
        self.assertEqual(feed["items"][0]["review"], tid)
        first = self.soon(lambda: [x for x in self.posts(sock) if f"{tid} done" in x], timeout=30)
        self.assertEqual(len(first), 1)
        [event] = self.events("task_finished")
        self.assertEqual(event, {"ts": saved["finished"], "event": "task_finished", "task": tid,
                                 "state": "done", "provider": saved["provider"], "error": saved["error"]})
        end = notify.log_end(self.desk)
        d.tick()
        Dispatcher(self.desk).tick()
        self.assertEqual(len(self.events("task_finished")), 1)
        self.assertEqual(notify.items_for(self.desk, notify.read_log(self.desk, end)[0],
                                        {"key": "probe", "session": sess}), [])

    def test_startup_repaired_end_is_in_a_new_followers_catch_up(self):
        key, me = self.missed_a_server_stop()
        tid = self.desk.new_task("Ended while the session was away", session={"pid": 4242, "start": "boot:77"})
        self.desk.update(tid, state="done", finished=now(), error="")
        Dispatcher(self.desk).tick()
        caught = self.starts_again(me, {"state": "up", "pid": 123, "quiet": 0, "answers": True})
        self.assertEqual(len(caught["summary"]), 1)
        self.assertIn(f"{tid} done", caught["summary"][0])
        self.assertEqual(caught["missed"]["key"], key)

    def test_startup_preserves_a_queued_tasks_cancel_without_posting_an_end(self):
        owner = {"pid": 4242, "start": "boot:77"}
        other = {"pid": 4343, "start": "boot:88"}
        tid = self.desk.new_task("Cancel before it starts", session=owner)
        with unittest.mock.patch.object(notify, "session_here", return_value=owner):
            self.hansa("cancel", tid)
        self.assertEqual(self.desk.meta(tid)["state"], "cancelled")
        self.assertEqual([e["task"] for e in self.events("task_cancel")], [tid])
        self.assertEqual(self.events("task_finished"), [])
        before = self.desk.events_path.read_bytes()
        pos = notify.log_end(self.desk)
        Dispatcher(self.desk).tick()
        Dispatcher(self.desk).tick()
        self.assertEqual(self.desk.events_path.read_bytes(), before)
        for sess in (owner, other):
            feed = notify.handle(self.desk, {"op": "feed", "me": {"key": "5252-0123abcd", "session": sess},
                                             "pos": pos, "done": pos})
            self.assertEqual(feed["items"], [])

    def test_a_task_that_ends_after_its_check_is_posted_once_to_its_session(self):
        held = cli.hold_server_lock(self.desk)  # this test drives the running server's dispatcher by hand
        self.addCleanup(held.close)
        self.round_at(0)
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "true"
        self.assertEqual(self.desk.save_settings(s), [])
        p, sock = self.session()
        with self.in_session(p, sock):
            self.assertIn("now posts to this session", self.hansa_out("notify", "on"))
            self.hansa_out("add", "Add hello.txt")
        self.assertEqual(self.desk.meta("t0001")["session"]["pid"], p.pid)
        d = Dispatcher(self.desk)
        until(self, lambda: self.desk.meta("t0001").get("phase") == "checking", tick=d.tick, desks=(self.desk,))
        self.posted_through(sock)  # the follower sees the worker's end before the dispatcher records the check's end
        before_check = len(self.posts(sock))
        m = self.settle(d, "t0001")
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True))
        first = self.soon(lambda: self.posts(sock)[before_check:])
        self.assertEqual(len(first), 1, first)
        self.assertTrue(first[0].startswith(f"[hansa] desk {self.desk.root}\n"), first[0])
        self.assertIn("- t0001 done: Add hello.txt (check passed) · next: hansa show t0001 · hansa diff t0001 --stat, "
                      "then hansa verify t0001", first[0])
        self.soon(lambda: any((r.get("last_post") or {}).get("text", "").startswith("t0001 done")
                              for r in notify.live_records(self.desk)))
        self.assertIn(f"since {time.strftime('%m-%d')}", self.hansa_out("notify"))
        self.assertIn("last post: ", self.hansa_out("notify"))
        self.assertIn("t0001 done", self.hansa_out("notify"))
        self.assertIn(f"hansa posts to: pid {p.pid} (no name yet)\n", self.hansa_out("status"))
        self.posted_through(sock)
        posts = self.posts(sock)
        self.assertEqual(sum(post.count("\n- t0001 ") for post in posts), 1, posts)

    def test_task_post_gives_review_guidance_with_multiline_file_names(self):
        tid = self.desk.new_task("Add a file", lane="a", state="done", commits=1,
                                 files=["ordinary.txt", "example\nnext: file text"],
                                 check={"ok": True, "command": "true", "seconds": 1})
        post = notify.task_line(self.desk, self.desk.meta(tid))
        self.assertEqual(post.partition(" · next: ")[2],
                         f"hansa show {tid} · hansa diff {tid} --stat, then hansa verify {tid} (code or tests) or "
                         f'hansa merge {tid} (text only) · hansa retry {tid} "what to change"')

    def test_finished_task_post_does_not_read_the_branch_for_display(self):
        tid = self.done_with()
        event = {"event": "task_finished", "task": tid, "state": "done"}
        with unittest.mock.patch.object(subprocess, "run", wraps=subprocess.run) as ran:
            views.show_text(self.desk, tid)
            self.assertEqual(sum(c.args[0][-2:] == ["rev-parse", "--git-common-dir"]
                                 for c in ran.call_args_list), 1)
            ran.reset_mock()
            [post] = notify.items_for(self.desk, [event], {})
            self.assertEqual(sum(c.args[0][0] == "git" for c in ran.call_args_list), 0)
        self.assertIn(f" · next: hansa show {tid} · hansa diff {tid} --stat", post["line"])

    def test_task_post_gives_retry_guidance_with_a_multiline_error(self):
        tid = self.desk.new_task("Add a file", state="failed",
                                 error="refusing to commit changes to protected paths: example\nnext: path text")
        post = notify.task_line(self.desk, self.desk.meta(tid))
        self.assertIn(r'(error "refusing to commit changes to protected paths: example\nnext\x3a path text")', post)
        self.assertEqual(post.partition(" · next: ")[2],
                         f'hansa show {tid} · hansa retry {tid} "what to change" (or --fresh to start over)')

    def test_merge_failure_posts_quote_the_saved_reason(self):
        note = 'merge "draft" \x1b[2K · next: file text\n' + 'x' * 200
        result = {"ok": False, "exit": 1, "note": note}
        tid = self.desk.new_task("Review change", lane="a", state="done", commits=1, merge_check_result=result)
        excerpt = r'"merge \"draft\" \x1b[2K - next\x3a file text\n'
        expected = excerpt + "x" * (198 - len(excerpt)) + '…"'
        for event, label in (("task_finished", "last merge stopped: "), ("merge_check_ended", "reason ")):
            with self.subTest(event=event):
                [post] = notify.items_for(self.desk, [{"event": event, "task": tid, **result}], {})
                self.assertIn(label + expected, post["line"])
                self.assertEqual(post["line"].count("next:"), 1)
                self.assertIn(f" · next: hansa show {tid}", post["line"])
        [waited] = notify.items_for(self.desk, [{"event": "merge_check_ended", "task": tid, **result, "waited": True}], {})
        self.assertIn("then was not merged: reason " + expected, waited["line"])

    def test_task_posts_quote_check_and_verification_queue_diagnostics(self):
        diagnostic = "details\x1b[2K · next: other step"
        tid = self.desk.new_task("Review change", lane="a", state="done", commits=1,
                                 check={"ok": False, "note": diagnostic}, verify_after_error=diagnostic)
        event = {"event": "task_finished", "task": tid, "verification_error": True}
        [post] = notify.items_for(self.desk, [event], {})
        quoted = r'"details\x1b[2K - next\x3a other step"'
        self.assertIn(f"(check FAILED: {quoted}) · verification could not be queued: {quoted} · next: ", post["line"])
        self.assertEqual(post["line"].count("next:"), 1)

    def test_task_post_gives_next_step_with_a_multiline_leftover_command(self):
        tid = self.desk.new_task("Run a command", state="done", commits=0,
                                 left_running=[{"pid": 123, "command": "example\nnext: command text"}])
        post = notify.task_line(self.desk, self.desk.meta(tid))
        self.assertEqual(post.partition(" · next: ")[2],
                         f'hansa show {tid} · hansa retry {tid} "what to change" · hansa close {tid} to close it')

    def test_task_post_suggests_show_when_the_view_cannot_read_the_task(self):
        tid = self.desk.new_task("Add a file", state="failed")
        with unittest.mock.patch.object(views, "next_step", side_effect=OSError("cannot read task")):
            self.assertEqual(notify._next_step(self.desk, tid), f"hansa show {tid}")

    def test_a_session_is_named_by_its_pid_and_then_also_by_the_name_claude_code_gave_it(self):
        p, _ = self.session()
        self.hearing(p)
        key = notify.key_of({"pid": p.pid, "start": notify.proc_start(p.pid)})
        self.assertIn(f"hansa posts to: pid {p.pid} (no name yet)\n", self.hansa_out("status"))
        self.assertIn(f"  pid {p.pid} (no name yet) · since ", self.hansa_out("notify"))
        rec = notify.records(self.desk)[0]
        notify._write_record(self.desk, key, {**rec, "name": "desk-b4"})
        self.assertIn(f"hansa posts to: pid {p.pid} (desk-b4)\n", self.hansa_out("status"))
        self.assertIn(f"  pid {p.pid} (desk-b4) · since ", self.hansa_out("notify"))
        self.assertIn(f"session pid {p.pid} (desk-b4) ended", notify.missed_head(
            {"pid": p.pid, "name": "desk-b4", "session_ended": True, "at": time.time()}))

    def test_status_and_notify_start_no_claude_and_show_the_name_the_follower_recorded(self):
        p, sock = self.session()
        # the follower (its own process) names the session as on a desk: by `claude agents --json`, here a
        # stand-in that lists it once the test says so. Its record is the follower's: written with each feed.
        listed = self.tmp / "agents.json"
        claude = self.tmp / "named" / "claude"
        claude.parent.mkdir()
        claude.write_text("#!/usr/bin/env python3\nimport os, sys\n"
                          "if sys.argv[1:3] != ['agents', '--json']:\n    sys.exit('only agents --json here')\n"
                          f"sys.stdout.write(open({str(listed)!r}).read() if os.path.exists({str(listed)!r}) "
                          "else '[]')\n")
        claude.chmod(0o755)
        os.environ["HANSA_CLAUDE"] = str(claude)
        from hansa import build
        build()  # hansa's own commit, which status shows: git once, not claude, whichever test runs first
        with unittest.mock.patch.object(notify, "agents_rows", side_effect=AssertionError("claude was started")), \
                unittest.mock.patch.object(notify.subprocess, "run", side_effect=AssertionError("a program ran")):
            with self.in_session(p, sock):
                self.assertIn(f"now posts to this session, pid {p.pid} (no name yet), through",
                              self.hansa_out("notify", "on"))
            self.assertIn(f"hansa posts to: pid {p.pid} (no name yet)", self.hansa_out("status"))
            self.assertIn(f"  pid {p.pid} (no name yet) · since ", self.hansa_out("notify"))
            write_json(listed, [{"pid": p.pid, "name": "desk-87"}])
            # Its first name lookup is after 5 s; a missing listing gets its own retry 15 s later.
            self.soon(lambda: f"hansa posts to: pid {p.pid} (desk-87)" in self.hansa_out("status"), timeout=60)
            self.assertIn(f"hansa posts to: pid {p.pid} (desk-87)", self.hansa_out("status"))
            self.assertIn(f"  pid {p.pid} (desk-87) · since ", self.hansa_out("notify"))
            with self.in_session(p, sock):
                self.assertIn(f"already notifies this session, pid {p.pid} (desk-87);", self.hansa_out("notify", "on"))
        with self.in_session(p, sock):
            self.hansa_out("notify", "off")

    def test_a_follower_looks_a_missing_name_up_again_later_each_time_up_to_five_minutes(self):
        clock, looked = [1000.0], []
        with unittest.mock.patch.object(notify.time, "time", side_effect=lambda: clock[0]):
            namer = notify.Namer(1, first=5, look=lambda: looked.append(clock[0]) or "")
            for _ in range(2000):
                namer.tick()
                if namer.thread:
                    namer.thread.join()
                clock[0] += 1
        self.assertEqual([b - a for a, b in zip(looked, looked[1:])][:8],
                         [16, 31, 61, 121, 241, 301, 301, 301])  # one second of the loop's own after each
        self.assertEqual(looked[0], 1005)
        n = len(looked)
        namer.look = lambda: looked.append(clock[0]) or "desk-87"
        with unittest.mock.patch.object(notify.time, "time", side_effect=lambda: clock[0]):
            for _ in range(700):
                self.assertIn(namer.tick(), ("", "desk-87"))
                if namer.thread:
                    namer.thread.join()
                clock[0] += 1
        self.assertEqual(namer.name, "desk-87")
        self.assertLessEqual(len(looked) - n, 3)  # once named, every five minutes: Claude Code may rename it

    def test_posting_does_not_wait_for_a_name_lookup(self):
        release = threading.Event()
        self.addCleanup(release.set)
        namer = notify.Namer(1, "old", first=0, look=lambda: release.wait(10) and "desk-87")
        self.assertEqual(namer.tick(), "old")  # the lookup started, and runs on by itself
        self.assertEqual(namer.tick(), "old")
        self.assertTrue(namer.thread.is_alive())
        release.set()
        namer.thread.join()
        self.assertEqual(namer.tick(), "desk-87")
        self.assertEqual(notify.NAME_LIMIT, 10)  # and a lookup that hangs is cut short
        with unittest.mock.patch.object(notify.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 10)) \
                as run:
            self.assertEqual(notify.session_name(1, notify.NAME_LIMIT), "")
        self.assertEqual(run.call_args.kwargs["timeout"], 10)

    def test_a_follower_posts_while_its_name_lookup_hangs(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "m", "effort": "", "base_url": "https://x"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.add_ask("Please fill in mimo's key")
        p, sock = self.session()
        sess = {"pid": p.pid, "start": notify.proc_start(p.pid)}
        key = notify.key_of(sess)
        started, release, got, broke = threading.Event(), threading.Event(), {}, []

        def look(pid, timeout=15):
            started.set()
            release.wait(60)
            return {"name": "desk-87", "status": "busy"}

        def meanwhile():  # the follower runs in this test's own thread; this plays the desk around it
            try:
                self.assertTrue(started.wait(30), "the follower never looked the name up")
                self.desk.write_key("mimo", "sk-mimo-12345678")  # a line for the session, while the lookup hangs
                got["posts"] = self.soon(lambda: self.posts(sock), timeout=10)
                self.assertFalse(release.is_set())
                release.set()
                got["name"] = self.soon(lambda: [r.get("name") for r in notify.records(self.desk)
                                                 if r.get("name")], timeout=10)
            except BaseException as e:  # noqa: BLE001 - raised again once the follower ended
                broke.append(e)
            finally:
                release.set()
                p.kill()
                p.wait()

        was = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, was)
        th = threading.Thread(target=meanwhile)
        with unittest.mock.patch.object(notify, "session_row", look), \
                contextlib.redirect_stdout(io.StringIO()):
            th.start()
            self.assertEqual(notify.follow(self.desk, key, sess, sock, "n"), 0)
        th.join()
        if broke:
            raise broke[0]
        self.assertIn("- mimo is ready now: done? Still open: to-do #1", got["posts"][0])
        self.assertEqual(got["name"], ["desk-87"])  # and what the lookup found is recorded once it ends

    def test_two_sessions_each_hear_their_own_tasks_and_both_hear_one_from_a_shell(self):
        (a, sa), (b, sb) = self.session(), self.session()
        for p, sock in ((a, sa), (b, sb)):
            with self.in_session(p, sock):
                self.hansa_out("notify", "on")
        with self.in_session(a, sa):
            self.hansa_out("add", "Task of a")
        with self.in_session(b, sb):
            self.hansa_out("add", "Task of b")
        self.hansa_out("add", "Task from a shell")  # no session: nobody's own
        d = Dispatcher(self.desk)
        for tid in ("t0001", "t0002", "t0003"):
            self.settle(d, tid)
        self.posted_through(sa, sb)
        heard_a, heard_b = "".join(self.posts(sa)), "".join(self.posts(sb))
        self.assertIn("t0001 done", heard_a)
        self.assertIn("t0003 done", heard_a)
        self.assertIn("t0002 done", heard_b)
        self.assertIn("t0003 done", heard_b)
        self.assertNotIn("t0002", heard_a)
        self.assertNotIn("t0001", heard_b)
        self.assertEqual(sorted(r["session"]["pid"] for r in notify.live_records(self.desk)), sorted([a.pid, b.pid]))
        self.assertIn("hansa notifies 2 session(s)", self.hansa_out("notify"))

    def test_a_cancel_is_not_posted_to_the_session_that_made_it(self):
        (a, sa), (b, sb) = self.session(), self.session()
        with self.in_session(a, sa):
            for title in ("Cancelled by a", "Cancelled by b", "Cancelled from a shell", "Verified, then cancelled"):
                self.hansa_out("add", title)
        vid = self.desk.new_task("Verify t0004", kind="verify", parent="t0004", lane="a")
        self.desk.update("t0004", state="done", verify=vid)
        self.desk.update(vid, state="running")
        with self.in_session(a, sa):
            self.hansa_out("cancel", "t0001")
            self.hansa_out("close", "t0004")  # and so its running verification, which hansa serve then stops
        self.desk.update(vid, state="cancelled", error="cancelled")
        with self.in_session(b, sb):
            self.hansa_out("cancel", "t0002")
        self.hansa_out("cancel", "t0003")
        sess = {p: {"pid": p.pid, "start": notify.proc_start(p.pid)} for p in (a, b)}
        events = [{"event": "task_finished", "task": t, "state": "cancelled"}
                  for t in ("t0001", "t0002", "t0003", "t0004", vid)]
        heard = {p: [x["key"][1] for x in notify.items_for(self.desk, events, {"key": "k", "session": sess[p]})]
                 for p in (a, b)}
        self.assertEqual(heard[a], ["t0002", "t0003"])  # neither what a cancelled nor the verification that went with it
        self.assertEqual(heard[b], ["t0001", "t0003", "t0004", vid])
        self.assertEqual(self.desk.meta(vid)["cancel_by"], sess[a])

    def test_a_queued_cancel_or_a_done_close_from_elsewhere_is_posted_to_the_session_that_made_it(self):
        # as the commands log them: a queued task's cancel and a done task's close write task_cancel and no
        # task_finished; a running task's cancel is posted when hansa serve has stopped it (its task_finished)
        (a, sa), (b, sb) = self.session(), self.session()
        with self.in_session(a, sa):
            for title in ("Cancelled by b", "Cancelled from a shell", "Closed by b", "Cancelled by a", "Running"):
                self.hansa_out("add", title)
        self.desk.update("t0003", state="done", finished=time.time())
        self.desk.update("t0005", state="running")
        start = notify.log_end(self.desk)
        with self.in_session(b, sb):
            self.hansa_out("cancel", "t0001")
            self.hansa_out("close", "t0003")
            self.hansa_out("cancel", "t0005")  # still running: hansa serve stops it and writes its end
        self.hansa_out("cancel", "t0002")
        with self.in_session(a, sa):
            self.hansa_out("cancel", "t0004")
        events, _ = notify.read_log(self.desk, start)
        sess = {p: {"pid": p.pid, "start": notify.proc_start(p.pid)} for p in (a, b)}
        heard = {p: {x["key"][1]: x["line"] for x in notify.items_for(self.desk, events, {"key": "k", "session": sess[p]})}
                 for p in (a, b)}
        self.assertEqual(sorted(heard[a]), ["t0001", "t0002", "t0003"])
        self.assertIn("t0001 cancelled: Cancelled by b (cancelled before it started) · next: hansa show t0001",
                      heard[a]["t0001"])
        self.assertIn("t0002 cancelled: Cancelled from a shell (cancelled before it started)", heard[a]["t0002"])
        self.assertIn("t0003 cancelled: Closed by b (closed without merging)", heard[a]["t0003"])
        self.assertEqual(sorted(heard[b]), ["t0002", "t0004"])  # not what b cancelled or closed itself

    def test_a_title_that_is_not_utf8_is_posted_with_the_byte_replaced_and_posting_goes_on(self):
        a, sa = self.session()
        with self.in_session(a, sa):
            self.hansa_out("notify", "on")
            # as `hansa add --title $'fix caf\xe9 menu'` gives it from a shell
            self.hansa_out("add", "--title", os.fsdecode(b"fix caf\xe9 menu"), "Fix the menu")
        self.settle(Dispatcher(self.desk), "t0001")
        said = self.soon(lambda: [x for x in self.posts(sa) if "t0001" in x], timeout=60)
        self.assertIn("- t0001 done: fix caf\ufffd menu", said[0])
        with self.in_session(a, sa):
            self.hansa_out("add", "Then this")
        self.settle(Dispatcher(self.desk), "t0002")
        self.assertIn("- t0002 done: Then this", self.soon(lambda: [x for x in self.posts(sa) if "t0002" in x],
                                                           timeout=60)[0])
        self.assertTrue(notify.live_records(self.desk))
        self.assertEqual(notify.clean("caf\udce9 \ud800"), "caf\ufffd \ufffd")

    def test_a_feed_with_nothing_new_reads_no_records_and_writes_the_followers_only_on_a_change_or_every_ten_s(self):
        t0 = time.time()
        clock = [t0]
        fake = unittest.mock.Mock(wraps=time, time=lambda: clock[0])
        me = {"key": "4242-0123abcd", "session": {"pid": 4242, "start": "x"}, "name": "", "last_post": None}
        f = notify.register_dir(self.desk) / f"{me['key']}.json"
        self.desk.event("note")
        end = notify.log_end(self.desk)
        with unittest.mock.patch.object(notify, "time", fake), \
                unittest.mock.patch.object(notify, "now", lambda: clock[0]), \
                unittest.mock.patch.object(notify, "live_records", wraps=notify.live_records) as lives:
            feed = lambda done: notify.handle(self.desk, {"op": "feed", "me": me, "pos": end, "done": done})
            for dt, done, seen in ((0, end, 0), (1, end, 0), (9.9, end, 0), (10, end, 10), (15, end, 10),
                                   (20, end, 20), (21, 0, 21), (22, 0, 21)):  # every 10 s, and when its position moves
                clock[0] = t0 + dt
                self.assertEqual(feed(done)["items"], [])
                self.assertEqual((notify.read_json(f)["seen"] - t0, notify.read_json(f)["pos"]), (seen, done), dt)
            self.assertEqual(lives.call_count, 0)  # no new events: nothing to sort out
            me["last_post"], clock[0] = {"at": t0, "text": "posted"}, t0 + 23  # what hansa notify shows: at once
            feed(0)
            rec = notify.read_json(f)
            self.assertEqual((rec["last_post"]["text"], rec["seen"]), ("posted", t0 + 23))
            self.desk.event("note")
            feed(0)
            self.assertEqual(lives.call_count, 1)

    def test_a_follower_ends_with_its_session_and_the_next_one_first_says_what_was_missed(self):
        a, sa = self.session()
        with self.in_session(a, sa):
            self.hansa_out("notify", "on")
        self.soon(lambda: notify.live_records(self.desk))
        a.kill()
        a.wait()
        self.soon(lambda: all(r.get("ended") for r in notify.records(self.desk)))  # it ended with the session
        self.assertIsNone(notify.running(self.desk, notify.key_of({"pid": a.pid, "start": notify.proc_start(a.pid)})))
        self.assertEqual(notify.live_records(self.desk), [])
        self.hansa_out("add", "Added while nobody listened")
        self.assertEqual(self.settle(Dispatcher(self.desk), "t0001")["state"], "done")
        with self.in_session(a, sa):
            self.assertIn("does not notify this session", self.hansa_out("notify", "off"))
        b, sb = self.session()
        with self.in_session(b, sb):
            self.hansa_out("notify", "on")
        first = self.soon(lambda: self.posts(sb))
        self.assertEqual(len(first), 1, first)
        # whose it is: the session that ended and when, not "no session heard" (another may have heard all along)
        head = first[0].splitlines()[0]
        self.assertRegex(head, rf": session pid {a.pid} \(no name yet\) ended at \d\d:\d\d; since then, for its tasks and requests:$")
        self.assertEqual(notify.missed_head({"pid": 16686, "name": "ntA", "session_ended": True,
                                             "at": time.mktime((2026, 9, 26, 22, 55, 0, 0, 0, -1))}),
                         "session pid 16686 (ntA) ended at 22:55; since then, for its tasks and requests:")
        self.assertIn("- t0001 done: Added while nobody listened", first[0])
        self.hansa_out("add", "Added after")  # then it carries on from the end of the log
        self.settle(Dispatcher(self.desk), "t0002")
        later = self.soon(lambda: self.posts(sb)[1:])
        self.assertIn("- t0002 done: Added after", later[0])
        self.assertNotIn("t0001", later[0])
        self.assertEqual(self.posts(sa), [])

    def test_what_an_ended_session_missed_is_posted_once(self):
        a, sa = self.session()
        with self.in_session(a, sa):
            self.hansa_out("notify", "on")
        self.soon(lambda: notify.live_records(self.desk))
        a.kill()
        a.wait()
        self.soon(lambda: all(r.get("ended") for r in notify.records(self.desk)))
        self.hansa_out("add", "Added while nobody listened")
        self.settle(Dispatcher(self.desk), "t0001")
        b, sb = self.session()
        with self.in_session(b, sb):
            self.hansa_out("notify", "on")
        self.assertIn("t0001 done", self.soon(lambda: self.posts(sb))[0])
        ended = self.soon(lambda: [r for r in notify.records(self.desk) if r["session"]["pid"] == a.pid
                                   and r.get("caught_up")])
        self.assertTrue(ended[0]["ended"])
        c, sc = self.session()  # a third session: B told it already, and has heard everything since
        with self.in_session(c, sc):
            self.hansa_out("notify", "on")
        self.soon(lambda: [r for r in notify.live_records(self.desk) if r["session"]["pid"] == c.pid])
        posts = self.soon(lambda: self.posts(sc))  # no server runs: C hears only its startup notice
        self.assertEqual(len(posts), 1, posts)
        self.assertNotIn("t0001", posts[0])
        self.assertNotRegex(posts[0], r"session pid .* ended at")
        lines = posts[0].splitlines()
        self.assertEqual(len(lines), 2, posts[0])
        self.assertEqual(lines[0], f"[hansa] desk {self.desk.root}")
        self.assertTrue(lines[1].startswith("- hansa serve is not running:"), posts[0])
        self.assertIn("next: hansa up", lines[1])
        self.assertEqual(len(self.posts(sb)), 1)

    def test_a_server_stop_missed_while_away_is_not_posted_when_the_server_runs_again(self):
        key, me = self.missed_a_server_stop()
        r = self.starts_again(me, {"state": "up", "pid": 123, "quiet": 0, "answers": True})
        self.assertEqual(r["summary"], [])  # no post: nothing starts a turn
        self.assertIsNone(r["missed"])
        self.assertIn("caught_up", notify.read_json(notify.register_dir(self.desk) / f"{key}.json"))

    def test_a_task_ended_too_is_posted_without_the_server_stop_it_missed(self):
        key, me = self.missed_a_server_stop()
        tid = self.desk.new_task("Added while nobody listened")
        self.desk.update(tid, state="done")
        self.desk.event("task_finished", task=tid, state="done")
        r = self.starts_again(me, {"state": "up", "pid": 123, "quiet": 0, "answers": True})
        self.assertEqual(len(r["summary"]), 1, r["summary"])
        self.assertIn(f"{tid} done: Added while nobody listened", r["summary"][0])
        self.assertNotIn("hansa serve stopped", r["summary"][0])
        self.assertIsNotNone(r["missed"])  # the task's line is still posted, as the ended session's

    def test_a_server_busy_or_stuck_when_the_next_follower_starts_is_not_told_it_stopped(self):
        for state in ("busy", "stuck"):
            with self.subTest(state=state):
                desk = init_desk(self.tmp / f"desk-{state}", "", "a")
                key, me = self.missed_a_server_stop(desk)
                r = self.starts_again(me, {"state": state, "pid": 123, "quiet": 900, "answers": False}, desk)
                self.assertEqual(r["summary"], [])
                self.assertIn("caught_up", notify.read_json(notify.register_dir(desk) / f"{key}.json"))

    def test_a_follower_killed_outright_counts_as_ended_when_the_next_one_starts(self):
        a, sa = self.session()
        with self.in_session(a, sa):
            self.hansa_out("notify", "on")
        live = self.soon(lambda: notify.live_records(self.desk))
        follower = notify.running(self.desk, live[0]["key"])
        self.assertEqual(live[0]["follower"], {"pid": follower["pid"], "start": follower["start"]})
        os.kill(follower["pid"], signal.SIGKILL)
        self.soon(lambda: not notify.alive(follower["pid"], follower["start"]))
        self.assertTrue(notify.live_records(self.desk))  # seen seconds ago: it would count as live for 30 s
        self.hansa_out("add", "Added while its follower was dead")
        self.settle(Dispatcher(self.desk), "t0001")
        with self.in_session(a, sa):
            self.assertIn("now posts to this session", self.hansa_out("notify", "on"))
        first = self.soon(lambda: self.posts(sa))
        self.assertIn(f"hansa stopped posting to session pid {a.pid} (no name yet) at ", first[0])
        self.assertIn("- t0001 done: Added while its follower was dead", first[0])

    def test_srt_that_cannot_run_is_posted_once_until_it_runs_again(self):
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "true"  # a lane that needs srt
        self.assertEqual(self.desk.save_settings(s), [])
        p, sock = self.session()
        with self.in_session(p, sock):
            self.hansa_out("notify", "on")
        self.soon(lambda: notify.live_records(self.desk))

        def tried(ran):  # a try of srt, as before each setup or check: its record, and the event
            said = "" if ran else "env: node: No such file or directory (exit 127)"
            write_json(self.desk.state_dir / "srt.json", {"found": True, "path": "/x/srt", "ran": ran, "said": said,
                                                          "at": now()})
            self.desk.event("srt_tried", found=True, path="/x/srt", ran=ran, said=said)

        def told():
            return [x for x in self.posts(sock) if "could not run srt" in x]
        tried(False)
        self.soon(told)
        tried(False)
        tried(False)
        self.posted_through(sock)
        self.assertEqual(len(told()), 1)
        tried(True)
        self.posted_through(sock)
        tried(False)  # it ran in between: this is news again
        self.soon(lambda: len(told()) == 2)

    def test_sleep_does_not_make_server_state_stuck_or_server_news_post_a_notice(self):
        from hansa import run
        at = 1700000000.0
        self.server_recorded_at(at, 1000.0)
        with unittest.mock.patch.object(time, "time", return_value=at + 16 * 60), \
                unittest.mock.patch.object(time, "clock_gettime", return_value=1005.0) as mono:
            self.assertEqual(run.server_state(self.desk),
                             {"state": "up", "pid": os.getpid(), "quiet": 5, "answers": True})
            st = views.status(self.desk)
            self.assertEqual(st["server_seconds_ago"], 5)
            self.assertEqual(notify.server_news(st, [], True, 0.0, 0.0), ([], 0.0, 0.0))
            self.assertIn("server up ·", self.hansa_out("status"))
            self.assertIn("now: server up", self.hansa_out("explain", "server"))
            self.assertEqual(run.last_round(self.desk), at)  # still a wall-clock timestamp
            mono.return_value = 1045.0
            self.assertEqual((run.server_state(self.desk)["state"], run.server_state(self.desk)["quiet"]),
                             ("busy", 45))
            self.assertIn("no round finished for 45 seconds", self.hansa_out("status"))
            self.assertIn("no round finished for 45 seconds", self.hansa_out("explain", "server"))

    def test_sixteen_minutes_awake_makes_server_state_stuck_and_server_news_post_a_notice(self):
        from hansa import run
        at = 1700000000.0
        self.server_recorded_at(at, 1000.0)
        with unittest.mock.patch.object(time, "time", return_value=at + 16 * 60), \
                unittest.mock.patch.object(time, "clock_gettime", return_value=1960.0):
            self.assertEqual(run.server_state(self.desk),
                             {"state": "stuck", "pid": os.getpid(), "quiet": 960, "answers": False})
            st = views.status(self.desk)
            self.assertEqual(st["server_seconds_ago"], 960)
            items, down, stuck = notify.server_news(st, [], True, 0.0, 0.0)
            self.assertEqual((len(items), down, stuck), (1, 0.0, at + 960))
            for said in (items[0]["line"], self.hansa_out("status"), self.hansa_out("explain", "server")):
                self.assertIn("16 minutes: busy or stuck", said)
            self.assertIn("hansa explain server", items[0]["line"])

    def test_a_gone_server_is_posted_and_so_is_the_next_one_that_runs(self):
        srv = self.serving()
        p, sock = self.session()
        with self.in_session(p, sock):
            self.hansa_out("notify", "on")
        self.soon(lambda: notify.live_records(self.desk))
        srv.kill()
        srv.wait()  # its heartbeat is fresh, but the process serve.lock names is gone
        told = self.soon(lambda: "not running" in self.server_posts(sock) and self.server_posts(sock))
        self.assertIn("hansa serve is not running (it stopped without a word): no task starts or ends until it runs "
                      "again · next: hansa up", told)
        self.assertFalse(views.status(self.desk)["server_up"])
        self.assertIn("server NOT running", self.hansa_out("status"))
        self.assertIn("now: server NOT running", self.hansa_out("explain", "server"))
        self.assertNotIn("hansa serve runs again", told)
        again = self.serving()  # a server started again
        self.soon(lambda: "hansa serve runs again" in self.server_posts(sock))
        again.kill()
        again.wait()
        self.assertFalse(views.status(self.desk)["server_up"])

    def test_a_server_stop_notice_names_the_desk_for_a_session_outside_it(self):
        gone = {"state": "gone", "pid": None, "answers": False}
        named = shlex.join(["hansa", "--desk", str(self.desk.root), "up"])
        for (session, _sock), want in ((self.session(self.tmp), f"next: {named}"),
                                       (self.session(), "next: hansa up")):
            sess = {"pid": session.pid, "start": notify.proc_start(session.pid)}
            me = {"key": notify.key_of(sess), "session": sess}
            items, _, _ = notify.server_news({"server": gone}, [], True, 0, 0, self.desk, me)
            self.assertIn(want, items[0]["line"])
            self.assertIn(want, notify._item(self.desk, {"event": "server_stopped"}, me)[1])
        # hansa does not know where the session is: `hansa up`, as before
        items, _, _ = notify.server_news({"server": gone}, [], True, 0, 0)
        self.assertIn("next: hansa up", items[0]["line"])
        self.assertIn("next: hansa up", notify._item(self.desk, {"event": "server_stopped"})[1])
        # a session's process cannot be read now: its recorded start folder still names the desk
        dead = {"pid": 999999, "start": "boot:1"}
        me = {"key": notify.key_of(dead), "session": dead}
        folder = self.tmp / "recorded"
        folder.mkdir()
        write_json(self.desk.state_dir / up.COORDINATOR_START,
                   {"kind": "notify", "folder": str(folder), "session": dead})
        self.assertIn(f"next: {named}", notify._item(self.desk, {"event": "server_stopped"}, me)[1])
        items, _, _ = notify.server_news({"server": gone}, [], True, 0, 0, self.desk, me)
        self.assertIn(f"next: {named}", items[0]["line"])
        write_json(self.desk.state_dir / up.COORDINATOR_START,
                   {"kind": "notify", "folder": str(self.desk.root), "session": dead})
        self.assertIn("next: hansa up", notify._item(self.desk, {"event": "server_stopped"}, me)[1])
        items, _, _ = notify.server_news({"server": gone}, [], True, 0, 0, self.desk, me)
        self.assertIn("next: hansa up", items[0]["line"])

    def test_a_gone_server_tells_a_session_outside_the_desk_to_name_it(self):
        srv = self.serving()
        p, sock = self.session(self.tmp)
        with self.in_session(p, sock):
            self.hansa_out("notify", "on")
        self.soon(lambda: notify.live_records(self.desk))
        srv.kill()
        srv.wait()  # stopped without a word: no server_stopped event
        told = self.soon(lambda: "not running" in self.server_posts(sock) and self.server_posts(sock))
        self.assertIn("next: " + shlex.join(["hansa", "--desk", str(self.desk.root), "up"]), told)

    def test_notify_on_twice_from_one_session_starts_one_follower(self):
        with self.assertRaises(SystemExit) as e:  # not from a Claude Code session: it says why, starts nothing
            main(["--desk", str(self.desk.root), "notify", "on"])
        self.assertIn("not run from one", str(e.exception.code))
        p, sock = self.session()
        hansa = str(Path(__file__).resolve().parent.parent / "bin" / "hansa")
        env = {**os.environ, "CLAUDE_PID": str(p.pid), "CLAUDE_CODE_MESSAGING_SOCKET": sock}
        # it returns at once: the follower keeps none of the caller's files, so its output pipe closes
        r = subprocess.run([hansa, "--desk", str(self.desk.root), "notify", "on"], capture_output=True, text=True,
                           env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("now posts to this session", r.stdout)
        with self.in_session(p, sock):
            self.assertIn("already notifies this session", self.hansa_out("notify", "on"))
        live = self.soon(lambda: notify.live_records(self.desk))
        self.assertEqual([x["session"]["pid"] for x in live], [p.pid])
        follower = notify.running(self.desk, live[0]["key"])
        with self.in_session(p, sock):
            self.assertIn("no longer posts", self.hansa_out("notify", "off"))
            self.assertIn("does not notify this session", self.hansa_out("notify", "off"))
        self.assertFalse(notify.alive(follower["pid"], follower["start"]))
        self.assertEqual(notify.live_records(self.desk), [])
        self.assertIn("notifies no session", self.hansa_out("notify"))

    def test_a_register_written_before_the_daily_clear_left_the_follower_loads_and_its_clear_is_ignored(self):
        p, sock = self.session()
        key = notify.key_of({"pid": p.pid, "start": notify.proc_start(p.pid)})
        old = {"key": key, "session": {"pid": p.pid, "start": notify.proc_start(p.pid)}, "socket": sock,
               "name": "coord", "follower": {"pid": os.getpid(), "start": notify.proc_start(os.getpid())},
               "uid": os.getuid(), "user": "someone", "since": time.time() - 60, "last_post": None, "pos": 0,
               "seen": time.time() - 20, "ended": None,  # live, and due to be seen again
               "clear": {"window": "04-09", "pane": "%7", "off": None, "began": time.time() - 3600,
                         "day": "2026-09-27", "state": "left", "at": time.time(), "left": "the box read 'x'",
                         "step": "back", "held": "a key was pressed"}}
        notify.register_dir(self.desk).mkdir(parents=True, exist_ok=True)
        (notify.register_dir(self.desk) / f"{key}.json").write_text(json.dumps(old))
        self.assertEqual([r["key"] for r in notify.live_records(self.desk)], [key])
        listed = notify.list_text(self.desk)
        self.assertIn(f"pid {p.pid} (coord)", listed)
        self.assertNotIn("daily clear", listed)
        self.assertNotIn("/clear", listed)
        self.assertIn(f"pid {p.pid} (coord)", views.status_text(views.status(self.desk)))
        me = {k: v for k, v in old.items() if k != "clear"}
        notify.handle(self.desk, {"op": "feed", "me": me, "pos": 0, "done": 0})  # its next write drops it
        self.assertNotIn("clear", json.loads((notify.register_dir(self.desk) / f"{key}.json").read_text()))

    def test_old_requests_are_open_todos_and_coordinator_records_the_outcome(self):
        write_json(self.desk.asks_path, [{"id": 3, "text": "Review access", "created": 1,
                                         "closed": None, "answer": ""}])
        self.assertEqual([a["id"] for a in views.status(self.desk)["asks"]], [3])
        self.hansa_out("ask", "--close", "3", "Principal granted access in the conversation")
        self.assertEqual(views.status(self.desk)["asks"], [])
        [row] = views.todo_list(self.desk)["rows"]
        self.assertEqual(row["reason"], "Principal granted access in the conversation")
        self.assertTrue(row["closed"])
        self.assertEqual(notify.items_for(self.desk, self.events("ask_closed"), {"key":"k", "session":None}), [])

    def test_an_old_page_answer_stays_closed_with_its_answer_without_a_post(self):
        old = {"id": 1, "text": "Review access", "created": 1, "closed": 2, "answer": "Access granted"}
        write_json(self.desk.asks_path, [old])
        self.desk.event("ask_closed", id=1, by="page")
        self.assertEqual(views.todo_list(self.desk, state="closed")["rows"], [old])
        self.assertEqual(views.todo_list(self.desk, state="open")["rows"], [])
        self.assertEqual(views.status(self.desk)["asks"], [])
        self.assertEqual(notify.items_for(self.desk, self.events("ask_closed"), {"key": "k", "session": None}), [])

    def test_the_coordinator_closes_its_own_request_with_a_reason(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "m", "effort": "", "base_url": "https://x"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.add_ask("Please fill in mimo's key")
        self.desk.add_ask("May the docs lane use the npm registry?")
        with self.assertRaises(SystemExit):  # the reason is required
            self.hansa_out("ask", "--close", "1")
        with self.assertRaises(SystemExit) as e:
            self.hansa_out("ask", "--close", "9", "done")
        self.assertIn("there is no to-do #9", str(e.exception.code))
        with unittest.mock.patch.dict(os.environ, {"HANSA_TASK": "t0001"}):  # a worker, verification
            with self.assertRaises(SystemExit) as e:
                self.hansa_out("ask", "--close", "1", "done")
            self.assertIn("only the coordinator closes a to-do", str(e.exception.code))
        self.assertEqual([a["closed"] for a in self.desk.asks()], [None, None])
        self.desk.write_key("mimo", "sk-mimo-12345678")  # ready now: the note and one post
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}):
            out = self.hansa_out("ask", "--close", "1", "The principal filled it in: sk-mimo-12345678")
        self.assertIn("to-do #1 is closed", out)
        a = self.desk.asks()[0]
        self.assertTrue(a["closed"])
        self.assertEqual((a["closed_by"], a["reason"]), ("coordinator", "The principal filled it in: [key of mimo]"))
        st = views.status(self.desk)
        self.assertEqual([x["id"] for x in st["asks"]], [2])  # status stops listing it
        self.assertNotIn("#1:", views.status_text(st))
        self.assertEqual([(x["id"], x["reason"]) for x in views.todo_list(self.desk, state="closed")["rows"]],
                         [(1, "The principal filled it in: [key of mimo]")])  # the page shows it, with the reason
        closed = self.events("ask_closed")
        self.assertEqual([(e["id"], e["by"], e["coordinator"]) for e in closed], [(1, "coordinator", True)])
        me = {"key": "k", "session": None}
        self.assertEqual(notify.items_for(self.desk, closed, me), [])  # the coordinator knows: no post
        self.assertEqual(notify.items_for(self.desk, self.events("ask_ready"), me), [])  # nor that it may be done
        with self.assertRaises(SystemExit) as e:
            self.hansa_out("ask", "--close", "1", "again")
        self.assertIn("to-do #1 is already closed by the coordinator", str(e.exception.code))
        asks = self.desk.asks()  # a page answer from an older version remains on record
        asks[1].update(closed=time.time(), answer="yes")
        write_json(self.desk.asks_path, asks)
        with self.assertRaises(SystemExit) as e:
            self.hansa_out("ask", "--close", "2", "done")
        self.assertIn("to-do #2 is already closed: yes", str(e.exception.code))
        self.assertEqual(len(self.events("ask_closed")), 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["ask", "--help"])
        self.assertIn('the coordinator closes the to-do: hansa ask --close N "<outcome>". The outcome is required',
                      " ".join(out.getvalue().split()))
        help_text = " ".join(out.getvalue().split())
        for text in ("--why", "--holds", "answers in the conversation", "Workers and verifications cannot close to-dos"):
            self.assertIn(text, help_text)
        inbox = self.hansa_out("help", "inbox")
        self.assertIn("principal answers in", " ".join(inbox.split()))
        self.assertIn("--holds", inbox)
        # the card says it once: --holds in hansa ask's row, and the principal's answer, given in the conversation,
        # closing the to-do in Tell the principal; the rest is in hansa ask --help (above) and the topic
        card = " ".join(self.hansa_out("help", "card").split())
        self.assertIn("--holds", card)
        self.assertIn("When they decide, close the to-do with their words (`hansa ask --close N", card)

    def test_a_post_reaches_a_real_inbox(self):
        why = unix_sockets_refused()  # srt on Linux refuses to make one, macOS's sandbox to bind it
        if why:
            skip_in_sandbox(self, why, *NEED_UNIX_SOCKETS)
        path = str(self.tmp / "inbox.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(srv.close)
        srv.bind(path)
        srv.listen(1)
        srv.settimeout(10)
        os.environ.pop("HANSA_NOTIFY_CAPTURE")
        notify.post(path, "[hansa] desk /d\n- t0001 done")
        conn, _ = srv.accept()
        with conn:
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
        self.assertEqual(json.loads(data), {"type": "user", "message": {"role": "user",
                                                                        "content": "[hansa] desk /d\n- t0001 done"}})
        with self.assertRaises(OSError):  # no inbox there (yet): the follower tries again for a minute
            notify.post(str(self.tmp / "none.sock"), "x")

    def test_coordinator_passes_its_options_to_claude(self):
        echo = self.tmp / "echo-claude"
        echo.write_text("#!/bin/sh\necho \"$@\"\n")
        echo.chmod(0o755)
        (self.desk.root / "CLAUDE.md").write_text("an older card\n")
        (self.desk.root / ".claude" / "agents").mkdir(parents=True)
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                            "coordinator", "--permission-mode", "dontAsk"],
                           capture_output=True, text=True, env={**os.environ, "HANSA_CLAUDE": str(echo)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--permission-mode dontAsk", r.stdout)
        self.assertIn("--effort max", r.stdout)
        repo = self.repo.resolve()
        self.assertIn(f"--add-dir {repo}", r.stdout)
        self.assertIn(f"Edit(//{str(repo).lstrip('/')}/**)", r.stdout)
        self.assertIn("Agent(general-purpose) Agent(Explore)", r.stdout)  # Claude Code's own helpers are off
        code = Path(__file__).resolve().parent.parent / "hansa"
        self.assertEqual((self.desk.root / "CLAUDE.md").read_text(), (code / "card.md").read_text())
        agents = self.desk.root / ".claude" / "agents"
        for name in ("scout.md", "reviewer.md"):  # the desk's helpers come along
            self.assertEqual(helper_as_shipped((agents / name).read_text()), (code / "agents" / name).read_text())
        self.assertIn("effort: medium", (agents / "scout.md").read_text())

    def test_workers_may_not_read_the_claude_code_files_of_the_folder_recorded_for_the_coordinator(self):
        from hansa import run, up
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        lane, p = self.desk.settings()["lanes"]["a"], self.desk.settings()["providers"]["claude"]
        f = (self.tmp / "own folder").resolve()
        f.mkdir()
        self.record_folder(f)
        own = [str(f / n) for n in (".claude", "CLAUDE.md", "CLAUDE.local.md")]
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        argv = json.loads(seen.read_text().splitlines()[-1])
        deny = self.sandbox_of(argv)["filesystem"]["denyRead"]
        srt = run.srt_settings(self.desk, lane, "claude", p, self.repo, str(self.tmp / "t"))["filesystem"]["denyRead"]
        for x in own:
            self.assertIn(x, deny)  # the worker's commands
            self.assertIn(x, srt)  # the setup and the check
            self.assertIn(f"Read(//{x.lstrip('/')}/**)", self.denied_by(argv))  # its Read tool
        self.assertEqual([x for x in deny if x.startswith(str(f))], own)  # the rest of the folder stays readable
        self.assertNotIn(str(f), self.desk.settings()["workers_may_not_read"])  # built in, not the principal's
        explained = self.hansa("explain", "lane", "a")
        self.assertIn("the Claude Code files of the folder hansa notify on recorded for the coordinator's session "
                      f"(built in): {', '.join(own)}", explained)
        # nothing for the desk or a folder in it, a lane's repository or a folder in it, nor for an entry the
        # principal's list would refuse: none of them stops a run
        odd = self.tmp / "own [1]"
        odd.mkdir()
        for folder in (self.desk.root, self.desk.notes_dir, self.repo, self.repo / "sub", odd):
            with self.subTest(folder=folder):
                self.record_folder(folder)
                self.assertEqual(run.session_private(self.desk), [])
                fs = run.lane_sandbox(self.desk, lane, "claude", p, self.repo)[1]["denyRead"]
                self.assertFalse({str(folder / n) for n in (".claude", "CLAUDE.local.md")} & set(fs))
                self.assertNotIn("Claude Code files of the folder", self.hansa("explain", "lane", "a"))
        # no longer recorded: hansa notify off in that session, or another folder recorded in its place
        self.record_folder(f)
        other = (self.tmp / "other").resolve()
        other.mkdir()
        up.record_session(self.desk, {"pid": 7, "start": "s"}, ["claude"], str(other))
        self.assertEqual(run.session_private(self.desk), [str(other / n) for n in run.SESSION_FILES])
        with unittest.mock.patch.object(notify, "turn_off", return_value="hansa no longer posts to this session"), \
                unittest.mock.patch.object(notify, "session_here", return_value={"pid": 7, "start": "s"}):
            self.hansa("notify", "off")
        self.assertEqual(run.session_private(self.desk), [])
        tid = self.desk.new_task("Add hello2.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assertFalse([x for x in self.sandbox_of(argv)["filesystem"]["denyRead"]
                          if x.startswith((str(f), str(other)))])

    def test_the_session_hansa_coordinator_starts_keeps_its_rules_with_a_folder_recorded(self):
        self.record_folder((self.tmp / "own folder").resolve())
        show = self.tmp / "argv-claude"
        show.write_text("#!/bin/sh\nfor x in \"$@\"; do echo \"$x\"; done\n")
        show.chmod(0o755)
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk",
                            str(self.desk.root), "coordinator"], capture_output=True, text=True,
                           env={**os.environ, "HANSA_CLAUDE": str(show)})
        self.assertEqual(r.returncode, 0, r.stderr)
        words = r.stdout.splitlines()
        self.assertEqual(words.count("--disallowedTools"), 1)
        denied = words[words.index("--disallowedTools") + 1:words.index("--model")]
        self.assertNotIn("--tools", words)
        self.assertFalse({"SendMessage", "ListAgents"}.intersection(denied))
        repo = str(self.repo.resolve()).lstrip("/")
        for rule in (f"Edit(//{repo}/**)", "Agent(general-purpose)"):
            self.assertIn(rule, denied)
        # its push and publish rules and Read on the desk's secrets/ are the desk's settings', not on its command line
        self.assertFalse([x for x in denied if x.startswith("Bash(") or "own folder" in x or "/secrets/" in x])
        self.assertEqual(json.loads((self.desk.root / ".claude" / "settings.json").read_text())["permissions"],
                         cli.permissions(self.desk))
        self.assertTrue(set(cli.no_publish_rules()) <= set(cli.permissions(self.desk)["deny"]))

    @unittest.skipIf(os.getuid() == 0, "root may write anywhere")
    def test_the_coordinator_turns_off_claude_codes_updates_only_where_this_account_cannot_write_its_install(self):
        def install(where, npm):  # a stand-in claude as npm or the native installer puts it, reached by a link
            pkg = where / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" if npm else where / "versions"
            pkg.mkdir(parents=True)
            (pkg / "cli").write_text("#!/bin/sh\necho \"updater=${DISABLE_AUTOUPDATER-unset}\"\n")
            (pkg / "cli").chmod(0o755)
            (where / "bin").mkdir()
            (where / "bin" / "claude").symlink_to(pkg / "cli")
            return where / "bin" / "claude", where / "lib" / "node_modules" if npm else pkg

        def start(claude, **extra):
            env = {k: v for k, v in os.environ.items() if k != "DISABLE_AUTOUPDATER"}
            r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk",
                                str(self.desk.root), "coordinator"], capture_output=True, text=True,
                               env={**env, "HANSA_CLAUDE": str(claude), **extra})
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip().splitlines()[0]

        for npm in (True, False):
            claude, held = install(self.tmp / f"own-{npm}", npm)
            self.assertEqual(start(claude), "updater=unset")  # the user's own install keeps updating
            claude, held = install(self.tmp / f"theirs-{npm}", npm)
            held.chmod(0o555)  # another account's: this one cannot write there
            self.addCleanup(held.chmod, 0o755)
            self.assertEqual(start(claude), "updater=1")
            self.assertEqual(start(claude, DISABLE_AUTOUPDATER="0"), "updater=0")  # a value of the user's stays
        (self.tmp / "own-True" / "bin").chmod(0o555)  # the command's own folder counts too
        self.addCleanup((self.tmp / "own-True" / "bin").chmod, 0o755)
        self.assertEqual(start(self.tmp / "own-True" / "bin" / "claude"), "updater=1")

    def test_the_coordinator_gets_an_operator_that_cannot_touch_code_or_keys(self):
        echo = self.tmp / "echo-claude"
        echo.write_text("#!/bin/sh\necho \"$@\"\n")
        echo.chmod(0o755)
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                            "coordinator"], capture_output=True, text=True, env={**os.environ, "HANSA_CLAUDE": str(echo)})
        self.assertEqual(r.returncode, 0, r.stderr)
        code = Path(__file__).resolve().parent.parent / "hansa"
        op = self.desk.root / ".claude" / "agents" / "operator.md"
        self.assertEqual(op.read_text(), (code / "agents" / "operator.md").read_text())
        tools = next(x for x in op.read_text().splitlines() if x.startswith("tools:"))
        self.assertIn("Bash", tools)
        self.assertIn("Edit", tools)
        # the helper runs with the coordinator's permissions, so these hold for it too
        self.assertIn(f"Edit(//{str(self.repo.resolve()).lstrip('/')}/**)", r.stdout)
        deny = json.loads((self.desk.root / ".claude" / "settings.json").read_text())["permissions"]["deny"]
        self.assertIn(f"Read(//{str(self.desk.root).lstrip('/')}/secrets/**)", deny)

    def test_helpers_effort_replaces_the_shipped_efforts_at_start_and_can_be_cleared(self):
        source = Path(cli.__file__).with_name("agents")
        agents = self.desk.root / ".claude" / "agents"
        shipped = {name: (source / name).read_text() for name in ("scout.md", "reviewer.md", "operator.md")}

        def installed():
            return {name: helper_as_shipped((agents / name).read_text()) for name in shipped}

        def start():
            code, out, err = self.start_coordinator()
            self.assertEqual(code, 0, err)
            self.assertIn("--effort max", out)

        self.assertEqual(self.desk.settings()["helpers_effort"], "")
        start()
        self.assertEqual(installed(), shipped)
        history_start = len(self.history_entries())
        self.assertEqual(self.page_save(lambda s: s.update(helpers_effort="high")), self.saved("start", "current"))
        # the start put them in the desk: the save writes them again at once (cli.refresh_helpers)
        self.assertEqual(installed(), {name: text.replace("\neffort: medium\n", "\neffort: high\n", 1)
                                       for name, text in shipped.items()})
        for model in ("", "sonnet"):
            with self.subTest(model=model):
                if model:
                    self.assertEqual(self.page_save(lambda s: s.update(helpers_model=model)), self.saved("start", "current"))
                start()
                for text in installed().values():
                    head = text.partition("\n---\n")[0].splitlines()
                    self.assertEqual([line for line in head if line.startswith("effort:")], ["effort: high"])
                    self.assertEqual([line for line in head if line.startswith("model:")], ['model: "sonnet"'] if model else [])

        self.assertEqual(self.page_save(lambda s: s.update(helpers_effort="")), self.saved("start", "current"))
        start()
        self.assertEqual(installed(), {name: text.replace('\n---\n', '\nmodel: "sonnet"\n---\n', 1)
                                       for name, text in shipped.items()})
        self.assertEqual([(e["old"], e["new"], e["by"]) for e in self.history_entries()[history_start:]
                          if e["path"] == "helpers_effort"],
                         [("", "high", "principal"), ("high", "", "principal")])

    # A page save that changes the helpers' model or effort writes the definitions a start put in the desk again,
    # as a start would write them now (cli.refresh_helpers, called from Desk.save_settings).
    def helpers_in_desk(self):
        agents = self.desk.root / ".claude" / "agents"
        return {f.name: (agents / f.name).read_text() if (agents / f.name).is_file() else None
                for f in sorted(Path(cli.__file__).with_name("agents").glob("*.md"))}

    def helpers_as_a_start_writes(self, model, effort):
        return {f.name: cli.helper_text(f.read_text(), model, effort)
                for f in sorted(Path(cli.__file__).with_name("agents").glob("*.md"))}

    def started_with_helpers(self):
        code, _, err = self.start_coordinator()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.helpers_in_desk(), self.helpers_as_a_start_writes("", ""))

    def test_a_page_save_of_the_helpers_model_or_effort_writes_the_definitions_as_a_start_would(self):
        self.started_with_helpers()
        names = sorted(self.helpers_in_desk())
        # Table: (row, the change on the page, the settings after it); the definitions are then as a start writes them
        rows = [("model blank to sonnet", {"helpers_model": "sonnet"}, ("sonnet", "")),
                ("model sonnet to blank", {"helpers_model": ""}, ("", "")),
                ("effort blank to high", {"helpers_effort": "high"}, ("", "high")),
                ("effort high to blank", {"helpers_effort": ""}, ("", ""))]
        for row, change, (model, effort) in rows:
            with self.subTest(row=row):
                before, was = len(self.events("helper_refreshed")), self.helpers_in_desk()
                self.assertEqual(self.page_save(lambda s: s.update(change)), self.saved("start", "current"))
                self.assertEqual((self.desk.settings()["helpers_model"], self.desk.settings()["helpers_effort"]),
                                 (model, effort))
                self.assertEqual(self.helpers_in_desk(), self.helpers_as_a_start_writes(model, effort))
                # recorded as a start records it: one helper_refreshed for each file that changed
                changed = [name for name, text in self.helpers_in_desk().items() if text != was[name]]
                self.assertTrue(changed)
                self.assertEqual(sorted(e["file"] for e in self.events("helper_refreshed")[before:]), changed)
        effort_lines = {name: [x for x in text.partition("\n---\n")[0].splitlines() if x.startswith("effort:")]
                        for name, text in self.helpers_in_desk().items()}
        self.assertEqual(effort_lines, {"operator.md": ["effort: medium"], "reviewer.md": ["effort: high"],
                                        "scout.md": ["effort: medium"]})  # each helper's own shipped level
        self.assertEqual(self.events("helpers_unrefreshed"), [])
        # and a start after those saves finds nothing to change
        before = len(self.events("helper_refreshed"))
        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="sonnet", helpers_effort="low")),
                         self.saved("start", "current"))
        written = self.helpers_in_desk()
        self.assertEqual(written, self.helpers_as_a_start_writes("sonnet", "low"))
        self.assertEqual(len(self.events("helper_refreshed")), before + len(names))
        code, _, err = self.start_coordinator()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.helpers_in_desk(), written)
        self.assertEqual(len(self.events("helper_refreshed")), before + len(names))

    def test_a_save_that_changes_neither_helper_setting_leaves_the_definitions_alone(self):
        self.started_with_helpers()
        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="sonnet")), self.saved("start", "current"))
        scout = self.desk.root / ".claude" / "agents" / "scout.md"
        scout.write_text(scout.read_text() + "a line the save must leave\n")  # would be undone by a write
        kept = self.helpers_in_desk()
        before = len(self.events("helper_refreshed"))
        self.assertEqual(self.page_save(lambda s: s.update(cool_minutes=s["cool_minutes"] + 1)),
                         {"ok": True, "problems": []})
        self.assertIn("cool_minutes", self.events("settings_saved")[-1]["changed"])
        self.assertEqual(self.helpers_in_desk(), kept)
        self.assertEqual(len(self.events("helper_refreshed")), before)

    def test_a_save_writes_no_helpers_on_a_desk_where_no_start_put_them(self):
        # no session was ever started here with hansa coordinator (one hansa up starts from a recorded command)
        self.assertEqual(self.helpers_in_desk(), {name: None for name in self.helpers_in_desk()})
        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="sonnet")), self.saved())
        self.assertEqual(self.desk.settings()["helpers_model"], "sonnet")
        self.assertEqual(self.helpers_in_desk(), {name: None for name in self.helpers_in_desk()})
        self.assertEqual((self.events("helper_refreshed"), self.events("helpers_unrefreshed")), ([], []))
        # a folder holding only someone else's agent is not one a start filled
        other = self.desk.root / ".claude" / "agents" / "theirs.md"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("---\nname: theirs\ndescription: x\n---\n")
        self.assertEqual(self.page_save(lambda s: s.update(helpers_effort="high")), self.saved())
        self.assertEqual(sorted(p.name for p in other.parent.iterdir()), ["theirs.md"])

    def test_helper_values_a_start_refuses_write_nothing(self):
        self.started_with_helpers()
        kept, refreshed = self.helpers_in_desk(), len(self.events("helper_refreshed"))
        for field, value in (("helpers_model", "-bad"), ("helpers_effort", "ultra")):
            with self.subTest(field=field):
                reply = self.page_save(lambda s: s.update({field: value}))
                self.assertFalse(reply["ok"])
                self.assertIn(field, reply["problems"][0])
                self.assertEqual(self.helpers_in_desk(), kept)
                # past the save's own checks (a hand-edited file): the same checks as coordinator_desk
                with self.assertRaises(SystemExit) as refused:
                    cli.helper_choices({field: value})
                with unittest.mock.patch.object(self.desk, "settings", return_value={**self.desk.settings(), field: value}):
                    cli.refresh_helpers(self.desk)
                self.assertEqual(self.helpers_in_desk(), kept)
                said = self.events("helpers_unrefreshed")[-1]["error"]
                self.assertEqual("hansa: " + said, str(refused.exception.code))
        self.assertEqual(len(self.events("helper_refreshed")), refreshed)

    def test_a_helper_write_that_fails_keeps_the_save_and_the_next_start_writes_them(self):
        import errno
        self.started_with_helpers()
        kept = self.helpers_in_desk()
        agents = self.desk.root / ".claude" / "agents"
        cases = [("disk full", unittest.mock.patch.object(cli, "write_text",
                                                          side_effect=OSError(errno.ENOSPC, "No space left on device")),
                  "No space left on device")]
        if os.geteuid() != 0:  # root writes into a folder without write permission all the same
            @contextlib.contextmanager
            def unwritable():
                modes = {p: stat.S_IMODE(p.stat().st_mode) for p in [agents, *agents.iterdir()]}
                for p in modes:
                    p.chmod(0o500 if p.is_dir() else 0o400)
                try:
                    yield
                finally:
                    for p, mode in modes.items():
                        p.chmod(mode)
            cases.append(("folder that cannot be written", unwritable(), "Permission denied"))
        for model, (label, failing, words) in zip(("sonnet", "haiku"), cases):
            with self.subTest(case=label):
                with failing:
                    self.assertEqual(self.page_save(lambda s: s.update(helpers_model=model)), self.saved(
                        "start", "behind", why=self.events("helpers_unrefreshed")[-1]["error"]))
                self.assertEqual(self.desk.settings()["helpers_model"], model)  # the settings are saved
                self.assertIn("helpers_model", self.events("settings_saved")[-1]["changed"])
                self.assertIn(words, self.events("helpers_unrefreshed")[-1]["error"])
                self.assertEqual(self.helpers_in_desk(), kept)
                self.assertEqual(sorted(p.name for p in agents.iterdir()), sorted(kept))  # no partial file left
        model = ("sonnet", "haiku")[len(cases) - 1]  # the last one saved
        code, _, err = self.start_coordinator()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.helpers_in_desk(), self.helpers_as_a_start_writes(model, ""))

    def test_a_saved_deny_entry_that_cannot_be_followed_later_is_still_denied_to_runs_and_the_coordinator(self):
        from hansa import run
        share = (self.tmp / "share").resolve()
        (share / "lnk").mkdir(parents=True)
        secret = str(share / "lnk" / "secret")
        self.assertTrue(self.page_save(lambda s: s.update(workers_may_not_read=[secret]))["ok"])
        with self.unfollowable(share / "lnk"):
            self.assertEqual(run.no_read(self.desk), ([secret], []))  # not "left out of this run"
            self.assertEqual(run.full_paths([secret]), [secret])
            self.assertIn(f"Read(//{secret.lstrip('/')})", run.no_read_rules([secret]))
            # the account's part, then root's checks of the plan again
            plan = cli.coordinator_desk(self.desk, os.getuid())
            self.assertEqual(plan["no_read"], [secret])
            self.assertEqual(cli.no_read_paths(self.desk, plan, "someone"), ([secret], []))

    def test_the_coordinator_neither_reads_nor_edits_its_own_claude_code_folder(self):
        echo = self.tmp / "echo-claude"
        echo.write_text("#!/bin/sh\nfor x in \"$@\"; do echo \"$x\"; done\n")
        echo.chmod(0o755)
        cc = self.own_folder()
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(cc)
        self.assertEqual(self.desk.save_settings(s), [])
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                            "coordinator"], capture_output=True, text=True, env={**os.environ, "HANSA_CLAUDE": str(echo)})
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = r.stdout.splitlines()
        deny = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
        self.assert_own_folder_closed(deny, cc.resolve())
        self.assertFalse(self.covered(deny, "Read", str(Path.home() / ".claude.json")))  # not the folder it runs from
        home = self.tmp / "own-home"  # no CLAUDE_CONFIG_DIR: ~/.claude, and ~/.claude.json beside it
        self.own_folder(home / ".claude")
        (home / ".claude" / "stats.json").write_text("{}")
        rules = cli.own_folder_rules({"HOME": str(home)})
        self.assert_own_folder_closed(rules, home.resolve() / ".claude", dot=home.resolve() / ".claude.json")
        self.assertTrue(self.covered(rules, "Read", f"{home.resolve()}/.claude/stats.json"))

    def test_starting_the_coordinator_on_its_own_desk_checks_what_workers_may_not_read_once(self):
        from hansa import desk as hdesk
        secret = str(self.tmp.resolve() / "keys")
        s = self.desk.settings()
        s["workers_may_not_read"] = [secret, str(self.repo.resolve())]  # one kept, one left out
        write_json(self.desk.settings_path, s)
        looks, started, err = [], {}, io.StringIO()
        real = hdesk.deny_parts

        def counted(*a, **k):
            looks.append(a[0])
            return real(*a, **k)
        with unittest.mock.patch("hansa.desk.deny_parts", counted), unittest.mock.patch("hansa.cli.deny_parts", counted), \
                unittest.mock.patch("os.execvpe", lambda prog, argv, e: started.update(argv=argv)), \
                unittest.mock.patch("os.chdir"), unittest.mock.patch("hansa.notify.start", lambda *x, **k: None), \
                contextlib.redirect_stderr(err):
            main(["--desk", str(self.desk.root), "coordinator"])
        self.assertEqual(looks, [[secret, str(self.repo.resolve())]])
        self.assertIn(f"Read(/{secret})", " ".join(started["argv"]))  # denied to the session all the same
        self.assertEqual(err.getvalue().count(f"workers cannot be kept from reading {self.repo.resolve()}"), 1)

    def test_coordinator_start_brings_the_desks_permissions_up_to_date(self):
        echo = self.tmp / "echo-claude"
        echo.write_text("#!/bin/sh\necho \"$@\"\n")
        echo.chmod(0o755)
        mine = self.desk.root / ".claude" / "settings.json"
        mine.write_text(json.dumps({"permissions": {"allow": ["Bash(bh:*)"], "deny": ["Read(//x/.bh/**)"]},
                                    "env": {"KEEP": "1"}}))
        start = [str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root), "coordinator"]
        for _ in range(2):  # the second start finds nothing to change
            r = subprocess.run(start, capture_output=True, text=True, env={**os.environ, "HANSA_CLAUDE": str(echo)})
            self.assertEqual(r.returncode, 0, r.stderr)
        s = json.loads(mine.read_text())
        root = str(self.desk.root).lstrip("/")
        self.assertEqual([x for x in s["permissions"]["allow"] if x.startswith("Bash(")],
                         hansa.up.allow_rules())
        self.assertNotIn("Bash(bh:*)", s["permissions"]["allow"])
        self.assertIn(f"Read(//{root}/.hansa/**)", s["permissions"]["deny"])
        self.assertEqual(s["env"], {"KEEP": "1"})  # other settings there stay
        self.assertEqual(len(list(self.desk.state_dir.glob("coordinator-settings.json.*"))), 1)  # the old one, kept once

    def test_coordinator_and_notify_launch_deny_read_and_edit_of_the_account_page_key(self):
        from hansa.desk import account_web_token_file
        state = Path(os.environ["XDG_STATE_HOME"])
        state.mkdir(exist_ok=True)
        alias = self.tmp / "state-alias"
        alias.symlink_to(state)
        (self.desk.state_dir / "serve-start.json").write_bytes(b"\xff")
        with unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(alias)}):
            key = account_web_token_file()
            self.assertFalse(key.exists())
            r = self.echo_coordinator()
            self.assertEqual(r.returncode, 0, r.stderr)
            project = json.loads((self.desk.root / ".claude" / "settings.json").read_text())["permissions"]["deny"]
            launch = cli.launch_rules(self.desk, str(self.tmp))
            for rules in (project, launch):
                for path in (key, key.resolve()):
                    for tool in ("Read", "Edit"):
                        self.assertTrue(self.covered(rules, tool, str(path)), (tool, path))

    def test_coordinator_refuses_account_state_paths_that_would_leave_the_key_open(self):
        for name, why in (("state[1]", "read as a pattern"), ("state), next", "more than one")):
            with self.subTest(name=name), unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.tmp / name)}):
                r = self.echo_coordinator()
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(why, r.stderr)
                self.assertIn(name, r.stderr)

    def test_the_coordinator_session_gets_a_follower_at_an_inbox_path_hansa_chose(self):
        echo = self.tmp / "echo-claude"  # the session: its pid (hansa's own, which it became) and its options
        echo.write_text("#!/bin/sh\necho \"$$ $@\"\nsleep 2\n")
        echo.chmod(0o755)
        start = [str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root), "coordinator"]
        r = subprocess.run(start, capture_output=True, text=True, env={**os.environ, "HANSA_CLAUDE": str(echo)},
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        pid, *argv = r.stdout.split()
        sock = argv[argv.index("--messaging-socket-path") + 1]
        self.assertLess(len(sock.encode()), 104)
        self.assertEqual(Path(sock).name, f"c{pid}.sock")
        self.assertEqual(stat.S_IMODE(os.stat(Path(sock).parent).st_mode), 0o700)  # only this account opens it
        rec = self.soon(lambda: [x for x in notify.records(self.desk) if x["session"]["pid"] == int(pid)])
        self.assertEqual((rec[0]["socket"], rec[0]["name"]), (sock, ""))  # named once Claude Code names it
        self.soon(lambda: all(x.get("ended") for x in notify.records(self.desk)))  # it ended with the session
        r = subprocess.run(start + ["--messaging-socket-path", str(self.tmp / "mine.sock")], capture_output=True,
                           text=True, env={**os.environ, "HANSA_CLAUDE": str(echo)}, timeout=30)
        self.assertEqual(r.stdout.split().count("--messaging-socket-path"), 1)  # the path given is the one followed
        self.soon(lambda: [x for x in notify.records(self.desk) if x["socket"] == str(self.tmp / "mine.sock")])

    def test_coordinator_blocks_teammate_launches_of_its_helpers_without_the_mod(self):
        argv, _, _ = self.start_with_mod(version="2.0.0")
        self.assertNotIn("--plugin-dir", argv)
        hooks = json.loads(argv[argv.index("--settings") + 1])["hooks"]
        [guard] = hooks["PreToolUse"]
        self.assertEqual(guard["matcher"], "^Agent$|^Task$")
        [action] = guard["hooks"]
        self.assertEqual(action["type"], "command")
        for role, extra, block in [
            ("scout", {"name": "reader"}, True), ("operator", {"team_name": "group"}, True),
            ("reviewer", {"name": "review"}, True), ("Re_viewer", {"name": "review"}, True),
            ("scout", {}, False), ("reviewer", {"run_in_background": True}, False), ("operator", {}, False),
            ("scout", {"model": "sonnet"}, False), ("reviewer", {"model": "opus", "run_in_background": True}, False),
            ("operator", {"model": "haiku"}, False), ("another-agent", {"name": "other"}, False),
        ]:
            with self.subTest(role=role, extra=extra):
                event = {"tool_input": {"subagent_type": role, "prompt": "private repository text", **extra}}
                r = subprocess.run(action["command"], shell=True, input=json.dumps(event), capture_output=True, text=True)
                self.assertEqual(r.returncode, 2 if block else 0, r.stderr)
                if block:
                    self.assertIn("subagent", r.stderr)
                else:
                    self.assertEqual(r.stdout, "")  # no updatedInput that replaces the call's model
                self.assertNotIn("private repository text", r.stderr + r.stdout)
        for malformed in ("{", '{"tool_input":null}'):
            r = subprocess.run(action["command"], shell=True, input=malformed, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2)

    def test_helper_launch_is_blocked_if_the_hooks_python_is_missing(self):
        with unittest.mock.patch.object(sys, "executable", str(self.tmp / "missing python")):
            argv, _, _ = self.start_with_mod(version="2.0.0")
        [guard] = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"]
        [action] = guard["hooks"]
        event = {"tool_input": {"subagent_type": "scout", "name": "reader"}}
        r = subprocess.run(action["command"], shell=True, input=json.dumps(event), capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_coordinator_installs_the_helper_launch_guard_and_both_read_only_shell_hooks_together(self):
        python = self.tmp / "hook python"
        python.symlink_to(sys.executable)
        with unittest.mock.patch.object(sys, "executable", str(python)):
            argv, _, _ = self.start_with_mod("-p", "one turn")
        [guard] = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"]
        self.assertEqual(guard["matcher"], "^Agent$|^Task$")
        [launch] = guard["hooks"]
        # A permitted and a refused call for each command from this same coordinator start.
        cases = [(launch["command"], "Agent", {"subagent_type": "scout"}, {"subagent_type": "scout", "name": "reader"})]
        for role in ("scout", "reviewer"):
            header = (self.desk.root / ".claude" / "agents" / f"{role}.md").read_text().partition("\n---\n")[0]
            [line] = [s for s in header.splitlines() if s.startswith("          command: ")]
            cases.append((json.loads(line.split(": ", 1)[1]), "Bash", {"command": "hansa status"},
                          {"command": "hansa merge t1"}))

        def check(command, tool, args, expected):
            event = json.dumps({"tool_name": tool, "tool_input": args})
            result = subprocess.run(command, shell=True, input=event, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, expected, (tool, args, result.stderr))

        for command, tool, permitted, refused in cases:
            check(command, tool, permitted, 0)
            check(command, tool, refused, 2)
        python.unlink()  # the coordinator already built its settings and installed the definitions
        for command, tool, permitted, _ in cases:
            check(command, tool, permitted, 2)

    def test_coordinator_removes_a_dead_sessions_turn_record_for_its_own_pid(self):
        d = self.desk.state_dir / "coordinator-turns"
        d.mkdir(parents=True)
        stale = d / f"{os.getpid()}.json"  # a dead session's, whose pid this start got
        write_json(stale, {"at": 1, "ok": False, "error": "rate_limit", "fails": 9, "failed_since": 1, "last_ok": 1})
        other = d / "4242.json"
        write_json(other, {"ok": True})
        argv, _, _ = self.start_with_mod()
        self.assertIn(f"--pid {os.getpid()}", argv[argv.index("--settings") + 1])  # the pid the hook is given
        self.assertFalse(stale.exists())  # gone before claude starts
        self.assertTrue(other.exists())

    def test_coordinator_takes_clear_daily_for_itself_and_gives_the_session_a_hook_after_a_clear(self):
        show = self.tmp / "argv-claude"  # the session: its options, one per line (and no version: no mod)
        show.write_text("#!/bin/sh\nfor x in \"$@\"; do echo \"$x\"; done\nsleep 1\n")
        show.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                            "coordinator", "--clear-daily", "04-09", "--permission-mode", "dontAsk"], capture_output=True,
                           text=True, env={**env, "HANSA_CLAUDE": str(show)}, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = r.stdout.splitlines()
        self.assertNotIn("--clear-daily", argv)
        self.assertNotIn("04-09", argv)
        self.assertIn("dontAsk", argv)
        self.assertNotIn("tmux", r.stderr)  # outside tmux all the same
        # no mod, no clear: the start says so, and nothing else clears it
        self.assertIn("hansa: hansa did not hand over the daily clear 04-09, because hansa did not load the "
                      "coordinator's mod (hansa could not tell which Claude Code this is from claude --version): the "
                      "session is not cleared.", r.stderr.splitlines())
        hook = json.loads(argv[argv.index("--settings") + 1])["hooks"]["SessionStart"][0]
        self.assertEqual(hook["matcher"], "clear")
        code = Path(__file__).resolve().parent.parent
        self.assertEqual(shlex.split(hook["hooks"][0]["command"]),  # hansa's own code, as the desk's owner
                         [str(code / "bin" / "hansa"), "--desk", str(self.desk.root), "coordinator-cleared"])
        rec = self.soon(lambda: notify.records(self.desk))
        self.assertNotIn("clear", rec[0])  # the follower clears nothing
        self.assertEqual(self.mod_record()["clear_daily"], "04-09")
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "coordinator", "--clear-daily", "9am"])
        self.assertIn("such as 04-09", str(e.exception.code))

    def test_a_second_coordinator_is_refused_while_the_first_runs_and_starts_once_it_has_ended(self):
        from hansa import up
        first = subprocess.Popen(["sleep", "120"])  # the coordinator's session hansa up started in tmux
        self.addCleanup(first.wait)
        self.addCleanup(first.kill)
        sess = {"pid": first.pid, "start": hansa.run.proc_start(first.pid)}
        rec = {"kind": "coordinator", "hansa": up.hansa_command(), "clear_daily": "", "words": ["--name", "shop"],
               "folder": str(self.desk.root), "tmux": {"server": ["-L", "hansa-shop"], "session": "coordinator"},
               "env": {}, "session": sess, "turn_hooks": True}
        start = self.desk.state_dir / "coordinator-start.json"
        write_json(start, rec)
        notify.register_dir(self.desk).mkdir(parents=True, exist_ok=True)
        write_json(notify.register_dir(self.desk) / f"{notify.key_of(sess)}.json",
                   {"key": notify.key_of(sess), "session": sess, "name": "shop", "seen": time.time()})
        kept = start.read_bytes()
        with self.assertRaises(SystemExit) as e:
            self.start_with_mod()
        said = str(e.exception.code)
        self.assertIn(f"the desk's coordinator already runs: pid {first.pid} (shop)", said)
        self.assertIn("Nothing was started", said)
        self.assertIn("-L hansa-shop attach -t coordinator", said)
        self.assertEqual(start.read_bytes(), kept)  # nothing recorded of the refused start
        self.assertFalse((self.desk.state_dir / "coordinator.json").exists())
        # a session not in tmux, which hansa posts to without a start record naming it
        write_json(start, {**rec, "session": {"pid": 1, "start": "other"}})
        with self.assertRaises(SystemExit) as e:
            self.start_with_mod()
        self.assertIn(f"pid {first.pid} (shop)", str(e.exception.code))
        self.assertIn("It does not run in tmux: go to the terminal it runs in", str(e.exception.code))
        self.start_with_mod("-p", "hello")  # a one-off run beside it is no second session
        first.kill()
        first.wait()
        argv, _, _ = self.start_with_mod("--name", "shop")  # once it has ended, it starts as before
        self.assertIn("--name", argv)
        self.assertEqual(up.read_coordinator(self.desk)["session"]["pid"], os.getpid())

    def test_a_one_off_coordinator_run_leaves_the_records_of_the_interactive_start_alone(self):
        from hansa import up
        self.start_with_mod("--clear-daily", "04-09", "--name", "shop")
        files = (self.desk.state_dir / "coordinator-start.json", self.desk.state_dir / "coordinator.json",
                 self.desk.mod_dir / "start.json")
        kept = {f: f.read_bytes() for f in files}
        for words in (["-p", "hello"], ["--print", "hello"], ["--version"]):
            with self.subTest(words=words):
                argv, _, _ = self.start_with_mod(*words)
                self.assertIn(words[0], argv)  # claude gets them as given
                self.assertEqual({f: f.read_bytes() for f in files}, kept)
        plan = up.restart_plan(self.desk, up.read_coordinator(self.desk))
        self.assertEqual(plan["words"], ["--name", "shop"])
        self.assertFalse(up.prints(plan["words"]))
        self.assertEqual(plugin.status(self.desk)["clear"]["window"], "04-09")

    def test_status_says_how_hansa_up_starts_the_coordinators_session_while_none_hears(self):
        folder = self.desk.root / "own folder"  # below the desk, so it reads the card
        folder.mkdir()
        write_json(self.desk.state_dir / "coordinator-start.json",
                   {"kind": "notify", "argv": ["claude", "--name", "n"], "folder": str(folder), "session": {"pid": 0}})
        line = f"hansa up starts the coordinator's session again, in tmux, in {folder} with claude --name n --continue"
        self.assertIn("hansa posts to no session (hansa notify on, from the coordinator's session)\n" + line + "\n",
                      self.hansa_out("status"))
        with unittest.mock.patch.object(notify, "names", return_value=["pid 1 (desk-b)"]):
            said = self.hansa_out("status")
        self.assertIn("hansa posts to: pid 1 (desk-b)", said)
        self.assertNotIn("hansa up starts the coordinator's session", said)

    # -- the coordinator's mod (hansa/plugin.py, hansa/mod/) ------------------------------------------------------

    def test_a_folder_inside_a_desk_is_no_desk_of_its_own_from_a_session_or_a_run(self):
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        root = self.desk.root
        places = [self.look_alike(root / "notes" / "x"), self.look_alike(root / "worktrees" / "a" / "deep" / "x"),
                  self.look_alike(root / ".hansa" / "other")]
        callers = {"session": {"CLAUDECODE": "1", "CLAUDE_PID": str(os.getpid())}, "run": {"HANSA_TASK": "t0001"}}
        for (who, env), place, how in [(c, p, h) for c in callers.items() for p in places
                                       for h in ("cwd", "--desk", "HANSA_DESK")]:
            if True:
                with self.subTest(who=who, place=str(place.relative_to(root)), how=how), \
                        unittest.mock.patch.dict(os.environ, env):
                    os.chdir(place if how == "cwd" else here)
                    argv = (["--desk", str(place)] if how == "--desk" else []) + ["release", "a", "t"]
                    named = {"HANSA_DESK": str(place)} if how == "HANSA_DESK" else {}
                    with unittest.mock.patch.dict(os.environ, named):
                        with self.assertRaises(SystemExit) as said:
                            main(argv)
                        with self.assertRaises(SystemExit):  # optional finding (hansa up) refuses too
                            Desk.find(str(place) if how == "--desk" else None, optional=True)
                    self.assertIn(f"lies inside the desk at {root}", str(said.exception))
                    self.assertIn("nothing was done", str(said.exception))
                    self.assertEqual(str(said.exception).count(". "), 0, "one sentence")
                    self.assertFalse((place / "events.jsonl").exists())
                    self.assertFalse((place / "releases").exists())
        # the outer desk itself, and a desk elsewhere, as before
        other = init_desk(self.tmp / "other desk", str(self.repo), "a")
        with unittest.mock.patch.dict(os.environ, callers["session"]):
            os.chdir(root / "notes")
            self.assertEqual(Desk.find().root, root)
            self.assertEqual(Desk.find(str(root)).root, root)
            self.assertEqual(Desk.find(str(other.root)).root, other.root)
            os.chdir(other.root / "tasks")
            self.assertEqual(Desk.find().root, other.root)

    def test_hansa_init_and_example_make_no_desk_inside_a_desk_from_a_session_or_a_run(self):
        for env in ({"CLAUDECODE": "1"}, {"HANSA_TASK": "t0001"}):
            with self.subTest(env=env), unittest.mock.patch.dict(os.environ, env):
                for argv, made in ((["init", str(self.desk.root / "notes" / "y")], self.desk.root / "notes" / "y"),
                                   (["example", str(self.desk.root / "notes" / "z")], self.desk.root / "notes" / "z")):
                    with self.assertRaises(SystemExit) as said:
                        main(argv)
                    self.assertIn(f"lies inside the desk at {self.desk.root}", str(said.exception))
                    self.assertFalse(made.exists())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            main(["init", str(self.tmp / "beside")])  # beside the desk: as before
        self.assertTrue(Desk(self.tmp / "beside").is_desk())

    def test_mod_makes_every_missing_parent_private_even_when_a_start_was_recorded_first(self):
        old = os.umask(0o002)
        try:
            for record_first in (False, True):
                with self.subTest(record_first=record_first), root_above(self.tmp):
                    desk = Desk(self.tmp / f"mod-{record_first}")
                    desk.root.mkdir(mode=0o700)
                    if record_first:
                        plugin.record_start(desk, {})
                    with unittest.mock.patch.object(plugin, "version", return_value="2.1.306"):
                        plan = plugin.plan(desk, "claude")
                    self.assertTrue(plan["on"], plan)
                    for folder in (desk.state_dir, *(p for p in desk.state_dir.rglob("*") if p.is_dir())):
                        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)
        finally:
            os.umask(old)

    def test_desk_lock_recreates_private_state_for_the_mod_under_a_group_umask(self):
        old = os.umask(0o002)
        try:
            shutil.rmtree(self.desk.state_dir)
            with self.desk.lock():
                self.assertEqual(stat.S_IMODE(self.desk.state_dir.stat().st_mode), 0o700)
            argv, _, said = self.start_with_mod()
            self.assertIn("--plugin-dir", argv, said)
        finally:
            os.umask(old)

    def test_mod_copy_makes_each_nested_folder_private_under_a_group_umask(self):
        old = os.umask(0o002)
        try:
            source, dest = self.tmp / "source", self.tmp / "copies"
            nested = source / "hooks" / "nested" / "deeper"
            nested.mkdir(parents=True)
            (nested / "code.js").write_text("// nested mod file\n")
            dest.mkdir(mode=0o700)
            copy, left = plugin.copy(dest, source)
            self.assertEqual(left, [])
            self.assertEqual((copy / "hooks/nested/deeper/code.js").read_text(), "// nested mod file\n")
            for folder in (copy, *(p for p in copy.rglob("*") if p.is_dir())):
                self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)
        finally:
            os.umask(old)

    def test_mod_for_another_accounts_desk_makes_private_parents_even_after_the_follower(self):
        old = os.umask(0o002)
        try:
            for follower_first in (False, True):
                with self.subTest(follower_first=follower_first):
                    home = self.tmp / f"home-{follower_first}"
                    home.mkdir(mode=0o755)
                    home.chmod(0o755)
                    with root_above(self.tmp), unittest.mock.patch.object(Path, "home", return_value=home), \
                            unittest.mock.patch.object(account, "desk_account", return_value="desk-owner"), \
                            unittest.mock.patch.object(plugin, "version", return_value="2.1.306"):
                        if follower_first:
                            notify.private_dir(self.desk)
                        plan = plugin.plan(self.desk, "claude")
                    self.assertTrue(plan["on"], plan)
                    private = home / ".hansa"
                    for folder in (private, *(p for p in private.rglob("*") if p.is_dir())):
                        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)
                    self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o755)
        finally:
            os.umask(old)

    def test_mod_refusal_preserves_modes_and_gives_the_owner_a_quoted_fix_under_a_group_umask(self):
        old = os.umask(0o002)
        try:
            desk = init_desk(self.tmp / "old desk")
            desk.root.chmod(0o775)
            with unittest.mock.patch.object(self, "desk", desk):
                argv, _, said = self.start_with_mod()
                self.assertNotIn("--plugin-dir", argv)
                fix = f"chmod go-w {shlex.quote(str(desk.root))}"
                self.assertIn(f"others may write in {desk.root}", said)
                self.assertIn(fix, said)
                self.assertIn(fix, self.mod_line())
            self.assertEqual(stat.S_IMODE(desk.root.stat().st_mode), 0o775)
            # Root's folder is trusted as an owner, but this account cannot repair its mode.
            with root_above(self.tmp), unittest.mock.patch.object(account, "uid", return_value=4242), \
                    unittest.mock.patch.object(account, "owner", return_value=0):
                why = plugin.folder_problem(desk.root)
            self.assertIn(f"others may write in {desk.root}", why)
            self.assertNotIn("chmod", why)
        finally:
            os.umask(old)

    def test_the_coordinator_loads_hansas_mod_for_that_start_only(self):
        argv, env, said = self.start_with_mod("--permission-mode", "dontAsk")
        copy = self.mod_copy()
        self.assertEqual(argv[argv.index("--plugin-dir") + 1], str(copy))
        self.assertEqual(argv[argv.index("--autocompact") + 1], "550000")
        self.assertLess(argv.index("--autocompact"), argv.index("dontAsk"))  # the principal's own options come last
        self.assertNotIn("did not", said)
        code = Path(__file__).resolve().parent.parent / "hansa" / "mod"
        for rel in (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.js"):
            self.assertEqual((copy / rel).read_bytes(), (code / rel).read_bytes())
        self.assertFalse((copy / "tests").exists())  # the mod's own tests stay in hansa/mod
        # a folder hansa made for this start, readable and writable only by whoever runs the session
        for f in (copy, *copy.rglob("*")):
            self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o700 if f.is_dir() else 0o600, f)
            self.assertEqual(os.stat(f).st_uid, os.getuid())
        # what the mod is given in the session's environment: the desk's own settings file, the one the page saves,
        # what its status line reads (plugin.line_env) and what the session started with (plugin.started_env), and
        # nothing else of hansa's; no plugin folders in the environment (a claude the session starts would
        # inherit them), nothing in a settings file, no second copy of the thresholds
        self.assertEqual(env["HANSA_MOD_SETTINGS"], str(self.desk.settings_path))
        self.assertEqual(sorted(k for k in env if k.startswith("HANSA_MOD")), ["HANSA_MOD_DESK", "HANSA_MOD_EFFORT",
                         "HANSA_MOD_HOME", "HANSA_MOD_LANGUAGE", "HANSA_MOD_MODEL", "HANSA_MOD_PAGE_EFFORT", "HANSA_MOD_PAGE_MODEL",
                         "HANSA_MOD_PAGE_PROVIDER", "HANSA_MOD_PROVIDER", "HANSA_MOD_SETTINGS", "HANSA_MOD_SUMMARY"])
        self.assertEqual(env["HANSA_MOD_HOME"], env.get("HOME") or os.path.expanduser("~"))  # the session's, for a ~
        self.assertEqual(sorted(p.name for p in self.desk.mod_dir.iterdir()), sorted([copy.name, "start.json"]))
        self.assertNotIn("CLAUDE_CODE_PLUGIN_DIRS", env)
        self.assertFalse({"enabledPlugins", "env", "autoCompactWindow"} & set(json.loads(argv[argv.index("--settings") + 1])))
        self.assertFalse({"enabledPlugins", "env", "autoCompactWindow"}
                         & set(json.loads((self.desk.root / ".claude" / "settings.json").read_text())))
        self.assertFalse((self.tmp / "own-claude" / "settings.json").exists())
        # the start's record: what hansa did, and the command line's --autocompact options, tied to this start
        rec = self.mod_record()
        self.assertEqual({k: rec[k] for k in ("loaded", "autocompact_options", "why", "version", "root")},
                         {"loaded": True, "autocompact_options": ["--autocompact", "550000"], "why": "",
                          "version": "2.1.306", "root": False})
        self.assertEqual(rec["start"], json.loads((self.desk.state_dir / "coordinator.json").read_text())["at"])
        # each start: a new copy in a new folder; the earlier copy is removed, what Claude Code wrote there with it
        (copy / ".claude-plugin" / "types").mkdir()
        (copy / ".claude-plugin" / "types" / "index.d.ts").write_text("// types\n")
        self.start_with_mod()
        self.assertNotEqual(self.mod_copy(), copy)
        self.assertFalse(copy.exists())
        # the page's save: compact when idle at in the file the mod reads at each decision, with nothing else written;
        # while working, from the next start
        changed = {"idle_at": 300000, "working_at": 700000}
        before = sorted(self.desk.mod_dir.iterdir())
        self.assertEqual(self.page_save(lambda s: s.update(coordinator_compact=changed)), self.saved("mod", "current", "same", "same"))
        self.assertEqual(json.loads(Path(env["HANSA_MOD_SETTINGS"]).read_text())["coordinator_compact"], changed)
        self.assertEqual(sorted(self.desk.mod_dir.iterdir()), before)
        # status: what hansa did at the start, and the desk's settings as they are now
        self.assertIn(self.MOD_LOADED, self.mod_line())
        self.assertIn("compact when idle at 300,000 tokens (the mod reads it); compact while working at 700,000 tokens",
                      views.status(self.desk)["compact_line"])
        argv, _, _ = self.start_with_mod()
        self.assertEqual(argv[argv.index("--autocompact") + 1], "700000")

    def test_workers_do_not_load_the_coordinators_mod(self):
        self.start_with_mod()  # its copy and record are in the desk now
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        self.settle(Dispatcher(self.desk), self.desk.meta(tid)["verify"])
        worker, verifier = [json.loads(x) for x in seen.read_text().splitlines()[-2:]]
        self.assertIn("checking another worker's finished task", verifier[verifier.index("--append-system-prompt") + 1])
        for argv in (worker, verifier):
            self.assertIn("-p", argv)
            self.assertFalse({"--plugin-dir", "--autocompact"} & set(argv))
            self.assertFalse([x for x in argv if "coordinator-mod" in x])

    def test_an_install_puts_the_mod_in_place_and_the_coordinator_started_from_it_copies_it_into_the_desk(self):
        code = Path(__file__).resolve().parent.parent
        top = self.tmp.resolve() / "inst"  # an install: bin/hansa, and of the package only the files hansa ships
        for f in (code / "hansa").rglob("*"):
            if f.is_file() and hansa.shipped(f.relative_to(code / "hansa")):
                (top / "hansa" / f.relative_to(code / "hansa")).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, top / "hansa" / f.relative_to(code / "hansa"))
        shutil.copytree(code / "bin", top / "bin")
        self.assertTrue((top / "hansa/bench/channel.py").is_file())
        mod = top / "hansa" / "mod"
        for rel in (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.js", "tests/register.test.ts"):
            self.assertTrue((mod / rel).is_file(), rel)
        with (mod / "hooks" / "register.js").open("a") as f:
            f.write("// as installed\n")  # so the copy shows which mod it was made from
        show = self.tmp / "argv-claude"  # Claude Code 2.1.306; the session: its options, one per line
        show.write_text('#!/bin/sh\n[ "$1" = "--version" ] && echo "2.1.306 (Claude Code)" && exit 0\n'
                        'for x in "$@"; do echo "$x"; done\nsleep 1\n')
        show.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "PYTHONPATH")}
        r = subprocess.run([str(top / "bin" / "hansa"), "--desk", str(self.desk.root), "coordinator"], cwd=self.tmp,
                           env={**env, "HANSA_CLAUDE": str(show), "CLAUDE_CONFIG_DIR": str(self.tmp / "own-claude"),
                                "PYTHONPATH": FAKEHOME, ROOT_ABOVE: str(self.tmp)},  # root_above, for its hansa
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("did not", " ".join(r.stderr.split()))
        argv = r.stdout.splitlines()
        copy = self.mod_copy()
        self.assertEqual(argv[argv.index("--plugin-dir") + 1], str(copy))
        self.assertEqual(argv[argv.index("--autocompact") + 1], "550000")
        for rel in (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.js"):
            self.assertEqual((copy / rel).read_bytes(), (mod / rel).read_bytes(), rel)
        self.assertTrue((copy / "hooks" / "register.js").read_text().endswith("// as installed\n"))
        self.assertFalse((copy / "tests").exists())
        self.soon(lambda: notify.records(self.desk) and all(x.get("ended") for x in notify.records(self.desk)))

    def test_an_older_claude_code_starts_without_the_mod_or_autocompact_and_says_so(self):
        for version, says in (("2.1.289", "Claude Code 2.1.289 is older than 2.1.290"),
                              ("", "hansa could not tell which Claude Code this is from claude --version")):
            argv, env, said = self.start_with_mod(version=version)
            self.assertFalse({"--plugin-dir", "--autocompact"} & set(argv))
            self.assertNotIn("HANSA_MOD_SETTINGS", env)
            update = " (claude update)" if version else ""  # only a version known to be too old is one to update
            self.assertIn(f"hansa did not load the coordinator's mod, because {says}{update}. More: hansa help inbox",
                          said)
            self.assertIn(f"hansa did not pass --autocompact, because {says}.", said)
            rec = self.mod_record()
            self.assertEqual((rec["loaded"], rec["autocompact_options"]), (False, []))
            self.assertIn(f"hansa did not load the coordinator's mod, because {says}; --autocompact options of its "
                          "command line: none", self.mod_line())
        self.assertFalse(list(self.desk.mod_dir.glob("plugin*")))
        # older than 2.1.306, whose hooks module names events an older engine does not know (which fails the whole
        # module): --autocompact (2.1.290) but no mod, no copy of it, and one line says so, and to update
        for version in ("2.1.290", "2.1.305"):
            argv, env, said = self.start_with_mod(version=version)
            self.assertNotIn("--plugin-dir", argv)
            self.assertEqual(argv[argv.index("--autocompact") + 1], "550000")
            self.assertFalse([k for k in env if k.startswith("HANSA_MOD")])
            self.assertFalse(list(self.desk.mod_dir.glob("plugin*")))
            self.assertEqual(said, f"hansa: hansa did not load the coordinator's mod, because Claude Code {version} is "
                                   "older than 2.1.306 (claude update). More: hansa help inbox")
            rec = self.mod_record()
            self.assertEqual((rec["loaded"], rec["autocompact_options"]), (False, ["--autocompact", "550000"]))
            self.assertIn(f"hansa did not load the coordinator's mod, because Claude Code {version} is older than "
                          "2.1.306; --autocompact options of its command line: --autocompact 550000.", self.mod_line())
        argv, env, said = self.start_with_mod("--clear-daily", "04-09", version="2.1.305")
        self.assertEqual(self.mod_said.splitlines()[1:],
                         ["hansa: hansa did not hand over the daily clear 04-09, because hansa did not load the "
                          "coordinator's mod (Claude Code 2.1.305 is older than 2.1.306): the session is not cleared."])
        argv, env, said = self.start_with_mod(version="2.1.306")
        self.assertNotIn("did not", said)
        self.assertIn("--plugin-dir", argv)
        self.assertEqual(env["HANSA_MOD_SUMMARY"], str(self.desk.root / "statusline.json"))
        # the version probe waits 10 seconds at most
        with unittest.mock.patch.object(plugin.subprocess, "run",
                                        side_effect=subprocess.TimeoutExpired("claude", 10)) as ran:
            self.assertEqual(plugin.version("claude"), "")
        self.assertEqual(ran.call_args.kwargs["timeout"], 10)

    # -- the status line's summary, which hansa serve writes at each round (plugin.summary) --------------------------

    def test_hansa_does_not_foretell_whether_hooks_run(self):
        # settings that turn hooks off, in each place this test owns (the user's, the desk's, the command line), and
        # claude's own options and variable that do: hansa reads none of them, passes the mod all the same, and
        # says nothing of them at the start
        own = self.tmp / "own-claude"
        own.mkdir()
        (own / "settings.json").write_text(json.dumps({"disableAllHooks": True}))
        (self.desk.root / ".claude" / "settings.local.json").write_text(json.dumps({"disableAllHooks": True}))
        for extra in ((), ("--settings", '{"disableAllHooks":true}'), ("--setting-sources", "project,local"),
                      ("--bare",), ("--safe-mode",)):
            argv, env, said = self.start_with_mod(*extra)
            self.assertIn("--plugin-dir", argv)
            self.assertEqual(argv[argv.index("--autocompact") + 1], "550000")
            self.assertNotIn("did not", said)
            self.assertNotIn("disableAllHooks", said)
        _, env, _ = self.start_with_mod(env={"CLAUDE_CODE_SIMPLE": "1"})
        self.assertEqual(env["CLAUDE_CODE_SIMPLE"], "1")
        # hansa sets no CLAUDE_CODE_PLUGIN_DIRS; one the caller's own environment holds is left as it is
        self.assertNotIn("CLAUDE_CODE_PLUGIN_DIRS", env)
        _, env, _ = self.start_with_mod(env={"CLAUDE_CODE_PLUGIN_DIRS": "/theirs/plugins"})
        self.assertEqual(env["CLAUDE_CODE_PLUGIN_DIRS"], "/theirs/plugins")
        # the docs say what such a session does, and when --autocompact is given
        docs = " ".join(self.hansa("help", "inbox").split())
        self.assertIn("A session whose settings turn hooks off runs without the mod's rules, and hansa cannot see "
                      "that; Claude Code's own auto-compact still applies to it.", docs)
        self.assertIn("`--autocompact` is given whenever Claude Code is new enough, whether or not the mod loads.", docs)

    def test_preparing_the_mod_never_stops_the_coordinator(self):
        # each step that fails leaves the mod off: the session starts as without hansa's mod, with --autocompact once
        # Claude Code is known to be new enough, and the start says in one line what failed; status says it too
        def broken(step, says, autocompact=True, failed=True, **kw):
            argv, env, said = self.start_with_mod(**kw)
            self.assertNotIn("--plugin-dir", argv, step)
            self.assertEqual("--autocompact" in argv, autocompact, step)
            self.assertIn("--model", argv)  # the rest of the start as ever
            self.assertNotIn("HANSA_MOD_SETTINGS", env, step)
            lines = [x for x in self.mod_said.splitlines() if "did not" in x]
            self.assertEqual(len(lines), 1 if autocompact else 2, step)
            self.assertTrue(lines[0].startswith(f"hansa: hansa did not load the coordinator's mod, because {says}"), lines)
            if not autocompact:
                self.assertTrue(lines[1].startswith(f"hansa: hansa did not pass --autocompact, because {says}"), lines)
            if failed:  # not a Claude Code to update
                self.assertNotIn("claude update", lines[0])
            self.assertIn(f"hansa did not load the coordinator's mod, because {says}", self.mod_line(), step)
        with unittest.mock.patch.object(plugin, "version", side_effect=RuntimeError("it hung up")):
            broken("the version probe", "asking Claude Code its version (claude --version) failed (RuntimeError: "
                   "it hung up)", autocompact=False)
        odd = self.tmp / "claude-odd"  # its --version prints what is not UTF-8: no version to be had
        odd.write_bytes(b"#!/bin/sh\nprintf '\\377\\376 2.1.306'\n")
        odd.chmod(0o755)
        broken("a version that is not UTF-8", "hansa could not tell which Claude Code this is", autocompact=False,
               failed=False, env={"HANSA_CLAUDE": str(odd)})
        with unittest.mock.patch.object(plugin, "home", side_effect=KeyError("getpwuid(): uid not found")):
            broken("the home folder", "finding the folder for the mod's copy (the home folder) failed (KeyError")
        shutil.rmtree(self.desk.mod_dir)  # (the starts above recorded themselves there)
        self.desk.mod_dir.write_text("")  # a file where the mod's folder goes: and so no record either
        argv, _, said = self.start_with_mod()
        self.assertNotIn("--plugin-dir", argv)
        self.assertIn(f"hansa did not load the coordinator's mod, because making the mod's folder {self.desk.mod_dir} "
                      "failed (FileExistsError", said)
        self.assertIn(f"hansa could not record this start in {self.desk.mod_dir / 'start.json'}", said)
        self.assertIn(self.MOD_UNKNOWN, self.mod_line())
        self.desk.mod_dir.unlink()
        self.desk.mod_dir.mkdir(mode=0o700)  # a safe folder, before testing an unwritable one below
        self.start_with_mod()
        self.desk.mod_dir.chmod(0o500)  # a folder hansa cannot write in: no copy, no record
        self.addCleanup(self.desk.mod_dir.chmod, 0o700)
        argv, _, said = self.start_with_mod()
        self.assertNotIn("--plugin-dir", argv)
        self.assertIn(f"hansa did not load the coordinator's mod, because copying the mod into {self.desk.mod_dir} failed "
                      "(PermissionError", said)
        self.assertIn(self.MOD_UNKNOWN, self.mod_line())  # never the earlier start's
        self.desk.mod_dir.chmod(0o700)
        # the record alone cannot be written: the mod loads all the same; the start says it in one line, and status
        # that it does not know
        (self.desk.mod_dir / "start.json").unlink()
        (self.desk.mod_dir / "start.json").mkdir()
        argv, _, said = self.start_with_mod()
        self.assertIn("--plugin-dir", argv)
        self.assertNotIn("did not", said)
        lines = [x for x in self.mod_said.splitlines() if "could not record" in x]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(f"hansa: hansa could not record this start in {self.desk.mod_dir / 'start.json'} ("))
        self.assertTrue(lines[0].endswith("hansa status and the page say they do not know how this session was started"))
        self.assertIn(self.MOD_UNKNOWN, self.mod_line())
        (self.desk.mod_dir / "start.json").rmdir()
        argv, _, said = self.start_with_mod()
        self.assertIn("--plugin-dir", argv)
        self.assertNotIn("did not", said)
        self.assertIn(self.MOD_LOADED, self.mod_line())
        # the earlier start's record is removed before the mod is prepared: a start that records nothing leaves none
        with unittest.mock.patch.object(plugin, "record_start", side_effect=OSError("disk full")):
            self.start_with_mod()
        self.assertFalse((self.desk.mod_dir / "start.json").exists())

    def page_line(self) -> str:
        """hansa status's line on when the page's coordinator model and effort reach the session (plugin.page_line)."""
        return plugin.page_line(self.desk.settings(), plugin.status(self.desk))

    def test_status_and_explain_say_when_the_pages_coordinator_model_and_effort_reach_the_session(self):
        # no start recorded: they apply at the start; hansa status says nothing of a session, hansa explain says so
        self.assertEqual(plugin.reach(self.desk.settings(), None)["session"], "none")
        self.assertIn("no start of the coordinator's session is recorded, so they apply when it is started with "
                      "hansa coordinator", self.hansa("explain"))
        # the page as at the start (claude, opus, max): the mod sends nothing
        self.start_with_mod()
        self.assertEqual(self.page_line(), "the page's coordinator settings are as at the session's start (opus on "
                                           "claude, effort max): the mod sends nothing.")
        self.assertIn(self.page_line(), self.status_lines())
        # model and effort changed, on the session's own provider: from the next turn
        s = self.desk.settings()
        s["providers"]["claude-b"] = {"kind": "subscription", "model": "sonnet", "effort": "", "config_dir": ""}
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(self.page_save(lambda s: s["coordinator"].update(model="sonnet", effort="high")),
                         self.saved("mod", "current", "turn", "turn", moved=True))
        line = self.page_line()
        for words in ("changed since the session's start (then opus on claude, effort max; now sonnet on claude, "
                      "effort high)", "its model sonnet applies from the session's next turn",
                      "its effort high applies from the session's next turn",
                      "The status line under the session's prompt shows the model and effort each request went out with"):
            self.assertIn(words, line)
        self.assertNotIn("the mod sent", line)  # hansa cannot see it
        self.assertIn(line, " ".join(self.hansa("explain").split()))
        # a subscription on the same login: from the next turn too; a cleared effort waits
        self.assertEqual(self.page_save(lambda s: s["coordinator"].update(provider="claude-b", model="", effort="")),
                         self.saved("mod", "current", "turn", "start", moved=True))
        line = self.page_line()
        self.assertIn("its model sonnet applies from the session's next turn", line)
        self.assertIn("its effort, cleared, waits for the coordinator's next start", line)
        # a provider on another endpoint: waits for the next start
        s = self.desk.settings()
        s["providers"]["other"] = {"kind": "compatible", "model": "glm-5", "effort": "", "base_url": "https://example.org"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(self.page_save(lambda s: s["coordinator"].update(provider="other", model="", effort="max")),
                         self.saved("mod", "current", "start", "same", moved=True, model_why="login"))
        line = self.page_line()
        self.assertIn("its provider other and model glm-5 wait for the coordinator's next start (other is another "
                      "endpoint or login than claude's, which the session got at its start)", line)
        self.assertIn("its effort is as at the start", line)
        self.assertNotIn("from the session's next turn", line)
        self.assertNotIn("status line", line)
        # a start whose record does not hold what the page held: at the next start
        rec = self.mod_record()
        (self.desk.mod_dir / "start.json").write_text(json.dumps({**rec, "page_model": None}))
        self.assertIn("apply at the coordinator's next start: the start's record does not hold what the page held "
                      "then", self.page_line())
        # a session recorded with hansa notify on that hansa up's launcher did not start (no mod): out of reach
        from hansa import up
        self.assertEqual(up.record_session(self.desk, {"pid": 12345, "start": "x"}, ["claude"], str(self.desk.root),
                                           []), "")
        line = self.page_line()
        self.assertIn("do not reach the coordinator's session: it was started outside hansa coordinator, from a "
                      "recorded command, and hansa up's launcher did not start it with the coordinator's mod", line)
        self.assertIn("The model and effort reach it once hansa up starts it again (Claude Code 2.1.306 or later) or "
                      "hansa coordinator starts it; the compaction while working, once hansa coordinator starts it.", line)
        self.assertNotIn("runs as it is, after a restart too", line)
        self.assertIn(line, " ".join(" ".join(self.status_lines()).split()))

    # What hansa status, hansa explain and the page say of a session hansa up's launcher started with the mod but
    # without handing the mod the page's values (plugin.reach: launched_no_page): it has the mod
    NO_PAGE = ("do not reach the coordinator's session while it runs: hansa up's launcher started it from a recorded "
               "command with the coordinator's mod, but handed the mod none of the page's coordinator values (an older "
               "hansa's launcher, or the page then held a coordinator model or effort hansa does not accept), so the "
               "mod sends none of the page's changes. The model and effort reach it once hansa up starts it again while "
               "the page holds values hansa accepts (Claude Code 2.1.306 or later) or hansa coordinator starts it")

    def says_the_launcher_handed_none(self):
        """hansa status and hansa explain, on the session as now recorded: the launcher gave it the mod, and the mod
        sends nothing; never that the launcher did not start it with the mod."""
        status = " ".join(" ".join(self.status_lines()).split())
        explained = " ".join(self.hansa("explain").split())
        for said in (status, explained):
            self.assertIn(self.NO_PAGE, said)
            self.assertNotIn("did not start it with the coordinator's mod", said)
        self.assertIn("through hansa up's launcher, which gave it hansa's status line, the coordinator's mod's "
                      "compaction when idle", status)
        self.assertNotIn("the page's coordinator effort", status)  # status_line: no page values handed over

    def saved_and_shown(self, answers: list) -> None:
        """The page's note after each save answer, in English and Chinese (the page's script)."""
        self.run_settings_fix_scenario("saved-launched-no-page", extra={"launchedNoPage": answers})

    def older_launchers_session(self) -> None:
        """A session an older hansa's launcher started: its record has the mod, and none of what the page held (no
        launch_start)."""
        from hansa import up
        folder = str(self.tmp / "own")
        os.mkdir(folder)
        self.assertEqual(up.record_session(self.desk, {"pid": 12345, "start": "x"}, ["claude", "--name", "desk b"],
                                           folder, [], mod=True), "")

    def refused_effort_session(self) -> None:
        """A session this launcher started while the page's coordinator effort, written into the settings file by hand,
        was one hansa does not accept: the mod, without the page's values."""
        s = json.loads(self.desk.settings_path.read_text())
        s["coordinator"]["effort"] = "extreme"
        self.desk.settings_path.write_text(json.dumps(s))
        argv, env = self.launch_with_mod("--name", "desk b")
        # the launcher put neither the refused effort ahead nor the model (the page's provider, claude, is not on the
        # session's login), and handed the mod no page values: it sends none of the page's changes (register.js: wanted)
        self.assertNotIn("--effort", argv)
        self.assertNotIn("--model", argv)
        self.assertFalse([k for k in env if k.startswith("HANSA_MOD_PAGE_")])
        self.assertEqual((env["HANSA_MOD_LINE_ONLY"], env["HANSA_MOD_EFFORT"]), ("1", ""))

    def no_page_values_said_and_handed_at_the_next_start(self) -> None:
        """What status and explain say of the session, before and after a change on the page; then hansa up starts it
        again through the launcher while the page holds accepted values: they are handed over."""
        self.says_the_launcher_handed_none()
        r = plugin.reach(self.desk.settings(), plugin.status(self.desk))
        self.assertEqual((r["session"], r["model"], r["effort"]), ("launched_no_page", None, None))
        self.assertEqual(self.page_save(lambda s: s["coordinator"].update(model="sonnet", effort="high")),
                         self.saved("launched_no_page", "absent", moved=True))
        self.says_the_launcher_handed_none()
        argv, env = self.launch_with_mod("--name", "desk b")
        self.assertEqual((env["HANSA_MOD_PAGE_MODEL"], env["HANSA_MOD_PAGE_EFFORT"]), ("sonnet", "high"))
        self.assertEqual(plugin.reach(self.desk.settings(), plugin.status(self.desk))["session"], "launched")

    def no_page_values_noted(self) -> None:
        """The page's note after a save of the coordinator's model and effort, in English and Chinese, from the save's
        answer as hansa makes it for the session."""
        answer = self.page_save(lambda s: s["coordinator"].update(model="sonnet", effort="high"))
        self.saved_and_shown([answer["coordinator_reach"]])

    def refused_model_session(self) -> None:
        """A session this launcher started while the page's coordinator model, written into the settings file by hand,
        was one hansa does not accept, on a provider on the session's own login (so an accepted one would go ahead) and
        with no effort: the mod, without the page's values."""
        self.own_login({"provider": "own", "model": "", "effort": ""})
        s = json.loads(self.desk.settings_path.read_text())
        s["coordinator"]["model"] = "-bad"
        self.desk.settings_path.write_text(json.dumps(s))
        argv, env = self.launch_with_mod("--name", "desk b")
        # the launcher put the refused model not ahead (nor an effort: the page holds none), and handed the mod the
        # session's subscription but no page values: it sends none of the page's changes (register.js: wanted)
        self.assertNotIn("--model", argv)
        self.assertNotIn("-bad", argv)
        self.assertNotIn("--effort", argv)
        self.assertFalse([k for k in env if k.startswith("HANSA_MOD_PAGE_")])
        self.assertNotIn("HANSA_MOD_MODEL", env)
        self.assertEqual((env["HANSA_MOD_PROVIDER"], env["HANSA_MOD_LINE_ONLY"], env["HANSA_MOD_EFFORT"]),
                         ("own", "1", ""))

    def test_status_and_explain_say_a_session_started_on_a_refused_page_model_has_the_mod_but_no_page_values(self):
        self.refused_model_session()
        self.no_page_values_said_and_handed_at_the_next_start()

    def test_the_pages_note_says_a_session_started_on_a_refused_page_model_has_the_mod_but_no_page_values(self):
        self.refused_model_session()
        self.no_page_values_noted()

    def test_status_and_explain_say_an_older_launchers_session_has_the_mod_and_gets_the_pages_values_at_its_next_start(self):
        self.older_launchers_session()
        self.no_page_values_said_and_handed_at_the_next_start()

    def test_the_pages_note_says_an_older_launchers_session_has_the_mod_and_gets_the_pages_values_at_its_next_start(self):
        self.older_launchers_session()
        self.no_page_values_noted()

    def test_status_and_explain_say_a_session_started_on_a_refused_page_effort_has_the_mod_but_no_page_values(self):
        self.refused_effort_session()
        self.no_page_values_said_and_handed_at_the_next_start()

    def test_the_pages_note_says_a_session_started_on_a_refused_page_effort_has_the_mod_but_no_page_values(self):
        self.refused_effort_session()
        self.no_page_values_noted()

    def test_the_launcher_tells_the_mod_the_subscription_on_the_sessions_login_when_the_pages_provider_is_elsewhere(self):
        # the session's login is own-claude, where the subscriptions own and own-b are; the page's provider is on
        # another login (claude, on ~/.claude) or an API endpoint at the start, then switched to own
        s = self.desk.settings()
        s["providers"]["api"] = {"kind": "compatible", "model": "glm-5", "effort": "", "base_url": "https://example.org"}
        self.assertEqual(self.desk.save_settings(s), [])
        for elsewhere in ("claude", "api"):
            with self.subTest(provider=elsewhere):
                self.own_login({"provider": elsewhere, "model": "", "effort": "max"})
                argv, env = self.launch_with_mod("--name", "desk b")
                self.assertNotIn("--model", argv)
                self.assertEqual((env.get("HANSA_MOD_PROVIDER"), env["HANSA_MOD_PAGE_PROVIDER"]), ("own", elsewhere))
                answer = self.page_save(lambda s: s["coordinator"].update(provider="own", model="sonnet"))
                self.assertEqual({k: answer["coordinator_reach"][k] for k in ("session", "model", "effort")},
                                 {"session": "launched", "model": "turn", "effort": "same"})
                self.assertIn("its model sonnet applies from the session's next turn", self.page_line())

    # The mod's turn as Claude Code's engine runs it, in node: its hooks for a turn of the main conversation and one
    # model request in it, with the environment the launcher handed over and the desk's settings file as it is now;
    # it prints the model and effort the request went out with ('as-made', 'max': as the engine made it)
    MOD_TURN = textwrap.dedent("""\
        import { readFileSync } from 'node:fs'
        import { register } from './register.mjs'
        const env = JSON.parse(process.argv[2])
        const on = {}
        register((name, fn) => { on[name] = fn; return { catch: () => undefined } })
        const $ = {
          env: { get: async name => typeof env[name] === 'string' ? env[name] : undefined },
          fs: { read: async path => readFileSync(path, 'utf8') },
          clock: { now: async () => Date.now(), every: () => ({ cancel () {} }), after: () => ({ cancel () {} }) },
          ui: { status: async () => undefined, log: async () => undefined },
          session: { model: async () => 'as-made' },
        }
        await on['turn.start']($, { text: 'work', turnId: 't1' }, async e => ({ turnId: e.turnId }))
        let went = null
        const step = on['turn.step']($, { turnId: 't1', index: 0, model: 'as-made', effort: 'max' }, async function * (e) {
          went = e
          return { turnId: 't1', index: 0, answer: '', toolUses: [], stopReason: 'end_turn', usage: { input_tokens: 1 } }
        })
        for (;;) if ((await step.next()).done) break
        console.log(JSON.stringify({ model: went.model, effort: went.effort }))
        """)

    def mod_turn(self, env: dict) -> dict:
        """What the mod sends on the main loop's next request (register.js: wanted), in the environment env as the
        launcher handed it over: {model, effort}."""
        if not shutil.which("node"):
            self.skipTest("needs node to run the coordinator's mod")
        folder = self.tmp / "mod-turn"
        folder.mkdir(exist_ok=True)
        shutil.copyfile(Path(plugin.__file__).with_name("mod") / "hooks" / "register.js", folder / "register.mjs")
        (folder / "turn.mjs").write_text(self.MOD_TURN)
        given = {k: v for k, v in env.items() if k.startswith("HANSA_MOD_")}
        r = subprocess.run(["node", str(folder / "turn.mjs"), json.dumps(given)], cwd=folder, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def login_answers(self, page_dir: str, session_dir: str) -> dict:
        """Whether the launcher, the mod, hansa status and hansa explain take the page's coordinator provider, a
        subscription whose config_dir is page_dir as written by hand, to be on the session's own login, whose
        CLAUDE_CONFIG_DIR is session_dir ('' for none): {place: True for the same login}. Each sends or names the
        page's effort, whatever the answer."""
        s = json.loads(self.desk.settings_path.read_text())
        s["providers"]["session"] = {"kind": "subscription", "model": "opus", "effort": "", "config_dir": session_dir}
        s["providers"]["page"] = {"kind": "subscription", "model": "haiku", "effort": "", "config_dir": page_dir}

        def coordinator(provider, model, effort):
            s["coordinator"] = {"provider": provider, "model": model, "effort": effort}
            self.desk.settings_path.write_text(json.dumps(s))
        # the launcher, with the page on the page's provider: its --model goes ahead only on the session's login
        coordinator("page", "sonnet", "high")
        argv, _ = self.launch_with_mod("--name", "desk b", config_dir=session_dir)
        ahead = argv[argv.index("--name") - 4:argv.index("--name")]
        self.assertEqual(ahead[-2:], ["--effort", "high"])
        answers = {"launcher": ahead[:2] == ["--model", "sonnet"]}
        # a session the launcher started on the session's own provider; the page then switched to the page's
        coordinator("session", "opus", "max")
        _, env = self.launch_with_mod("--name", "desk b", config_dir=session_dir)
        self.assertEqual((env["HANSA_MOD_PROVIDER"], env["HANSA_MOD_PAGE_PROVIDER"]), ("session", "session"))
        coordinator("page", "sonnet", "high")
        went = self.mod_turn(env)
        self.assertEqual(went["effort"], "high")
        answers["mod"] = went["model"] == "sonnet"
        self.assertIn(went["model"], ("sonnet", "as-made"))
        r = plugin.reach(self.desk.settings(), plugin.status(self.desk))
        self.assertEqual((r["session"], r["effort"]), ("launched", "turn"))
        answers["status"] = r["model"] == "turn"
        self.assertIn(r["model"], ("turn", "start"))
        said = {"status": " ".join(" ".join(self.status_lines()).split()),
                "explain": " ".join(self.hansa("explain").split())}
        for place, text in said.items():
            self.assertIn("its effort high applies from the session's next turn", text)
            turn = "its model sonnet applies from the session's next turn" in text
            elsewhere = "its provider page and model sonnet apply once hansa coordinator starts the session on page" in text
            self.assertNotEqual(turn, elsewhere, text)
            answers[f"{place} says"] = turn
        return answers

    def same_answer(self, page_dir: str, session_dir: str, same: bool) -> None:
        answers = self.login_answers(page_dir, session_dir)
        self.assertEqual(answers, dict.fromkeys(answers, same))

    def test_a_blank_login_on_the_page_and_none_for_the_session_are_one_login_everywhere(self):
        self.same_answer("", "", True)

    def test_a_tilde_claude_login_on_the_page_is_the_default_login_everywhere(self):
        self.same_answer("~/.claude", "", True)

    def test_the_home_folders_claude_written_in_full_is_the_default_login_everywhere(self):
        for written in (os.path.expanduser("~/.claude"), os.path.expanduser("~/.claude") + "/"):
            with self.subTest(config_dir=written):
                self.same_answer(written, "", True)

    def test_a_blank_login_on_the_page_is_a_session_on_the_home_folders_claude_in_full_everywhere(self):
        self.same_answer("", os.path.expanduser("~/.claude"), True)

    def test_another_folder_on_the_page_is_another_login_everywhere_the_effort_still_sent(self):
        self.same_answer(str(self.tmp / "other-claude"), "", False)

    def test_a_symbolic_link_to_the_sessions_login_is_another_login_everywhere(self):
        # the mod has no file system of its own to resolve it with: by the words alone, in all four places
        link = self.tmp / "linked-claude"
        link.symlink_to(os.path.expanduser("~/.claude"))
        self.same_answer(str(link), "", False)

    def test_hansa_and_the_mod_put_a_login_in_the_same_words(self):
        # plugin.login_key and register.js's loginKey, on what a hand-written config_dir may hold
        if not shutil.which("node"):
            self.skipTest("needs node to run the coordinator's mod")
        written = ["", "~", "~/", "~/.claude", "~/.claude/", "~user/x", "/h/.claude", "/h//.claude/.", "/h/a/../.claude",
                   "/../h/.claude", "/", "//", "rel/../../x", "./x/", "..", "/h/.claude-b"]
        folder = self.tmp / "login-key"
        folder.mkdir()
        source = (Path(plugin.__file__).with_name("mod") / "hooks" / "register.js").read_text()
        (folder / "register.mjs").write_text(source + "\nexport { loginKey }\n")
        (folder / "keys.mjs").write_text("import { loginKey } from './register.mjs'\n"
                                         "const [written, home] = JSON.parse(process.argv[2])\n"
                                         "console.log(JSON.stringify(written.map(w => loginKey(w, home))))\n")
        for home in ("/h", "/h/", "/", ""):
            with self.subTest(home=home):
                r = subprocess.run(["node", str(folder / "keys.mjs"), json.dumps([written, home])], cwd=folder,
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(json.loads(r.stdout), [plugin.login_key(w, home) for w in written])
        self.assertEqual([plugin.login_key(w, "/h") for w in ("", "~/.claude/", "/h//x/../.claude/.", "/../h/.claude")],
                         ["/h/.claude"] * 4)
        self.assertEqual(plugin.login_key("~/.claude", None), "~/.claude")

    def launch_with_mod(self, *words, login="own-claude", config_dir=None):
        """hansa up's launcher (hansa notify-launch) in this process, on a Claude Code new enough for the mod, for a
        session on the login in the test's folder `login` (config_dir: CLAUDE_CONFIG_DIR as written instead, '' for
        none: the default login), catching the claude it would become: (argv, env)."""
        started = {}
        with root_above(self.tmp), \
                unittest.mock.patch("os.execvpe", lambda prog, argv, e: started.update(argv=argv, env=e)), \
                unittest.mock.patch.dict(os.environ, {"HANSA_CLAUDE": str(self.versioned_claude("2.1.306")),
                                                      "CLAUDE_CONFIG_DIR": str(self.tmp / login)}), \
                unittest.mock.patch("hansa.notify.start", lambda *x, **k: None), \
                contextlib.redirect_stderr(io.StringIO()):
            if config_dir is not None:
                os.environ["CLAUDE_CONFIG_DIR"] = config_dir
                if not config_dir:
                    del os.environ["CLAUDE_CONFIG_DIR"]
            main(["--desk", str(self.desk.root), "notify-launch", "claude", *words])
        return started["argv"], started["env"]

    def own_login(self, coordinator: dict) -> None:
        """Providers on the session's login (own-claude in the test's folder), as the page saves them: own and own-b,
        two subscriptions on it, beside the desk's claude, on ~/.claude; and the coordinator's settings as given."""
        s = self.desk.settings()
        login = str(self.tmp / "own-claude")
        s["providers"]["own"] = {"kind": "subscription", "model": "opus", "effort": "", "config_dir": login}
        s["providers"]["own-b"] = {"kind": "subscription", "model": "sonnet", "effort": "", "config_dir": login}
        s["coordinator"] = coordinator
        self.assertEqual(self.desk.save_settings(s), [])

    def test_a_session_hansa_up_started_gets_the_pages_coordinator_model_and_effort_from_its_next_turn(self):
        self.own_login({"provider": "own", "model": "", "effort": "max"})
        argv, env = self.launch_with_mod("--name", "desk b")
        # the page's model (its provider is the session's login) and effort, ahead of the recorded words
        self.assertEqual(argv[argv.index("--name") - 4:argv.index("--name")], ["--model", "opus", "--effort", "max"])
        self.assertEqual((env["HANSA_MOD_PROVIDER"], env["HANSA_MOD_PAGE_PROVIDER"], env["HANSA_MOD_PAGE_MODEL"],
                          env["HANSA_MOD_PAGE_EFFORT"], env["HANSA_MOD_LINE_ONLY"]), ("own", "own", "opus", "max", "1"))
        # the page not changed since: nothing is sent
        r = plugin.reach(self.desk.settings(), plugin.status(self.desk))
        self.assertEqual((r["session"], r["model"], r["effort"]), ("launched", "same", "same"))
        self.assertEqual(self.page_line(), "the page's coordinator settings are as at the session's start (opus on "
                                           "own, effort max): the mod sends nothing.")
        self.assertIn("compaction when idle, at the desk's idle_at, and the page's coordinator effort (and its model, on "
                      "the session's own login) from the next turn after the page changes them", " ".join(self.status_lines()))
        # model and effort changed on the page: from the next turn, as in hansa coordinator's session
        answer = self.page_save(lambda s: s["coordinator"].update(model="sonnet", effort="high"))
        self.assertEqual({k: answer["coordinator_reach"][k] for k in ("session", "model", "effort", "moved")},
                         {"session": "launched", "model": "turn", "effort": "turn", "moved": True})
        line = self.page_line()
        self.assertIn("its model sonnet applies from the session's next turn", line)
        self.assertIn("its effort high applies from the session's next turn", line)
        self.assertIn(line, " ".join(self.hansa("explain").split()))
        # another subscription on the session's login: the model from the next turn too
        answer = self.page_save(lambda s: s["coordinator"].update(provider="own-b", model="", effort="high"))
        self.assertEqual((answer["coordinator_reach"]["session"], answer["coordinator_reach"]["model"]),
                         ("launched", "turn"))
        # a subscription on another login: its model waits for hansa coordinator, the effort still goes out
        answer = self.page_save(lambda s: s["coordinator"].update(provider="claude", model="", effort="low"))
        self.assertEqual({k: answer["coordinator_reach"][k] for k in ("session", "model", "model_why", "effort")},
                         {"session": "launched", "model": "start", "model_why": "login", "effort": "turn"})
        line = self.page_line()
        self.assertIn("its provider claude and model opus apply once hansa coordinator starts the session on claude "
                      "(claude is another endpoint or login than the session's own, which it got at its start)", line)
        self.assertIn("its effort low applies from the session's next turn", line)
        self.assertNotIn("wait for the coordinator's next start", line)
        # a page model that is not a name hansa accepts: not sent (as hansa coordinator's session)
        s = self.desk.settings()
        s["coordinator"] = {"provider": "own", "model": "-x", "effort": "max"}
        r = plugin.reach(s, plugin.status(self.desk))
        self.assertEqual((r["session"], r["model"], r["model_why"]), ("launched", "start", "value"))
        self.assertIn("its provider and model apply once hansa coordinator starts the session (the mod would not send "
                      "them)", plugin.page_line(s, plugin.status(self.desk)))

    def test_a_session_hansa_up_started_on_another_login_than_the_pages_provider_gets_the_effort_only(self):
        # the page's provider (claude, on ~/.claude) is not on the session's login, and no subscription on it is
        argv, env = self.launch_with_mod("--name", "desk b", login="elsewhere")
        self.assertNotIn("--model", argv)
        self.assertEqual(argv[argv.index("--name") - 2:argv.index("--name")], ["--effort", "max"])
        self.assertNotIn("HANSA_MOD_PROVIDER", env)  # so the mod never sends a model
        self.assertEqual((env["HANSA_MOD_PAGE_PROVIDER"], env["HANSA_MOD_PAGE_MODEL"]), ("claude", "opus"))
        r = plugin.reach(self.desk.settings(), plugin.status(self.desk))
        self.assertEqual((r["session"], r["model"], r["effort"], r["started"]),
                         ("launched", "same", "same", {"provider": "", "model": "", "effort": "max"}))
        self.assertIn("the session started on its default model on its own login, effort max", self.page_line())
        answer = self.page_save(lambda s: s["coordinator"].update(model="sonnet", effort="high"))
        self.assertEqual({k: answer["coordinator_reach"][k] for k in ("session", "model", "model_why", "effort")},
                         {"session": "launched", "model": "start", "model_why": "login", "effort": "turn"})
        line = self.page_line()
        self.assertIn("its provider claude and model sonnet apply once hansa coordinator starts the session on claude",
                      line)
        self.assertIn("its effort high applies from the session's next turn", line)

    def test_a_coordinator_provider_the_session_cannot_run_on_waits_for_the_next_start(self):
        # a Codex provider is not one a Claude Code session runs on: the mod sends nothing, so its model waits, even
        # when the session started on a provider of that name (plugin.reach: the provider's kind)
        self.start_with_mod()
        s = self.desk.settings()
        s["providers"]["cx"] = {"kind": "codex", "model": "gpt-example", "effort": ""}
        s["coordinator"] = {"provider": "cx", "model": "", "effort": "max"}
        for session in ("claude", "cx"):
            with self.subTest(session=session):
                st = {**plugin.status(self.desk), "provider": session}
                r = plugin.reach(s, st)
                self.assertEqual((r["session"], r["model"], r["model_why"], r["effort"]), ("mod", "start", "value", "same"))
                line = plugin.page_line(s, st)
                self.assertIn("its provider and model wait for the coordinator's next start (the mod would not send them)",
                              line)
                self.assertNotIn("next turn", line)

    def test_without_the_mod_the_pages_coordinator_settings_wait_for_the_next_start(self):
        # the start recorded what the page held, but hansa did not load the mod: nothing is sent (plugin.reach)
        self.start_with_mod()
        self.assertEqual(self.page_save(lambda s: s["coordinator"].update(model="sonnet", effort="high")),
                         self.saved("mod", "current", "turn", "turn", moved=True))
        rec = self.mod_record()
        (self.desk.mod_dir / "start.json").write_text(json.dumps({**rec, "loaded": False, "why": "it was too old"}))
        r = plugin.reach(self.desk.settings(), plugin.status(self.desk))
        self.assertEqual((r["session"], r["model"], r["effort"]), ("start", None, None))
        self.assertEqual(self.page_line(), "the page's coordinator settings (sonnet on claude, effort high) apply at the "
                                           "coordinator's next start: hansa did not load the coordinator's mod at its "
                                           "start.")
        self.assertIn(self.page_line(), " ".join(self.hansa("explain").split()))

    def test_status_and_explain_say_the_helpers_wait_when_a_save_could_not_rewrite_their_definitions(self):
        self.assertIn("Without the mod, and for a blank value, the helper definitions carry them from the coordinator's "
                      "next start with hansa coordinator", " ".join(self.hansa("explain").split()))
        code, _, err = self.start_coordinator()
        self.assertEqual(code, 0, err)
        explained = " ".join(self.hansa("explain").split())
        self.assertIn("Without the mod, and for a blank value, the helper definitions in the desk's .claude/agents/ "
                      "carry them: a save rewrites them, and Claude Code reads them for the next helper the coordinator "
                      "starts.", explained)
        self.assertFalse([x for x in self.status_lines() if x.startswith("helpers' model and effort")])
        with unittest.mock.patch("hansa.cli.write_text", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(self.page_save(lambda s: s.update(helpers_effort="low")), self.saved(
                "start", "behind", why=self.events("helpers_unrefreshed")[-1]["error"]))
        why = "Without the mod, and for a blank value, they wait for the coordinator's next start: hansa could not " \
              "rewrite the helper definitions in the desk's .claude/agents/ after the last save ("
        self.assertIn(why, " ".join(self.hansa("explain").split()))
        [line] = [x for x in self.status_lines() if x.startswith("helpers' model and effort")]
        self.assertIn(why, line)
        self.assertIn("No space left on device", line)
        # the next start writes them
        code, _, err = self.start_coordinator()
        self.assertEqual(code, 0, err)
        self.assertFalse([x for x in self.status_lines() if x.startswith("helpers' model and effort")])

    def test_hansa_status_says_only_what_hansa_did_at_the_coordinators_start(self):
        self.assertIsNone(plugin.status(self.desk))  # no coordinator started yet
        self.assertNotIn("coordinator's session started", views.status_text(views.status(self.desk)))
        self.assertNotIn("compaction", views.status_text(views.status(self.desk)))
        self.start_with_mod()
        started = time.strftime("%m-%d %H:%M", time.localtime(self.mod_record()["start"]))
        lines = views.status_text(views.status(self.desk)).splitlines()
        self.assertIn(f"coordinator's session started {started}: {self.MOD_LOADED} More: hansa help inbox", lines)
        self.assertIn(self.MOD_WORDS, lines)  # the desk's settings, which the mod reads
        self.start_with_mod(version="2.1.200")
        started = time.strftime("%m-%d %H:%M", time.localtime(self.mod_record()["start"]))
        self.assertIn(f"coordinator's session started {started}: hansa did not load the coordinator's mod, because "
                      "Claude Code 2.1.200 is older than 2.1.290; --autocompact options of its command line: none. More: "
                      "hansa help inbox", views.status_text(views.status(self.desk)))
        # hansa reads none of the mod's files: what the mod could leave beside its copy changes nothing said
        self.start_with_mod()
        started = time.strftime("%m-%d %H:%M", time.localtime(self.mod_record()["start"]))
        before = views.status(self.desk)["mod_line"]
        for name in ("heartbeat.json", "alerted.json", "settings.json"):
            (self.desk.mod_dir / name).write_text(json.dumps({"at": time.time(), "launch": "x", "idle_at": 100000}))
        self.assertEqual(views.status(self.desk)["mod_line"], before)
        # a record that is not this start's, cannot be read, or does not hold a fact (an older hansa's): not known
        rec = self.mod_record()
        for bad in (b"\xff", b'{"start": Infinity}', b'{"start": "x"}', b"[]",
                    json.dumps({**rec, "start": rec["start"] - 60}).encode(),  # an earlier start's, left there
                    json.dumps({"start": rec["start"], "plugin": True, "autocompact": 550000, "why": ""}).encode(),
                    json.dumps({"start": rec["start"], "plugin": True, "autocompact": "550000", "why": ""}).encode(),
                    json.dumps({**rec, "loaded": "yes", "autocompact_options": [550000]}).encode()):
            (self.desk.mod_dir / "start.json").write_bytes(bad)
            st = views.status(self.desk)
            self.assertEqual(f"coordinator's session started {started}: {self.MOD_UNKNOWN}.", st["mod_line"], bad)
            self.assertIn(f"{st['mod_line']} More: hansa help inbox", views.status_text(st).splitlines())
        (self.desk.mod_dir / "start.json").write_text(json.dumps({**rec, "autocompact_options": None}))
        self.assertIn("hansa loaded the coordinator's mod; --autocompact options of its command line: not known.",
                      views.status(self.desk)["mod_line"])
        (self.desk.mod_dir / "start.json").write_text(json.dumps({**rec, "loaded": False, "why": None}))
        self.assertIn("hansa did not load the coordinator's mod, because of what is not known; --autocompact options of its "
                      "command line: --autocompact 550000", views.status(self.desk)["mod_line"])
        (self.desk.mod_dir / "start.json").unlink()
        self.assertIn(self.MOD_UNKNOWN, views.status(self.desk)["mod_line"])

    def test_hansa_status_escapes_the_reason_a_start_did_not_load_the_mod(self):
        # an escape sequence in the reason, in a record left there or in what root gives the account to record, does
        # not reach the terminal: written out, as in the --autocompact options next to it
        self.start_with_mod("--clear-daily", "04-09")
        rec = {**self.mod_record(), "loaded": False, "why": "red \x1b[31mhere"}
        (self.desk.mod_dir / "start.json").write_text(json.dumps(rec))
        self.assertIn("because red \\x1b[31mhere; --autocompact", self.mod_line())
        self.assertIn("no daily clear 04-09, because hansa did not load the coordinator's mod (red \\x1b[31mhere).",
                      self.status_lines())
        self.assertNotIn("\x1b", views.status_text(views.status(self.desk)))
        plugin.record_start(self.desk, rec, root=True)
        self.assertEqual(self.mod_record()["why"], "red \\x1b[31mhere")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_page_says_only_what_hansa_did_at_the_coordinators_start(self):
        from hansa import web
        harness = self.tmp / "page.js"
        script = self.PAGE_HARNESS.replace("console.log(JSON.stringify(nulls));",
                                           "console.log(JSON.stringify({nulls, text: ids['#state-list'].textContent, "
                                           "warn: ids['#state'].className, settings: ids['#tab-settings'].textContent}));")
        for version, says, zh, warn in (
                ("2.1.306", self.MOD_LOADED, "Hansa 加载了协调员的 mod；命令行里的 --autocompact 选项：--autocompact 550000",
                 "muted"),
                ("2.1.200", "hansa did not load the coordinator's mod, because Claude Code 2.1.200 is older than 2.1.290; "
                 "--autocompact options of its command line: none",
                 "Hansa 没有加载协调员的 mod，因为：Claude Code 2.1.200 早于 2.1.290",
                 "warn"),
                ("caller", "--autocompact options of its command line: --autocompact 550000 --autocompact=700000.",
                 "命令行里的 --autocompact 选项：--autocompact 550000 --autocompact=700000", "muted"),
                ("unrecorded", self.MOD_UNKNOWN, "Hansa 是否加载了协调员的 mod：不知道；命令行里的 --autocompact 选项：不知道",
                 "warn"),
                ("no reason", "hansa did not load the coordinator's mod, because of what is not known; --autocompact "
                 "options of its command line: --autocompact 550000",
                 "Hansa 没有加载协调员的 mod，因为：不知道；命令行里的 --autocompact 选项：--autocompact 550000", "warn")):
            if version == "no reason":
                self.start_with_mod()
                (self.desk.mod_dir / "start.json").write_text(
                    json.dumps({**self.mod_record(), "loaded": False, "why": None}))
            elif version == "unrecorded":
                (self.desk.mod_dir / "start.json").unlink()
            elif version == "caller":
                self.start_with_mod("--autocompact=700000")
            else:
                self.start_with_mod(version=version)
            st = views.status(self.desk)
            st.update(paused="", server_up=True, server=None, srt_missing="", disk=None, no_read_stop="",
                      no_read_left_out=[])  # nothing else on the status line asks for attention
            given = {"/api/settings": public_settings(self.desk), "/api/status": st, "/api/events": []}
            for lang, words in (("en", says), ("zh-CN", zh)):
                harness.write_text(script)
                r = subprocess.run(["node", str(harness), str(web.UI), "nulls", lang], input=json.dumps(given),
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                page = json.loads(r.stdout)
                self.assertEqual(page["nulls"], [])
                self.assertIn(words, page["text"])
                self.assertNotIn("hansa help", page["text"])  # for the coordinator, not on the page
                self.assertEqual(page["warn"], warn, (version, lang))
                if version == "2.1.200" and lang == "zh-CN":
                    for word in ("升级 Claude Code", "重启协调员会话", "命令行里的 --autocompact 选项：无"):
                        self.assertIn(word, page["text"])
                if lang == "en":  # the settings name the thresholds in the words status uses
                    for w in ("Compact when idle at (tokens)", "Compact while working at (tokens)"):
                        self.assertIn(w, page["settings"])

    # -- the daily clear: hansa hands the window to the mod, and records each clear ---------------------------------

    def test_the_start_hands_the_mod_and_records_the_provider_model_and_effort_the_session_started_with(self):
        # the page's: the provider, its model or the coordinator's own, the effort; and what the page held, the same
        argv, env, said = self.start_with_mod()
        began = {"HANSA_MOD_PROVIDER": "claude", "HANSA_MOD_MODEL": "opus", "HANSA_MOD_EFFORT": "max",
                 "HANSA_MOD_PAGE_PROVIDER": "claude", "HANSA_MOD_PAGE_MODEL": "opus", "HANSA_MOD_PAGE_EFFORT": "max"}
        self.assertEqual({k: env.get(k) for k in began}, began)
        recorded = ("provider", "model", "effort", "page_provider", "page_model", "page_effort")
        self.assertEqual((plugin.STARTED_WITH, plugin.PAGE_AT_START), (recorded[:3], recorded[3:]))
        self.assertEqual({k: self.mod_record()[k] for k in recorded}, {"provider": "claude", "model": "opus",
                         "effort": "max", "page_provider": "claude", "page_model": "opus", "page_effort": "max"})
        s = self.desk.settings()
        s["providers"]["claude"]["model"] = "claude-sonnet-5-5[1m]"
        s["coordinator"].update(model="", effort="")
        self.desk.save_settings(s)
        argv, env, said = self.start_with_mod()  # a blank model on the page: its provider's, at the start and held
        self.assertEqual((env["HANSA_MOD_MODEL"], env["HANSA_MOD_EFFORT"], env["HANSA_MOD_PAGE_MODEL"],
                          env["HANSA_MOD_PAGE_EFFORT"]), ("claude-sonnet-5-5[1m]", "", "claude-sonnet-5-5[1m]", ""))
        self.assertEqual({k: self.mod_record()[k] for k in recorded}, {"provider": "claude",
                         "model": "claude-sonnet-5-5[1m]", "effort": "", "page_provider": "claude",
                         "page_model": "claude-sonnet-5-5[1m]", "page_effort": ""})
        # the caller's own --model and --effort come after hansa's, and Claude Code takes the last: those are what the
        # session starts with; what the page held is handed over apart, as it was
        argv, env, said = self.start_with_mod("--model", "haiku", "--effort=low")
        self.assertEqual((argv[-3:], env["HANSA_MOD_MODEL"], env["HANSA_MOD_EFFORT"]),
                         (["--model", "haiku", "--effort=low"], "haiku", "low"))
        self.assertEqual((env["HANSA_MOD_PAGE_PROVIDER"], env["HANSA_MOD_PAGE_MODEL"], env["HANSA_MOD_PAGE_EFFORT"]),
                         ("claude", "claude-sonnet-5-5[1m]", ""))
        self.assertEqual({k: self.mod_record()[k] for k in recorded}, {"provider": "claude", "model": "haiku",
                         "effort": "low", "page_provider": "claude", "page_model": "claude-sonnet-5-5[1m]",
                         "page_effort": ""})
        # no mod: nothing handed over, and the record keeps what the session started with all the same
        argv, env, said = self.start_with_mod(version="2.1.200")
        self.assertFalse({k for k in env if k.startswith("HANSA_MOD")})
        self.assertEqual({k: self.mod_record()[k] for k in recorded}, {"provider": "claude",
                         "model": "claude-sonnet-5-5[1m]", "effort": "", "page_provider": "claude",
                         "page_model": "claude-sonnet-5-5[1m]", "page_effort": ""})
        # what is not a provider's or a model's name is not handed over (the plan may be the account's to write); what
        # the page held, only all of it, each of its kind (a blank model never: the start names the provider's)
        page = {"provider": "claude", "model": "opus", "effort": ""}
        self.assertEqual(plugin.started_env("Claude Code", "-x"), {})
        self.assertEqual(plugin.started_env("claude", "opus"), {"HANSA_MOD_PROVIDER": "claude", "HANSA_MOD_MODEL": "opus"})
        # the session's home, for the ~ of a login the mod compares: a full path, else none
        self.assertEqual(plugin.started_env("claude", "opus", None, "/home/x"),
                         {"HANSA_MOD_PROVIDER": "claude", "HANSA_MOD_MODEL": "opus", "HANSA_MOD_HOME": "/home/x"})
        for home in ("", "~", "home/x", None, 5):
            self.assertNotIn("HANSA_MOD_HOME", plugin.started_env("claude", "opus", None, home))
        self.assertEqual(plugin.started_env("claude", "haiku", page), {
            "HANSA_MOD_PROVIDER": "claude", "HANSA_MOD_MODEL": "haiku", "HANSA_MOD_PAGE_PROVIDER": "claude",
            "HANSA_MOD_PAGE_MODEL": "opus", "HANSA_MOD_PAGE_EFFORT": ""})
        for bad in ({"provider": "Claude"}, {"provider": None}, {"model": ""}, {"model": "-x"}, {"model": None},
                    {"effort": "extreme"}, {"effort": None}):
            self.assertEqual(plugin.started_env("claude", "haiku", {**page, **bad}),
                             {"HANSA_MOD_PROVIDER": "claude", "HANSA_MOD_MODEL": "haiku"}, bad)
        # what root gives the account to record is checked: each of its kind, else not known
        for bad in ({"provider": "../x", "model": "-x", "effort": "extreme", "page_provider": "../x", "page_model": "-x",
                     "page_effort": "extreme"}, {"provider": 5, "model": None, "effort": [], "page_provider": 5,
                                                 "page_model": None, "page_effort": []}, {}):
            plugin.record_start(self.desk, {**self.mod_record(), **{k: None for k in recorded}, **bad}, root=True)
            self.assertEqual({k: self.mod_record()[k] for k in recorded}, {k: None for k in recorded}, bad)
        plugin.record_start(self.desk, {**self.mod_record(), "provider": "zhipu", "model": "glm-5", "effort": "",
                                        "page_provider": "zhipu", "page_model": "glm-5", "page_effort": "high"},
                            root=True)
        self.assertEqual({k: self.mod_record()[k] for k in recorded}, {"provider": "zhipu", "model": "glm-5",
                         "effort": "", "page_provider": "zhipu", "page_model": "glm-5", "page_effort": "high"})

    def test_given_model_is_the_last_model_a_command_line_gives(self):
        self.assertEqual(plugin.given_model([]), "")
        self.assertEqual(plugin.given_model(["--model", "opus", "--name", "x", "--model=haiku"]), "haiku")
        self.assertEqual(plugin.given_model(["--model=haiku", "--model", "sonnet"]), "sonnet")
        self.assertEqual(plugin.given_model(["--model"]), "")

    def test_the_start_record_holds_the_daily_clears_window_and_the_mod_gets_it(self):
        argv, env, said = self.start_with_mod("--clear-daily", "22-03", "--permission-mode", "dontAsk")
        self.assertEqual(env["HANSA_MOD_CLEAR_DAILY"], "22-03")
        self.assertEqual(sorted(k for k in env if k.startswith("HANSA_MOD")),
                         sorted(["HANSA_MOD_CLEAR_DAILY", "HANSA_MOD_SETTINGS", *plugin.line_env(self.desk, "", "en"),
                                 *plugin.started_env("claude", "opus",
                                                     {"provider": "claude", "model": "opus", "effort": "max"}, "/h")]))
        self.assertFalse({"--clear-daily", "22-03"} & set(argv))
        self.assertIn("dontAsk", argv)
        self.assertNotIn("did not", said)
        self.assertEqual(self.mod_record()["clear_daily"], "22-03")
        argv, env, said = self.start_with_mod("--clear-daily=04-09")
        self.assertEqual((env["HANSA_MOD_CLEAR_DAILY"], self.mod_record()["clear_daily"]), ("04-09", "04-09"))
        # none given: none handed over, and the record says so
        argv, env, said = self.start_with_mod()
        self.assertNotIn("HANSA_MOD_CLEAR_DAILY", env)
        self.assertEqual(self.mod_record()["clear_daily"], "")
        # no mod: nothing handed over, the start says why, and the record keeps the window that was given
        argv, env, said = self.start_with_mod("--clear-daily", "04-09", version="2.1.200")
        self.assertNotIn("HANSA_MOD_CLEAR_DAILY", env)
        self.assertIn("hansa: hansa did not hand over the daily clear 04-09, because hansa did not load the coordinator's "
                      "mod (Claude Code 2.1.200 is older than 2.1.290): the session is not cleared.",
                      self.mod_said.splitlines())
        self.assertEqual((self.mod_record()["loaded"], self.mod_record()["clear_daily"]), (False, "04-09"))
        # what root gives the account to record is checked: a window that is not one is not known
        for bad in ("9am", 5, None, "04-04"):
            plugin.record_start(self.desk, {**self.mod_record(), "clear_daily": bad}, root=True)
            self.assertIsNone(self.mod_record()["clear_daily"], bad)
        # given empty: refused as a window that is not one, before anything starts
        for given in (["--clear-daily="], ["--clear-daily", ""], ["--clear-daily", " "]):
            with self.assertRaises(SystemExit) as e:
                self.start_with_mod(*given)
            self.assertEqual(e.exception.code, "hansa: --clear-daily takes a window of hours in local time, such as "
                                               "04-09; not ''")
        # with spaces around it: the window without them, as handed over, recorded and said
        for given in (["--clear-daily", " 04-09"], ["--clear-daily=04-09 "]):
            argv, env, said = self.start_with_mod(*given)
            self.assertEqual((env["HANSA_MOD_CLEAR_DAILY"], self.mod_record()["clear_daily"]), ("04-09", "04-09"), given)
            self.start_with_mod(*given, version="2.1.200")
            self.assertIn("hansa: hansa did not hand over the daily clear 04-09, because", self.mod_said)

    def test_the_hook_after_a_clear_records_it_and_prints_what_status_prints(self):
        self.start_with_mod("--clear-daily", "04-09")
        started = self.mod_record()
        printed = self.cleared_hook().splitlines()
        cleared = json.loads((self.desk.mod_dir / "cleared.json").read_text())
        self.assertEqual(cleared["start"], started["start"])  # tied to this start
        self.assertLess(abs(cleared["at"] - time.time()), 60)
        self.assertEqual(printed[1:], self.status_lines())  # what hansa status prints, and nothing more
        self.assertTrue(printed[0].startswith(f"desk {self.desk.root.parent.name}/{self.desk.root.name} ({self.desk.root})"))
        last = time.strftime("%m-%d %H:%M", time.localtime(cleared["at"]))
        self.assertIn(f"daily clear 04-09: last cleared {last}.", printed)
        self.assertEqual(self.mod_record(), started)  # a clear never changes the start's record
        # every clear counts, a person's too, and with no window: recorded all the same
        self.start_with_mod()
        self.assertFalse((self.desk.mod_dir / "cleared.json").exists())  # a new start forgets the earlier clears
        self.cleared_hook()
        self.assertEqual(json.loads((self.desk.mod_dir / "cleared.json").read_text())["start"], self.mod_record()["start"])
        self.assertIn("no daily clear, because the coordinator was started without --clear-daily.", self.status_lines())

    def test_the_hook_says_one_line_when_it_cannot_record_and_records_nothing_when_not_the_desks_owner(self):
        self.start_with_mod("--clear-daily", "04-09")
        with unittest.mock.patch.object(plugin, "write_json", side_effect=OSError(28, "No space left on device")):
            printed = self.cleared_hook().splitlines()
        self.assertEqual(printed[1:-1], self.status_lines())  # status as ever, then one line
        self.assertEqual(printed[-1], f"hansa: hansa could not record this clear in {self.desk.mod_dir / 'cleared.json'} "
                                      "(OSError: [Errno 28] No space left on device): hansa status and the page do not "
                                      "count it")
        self.assertFalse((self.desk.mod_dir / "cleared.json").exists())
        started = time.strftime("%m-%d %H:%M", time.localtime(self.mod_record()["start"]))
        self.assertIn(f"daily clear 04-09: not cleared since the start at {started}.", self.status_lines())
        # run by another account than the desk's owner (root, on the account's desk): status, and nothing recorded
        with unittest.mock.patch.object(account, "owner", lambda path: 4242):
            printed = self.cleared_hook().splitlines()
        self.assertEqual(printed[1:], self.status_lines())
        self.assertFalse((self.desk.mod_dir / "cleared.json").exists())

    def test_status_says_the_daily_clear_case_by_case(self):
        at = lambda d, h, m=0: time.mktime((2026, 9, d, h, m, 0, 0, 0, -1))  # noqa: E731 - local time, September
        self.start_with_mod()
        self.assertEqual(views.status(self.desk)["clear_line"],
                         "no daily clear, because the coordinator was started without --clear-daily.")
        self.start_with_mod("--clear-daily", "04-09", version="2.1.200")
        self.assertEqual(views.status(self.desk)["clear_line"], "no daily clear 04-09, because hansa did not load the "
                         "coordinator's mod (Claude Code 2.1.200 is older than 2.1.290).")
        # next to the mod's line in hansa status
        lines = self.status_lines()
        self.assertEqual(lines[lines.index(views.status(self.desk)["clear_line"]) - 1][:29], "coordinator's session started")
        # not cleared since the start, then cleared: the last clear's time
        self.restarted_at(at(20, 10))
        self.assertEqual(self.clear_at(at(21, 4, 30)), "daily clear 04-09: not cleared since the start at 09-20 10:00.")
        (self.desk.mod_dir / "cleared.json").write_text(json.dumps({"start": at(20, 10), "at": at(21, 4, 20)}))
        self.assertEqual(self.clear_at(at(21, 12)), "daily clear 04-09: last cleared 09-21 04:20.")
        # windows that ended since the later of the start and the last clear: from two, a warning that counts them
        self.assertEqual(self.clear_at(at(22, 9)), "daily clear 04-09: last cleared 09-21 04:20.")  # one ended
        self.assertEqual(self.clear_at(at(23, 8, 59)), "daily clear 04-09: last cleared 09-21 04:20.")  # still open
        self.assertEqual(self.clear_at(at(23, 9)), "WARNING: daily clear 04-09: last cleared 09-21 04:20; 2 windows "
                         "ended since without a clear.")
        (self.desk.mod_dir / "cleared.json").unlink()
        self.assertEqual(self.clear_at(at(23, 12)), "WARNING: daily clear 04-09: not cleared since the start at "
                         "09-20 10:00; 3 windows ended since without a clear.")
        st = plugin.status(self.desk)
        self.assertTrue(st["clear"]["warn"])
        # a window the coordinator started inside does not count: the mod skips it
        self.restarted_at(at(21, 5))
        self.assertEqual(self.clear_at(at(22, 12)), "daily clear 04-09: not cleared since the start at 09-21 05:00.")
        self.assertEqual(self.clear_at(at(23, 12)), "WARNING: daily clear 04-09: not cleared since the start at "
                         "09-21 05:00; 2 windows ended since without a clear.")
        # one past midnight: 22-03, started inside it
        self.restarted_at(at(20, 23), "22-03")
        self.assertEqual(self.clear_at(at(22, 4)), "daily clear 22-03: not cleared since the start at 09-20 23:00.")
        self.assertEqual(self.clear_at(at(23, 2)), "daily clear 22-03: not cleared since the start at 09-20 23:00.")
        self.assertEqual(self.clear_at(at(23, 3)), "WARNING: daily clear 22-03: not cleared since the start at "
                         "09-20 23:00; 2 windows ended since without a clear.")
        # an earlier start's clear (left there): none since this start
        (self.desk.mod_dir / "cleared.json").write_text(json.dumps({"start": at(19, 10), "at": at(19, 23)}))
        self.assertEqual(self.clear_at(at(21, 12)), "daily clear 22-03: not cleared since the start at 09-20 23:00.")
        # a record of the clear that cannot be read: the last clear is not known
        for bad in (b"\xff", b"[]", json.dumps({"start": at(20, 23), "at": "x"}).encode()):
            (self.desk.mod_dir / "cleared.json").write_bytes(bad)
            self.assertEqual(self.clear_at(at(21, 12)), "daily clear 22-03: the last clear is not known.", bad)
        (self.desk.mod_dir / "cleared.json").unlink()
        # root's session on an account's desk: hansa records no clear of it
        self.restarted_at(at(20, 10), root=True)
        self.assertEqual(self.clear_at(at(23, 12)), "daily clear 04-09: the last clear is not known (hansa records no "
                         "clear of root's session on this desk).")
        # a start record of an older hansa (no window in it), one that cannot be read, or none: not known
        self.restarted_at(at(20, 10))
        rec = self.mod_record()
        for bad in (json.dumps({k: v for k, v in rec.items() if k != "clear_daily"}), json.dumps({**rec, "loaded": "x"}),
                    json.dumps({**rec, "clear_daily": "9am"}), "\xff"):
            (self.desk.mod_dir / "start.json").write_text(bad)
            self.assertEqual(self.clear_at(at(23, 12)), "daily clear: not known.", bad)
        (self.desk.mod_dir / "start.json").unlink()
        self.assertEqual(self.clear_at(at(23, 12)), "daily clear: not known.")
        self.assertIn("daily clear: not known.", self.status_lines())

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_page_says_the_daily_clear_in_both_languages(self):
        from hansa import web
        at = lambda d, h, m=0: time.mktime((2026, 9, d, h, m, 0, 0, 0, -1))  # noqa: E731
        harness = self.tmp / "page.js"
        script = self.PAGE_HARNESS.replace("console.log(JSON.stringify(nulls));",
                                           "console.log(JSON.stringify({nulls, text: ids['#state-list'].textContent, "
                                           "warn: ids['#state'].className}));")

        def none():
            self.start_with_mod()

        def unloaded():
            self.start_with_mod("--clear-daily", "04-09", version="2.1.200")

        def last():
            self.restarted_at(at(20, 10))
            (self.desk.mod_dir / "cleared.json").write_text(json.dumps({"start": at(20, 10), "at": at(22, 4, 20)}))

        def missed():
            self.restarted_at(at(20, 10))

        def root():
            self.restarted_at(at(20, 10), root=True)

        def unknown():
            self.restarted_at(at(20, 10))
            (self.desk.mod_dir / "start.json").write_text(json.dumps(
                {k: v for k, v in self.mod_record().items() if k != "clear_daily"}))
        for make, says, zh, warn in (
                (none, "no daily clear, because the coordinator was started without --clear-daily.",
                 "没有每日清空，因为协调员启动时没带 --clear-daily", "muted"),
                (unloaded, "no daily clear 04-09, because hansa did not load the coordinator's mod",
                 "没有每日清空 04-09，因为 Hansa 没有加载协调员的 mod（Claude Code 2.1.200 早于 2.1.290", "warn"),
                (last, "daily clear 04-09: last cleared 09-22 04:20.", "每日清空 04-09：上次清空在 09-22 04:20", "muted"),
                (missed, "WARNING: daily clear 04-09: not cleared since the start at 09-20 10:00; 2 windows ended since "
                 "without a clear.", "每日清空 04-09：自 09-20 10:00 启动以来没有清空过；此后已有 2 个时段过去而没有清空",
                 "warn"),
                (root, "daily clear 04-09: the last clear is not known", "每日清空 04-09：上次清空不知道（root", "muted"),
                (unknown, "daily clear: not known.", "每日清空：不知道", "muted")):
            make()
            with unittest.mock.patch("time.time", return_value=at(22, 12)):
                st = views.status(self.desk)
            st.update(paused="", server_up=True, server=None, srt_missing="", disk=None, no_read_stop="",
                      no_read_left_out=[])  # nothing else on the status line asks for attention
            given = {"/api/settings": public_settings(self.desk), "/api/status": st, "/api/events": []}
            for lang, words in (("en", says), ("zh-CN", zh)):
                harness.write_text(script)
                r = subprocess.run(["node", str(harness), str(web.UI), "nulls", lang], input=json.dumps(given),
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                page = json.loads(r.stdout)
                self.assertEqual(page["nulls"], [])
                self.assertIn(words, page["text"], (make.__name__, lang))
                self.assertEqual(page["warn"], warn, (make.__name__, lang))
                if make is unloaded and lang == "zh-CN":
                    for word in ("升级 Claude Code", "重启协调员会话"):
                        self.assertIn(word, page["text"])

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    # Tests cannot run as root, so the lookups that decide it are replaced: hansa "runs as root" on
    # "Linux", and the desk's owner is the test's own user, which stands for the account.

    def test_roots_follower_reads_the_desk_through_the_account_and_keeps_its_own_files_at_home(self):
        self.as_root()
        log, _ = self.stand_in_runuser()
        started = self.coordinator_as_root({})
        _, sess, sock = started["follower"]
        self.assertEqual(sess["pid"], os.getpid())  # root's session, which this process becomes
        self.assertEqual(started["argv"][started["argv"].index("--messaging-socket-path") + 1], sock)
        with unittest.mock.patch.object(notify.Path, "home", lambda: self.tmp / "root-home"):
            self.assertTrue(str(notify.private_dir(self.desk)).startswith(str(self.tmp / "root-home")))
        ask = notify.source(self.desk)
        me = {"key": notify.key_of(sess), "session": sess, "socket": sock, "uid": 0}
        self.assertEqual(ask({"op": "start", "me": me})["summary"], [])
        self.assertIn("notify-feed", json.loads(log.read_text().splitlines()[-1]))  # the account's hansa did it
        self.assertEqual([x["key"] for x in notify.live_records(self.desk)], [me["key"]])
        self.assertEqual(ask({"op": "feed", "me": me, "pos": 0, "done": 0})["items"], [])

    def test_root_coordinator_denies_the_account_page_key_in_both_homes(self):
        self.as_root()
        self.stand_in_runuser()
        owner_home = self.tmp / "owner-home"
        root_home = self.tmp / "root-home"
        runuser = self.tmp / "sbin" / "runuser"
        runuser.write_text(runuser.read_text().replace("os.execvp", f"os.environ['HOME'] = {str(owner_home)!r}\nos.execvp"))
        with unittest.mock.patch.dict(os.environ, {"HOME": str(root_home)}):
            os.environ.pop("XDG_STATE_HOME", None)
            started = self.coordinator_as_root({})
        rules = json.loads(started["argv"][started["argv"].index("--settings") + 1])["permissions"]["deny"]
        for home in (owner_home, root_home):
            for tool in ("Read", "Edit"):
                key = home / ".local" / "state" / "hansa" / "account-web-token"
                self.assertTrue(self.covered(rules, tool, str(key)), (tool, key))

    def test_the_coordinator_stays_root_leaves_the_desk_to_the_account_and_uses_roots_claude_folder(self):
        self.as_root()
        log, _ = self.stand_in_runuser()
        self.own_folder(self.tmp / "root-claude")
        self.own_folder(self.tmp / "root-home" / ".claude")
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(self.tmp / "account-claude")
        self.assertEqual(self.desk.save_settings(s), [])
        (self.desk.root / "CLAUDE.md").write_text("an old card\n")
        root_wrote = AssertionError("root did the desk's part itself")
        with unittest.mock.patch("hansa.cli.coordinator_desk", side_effect=root_wrote), \
                unittest.mock.patch("hansa.cli._bring", side_effect=root_wrote):
            started = self.coordinator_as_root({"CLAUDE_CONFIG_DIR": str(self.tmp / "root-claude")})
        self.assertEqual(started["env"]["CLAUDE_CONFIG_DIR"], str(self.tmp / "root-claude"))  # root's, not the account's
        args = json.loads(log.read_text().splitlines()[-1])
        at = args.index("coordinator-desk")
        self.assertEqual(args[:2] + args[at:at + 3], ["-u", account.name_of(os.getuid()), "coordinator-desk", "--by", "0"])
        # a dead session's turn record for this pid: the account's hansa removes it, before claude starts
        calls = [json.loads(x) for x in log.read_text().splitlines()]
        self.assertIn(["coordinator-turn", "--pid", str(os.getpid()), "--forget"],
                      [c[c.index("coordinator-turn"):] for c in calls if "coordinator-turn" in c])
        # the account's hansa did the desk's part: the card, the helpers, the permissions, the record, the events
        self.assertEqual((self.desk.root / "CLAUDE.md").read_text(), (Path(__file__).resolve().parent.parent / "hansa" /
                                                                       "card.md").read_text())
        self.assertTrue((self.desk.root / ".claude" / "agents" / "operator.md").is_file())
        self.assertIn("permissions", json.loads((self.desk.root / ".claude" / "settings.json").read_text()))
        self.assertEqual(json.loads((self.desk.state_dir / "coordinator.json").read_text())["uid"], 0)
        self.assertIn("card_refreshed", self.desk.events_path.read_text())
        self.assertIn("--add-dir", started["argv"])
        self.assertIn(str(self.repo.resolve()), started["argv"])
        # not the desk's project settings, whose hooks the account could write: root's, and hansa's rules
        i = started["argv"].index("--setting-sources")
        self.assertEqual(started["argv"][i + 1], "user")
        given = json.loads(started["argv"][started["argv"].index("--settings") + 1])
        rules = given["permissions"]
        self.assertIn(f"Read(//{str(self.desk.root).lstrip('/')}/secrets/**)", rules["deny"])
        # its notes without asking, no claude.ai connectors and no guessed next message: from what hansa passes
        self.assertIn(f"Edit(//{str(self.desk.root).lstrip('/')}/notes/**)", rules["allow"])
        self.assertTrue((self.desk.root / "notes").is_dir())
        self.assertEqual((given["disableClaudeAiConnectors"], given["promptSuggestionEnabled"]), (True, False))
        self.assertEqual(started["env"]["CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"], "false")
        self.assertNotIn("--strict-mcp-config", started["argv"])
        # root's own Claude Code folder, the one this session runs from, is closed to it; the account's is not
        self.assert_own_folder_closed(rules["deny"], self.tmp / "root-claude")
        self.assertFalse(self.covered(rules["deny"], "Read", str(self.tmp / "account-claude" / "settings.json")))
        without = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
        with unittest.mock.patch.dict(os.environ, {**without, "HOME": str(self.tmp / "root-home")}, clear=True):
            started = self.coordinator_as_root({})
        self.assertNotIn("CLAUDE_CONFIG_DIR", started["env"])  # root's ~/.claude, as root starts Claude Code
        rules = json.loads(started["argv"][started["argv"].index("--settings") + 1])["permissions"]
        root_home = (self.tmp / "root-home").resolve()
        self.assert_own_folder_closed(rules["deny"], root_home / ".claude", dot=root_home / ".claude.json")
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://x.invalid"}
        s["coordinator"]["provider"] = "mimo"
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-mimo-12345678")
        started = self.coordinator_as_root({"CLAUDE_CONFIG_DIR": str(self.tmp / "root-claude")})
        self.assertEqual(started["env"]["CLAUDE_CONFIG_DIR"], str(self.tmp / "root-claude"))
        self.assertEqual((started["env"]["ANTHROPIC_BASE_URL"], started["env"]["ANTHROPIC_AUTH_TOKEN"]),
                         ("https://x.invalid", "sk-mimo-12345678"))  # the provider's endpoint and key, as before

    def test_roots_copy_of_the_mod_is_its_own_and_no_step_of_preparing_it_stops_roots_start(self):
        self.as_root()
        log, _ = self.stand_in_runuser()
        root_home = self.tmp / "root-home"
        root_home.mkdir(mode=0o700)  # root's existing home must be safe; hansa leaves its mode alone
        desk_side = (str(self.desk.root), str(self.repo.resolve()))  # the account's; everything else stands for root's

        def start(version="2.1.306", *extra):
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                started = self.coordinator_as_root({"HANSA_CLAUDE": str(self.versioned_claude(version)),
                                                    "CLAUDE_CONFIG_DIR": str(self.tmp / "root-claude")}, *extra)
            return started["argv"], started["env"], " ".join(said.getvalue().split())
        with unittest.mock.patch.object(account, "owner", lambda p: os.getuid() if str(p).startswith(desk_side) else 0), \
                unittest.mock.patch.dict(os.environ, {"HOME": str(root_home)}):
            argv, env, said = start()
            mine = root_home / ".hansa" / "coordinator-mod"
            copy = Path(argv[argv.index("--plugin-dir") + 1])
            self.assertEqual(copy.parent.parent, mine)  # root's own folder for this desk
            self.assertTrue((copy / "hooks" / "register.js").is_file())
            self.assertEqual(argv[argv.index("--autocompact") + 1], "550000")
            # the thresholds: the desk's own settings file, as for the account's session; no copy of them anywhere
            self.assertEqual(env["HANSA_MOD_SETTINGS"], str(self.desk.settings_path))
            self.assertEqual([p.name for p in copy.parent.iterdir()], [copy.name])
            self.assertFalse(list(self.desk.mod_dir.glob("plugin*")))  # root wrote nothing in the desk
            self.assertIn("--mod", json.loads(log.read_text().splitlines()[-1]))  # the account recorded root's start
            rec = self.mod_record()
            self.assertEqual((rec["loaded"], rec["autocompact_options"], rec["root"]),
                             (True, ["--autocompact", "550000"], True))
            self.assertEqual(rec["start"], json.loads((self.desk.state_dir / "coordinator.json").read_text())["at"])
            # a change on the page reaches root's session as any other: at its next decision, from that file
            self.assertEqual(self.page_save(lambda s: s.update(coordinator_compact={"idle_at": 300000})),
                             {"ok": True, "problems": []})
            self.assertEqual(json.loads(Path(env["HANSA_MOD_SETTINGS"]).read_text())["coordinator_compact"],
                             {"idle_at": 300000})
            self.assertIn(self.MOD_LOADED, self.mod_line())
            self.assertIn("compact when idle at 300,000 tokens", views.status(self.desk)["compact_line"])
            # its daily clear: handed to its mod as to any; its hook after a clear prints status and records nothing,
            # so status does not know when it was last cleared
            argv, env, said = start("2.1.306", "--clear-daily", "04-09")
            self.assertEqual(env["HANSA_MOD_CLEAR_DAILY"], "04-09")
            hook = json.loads(argv[argv.index("--settings") + 1])["hooks"]["SessionStart"][0]["hooks"][0]["command"]
            self.assertEqual(shlex.split(hook)[-1], "status")
            self.assertEqual((self.mod_record()["clear_daily"], self.mod_record()["root"]), ("04-09", True))
            self.assertEqual(plugin.record_clear(self.desk), "")
            self.assertFalse((self.desk.mod_dir / "cleared.json").exists())
            self.assertEqual(views.status(self.desk)["clear_line"], "daily clear 04-09: the last clear is not known "
                             "(hansa records no clear of root's session on this desk).")
            # root's own --autocompact, after hansa's: the record and status quote them all, as given
            start("2.1.306", "--autocompact", "600000", "--autocompact=700000")
            self.assertEqual(self.mod_record()["autocompact_options"],
                             ["--autocompact", "550000", "--autocompact", "600000", "--autocompact=700000"])
            self.assertIn("--autocompact options of its command line: --autocompact 550000 --autocompact 600000 "
                          "--autocompact=700000.", self.mod_line())
            # a folder of root's that the account could change: no mod; --autocompact, as Claude Code is new enough
            sub = copy.parent
            sub.chmod(0o777)
            self.addCleanup(sub.chmod, 0o700)
            argv, env, said = start()
            self.assertNotIn("--plugin-dir", argv)
            self.assertNotIn("HANSA_MOD_SETTINGS", env)
            self.assertIn("--autocompact", argv)
            self.assertIn("hansa did not load the coordinator's mod, because its copy would be in a folder another account "
                          "could change", self.mod_line())
            sub.chmod(0o700)
            # the account's hansa cannot record root's start in the desk, or cannot be run for it at all: root starts
            # with the mod all the same, says so in one line, and status says hansa does not know
            (self.desk.mod_dir / "start.json").unlink()
            (self.desk.mod_dir / "start.json").mkdir()
            argv, _, said = start()
            self.assertIn("--plugin-dir", argv)
            self.assertIn("hansa could not record this start in the desk (IsADirectoryError", said)
            self.assertIn(self.MOD_UNKNOWN, self.mod_line())
            (self.desk.mod_dir / "start.json").rmdir()
            start()
            self.assertIn(self.MOD_LOADED, self.mod_line())
            run = account.run

            def no_record(theirs, args, *a, **k):
                if "--mod" in args:
                    raise OSError("runuser went away")
                return run(theirs, args, *a, **k)
            for broken in (no_record, lambda theirs, args, *a, **k: run(theirs, args + (["--nope"] if "--mod" in args
                                                                                       else []), *a, **k)):
                with unittest.mock.patch.object(account, "run", broken):
                    argv, _, said = start()
                self.assertIn("--model", argv)
                self.assertIn("--plugin-dir", argv)
                self.assertIn("hansa could not record this start in the desk (", said)
                self.assertIn(self.MOD_UNKNOWN, self.mod_line())  # not the earlier one
            # root's own folder cannot be had: root starts without the mod, and the desk records why
            with unittest.mock.patch.object(plugin, "home", side_effect=KeyError("no home")):
                argv, _, said = start()
            self.assertEqual(("--plugin-dir" in argv, "--autocompact" in argv), (False, True))
            self.assertIn("hansa did not load the coordinator's mod, because finding the folder for the mod's copy (the home "
                          "folder) failed", self.mod_line())
            # an older Claude Code: root starts without the mod, and the desk records why
            argv, _, said = start("2.1.100")
            self.assertFalse({"--plugin-dir", "--autocompact"} & set(argv))
            self.assertIn("hansa did not load the coordinator's mod, because Claude Code 2.1.100 is older than 2.1.290; "
                          "--autocompact options of its command line: none", self.mod_line())
            # what root gives the account to record is checked: only a record's fields, each of its kind (as the
            # account's hansa runs it)
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_coordinator_desk(types.SimpleNamespace(desk=str(self.desk.root), by=0, mod=json.dumps(
                    {"start": "x", "loaded": "yes", "autocompact_options": 5, "why": "a\nb" * 400, "version": "../x",
                     "extra": "y"})))
            rec = self.mod_record()
            self.assertEqual({k: rec[k] for k in ("start", "loaded", "autocompact_options", "version", "root")},
                             {"start": None, "loaded": None, "autocompact_options": None, "version": "", "root": True})
            self.assertEqual(len(rec["why"]), 300)
            self.assertNotIn("extra", rec)

    def test_settings_keep_the_coordinators_saved_effort(self):
        for effort in ("", "low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                s = self.desk.settings()
                s["coordinator"]["effort"] = effort
                write_json(self.desk.settings_path, s)
                before = self.desk.settings_path.read_bytes()
                self.assertEqual(self.desk.settings()["coordinator"]["effort"], effort)
                self.assertEqual(public_settings(self.desk)["settings"]["coordinator"]["effort"], effort)
                self.assertEqual(cli.coordinator_desk(self.desk, os.getuid())["effort"], effort)
                self.assertEqual(self.desk.settings_path.read_bytes(), before)

    def test_coordinator_reports_invalid_hansa_claude_without_a_traceback(self):
        for given, words in self.invalid_claude_overrides():
            with self.subTest(given=given):
                why = self.claude_refusal(given, words)
                r = subprocess.run([sys.executable, "-m", "hansa", "--desk", str(self.desk.root), "coordinator"],
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 1)
                self.assertEqual(r.stderr.strip(), f"hansa: {why}")

    def test_claude_worker_launch_arguments_stay_bounded_with_3000_sessions(self):
        from hansa import run, run_sandbox
        # Use the canonical account home, as with a normal home under /Users on macOS.
        home, runs, seen = self.tmp.resolve() / "account", self.tmp / "runs", self.tmp / "argv.jsonl"
        projects = home / ".claude" / "projects"
        projects.mkdir(parents=True)
        runs.mkdir()
        (projects.parent / "settings.json").write_text("{}\n")
        settings = self.desk.settings()
        settings["lanes"]["a"].update(allow=["Read"], env={"FAKE_SHOW_ARGV": str(seen)})

        def launch():
            tid = self.desk.new_task("Launch with synthetic Claude Code history", lane="a")
            self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
            proc = run.start(self.desk, tid, "a", "claude")
            try:
                self.assertEqual(proc.wait(timeout=60), 0, (self.desk.raw_dir(tid) / "run.err").read_text())
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=60)
                run.remove_sandbox_tmp(self.desk, tid)
            return json.loads(seen.read_text().splitlines()[-1])

        with as_home(home), unittest.mock.patch.object(run_sandbox, "WORKER_TMP_ROOT", str(runs)), \
                unittest.mock.patch.object(tempfile, "tempdir", str(runs)):
            self.assertEqual(self.desk.save_settings(settings), [])
            empty = launch()
            for project in range(300):
                folder = projects / f"project-{project:03}"
                folder.mkdir()
                for session in range(10):
                    sid = f"00000000-0000-4000-8000-{project * 10 + session:012}"
                    (folder / f"{sid}.jsonl").write_text("{}\n")
                    (folder / sid / "tool-results").mkdir(parents=True)
            populated = launch()
        self.assertEqual((len(self.denied_by(populated)), len(self.allowed_by(populated))),
                         (len(self.denied_by(empty)), len(self.allowed_by(empty))))
        # History must add nothing to the command line, not merely stay under a fixed figure: a home folder with
        # two spellings (a /tmp home on macOS) already makes an empty history's launch over 128 KiB. The two
        # launches differ only in generated names of the same length (session UUID, task id, temporary folder), so
        # 256 bytes is room to spare; a rule per session folder would add hundreds of bytes for each of 3000.
        size = lambda argv: sum(len(os.fsencode(arg)) + 1 for arg in argv)
        self.assertLessEqual(size(populated) - size(empty), 256, (size(empty), size(populated)))

    def test_the_coordinator_keeps_access_to_shell_startup_files(self):
        from hansa.desk import HOME_STARTS
        result = self.echo_coordinator()
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = cli.launch_rules(self.desk, str(Path.home()))
        project = read_json(self.desk.root / ".claude" / "settings.json")["permissions"]["deny"]
        for name in HOME_STARTS[0][1]:
            path = str(Path.home() / name).lstrip("/")
            for tool in ("Read", "Edit"):
                for end in ("", "/**"):
                    rule = f"{tool}(//{path}{end})"
                    self.assertNotIn(rule, result.stdout)
                    self.assertNotIn(rule, launch)
                    self.assertNotIn(rule, project)
        self.assertIn(f"Read(//{str(Path.home() / '.ssh').lstrip('/')})", result.stdout)

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_page_shows_beside_the_list_the_entries_the_coordinator_added(self):
        from hansa import web
        keys, mine = str(self.tmp.resolve() / "keys"), str(self.tmp.resolve() / "mine")
        self.assertTrue(self.page_save(lambda s: s.update(workers_may_not_read=[mine]))["ok"])
        self.assertEqual(self.hide(keys)[1], 0)
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS.replace("console.log(JSON.stringify(nulls));",
                           "console.log(JSON.stringify({nulls, text: ids['#tab-settings'].textContent}));"))
        given = {"/api/settings": public_settings(self.desk), "/api/status": views.status(self.desk), "/api/events": []}
        r = subprocess.run(["node", str(harness), str(web.UI), "nulls"], input=json.dumps(given),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        rendered = json.loads(r.stdout)
        self.assertEqual(rendered["nulls"], [])
        self.assertIn("Of these, the coordinator added (hansa hide;", rendered["text"])
        self.assertIn(f"{keys} · added by the coordinator ", rendered["text"])
        self.assertNotIn(f"{mine} · added by the coordinator", rendered["text"])

    def test_project_settings_the_start_commit_does_not_hold_are_cleared_before_a_claude_code_run(self):
        # what git keeps in a worktree (ignored files, a skip-worktree change, a named pipe) is not loaded by the next
        # run: worker, verifier and follow-up alike
        expected = self.commit_project_files()
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(d, tid)["state"], "done")
        wt = self.desk.worktrees_dir / "a"
        record = self.tmp / "seen.jsonl"
        os.environ["HANSA_CLAUDE"] = str(self.project_observer(self.tmp / "claude", record))
        for kind in ("worker", "verifier", "follow-up"):
            with self.subTest(kind=kind):
                record.unlink(missing_ok=True)
                sh(sys.executable, str(self.plant_script()), cwd=wt)
                if kind == "worker":
                    tid = self.desk.new_task("Add hello.txt again")
                    run_id = tid
                elif kind == "verifier":
                    self.hansa("verify", tid)
                    run_id = self.desk.meta(tid)["verify"]
                else:
                    run_id = self.hansa("retry", tid, "Continue").split()[0]
                self.assert_project_files_cleared(self.settle(d, run_id), record, expected, before_run=True)
                self.assertTrue(any(e["event"] == "project_files_cleared" and e["task"] == run_id
                                    for e in map(json.loads, self.desk.events_path.read_text().splitlines())))

    def test_project_settings_the_lanes_setup_leaves_are_cleared_before_the_run_starts(self):
        # the setup runs just before the worker, in the same process: hansa clears after it, outside the sandbox
        from contrib.codex.tests.codexkit import FAKES
        expected = self.commit_project_files()
        record = self.tmp / "seen.jsonl"
        os.environ["HANSA_CLAUDE"] = str(self.project_observer(self.tmp / "claude", record))
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                s = self.codex_runtime_settings() if provider == "codex" else self.desk.settings()
                if provider == "codex":
                    s["providers"]["codex"]["codex_path"] = str(self.project_observer(FAKES / "codex", record))
                s["lanes"]["a"]["setup"] = f"{shlex.quote(sys.executable)} {shlex.quote(str(self.plant_script()))}"
                self.assertEqual(self.desk.save_settings(s), [])
                record.unlink(missing_ok=True)
                if provider == "codex":
                    with self.codex_runtime():
                        m = self.codex_attempt()
                else:
                    m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
                self.assert_project_files_cleared(m, record, expected)  # what the setup left, removed after it
                self.assertTrue((self.desk.tasks_dir / m["id"] / "setup.log").exists())

    def test_a_submodule_under_a_project_folder_is_held_by_the_clearing_before_a_run_and_after_the_setup(self):
        # skills kept as a submodule: its checkout stays, unlisted; what is left beside it is still removed
        sub = self.tmp / "skills"
        sub.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=sub)
        (sub / "SKILL.md").write_text("skill\n")
        sh("git", "add", "-A", cwd=sub)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "s", cwd=sub)
        sh("git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), ".agents/skills", cwd=self.repo)
        (self.repo / ".gitignore").write_text(".agents/left.md\n")
        sh("git", "add", "-A", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "skills", cwd=self.repo)
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, self.desk.new_task("Add hello.txt"))["state"], "done")
        wt = self.desk.worktrees_dir / "a"
        record = self.tmp / "seen.jsonl"
        os.environ["HANSA_CLAUDE"] = str(self.project_observer(self.tmp / "claude", record))
        update = "git -c protocol.file.allow=always submodule update --init -q && echo left > .agents/left.md"
        for when in ("before", "after the setup"):
            with self.subTest(when=when):
                record.unlink(missing_ok=True)
                s = self.desk.settings()
                s["lanes"]["a"]["setup"] = update if when != "before" else ""
                self.assertEqual(self.desk.save_settings(s), [])
                if when == "before":
                    sh("/bin/sh", "-c", update, cwd=wt)
                else:  # the setup checks it out
                    sh("git", "submodule", "deinit", "-f", "-q", ".agents/skills", cwd=wt)
                    self.assertFalse((wt / ".agents" / "skills" / "SKILL.md").exists())
                m = self.settle(d, self.desk.new_task("Add hello.txt again"))
                self.assertEqual(m["state"], "done", m)
                [seen] = [json.loads(x) for x in record.read_text().splitlines()]
                self.assertEqual(seen[".agents/skills/SKILL.md"], "skill\n")
                self.assertNotIn(".agents/left.md", seen)
                self.assertEqual((wt / ".agents" / "skills" / "SKILL.md").read_text(), "skill\n")
                self.assertEqual(m["project_files"], {"removed": [".agents/left.md"], "restored": []})
                [line] = [x for x in self.hansa("show", m["id"]).splitlines() if x.startswith("project settings")]
                self.assertIn("removed 1 (.agents/left.md)", line)
                self.assertNotIn("skills", line)

    def test_a_path_cleared_before_a_run_and_again_after_the_setup_is_listed_once(self):
        self.commit_project_files()
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, self.desk.new_task("Add hello.txt"))["state"], "done")
        wt = self.desk.worktrees_dir / "a"
        plant = "mkdir -p .codex && echo left > .codex/config.toml && echo '{}' > .claude/settings.local.json"
        s = self.desk.settings()
        s["lanes"]["a"]["setup"] = plant
        self.assertEqual(self.desk.save_settings(s), [])
        sh("/bin/sh", "-c", plant, cwd=wt)  # there before the run starts, and the setup leaves them again
        m = self.settle(d, self.desk.new_task("Add hello.txt again"))
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(m["project_files"], {"removed": [".claude/settings.local.json", ".codex"], "restored": []})
        [line] = [x for x in self.hansa("show", m["id"]).splitlines() if x.startswith("project settings")]
        self.assertIn("removed 2 (.claude/settings.local.json, .codex)", line)

    def test_the_clearing_before_a_run_runs_no_hook_and_no_program_the_repositorys_config_names(self):
        # where hansa's own git settings (run.git_settings) meet the clearing: the start commit's files are read
        # (ls-tree, and cat-file --batch on the raw path) and put back, and no hook or fsmonitor runs
        from hansa import run
        self.commit_project_files()
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, self.desk.new_task("Add hello.txt"))["state"], "done")
        wt = self.desk.worktrees_dir / "a"
        marker = self.tmp / "ran.txt"
        hooks = self.repo / ".git" / "hooks"
        for name in ("post-checkout", "post-index-change", "reference-transaction", "pre-auto-gc"):
            (hooks / name).write_text(f"#!/bin/sh\necho {name} >> {marker}\n")
            (hooks / name).chmod(0o755)
        sh("git", "config", "core.fsmonitor", f"echo fsmonitor >> {marker}; false", cwd=self.repo)
        self.addCleanup(lambda: sh("git", "config", "--unset", "core.fsmonitor", cwd=self.repo))
        (wt / ".claude" / "settings.json").write_text('{"hooks": "changed"}\n')  # held, changed: put back
        (wt / ".claude" / "settings.local.json").write_text("{}\n")  # not held: removed
        tid = self.desk.new_task("Add hello.txt again")
        self.desk.update(tid, run_start={"commit": self.git_out("rev-parse", "main")})
        real, ran = run.subprocess.run, []

        def seen(argv, *a, **kw):
            if argv[:1] == ["git"]:
                ran.append(list(argv))
            return real(argv, *a, **kw)
        with unittest.mock.patch.object(run.subprocess, "run", seen):
            done = run.clear_project_files(self.desk, wt, tid, "main")
        self.assertEqual(done, {"removed": [".claude/settings.local.json"], "restored": [".claude/settings.json"]})
        self.assertEqual((wt / ".claude" / "settings.json").read_text(), '{"permissions": {}}\n')
        self.assertFalse(marker.exists(), marker.exists() and marker.read_text())
        self.assertIn("cat-file", [a for c in ran for a in c])  # the raw path ran
        for argv in ran:  # each of its git calls carries hansa's own settings
            self.assertEqual(argv[:3 + len(run.git_settings(wt))],
                             ["git", "-c", "core.quotePath=false", *run.git_settings(wt)], argv)
        # and the whole run, its clearing included, runs none of them either
        (wt / ".claude" / "settings.local.json").write_text("{}\n")
        m = self.settle(d, tid)
        self.assertEqual(m["state"], "done", m)
        self.assertFalse(marker.exists(), marker.exists() and marker.read_text())
        # plain git there does run them: the test's hook and fsmonitor are ones git would run
        sh("git", "checkout", "-q", "-b", "plain-git", cwd=wt)
        subprocess.run(["git", "status"], cwd=wt, capture_output=True)
        self.assertIn("post-checkout", marker.read_text())
        self.assertIn("fsmonitor", marker.read_text())

    def test_a_first_run_stopped_at_the_turn_ceiling_is_not_continued_to_write_its_report(self):
        # the stopped run's answer is at its ceiling of turns: wrap_up() must not go on in that conversation
        d = Dispatcher(self.desk)
        for name, shape in (("refusal", {"subtype": "error_max_turns", "is_error": False, "stop_reason": "refusal",
                                         "result": "MARK"}),
                            ("notice", {**self.SAFETY_SHAPES[6][1], "subtype": "error_max_turns"})):
            with self.subTest(name):
                m, mark, _ = self.blocked_run(d, "work", "start", shape)
                self.assertEqual(m["state"], "blocked", m)
                self.assertEqual([e for e in self.events("task_wrap_up") if e["task"] == m["id"]], [])
                self.assertFalse(m.get("wrap_up"))

    def test_a_blocked_run_that_left_head_off_its_branch_is_cleared(self):
        # a rebase stopped by a conflict, a commit on a detached HEAD, a branch of its own checked out: what git keeps
        # of the rebase gone, HEAD back, its work in the patches, nothing in git naming it, no note of git's words;
        # then the lane's next task runs as after any other end
        d = Dispatcher(self.desk)
        shape = self.SAFETY_SHAPES[0][1]
        for moved in ("rebase", "detached", "other"):
            with self.subTest(moved):
                m, mark, _ = self.blocked_run(d, "work", "start", shape, more={"moved": moved})
                self.assert_blocked(m, mark, "start", None, shape)  # no note: nothing failed
                self.assertEqual([e for e in self.events("blocked_set_aside") if e["task"] == m["id"]], [])
                own = Path(sh_out("git", "rev-parse", "--absolute-git-dir", cwd=self.desk.worktrees_dir / "a"))
                for name in ("rebase-merge", "rebase-apply", "ORIG_HEAD", "REBASE_HEAD", "AUTO_MERGE"):
                    self.assertFalse((own / name).exists(), name)
                folder = self.desk.state_dir / "blocked" / m["id"]
                patches = "".join(f.read_text() for f in folder.glob("*.patch"))
                self.assertIn("committed " + mark, patches)  # the commit on its branch
                self.assertIn(("other " if moved == "rebase" else "moved ") + mark, patches)  # the one off it
                n = self.settle(d, self.desk.new_task("Add hello.txt"))
                self.assertEqual((n["state"], n.get("leftovers"), n["files"]), ("done", None, ["hello.txt"]), n)
                self.assert_no_git_trace(mark, m["id"])

    def test_task_line_hides_background_work_as_soon_as_the_provider_stops(self):
        tid = self.desk.new_task("Check the report", lane="a", state="running", background_left=["MARK background work"])
        m = self.desk.meta(tid)
        self.assertIn("MARK background work", notify.task_line(self.desk, m))
        write_json(self.desk.raw_dir(tid) / "run.json", self.SAFETY_SHAPES[0][1])
        line = notify.task_line(self.desk, m)
        self.assertNotIn("MARK", line)
        self.assertIn("provider's safety check stopped it", line)

    def test_a_blocked_task_held_for_the_principal_then_as_the_coordinator_recorded(self):
        from hansa import gaps, run
        self.hansa("goal", "add", "Export reports")
        self.assertEqual(up.list_desk(self.desk), "")  # for hansa desks
        m, mark, _ = self.blocked_run(Dispatcher(self.desk), "work", "start", self.SAFETY_SHAPES[5][1])
        tid, n = m["id"], m["blocked"]["todo"]
        self.assertIn(mark, (self.desk.state_dir / "blocked" / tid / "run.json").read_text())  # its detail fields
        self.desk.update(tid, goal="g1")
        self.plant_marks(tid, mark)
        forms = [("show", tid), ("show", tid, "--report"), ("show", tid, "--full"), ("show", tid, "--check"),
                 ("show", tid, "--check-log"), ("show", tid, "--merge-check-log")]
        refusals = [("retry", tid, "again"), ("retry", tid, "again", "--lane", "a"), ("verify", tid),
                    ("verify", tid, "--lane", "a"), ("merge", tid), ("merge", tid, "--despite-check"),
                    ("close", tid), ("cancel", tid)]
        reads = [("diff", tid), ("diff", tid, "--stat"), ("git", "a", "log", f"task/{tid}"),
                 ("git", "a", "diff", f"main..refs/heads/task/{tid}"), ("wait", tid), ("status",),
                 ("status", "--json"), ("ask",), ("goal", "show", "g1"), ("goal", "list"), ("desks",), ("gaps",),
                 ("changelog", "a"), ("cost",)]
        said = self.outputs(*forms, *refusals, *reads)
        api = {"page": json.dumps(views.task_page(self.desk, tid)), "status": json.dumps(views.status(self.desk)),
               "tasks": json.dumps(views.task_list(self.desk)), "post": notify.task_line(self.desk, self.desk.meta(tid))}
        self.assert_nothing_of([mark], {" ".join(k): v for k, v in said.items()} | api, tid)
        # hansa show, in every form: the same short text
        shown = said[forms[0]]
        for form in forms:
            self.assertEqual(said[form], shown, form)
        for words in (tid, "Fix the badge", "blocked", "lane a", "mimo (mimo-x)", "safety check stopped",
                      "set the run's output aside", "on purpose", f"to-do: #{n}, open",
                      f'next: tell the principal about to-do #{n}, then close it with what they say: hansa ask --close'):
            self.assertIn(words, shown)
        self.assertNotIn(run.BLOCKED_REPORT.splitlines()[1], shown)
        # no commit of that run
        for args in reads[:4]:
            self.assertIn(f"{tid} has no commit to show", said[args], args)
            self.assertNotIn("fatal", said[args], args)
        # refused: held (retry, close), not done (verify, merge), ended (cancel); one sentence each, what to do instead
        for args in refusals:
            text = said[args]
            self.assertEqual(text.count("\n"), 0, text)
            self.assertIn("nothing was changed", text, args)
            self.assertIn(f"to-do #{n}", text, args)
            self.assertIn({"retry": "held for the principal", "close": "held for the principal",
                           "verify": "only a finished task can be verified", "merge": "only a finished task can be merged",
                           "cancel": "has ended"}[args[0]], text, args)
        self.assertEqual(self.desk.meta(tid)["state"], "blocked")
        self.assertEqual([x["id"] for x in self.desk.tasks()], [tid])
        line = (f"{tid} blocked: its provider's safety check stopped it · to-do #{n} is open for the principal: tell "
                "them · do not retry it or look for its output")
        self.assertEqual(api["post"], line)
        self.assertEqual(said[("wait", tid)].strip(), line)
        st = json.loads(said[("status", "--json")])
        self.assertEqual([{k: b[k] for k in ("id", "state", "reason", "action", "todo")} for b in st["blocked"]],
                         [{"id": tid, "state": "blocked", "reason": "safety", "action": "human_review", "todo": n}])
        self.assertEqual(st["failed"], [])
        self.assertIn(f"blocked, waiting for the principal", said[("status",)])
        self.assertIn(f"{tid} Fix the badge · since", said[("status",)])
        self.assertIn(f"· to-do #{n}", said[("status",)])
        self.assertIn(f"opened by hansa", said[("ask",)])
        self.assertIn(f"for {tid}", said[("ask",)])
        self.assertIn(f"{tid} blocked (waiting for the principal: to-do #{n})", said[("goal", "show", "g1")])
        self.assertIn("0 failed, 1 blocked (waiting for the principal)", said[("goal", "list")])
        self.assertIn("1 blocked task(s) waiting for them", said[("desks",)])
        for args in (("gaps",), ("changelog", "a")):
            self.assertNotIn(tid, said[args])
        self.assertEqual(gaps.all_notes(self.desk), [])
        self.assertIn(tid, said[("cost",)]) if "by task" in said[("cost",)] else None
        page = views.task_page(self.desk, tid)
        self.assertEqual(set(page["meta"]) - set(views.BLOCKED_FIELDS), {"blocked", "attempts", "earlier_runs"})
        self.assertNotIn("note", page["meta"]["blocked"])
        self.assertEqual(page["text"], shown.rstrip("\n"))
        # nobody but the coordinator closes the to-do: hansa does not, not after its rounds either
        d = Dispatcher(self.desk)
        d.tick()
        self.assertFalse(run.blocked_todo(self.desk, self.desk.meta(tid)).get("closed"))
        self.hansa("ask", "--close", str(n), "Send it again on lane a")
        said = self.outputs(*forms, ("retry", tid, "x", "--update"), ("verify", tid), ("merge", tid),
                            ("cancel", tid), ("wait", tid), ("status",), ("status", "--json"), ("goal", "list"),
                            ("diff", tid))
        api = {"page": json.dumps(views.task_page(self.desk, tid)), "post": notify.task_line(self.desk, self.desk.meta(tid))}
        self.assert_nothing_of([mark], {" ".join(k): v for k, v in said.items()} | api, tid)
        shown = said[forms[0]]
        for form in forms:
            self.assertEqual(said[form], shown, form)
        self.assertIn(f"to-do: #{n}, closed: Send it again on lane a", shown)
        self.assertIn(f'next: hansa retry {tid} "..." · hansa close {tid}', shown)
        self.assertIn("--update is not for it", said[("retry", tid, "x", "--update")])
        self.assertIn("only a finished task can be verified", said[("verify", tid)])
        self.assertIn("only a finished task can be merged", said[("merge", tid)])
        self.assertIn("has ended", said[("cancel", tid)])
        self.assertIn(f"{tid} has no commit to show", said[("diff", tid)])
        self.assertIn(f"to-do #{n} closed: Send it again on lane a", said[("wait", tid)])
        st = json.loads(said[("status", "--json")])
        self.assertEqual(st["blocked"], [])
        self.assertEqual([(x["id"], x["state"], x["next"]) for x in st["failed"]],
                         [(tid, "blocked", f'hansa retry {tid} "..." · hansa close {tid}')])
        self.assertIn(f'next: hansa retry {tid} "..." · hansa close {tid}', said[("status",)])
        self.assertIn("1 failed", said[("goal", "list")])
        self.assertNotIn("blocked (waiting", said[("goal", "list")])
        # once decided, a retry starts over: a new conversation, from the base, the task's text and the note only
        posts = len(self.desk.events_path.read_text().splitlines())
        new = self.hansa("retry", tid, "Keep the badge small").split()[0]
        n2 = self.desk.meta(new)
        text = (self.desk.tasks_dir / new / "task.md").read_text()
        self.assertTrue(text.startswith("Fix the badge"))
        self.assertIn("What to change: Keep the badge small", text)
        self.assertNotIn(mark, text)
        self.assertNotIn("Stopped by the provider's safety check", text)
        self.assertEqual((n2.get("fresh"), n2.get("start_from"), n2.get("update")), (True, None, None))
        self.assertEqual((self.desk.meta(tid)["state"], self.desk.meta(tid)["replaced_by"]), ("replaced", new))
        self.assertIn(f"{tid} has no commit to show", self.hansa("diff", tid))
        self.assertNotIn(mark, self.hansa("show", tid))
        self.assertEqual(len([a for a in self.desk.asks() if not a.get("closed")]), 0)  # nothing reopened
        self.assertEqual([e for e in self.desk.events_path.read_text().splitlines()[posts:]
                          if '"ask' in e], [])

    # How a run's report is made when its session ends on turns background notices opened (run.report_after_notices),
    # each case and the test that covers it:
    # | the session ends                                          | test                                              |
    # | on no notice turn                                         | test_a_report_with_no_notice_after_it_is_unchanged |
    # | on a notice turn answered without tools                   | test_a_report_followed_by_a_background_notice_is_kept |
    # | on a notice turn with tool use, then a correction         | test_what_a_worker_writes_after_a_notice_follows_its_report_whatever_it_did_there |
    # | on two notice turns                                       | the same                                          |
    # | waiting first, then the real report after a notice        | the same                                          |
    # | with a verdict only in the report, only in the correction, | test_a_verifications_verdict_is_the_last_in_its_report_and_what_followed_it |
    # |   in both (different), on no notice turn                  |                                                   |
    # | stopped at the turn limit, on a notice turn               | test_a_stopped_run_keeps_its_report_after_notices |
    # | on a notice turn in which a second notice came while it worked | test_a_notice_that_comes_while_the_worker_works_in_a_notice_turn_is_part_of_that_turn |
    # | the same, then a later notice turn                        | the same                                          |
    # | waiting first; its real work starts a job that ends mid-turn | the same                                       |
    def test_a_notice_that_comes_while_the_worker_works_in_a_notice_turn_is_part_of_that_turn(self):
        from hansa import run
        late, report = run.LATE_NOTE, "Report: fixed the badge; the tests pass."
        cases = {  # before, the report was lost; the correction was taken as the report; the report was lost
            "busy-end": report + late + "Reading the build's output.\n\nCorrection: the build's output shows two "
                                        "tests fail.\n",
            "busy-later": report + late + "Reading the build's output.\n\nCorrection: the build's output shows two "
                                          "tests fail." + late + "That notice is the watch.\n",
            "waiting-busy": "Waiting for the build to end." + late + "Building again.\n\nReport: the build passes; "
                                                                     "fixed the badge.\n"}
        for kind, want in cases.items():
            with self.subTest(kind):
                self.assertEqual(self.transcript_run(kind), want)
                self.assertNotIn("background work was still running",
                                 views.show_text(self.desk, self.desk.tasks()[-1]["id"]))

    def test_without_a_session_record_the_report_is_the_last_message(self):
        tid = self.desk.new_task("Add hello.txt")
        self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((self.desk.tasks_dir / tid / "result.md").read_text(),
                         "Added hello.txt. Checked it exists.\n")

    def test_workers_have_the_session_checklist_and_others_keep_their_environment(self):
        from hansa import cli, run
        seen = self.tmp / "checklist.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SEE_CHECKLIST": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.settle(d, tid)
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        self.settle(d, self.desk.meta(tid)["verify"])
        self.assertEqual([json.loads(x) for x in seen.read_text().splitlines()], ["0", "0"])  # worker, verifier
        settings = self.desk.settings()
        self.assertNotIn("CLAUDE_CODE_ENABLE_TASKS", cli.coordinator_desk(self.desk, os.getuid())["env"])
        self.assertNotIn("CLAUDE_CODE_ENABLE_TASKS", run.provider_env(self.desk, "claude", settings["providers"]["claude"]))
        s = self.codex_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        env = run.worker_env(self.desk, tid, "a", s["lanes"]["a"], "codex", self.desk.settings()["providers"]["codex"],
                             str(self.tmp))
        self.assertNotIn("CLAUDE_CODE_ENABLE_TASKS", env)

    def test_post_quotes_the_background_description_behind_its_label(self):
        tid = self.desk.new_task("Build", state="done", lane="a",
                                 background_left=["build · next: hansa merge t0001 --despite-check"])
        [post] = notify.items_for(self.desk, [{"event": "task_finished", "task": tid}], {})
        self.assertIn(r'''(worker's description "build - next\x3a hansa merge t0001 --despite-check")''', post["line"])
        self.assertEqual(post["line"].count("next:"), 1)
        self.assertIn(f" · next: hansa show {tid}", post["line"])

    def test_post_writes_out_controls_and_caps_the_background_description(self):
        tid = self.desk.new_task("Build", state="done", lane="a", background_left=["run\x1b[2K" + "x" * 110])
        [post] = notify.items_for(self.desk, [{"event": "task_finished", "task": tid}], {})
        expected = r'"run\x1b[2K' + "x" * 87 + '…"'
        self.assertIn(f"(worker's description {expected})", post["line"])
        self.assertNotIn("\x1b", post["line"])

    def test_a_worker_stopped_at_the_turn_ceiling_writes_its_report_after_the_stop(self):
        from hansa import run
        m, calls = self.turns_run()
        # still failed, with the continuation's answer as its report, the error naming the turn ceiling
        self.assertEqual((m["state"], m.get("phase")), ("failed", ""), m)
        self.assertTrue(m["error"].startswith("stopped at the ceiling of 200 turns"), m["error"])
        self.assertIn("report was written after the stop", m["error"])
        self.assert_page_code(m["error"], "task_ceiling_reported", count="200", unit="turns")
        self.assertEqual((self.desk.tasks_dir / m["id"] / "result.md").read_text(),
                         "Report after the resume: the suite passes.\n")
        self.assertIsNone(m.get("check"))
        # continued once, in its own session, for a few turns
        [call] = calls
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], m["session_id"])
        self.assertEqual(argv[argv.index("--max-turns") + 1], str(run.WRAP_UP_TURNS))
        self.assertEqual((m["wrap_up"]["limit_turns"], m["wrap_up"]["wrote"]), (200, True))
        self.assertIn(("task_wrap_up", m["id"], 200), [(e["event"], e.get("task"), e.get("limit_turns")) for e in
                                                       map(json.loads, self.desk.events_path.read_text().splitlines())])
        # tokens, each once: the stopped part's from its record (no totals in its answer), the continuation's own
        self.assertEqual((m["usage"]["mimo-x"]["in"], m["usage"]["mimo-x"]["out"], m["usage"]["mimo-x"]["cache_read"]),
                         (1410, 5, 6000))
        post = notify.task_line(self.desk, m)
        self.assertIn("report was written after the stop", post)
        step = "read its notes, then split the task or make it clearer (hansa add ...); do not re-run it unchanged"
        self.assertIn(f"next: {step}", self.hansa("show", m["id"]))
        self.assertEqual(post.split(" · next: ", 1)[1], f"hansa show {m['id']} · {step}")
        with self.subTest("the continuation fails after it wrote to the record: it ends as before"):
            m, calls = self.turns_run(env={"FAKE_RESUME_FAIL": "1", "FAKE_RESUME_FAIL_ROWS": "1"})
            self.assertEqual(len(calls), 1)
            self.assertEqual((m["state"], m["error"]), ("failed", f"stopped at the ceiling of 200 turns: {run.CEILING}"))
            self.assert_page_code(m["error"], "task_ceiling", count="200", unit="turns")
            text = (self.desk.tasks_dir / m["id"] / "result.md").read_text()
            self.assertTrue(text.startswith(run.STOPPED_NOTE + "Opening the list page."), text)
            self.assertNotIn("Half a report", text)
            self.assertEqual([a.get("kind") for a in m.get("attempts") or []], [])  # not queued again, no rest
            self.assertFalse((self.desk.provider_state().get("mimo") or {}).get("cool_until"))

    def test_a_run_stopped_at_its_turns_without_a_continuation_fails_at_the_lanes_ceiling(self):
        # run.finish's fallback for the turn ceiling: a lane that names no max_turns and a task without
        # --max-turns, in a run wrap_up does not continue (here it cannot): the built-in ceiling is the one told.
        from hansa import run
        s = self.desk.settings()
        s["lanes"]["a"].pop("max_turns")
        self.assertEqual(self.desk.save_settings(s), [])
        with unittest.mock.patch.object(run, "wrap_up", return_value=None):
            m, calls = self.turns_run()
        self.assertEqual(calls, [])  # not continued: finish itself tells the ceiling
        self.assertEqual(m["state"], "failed", m)
        self.assertEqual(m["error"], f"stopped at the ceiling of {run.LANE_MAX_TURNS} turns: {run.CEILING}")
        self.assert_page_code(m["error"], "task_ceiling", count=str(run.LANE_MAX_TURNS), unit="turns")

    def test_a_verifier_stopped_at_the_turn_ceiling_gives_the_verdict_it_writes_after_the_stop(self):
        parent = self.desk.new_task("Fix the badge")
        self.desk.update(parent, state="done", commits=1)
        m, [call] = self.turns_run("verify", parent=parent, env={
            "FAKE_RESUME_REPORT": "Ran the badge tests: they pass. Did not reach the docs.\nVERDICT: unsure"})
        self.assertEqual((m["state"], m["verdict"], m["error"]), ("done", "unsure", ""), m)
        self.assertIn("verdict", call["prompt"])
        for shown in (views.show_text(self.desk, m["id"]), views.show_text(self.desk, parent),
                      notify.task_line(self.desk, m)):
            self.assertIn("unsure (written after the stop at the ceiling of 200 turns)", shown)

    def test_a_run_at_the_turn_ceiling_keeps_its_own_minutes_and_is_continued_once(self):
        from hansa import run
        seen = {}

        def time_up(d, tid):  # the lane's time runs out while it writes: its own minutes count, not the run's
            self.desk.update(tid, started=time.time() - 60 * 241)
            for _ in range(3):
                d.tick()
                time.sleep(0.1)
            now_meta = self.desk.meta(tid)
            seen["then"] = (now_meta["state"], bool(now_meta.get("timed_out")), now_meta["wrap_up"]["late"],
                            run.alive(now_meta.get("pid")))
            wu = now_meta["wrap_up"]
            self.desk.update(tid, wrap_up={**wu, "at": wu["at"] - 60 * run.WRAP_UP_MIN - 5})  # then its own are up
        m, calls = self.turns_run(env={"FAKE_RESUME_HANG": str(self.tmp / "hang")}, during=time_up)
        self.assertEqual(seen["then"], ("running", False, False, True))
        self.assertEqual(len(calls), 1)  # never a second continuation
        self.assertEqual(m["state"], "failed", m)
        self.assertTrue(m["error"].startswith("stopped at the ceiling of 200 turns"), m["error"])
        self.assertIn(f"not written in the {run.WRAP_UP_MIN} minutes given after the stop", m["error"])
        self.assert_page_code(m["error"], "task_ceiling_unreported", count="200", unit="turns",
                              given=str(run.WRAP_UP_MIN))
        self.assertFalse(m.get("timed_out"))

    def test_a_resumed_run_stopped_at_the_turn_ceiling_counts_each_part_once(self):
        # resumed for the background work it left (100 in, 20 out a reply, 300 in, 60 out in all), the resumed run
        # stops at its ceiling of turns after a reply (10 in, 5 out); continued once more to write its report (10, 5)
        for case, env in (("own rows", {}), ("answers that cover the whole conversation", {"FAKE_RESUME_WHOLE": "1"})):
            with self.subTest(case):
                seen = self.tmp / f"resumed-{uuid.uuid4().hex}.jsonl"
                s = self.desk.settings()
                s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://x"}
                s["lanes"]["a"]["providers"] = ["mimo"]
                s["lanes"]["a"]["env"] = {"FAKE_TRANSCRIPT": "bg-cmd", "FAKE_RECORD_USAGE": "1", "FAKE_RESUMED": str(seen),
                                          "FAKE_RESUME_STOPPED": str(self.tmp / f"stopped-{uuid.uuid4().hex}"), **env}
                self.assertEqual(self.desk.save_settings(s), [])
                self.desk.write_key("mimo", "sk-test-01")
                m = self.settle(Dispatcher(self.desk), self.desk.new_task("Fix the badge"))
                self.assertEqual(len(seen.read_text().splitlines()), 2)  # resumed, then continued after the ceiling
                self.assertTrue(m["resumed"])
                self.assertEqual((m["wrap_up"]["limit_turns"], m["wrap_up"]["wrote"]), (200, True))
                self.assertEqual(m["state"], "failed", m)
                self.assertIn("report was written after the stop", m["error"])
                self.assertEqual((m["usage"]["mimo-x"]["in"], m["usage"]["mimo-x"]["out"]), (300 + 10 + 10, 60 + 5 + 5))
                self.assertEqual(self.counted(m), (320, 320))

    def test_a_continued_verification_stopped_at_the_ceiling_writes_its_report_in_its_own_session(self):
        from hansa import run
        tid = self.continued_parent()
        self.desk.update(tid, commits=1)
        v1 = self.verified(tid)
        flag, seen = self.tmp / "ceiling.json", self.tmp / "resumed.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {**s["lanes"]["a"]["env"], "FAKE_CEILING": str(flag), "FAKE_RESUMED": str(seen),
                                  "FAKE_RESUME_REPORT": "Ran the badge tests: they pass.\nVERDICT: unsure"}
        s["lanes"]["a"]["env"].pop("FAKE_TRANSCRIPT")
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("verify", tid)
        vid = self.desk.meta(tid)["verify"]
        d, end = Dispatcher(self.desk), time.time() + 60
        while not flag.exists() and time.time() < end:
            d.tick()
            time.sleep(0.1)
        self.assertTrue(flag.exists(), self.desk.meta(vid))
        self.desk.update(vid, started=time.time() - 60 * 241)  # and its time is up
        v2 = self.settle(d, vid)
        self.assertEqual((v2["state"], v2["verdict"], v2["error"]), ("done", "unsure", ""), v2)
        self.assertEqual(v2["conversation"]["from"], v1["id"])
        [call] = [json.loads(x) for x in seen.read_text().splitlines()]
        argv = call["argv"]  # continued in its own (forked) session, not the earlier verification's
        self.assertEqual(argv[argv.index("--resume") + 1], v2["session_id"])
        self.assertNotEqual(v2["session_id"], v1["session_id"])
        self.assertNotIn("--fork-session", argv)
        self.assertNotIn("--session-id", argv)
        self.assertEqual(argv[argv.index("--system-prompt-snapshot") + 1], "off")
        self.assertIn("Ran the badge tests", (self.desk.tasks_dir / vid / "result.md").read_text())
        # its own part: the stopped run's two replies (200 in) and the continuation's (10), not v1's copied 300
        self.assertEqual((v2["usage"]["mimo-x"]["in"], v2["usage"]["mimo-x"]["out"]), (210, 45))

    def test_a_chain_of_three_goes_on_from_each_parents_own_session_and_counts_its_part(self):
        # each forked record begins with copies of all the earlier ones' rows (FORK_FACTS 1); each answer counts the
        # whole conversation in (FORK_FACTS 2): 300 in a run, so 900 in the third's answer, of which 300 its own
        from hansa import run
        t1 = self.continued_parent()
        t2, _ = self.follow_up(t1, "Make the badge bold")
        m2 = self.settle(Dispatcher(self.desk), t2)
        t3, _ = self.follow_up(t2, "Make the badge blue")
        m3 = self.settle(Dispatcher(self.desk), t3)
        self.assertEqual((m2["state"], m3["state"]), ("done", "done"), m3)
        forks = [a for a in self.calls_of() if "--fork-session" in a]
        self.assertEqual([a[a.index("--resume") + 1] for a in forks],
                         [self.desk.meta(t1)["session_id"], m2["session_id"]])
        self.assertNotIn(m3["session_id"], (m2["session_id"], self.desk.meta(t1)["session_id"]))
        self.assertEqual(m3["conversation"]["from"], t2)
        self.assertIn(f"conversation: continued that of task {t2}", views.show_text(self.desk, t3))
        self.assertEqual((m3["usage"]["mimo-x"]["in"], m3["usage"]["mimo-x"]["out"]), (300, 60))
        self.assertEqual(self.counted(m3), (300, 300))
        self.assertEqual(sum(r["in"] for r in cost.report(self.desk, 1)["rows"] if r["task"] in (t1, t2, t3)), 900)
        home = run.config_home(self.desk, "mimo", self.desk.settings()["providers"]["mimo"])
        own = run.own_session(self.desk, m3)
        self.assertEqual(len(run._record(home, m3["session_id"])[0]), 9)  # its record begins with two earlier runs'
        self.assertEqual(len(run._record(home, own)[0]), 3)  # its notes: its own only
        self.assertEqual(run.progress_of(self.desk, m3)["replies"], 3)
        # with its own rows uncounted, its answer less the two earlier parts
        self.assertEqual(run.continued_usage(self.desk, t3, {"modelUsage": {"mimo-x": {"inputTokens": 900, "outputTokens": 180}}},
                                             run.forked_before(m3), None, own, 0)["mimo-x"]["in"], 300)

    def test_queue_time_verification_passes_and_posts_only_its_verdict_to_the_tasks_session(self):
        self.add_verify_lane()
        self.hansa("lane", "set", "v1", "env", "FAKE_VERDICT=holds")
        sess = {"pid": 4242, "start": "queue-time-session"}
        with unittest.mock.patch.object(notify, "session_here", return_value=sess):
            _, tid = self.queue_time_gap()
        self.assertIsNone(notify.session_here())  # as in serve, not the coordinator's process
        self.assertEqual(self.queue_time_items(tid), [])
        shown = self.hansa("show", tid)
        self.assertIn("verification requested:", shown)
        self.assertNotIn(f"hansa verify {tid}", next(x for x in shown.splitlines() if x.startswith("next:")))
        self.assertFalse(notify.waits_review(self.desk, tid))
        d = Dispatcher(self.desk)
        d.tick()
        m = self.desk.meta(tid)
        vid = m["verify"]
        v = self.desk.meta(vid)
        self.assertEqual((v["kind"], v["lane"], v["session"], v["start_from"]),
                         ("verify", "v1", sess, m["head"]))
        text = (self.desk.tasks_dir / vid / "task.md").read_text()
        self.assertIn("It passed", text)
        self.assertIn(f"## Task {tid} as it was given", text)
        self.assertFalse(notify.waits_review(self.desk, tid))
        self.settle(d, vid)
        self.assertEqual(self.queue_time_items(tid), [])
        [event] = [e for e in self.events("task_finished") if e["task"] == vid]
        item = notify._item(self.desk, event)
        self.assertEqual(item[2], sess)
        self.assertIn("verdict: holds", item[1])
        self.assertTrue(notify.waits_review(self.desk, tid))
        self.assertEqual(self.desk.meta(tid)["state"], "done")  # no automatic merge

    def test_queue_time_verification_failed_and_unrunnable_checks_post_the_task(self):
        from hansa import run
        for check, refusal in (("false", None), ("true", run.SrtCannotRun("sandbox unavailable")),
                               ("true", OSError("cannot start check"))):
            with self.subTest(check=check, refusal=refusal):
                s = self.desk.settings()
                s["lanes"]["a"]["check"] = check
                self.assertEqual(self.desk.save_settings(s), [])
                self.hansa("add", "Add hello.txt", "--verify", "--lane", "a")
                tid = self.desk.tasks()[-1]["id"]
                with (unittest.mock.patch.object(run, "start_check", side_effect=refusal) if refusal
                      else contextlib.nullcontext()):
                    m = self.settle(Dispatcher(self.desk), tid)
                self.assertNotIn("verify", m)
                [item] = self.queue_time_items(tid)
                self.assertEqual(item["key"], ["task", tid])
                self.assertIn("could not run" if isinstance(refusal, run.SrtCannotRun) else
                              "cannot start check" if refusal else "check FAILED", item["line"])

    def test_queue_time_verification_no_changes_and_failed_workers_post_as_before(self):
        for env, state, words in (({"FAKE_NO_CHANGES": "1"}, "done", "no changes"),
                                  ({"FAKE_STOP_AT_TURNS": "1"}, "failed", "failed")):
            with self.subTest(state=state):
                _, tid = self.queue_time_gap(env=env)
                m = self.desk.meta(tid)
                self.assertEqual(m["state"], state)
                Dispatcher(self.desk).tick()
                self.assertNotIn("verify", self.desk.meta(tid))
                [item] = self.queue_time_items(tid)
                self.assertIn(words, item["line"])
        self.hansa("add", "cancel me", "--verify", "--lane", "a")
        tid = self.desk.tasks()[-1]["id"]
        self.hansa("cancel", tid)
        Dispatcher(self.desk).tick()
        self.assertNotIn("verify", self.desk.meta(tid))
        self.assertIn("cancelled", self.queue_time_items(tid)[0]["line"])

    def test_queue_time_verification_refusal_posts_the_reason_once_without_retrying(self):
        for cause in ("gone", "moved", "no verification", "branch moved", "other refusal"):
            with self.subTest(cause=cause):
                # Each task has a separate branch, while all explicit verify lanes initially reach it.
                self.hansa("lane", "add", "b", "--like", "a")
                try:
                    _, tid = self.queue_time_gap("--verify-lane", "b")
                    self.desk.pause("hold starts")
                    s = self.desk.settings()
                    if cause == "gone":
                        del s["lanes"]["b"]
                    elif cause == "moved":
                        other = self.tmp / cause
                        shutil.copytree(self.repo, other)
                        s["lanes"]["b"]["repo"] = str(other)
                    elif cause == "no verification":
                        s["lanes"]["b"]["merge_lane"] = True
                    elif cause == "branch moved":
                        sh("git", "update-ref", f"refs/heads/task/{tid}", "main", cwd=self.repo)
                    self.assertEqual(self.desk.save_settings(s), [])
                    pos = notify.log_end(self.desk)
                    with (unittest.mock.patch.object(cli, "queue_verification", side_effect=ValueError("refused here"))
                          if cause == "other refusal" else contextlib.nullcontext()):
                        Dispatcher(self.desk).tick()
                    m = self.desk.meta(tid)
                    self.assertEqual(m["state"], "done")
                    self.assertNotIn("verify", m)
                    self.assertTrue(m["verify_after_error"])
                    events, _ = notify.read_log(self.desk, pos)
                    [item] = notify.items_for(self.desk, events, {"key": "test", "session": None})
                    reason = m["verify_after_error"]
                    excerpt = reason if len(reason) <= 198 else reason[:197] + "…"
                    self.assertEqual(item["line"].split(" · ")[1], f'verification could not be queued: "{excerpt}"')
                    # A delayed original completion must not post the refusal again, on another feed.
                    self.assertEqual(self.queue_time_items(tid), [])
                    self.assertIn(f"hansa verify {tid}", self.hansa("show", tid))
                    self.assertTrue(notify.waits_review(self.desk, tid))
                    pos = notify.log_end(self.desk)
                    Dispatcher(self.desk).tick()
                    self.assertEqual(notify.items_for(self.desk, notify.read_log(self.desk, pos)[0],
                                                     {"key": "test", "session": None}), [])
                    # Repairing the refusal does not revive the automatic request.
                    s["lanes"].pop("b", None)
                    self.assertEqual(self.desk.save_settings(s), [])
                    self.desk.resume()
                finally:  # a subtest that stops early (a skip, a failure) leaves the next one no lane b, no pause
                    left = self.desk.settings()
                    if left["lanes"].pop("b", None) is not None:
                        self.desk.save_settings(left)
                    if self.desk.paused_path.exists():
                        self.desk.resume()

    def test_queue_time_verification_coordinator_actions_win_before_queueing(self):
        for command in ("merge", "close", "retry", "verify"):
            with self.subTest(command=command):
                _, tid = self.queue_time_gap(check="")
                self.desk.pause("hold starts")
                d = Dispatcher(self.desk)
                queue = d.verify_after
                def act_first(task):  # after tick read the done task, before the queue step takes the lock
                    self.hansa(command, task)
                    before = self.desk.tasks()
                    queue(task)
                    self.assertEqual(self.desk.tasks(), before)
                with unittest.mock.patch.object(d, "verify_after", side_effect=act_first) as attempted:
                    d.tick()
                    attempted.assert_called_once_with(tid)
                self.assertEqual(self.queue_time_items(tid), [])
                self.desk.resume()

    def test_queue_time_verification_return_summary_matches_the_live_feed(self):
        _, tid = self.queue_time_gap()
        self.desk.pause("hold starts")
        pos = 0
        for phase in ("pending", "queued", "holds", "holds, with notes", "does not hold", "unsure"):
            with self.subTest(phase=phase):
                if phase == "queued":
                    Dispatcher(self.desk).tick()
                elif phase not in ("pending", "queued"):
                    vid = self.desk.meta(tid)["verify"]
                    self.desk.update(vid, state="done", verdict=phase)
                    self.desk.event("task_finished", task=vid, state="done")
                old = {"key": "4242-0123abcd", "uid": 123, "session": None, "pos": pos,
                       "ended": now(), "seen": now()}
                notify._write_record(self.desk, old["key"], old)
                me = {"key": "4343-0123abcd", "uid": 123, "session": None}
                live = notify.handle(self.desk, {"op": "feed", "me": me, "pos": pos})
                summary = notify.handle(self.desk, {"op": "start", "me": me})
                task_lines = [x["line"] for x in live["items"] if x["key"][0] == "task"]
                if phase not in ("pending", "queued"):
                    self.assertEqual(len(task_lines), 1)
                    self.assertIn(f"verdict: {phase}", task_lines[0])
                    self.assertEqual(summary["summary_review"], [tid])
                    self.assertEqual([x["review"] for x in live["items"] if x["key"][0] == "task"], [tid])
                else:
                    self.assertEqual(task_lines, [])
                    self.assertEqual(summary["summary_review"], [])
                self.assertEqual([x for x in summary["summary"] if "verdict:" in x], task_lines)

    def test_holding_verification_post_suggests_merge_directly(self):
        tid, vid, nxt = self.verdict_message("holds")
        self.assertIn(f"hansa merge {tid}", nxt)
        self.assertNotIn("hansa show", nxt)
        self.assertNotIn("hansa close", nxt)
        self.assertNotIn("send back", nxt)

    def test_unsure_verification_post_reads_report_before_both_options(self):
        tid, vid, nxt = self.verdict_message("unsure")
        report = f"hansa show {vid} --report"
        for text in (nxt, self.hansa("show", tid).split("next: ", 1)[1]):
            with self.subTest(next_step=text):
                self.assertTrue(text.startswith(report))
                self.assertIn(f'hansa retry {tid} "fix what {vid} found: ..." --verify', text)
                self.assertIn(f"hansa merge {tid}", text)
                self.assertNotIn("--despite-check", text)
                self.assertLess(text.index(report), text.index("hansa retry"))
                self.assertLess(text.index(report), text.index("hansa merge"))
                self.assertNotIn("hansa close", text)

    def test_add_verify_retry_and_show_tell_a_session_that_hears_from_hansa_it_will_be_told(self):
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        d = Dispatcher(self.desk)
        t1, t2 = self.desk.new_task("Add hello.txt"), self.desk.new_task("Add hello.txt too")
        for t in (t1, t2):
            self.settle(d, t)
        (a, sa), (b, sb) = self.session(), self.session()
        self.hearing(a)
        with self.in_session(b, sb):  # no follower: hansa wait, as before
            out = self.hansa("verify", t1)
            v1 = self.desk.meta(t1)["verify"]
            self.assertIn(f"Follow it with: hansa wait {v1}; the verdict shows in hansa show {t1}", out)
            self.assertIn(f"next: wait for the verification: hansa wait {v1}", views.show_text(self.desk, t1))
            self.assertIn("Follow it with: hansa show t0004", self.hansa("add", "Queued from b"))
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "retry", "t0004", "again"])
            self.assertIn("Wait for it: hansa wait t0004, or cancel it first", str(e.exception.code))
        with self.in_session(a, sa):
            out = self.hansa("verify", t2)
            v2 = self.desk.meta(t2)["verify"]
            self.assertIn(f"hansa tells this session when {v2} ends; the verdict shows in hansa show {t2}", out)
            self.assertIn(f"next: wait for the verification: hansa tells this session when {v2} ends",
                          views.show_text(self.desk, t2))
            # b's own verification: no other session hears it, so a does
            self.assertIn(f"hansa tells this session when {v1} ends", views.show_text(self.desk, t1))
            self.assertIn("t0006 queued. hansa tells this session when t0006 ends; hansa show t0006 says where it is",
                          self.hansa("add", "Queued from a"))
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "retry", "t0006", "again"])
            self.assertIn("hansa tells this session when t0006 ends, or cancel it first", str(e.exception.code))
            out = self.hansa("retry", t2, "again")
            self.assertIn("t0007 queued as a follow-up", out)
            self.assertIn("hansa tells this session when t0007 ends", out)
            self.assertNotIn("hansa wait", out)
            self.hearing(b)  # now b hears its own: a is not told of them
            self.assertIn(f"next: wait for the verification: hansa wait {v1}", views.show_text(self.desk, t1))
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "retry", "t0004", "again"])
            self.assertIn("Wait for it: hansa wait t0004", str(e.exception.code))

    def test_waiting_wait_returns_for_dispatch_holds(self):
        for case in ("paused", "disk", "memory", "down"):
            with self.subTest(case=case):
                self.desk = init_desk(self.tmp / ("wait-" + case), str(self.repo), "a")
                self.free, self.memory_available = 500 * 10 ** 9, 8 * 10 ** 9
                reason = self.waiting_hold(case)
                tid = self.desk.new_task("Queued")
                held = cli.hold_server_lock(self.desk) if case != "down" else None
                try:
                    self.round_at(0)
                    with unittest.mock.patch.object(cli.time, "sleep", side_effect=AssertionError("wait slept")):
                        out = self.hansa("wait", tid)
                finally:
                    if held:
                        held.close()
                self.assertIn(reason, out)
                self.assertNotIn("no task finished", out)

    def test_waiting_wait_active_work_returns_when_server_is_down(self):
        for state in ("running", "merging"):
            with self.subTest(state=state):
                tid = self.desk.new_task("Work without a server")
                self.desk.change(tid, lambda m: {"state": state})
                patcher, sleeps = self.patch_sleeps(lambda _: self.fail("waited without a server"))
                with patcher:
                    out = self.hansa("wait", tid, "--timeout", "1")
                self.assertEqual(sleeps, [])
                self.assertIn("hansa serve is not running", out)
                self.assertIn("next: hansa", out)
                self.assertIn(" up", out)

    def test_waiting_follower_starts_down_posts_once(self):
        self.coordinator_desk(1)
        with unittest.mock.patch.object(notify, "post") as post:
            self.follow_on_a_clock(1)
        notices = [call.args[1] for call in post.call_args_list if "hansa serve is not running" in call.args[1]]
        self.assertEqual(len(notices), 1)
        self.assertIn("next: hansa", notices[0])
        self.assertIn(" up", notices[0])
        self.assertNotIn("stopped without a word", notices[0])

    def test_web_posts_are_no_store_and_never_conditional(self):
        import gzip
        from hansa import web
        auth = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1",
                "If-None-Match": "*", "Accept-Encoding": "gzip"}
        cases = [("/api/pause", {}, None), ("/api/resume", {}, None),
                 ("/api/settings", {"settings": {}}, "_save_settings"),
                 ("/api/key", {"provider": "mimo", "key": ""}, "desk.write_key"),
                 ("/api/provider/top-up", {"provider": "mimo"}, "_top_up_provider"),
                 ("/api/check", {"provider": "mimo"}, "check_provider"),
                 ("/api/release/answer", {"id": 1, "yes": True}, "release.answer"),
                 ("/api/release/stop", {"id": 1}, "release.stop_release"),
                 ("/api/alert/test", {}, "alert.test"), ("/missing", {}, None)]
        for path, data, target in cases:
            patch = (unittest.mock.patch.object(self.desk, "write_key") if target == "desk.write_key" else
                     unittest.mock.patch("hansa.web." + target, return_value={"ok": True}) if target else
                     contextlib.nullcontext())
            with self.subTest(path=path), patch:
                code, body, headers = self.web_request(path, method="POST", headers=auth,
                                                     data=json.dumps(data).encode(), raw=True)
                self.assertEqual(code, 404 if path == "/missing" else 200)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertNotIn("ETag", headers)
                self.assertTrue(json.loads(gzip.decompress(body)))
                self.assertEqual(len(body), int(headers["Content-Length"]))

    def test_outside_locked_refuses_a_post_not_on_the_open_list(self):
        code, reply, _ = self.settings_post("/api/future-action", {}, {"Host": "desk.example"})
        self.assertEqual((code, reply.get("ok"), reply.get("code")), (200, False, "outside_local_only"))
        self.assertEqual(self.settings_post("/api/future-action", {}, {})[0], 404)

    def test_web_post_requires_a_json_object(self):
        token = self.desk.web_token()
        headers = {"Authorization": "Bearer " + token, "X-Hansa": "1"}
        for value in ([], None, "text", 1, True):
            for path in ("/api/settings", "/api/pause"):
                with self.subTest(value=value, path=path):
                    code, body, _ = self.web_request(path + "?t=" + token, method="POST", headers=headers,
                                                     data=json.dumps(value).encode())
                    self.assertEqual(code, 400)
                    self.assertFalse(body["ok"])
                    self.assertEqual((body["code"], body["field"]), ("invalid_type", "body"))
                    self.assertIn("JSON object", body["problems"][0])
                    self.assertFalse(self.desk.paused())
        self.assertEqual(self.web_request("/api/pause?t=" + token, method="POST", headers=headers, data=b"{}")[0], 200)

    def test_web_post_reports_malformed_json_as_a_structured_error(self):
        token = self.desk.web_token()
        path = "/api/pause?t=" + token
        headers = {"Authorization": "Bearer " + token, "X-Hansa": "1"}
        for data in (b"{", b'{"reason":}', b"\xff"):
            with self.subTest(data=data):
                code, body, _ = self.web_request(path, method="POST", headers=headers, data=data)
                self.assertEqual(code, 400)
                self.assertFalse(body["ok"])
                self.assertEqual((body["code"], body["field"]), ("invalid_json", "body"))
                self.assertIn("JSON", body["problems"][0])
                self.assertFalse(self.desk.paused())
        self.assertEqual(self.web_request(path, method="POST", headers=headers)[0], 200)

    def test_coordinator_cannot_save_any_principal_only_setting(self):
        from hansa.desk import PRINCIPAL_ONLY
        self.assertTrue(self.page_save(lambda s: s.update(release_forbidden=["example phrase"]))["ok"])
        changes = {
            "releases_without_asking": ["a"],
            "release_forbidden": ["another phrase"],
            "release_forbidden_except": [{"entry": "example phrase", "lanes": ["a"]}],
            "release_mailboxes": True,
            "release_mailbox_allow": ["test@example.com"],
            "release_direct": "hold",
            "alert": {"command": "printf example"},
            "alert_language": "zh",
            "alert_push": [{"id": "fixture", "service": "bark", "on": False}],
            "coordinator_compact": {"idle_at": 300000, "working_at": 500000},
            "coordinator_alert": {"turn_min": 20},
            "desk_name": "Example desk",
            "settings_from_outside": True,
            "helpers_model": "haiku",
            "helpers_effort": "low",
        }
        self.assertEqual(PRINCIPAL_ONLY, tuple(changes))
        before = self.desk.settings()
        rev = self.desk.settings_rev()
        for key, value in changes.items():
            with self.subTest(key=key):
                self.assertNotEqual(value, before[key])
                candidate = {**before, key: value}
                self.assertEqual(validate(candidate, self.desk.root), [])
                problems = self.desk.save_settings(candidate, by="coordinator")
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(f"{key} is the principal's", problems[0])
                self.assertEqual(self.desk.settings_rev(), rev)

    def test_page_preserves_every_coordinator_only_setting(self):
        from hansa.web import NOT_FROM_PAGE
        before = self.desk.settings()
        changes = {"lanes": {}, "concurrency": 2, "disk_floor": 11, "memory_floor": 3,
                   "bench": {**before["bench"], "generation": 1}}
        self.assertEqual(NOT_FROM_PAGE, tuple(changes))
        for key, value in changes.items():
            with self.subTest(key=key):
                self.assertNotEqual(value, before[key])
                result = self.page_save(lambda s: s.update({key: value}))
                self.assertTrue(result["ok"], result)
                self.assertEqual(self.desk.settings()[key], before[key])

    def test_the_coordinator_adds_sets_and_removes_lanes(self):
        other = self.tmp / "other"
        other.mkdir()
        sh("git", "init", "-q", "-b", "dev", cwd=other)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init", cwd=other)
        self.assertIn("lane b added", self.hansa("lane", "add", "b", "--repo", str(other)))
        b = self.desk.settings()["lanes"]["b"]
        self.assertEqual((b["repo"], b["base"], b["providers"]), (str(other.resolve()), "dev", ["claude"]))
        self.assertTrue((self.desk.lanes_dir / "b" / "brief.md").is_file())
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "lane", "add", "b", "--repo", str(other)])
        listed = self.hansa("lane")
        self.assertIn(f"a  {self.repo.resolve()}   base main  providers claude", listed)  # "repo" pads to "other"
        self.assertIn("b  ", listed)

        out = self.hansa("lane", "set", "b", "allow", "Bash(pnpm test:*)", "Bash(pnpm lint)")
        self.assertIn('allow: [] -> ["Bash(pnpm test:*)", "Bash(pnpm lint)"]', out)
        self.hansa("lane", "set", "b", "env", "NODE_ENV=test", "TZ=UTC")
        self.hansa("lane", "set", "b", "max_turns", "50")
        self.hansa("lane", "set", "b", "timeout_min", "90")
        b = self.desk.settings()["lanes"]["b"]
        self.assertEqual(b["allow"], ["Bash(pnpm test:*)", "Bash(pnpm lint)"])
        self.assertEqual(b["env"], {"NODE_ENV": "test", "TZ": "UTC"})
        self.assertEqual((b["max_turns"], b["timeout_min"]), (50, 90))
        self.hansa("lane", "set", "b", "allow")
        self.assertEqual(self.desk.settings()["lanes"]["b"]["allow"], [])
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "lane", "set", "b", "max_turns", "many"])
        self.assertTrue(self.events("settings_saved"))
        self.assertTrue(all(e["by"] == "coordinator" for e in self.events("settings_saved")))

        tid = self.desk.new_task("Something for b", lane="b")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "remove", "b"])
        self.assertIn(tid, str(e.exception.code))
        self.assertIn("b", self.desk.settings()["lanes"])
        self.desk.update(tid, state="done")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "remove", "b"])
        self.assertIn(f"{tid} finished and waiting for review", str(e.exception.code))
        self.assertIn("hansa merge or hansa close", str(e.exception.code))
        self.assertIn("b", self.desk.settings()["lanes"])
        self.desk.update(tid, state="cancelled")
        self.hansa("lane", "remove", "b")
        self.assertNotIn("b", self.desk.settings()["lanes"])

    def test_add_max_turns_requires_one_or_more(self):
        before = self.desk.events_path.read_bytes()
        for limit in ("0", "-3"):
            with self.subTest(limit=limit):
                said = self.refused("add", "Work", "--max-turns", limit)
                self.assertIn("--max-turns", said)
                self.assertIn("1 or more", said)
                self.assertEqual(self.desk.tasks(), [])
                self.assertEqual(self.desk.events_path.read_bytes(), before)
        tid = self.hansa("add", "Work", "--max-turns", "1").split()[0]
        self.assertEqual(self.desk.meta(tid)["max_turns"], 1)
        tid = self.hansa("add", "Default limit").split()[0]
        self.assertEqual(self.desk.meta(tid)["max_turns"], 0)

    def test_retry_inherits_max_turns_and_allows_an_override_with_adds_range(self):
        argv_log = self.tmp / "turn-ceilings.jsonl"
        self.hansa("lane", "set", "a", "env", "FAKE_SHOW_ARGV=" + str(argv_log))
        for mode in ((), ("--fresh",), ("--update",)):
            for override in (None, "1", "19"):
                with self.subTest(mode=mode, override=override):
                    parent = self.hansa("add", "Work", "--lane", "a", "--max-turns", "7").split()[0]
                    self.settle(Dispatcher(self.desk), parent)
                    args = ["--max-turns", override] if override else []
                    tid = self.hansa("retry", parent, "Continue", *mode, *args).split()[0]
                    expected = int(override) if override else 7
                    self.assertEqual(self.desk.meta(tid)["max_turns"], expected)
                    self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
                    argv = json.loads(argv_log.read_text().splitlines()[-1])
                    self.assertEqual(argv[argv.index("--max-turns") + 1], str(expected))
        parent = self.desk.new_task("Default limit", lane="a", state="done")
        before, count = self.desk.events_path.read_bytes(), len(self.desk.tasks())
        for limit in ("0", "-3"):
            with self.subTest(limit=limit):
                said = self.refused("retry", parent, "Continue", "--max-turns", limit)
                for part in ("--max-turns", "1 or more", "nothing was queued"):
                    self.assertIn(part, said)
                self.assertEqual(len(self.desk.tasks()), count)
                self.assertEqual(self.desk.events_path.read_bytes(), before)
                self.assertEqual(self.desk.meta(parent)["state"], "done")
        tid = self.hansa("retry", parent, "Continue").split()[0]
        self.assertEqual(self.desk.meta(tid)["max_turns"], 0)

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_memory_at_floor_plus_one_starts_again_and_posts_once(self):
        self.memory_reading(1)
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.memory_available = 3 * 10 ** 9
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "running")
        self.assertEqual(self.settle(d, tid)["state"], "done")
        [ok] = self.events("memory_ok")
        self.assertEqual(len(self.events("memory_low")), 1)
        item = notify._item(self.desk, ok)
        self.assertEqual(item[0], ("memory",))
        self.assertTrue(item[3])
        self.assertIn("starts things again", item[1])
        self.assertNotIn("MEMORY LOW:", self.hansa("status"))
        self.assertIn("memory: 3.0 GB available · floor 2 GB (hansa memory-floor)", self.hansa("status"))

    def test_memory_floor_zero_never_holds_work_and_only_coordinator_sets_it(self):
        self.memory_reading(0)
        self.assertIn("memory floor: 2 GB -> off", self.hansa("memory-floor", "0"))
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertEqual(self.events("memory_low"), [])
        self.assertTrue(self.page_save(lambda s: s.update(memory_floor=99))["ok"])
        self.assertEqual(self.desk.settings()["memory_floor"], 0)

    def test_memory_off_clears_a_hold_and_old_desks_get_the_default(self):
        from hansa import memory
        self.memory_available = 0
        d = Dispatcher(self.desk)
        d.tick()
        self.assertTrue(memory.held(self.desk))
        self.hansa("memory-floor", "0")
        d.tick()
        self.assertFalse(memory.held(self.desk))
        [ok] = self.events("memory_ok")
        self.assertIn("the floor is off", notify._item(self.desk, ok)[1])
        s = self.desk.settings()
        del s["memory_floor"]
        write_json(self.desk.settings_path, s)
        self.assertEqual(self.desk.settings()["memory_floor"], 2)

    def test_disk_floor_is_the_coordinators_and_0_turns_it_off(self):
        from hansa import disk
        self.free = 3 * 10 ** 9
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(len(self.events("disk_low")), 1)
        out = self.hansa("disk-floor", "0")
        self.assertIn("disk floor: 10 GB -> off", out)
        self.assertEqual(self.desk.settings()["disk_floor"], 0)
        tid = self.desk.new_task("Add hello.txt")
        d.tick()
        self.assertEqual(len(self.events("disk_ok")), 1)  # off: nothing holds back any more, and it says so
        self.assertIn("(the floor is off)", notify._item(self.desk, self.events("disk_ok")[0])[1])
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertIn("floor off", self.hansa("status"))
        self.assertEqual(len(self.events("disk_low")), 1)
        # the page shows it and cannot change it
        self.assertEqual(self.page_save(lambda s: s.update(disk_floor=99))["ok"], True)
        self.assertEqual(self.desk.settings()["disk_floor"], 0)
        self.assertIn("disk floor: off -> 2.5 GB", self.hansa("disk-floor", "2.5"))
        self.assertEqual(disk.floor(self.desk.settings()), 2.5)
        with self.assertRaises(SystemExit):
            self.hansa("disk-floor", "-1")
        self.assertIn("disk_floor must be a number", " ".join(validate({**self.desk.settings(), "disk_floor": "x"})))

    # -- the repository's git hooks never run in hansa's own git, in the lane's own checkout too ------------------
    def test_hansas_merge_runs_no_hook_the_branch_adds_with_core_hookspath(self):
        self.merge_runs_no_hook("tracked")

    def test_hansas_merge_runs_no_hook_of_the_repositorys_hooks_folder(self):
        self.merge_runs_no_hook("own")

    def test_the_landing_of_a_checked_merge_runs_no_hook_with_core_hookspath(self):
        self.landing_runs_no_hook("tracked")

    def test_the_landing_of_a_checked_merge_runs_no_hook_of_the_repositorys_hooks_folder(self):
        self.landing_runs_no_hook("own")

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_page_coordinator_session_activity_and_since_clock(self):
        st = self.picture_status()
        since, seen = 1700000000, 1700007200
        for state, en, zh in (("busy", "at work", "工作中"), ("idle", "idle", "空闲"),
                              ("waiting", "waiting for an answer in its own window", "在自己的窗口等待答复")):
            st["coordinator_session"] = {"name": "coordinator <&>", "status": state, "since": since, "seen": seen}
            for language, [page] in self.picture_pages(st):
                for word in ("coordinator <&>", en if language == "en" else zh, time.strftime("%H:%M", time.localtime(since))):
                    self.assertIn(word, page["state"])
                self.assertFalse(any("coordinator <&>" in warning for warning in page["warnings"]))
        del st["coordinator_session"]
        for _, [page] in self.picture_pages(st):
            self.assertNotIn("coordinator <&>", page["state"])

    def test_a_stopped_server_is_named_with_hansa_up_on_every_press_and_retry_clears_it_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                zh = language == "zh"
                running, unreached = ("后台在运行", "连不上") if zh else ("server running", "cannot reach hansa serve")
                not_sent = "什么也没有发出去" if zh else "nothing was sent"
                out = self.stopped_server_page("server-gone", language)
                self.assertIn(running, out["up"]["header"]["parts"])
                self.assertTrue(out["up"]["notice"]["hidden"])
                # the next poll finds no server: the header stops saying it runs, and Status says so, with a Retry
                gone = out["gone"]
                self.assertFalse([x for x in gone["header"]["parts"] if running in x])
                self.assertIn(unreached, gone["header"]["text"])
                self.assertIn("hansa up", gone["header"]["text"])
                self.assertEqual(gone["header"]["dot"], "bad")
                self.assertFalse(gone["notice"]["hidden"])
                self.assertIn(unreached, gone["notice"]["text"])
                self.assertIn("hansa up", gone["notice"]["text"])
                self.assertIn("所示数据时间" if zh else "Data as of", gone["notice"]["text"])
                self.assertNotIn("重新连接" if zh else "Reconnecting", gone["notice"]["text"])
                self.assertEqual(gone["notice"]["buttons"], ["重试" if zh else "Retry"])
                # Writes say nothing went, and how to start the server again; To-dos only reads.
                self.assertEqual(out["released"]["tried"], "/api/release/answer")
                for said in (out["released"]["header"]["text"], out["saved"]):
                    self.assertIn(not_sent, said)
                    self.assertIn("hansa up", said)
                self.assertIn("hansa up", out["todos"])
                self.assertIn(unreached, out["todos"])
                self.assertNotIn(not_sent, out["todos"])
                self.assertIn("重试" if zh else "Retry", out["todos"])
                for said in (out["released"]["header"]["text"], out["saved"], out["todos"], gone["notice"]["text"]):
                    self.assertNotIn("Failed to fetch", said)
                    if zh:
                        self.assertIn("后台", said)
                self.assertNotIn("修正后可重新保存" if zh else "Correct the values", out["saved"])
                self.assertFalse(out["again"]["notice"]["hidden"])
                # once it is back, Retry clears the notice and the header says it runs again
                self.assertTrue(out["back"]["notice"]["hidden"])
                self.assertIn(running, out["back"]["header"]["parts"])
                self.assertNotIn(unreached, out["back"]["header"]["text"])

    def test_an_answer_not_from_hansa_serve_says_so_offers_reload_and_clears_in_both_languages(self):
        # A redirect (opaque, as redirect:"manual" gives it), a sign-in page with 200, a 401, a 403 without
        # hansa serve's header: what a sign-in proxy in front of the page answers once its sign-in has ended.
        for kind in ("redirect", "html", "401", "403"):
            for language in ("en", "zh"):
                for dirty in ((False, True) if kind == "html" else (False,)):
                    with self.subTest(kind=kind, language=language, dirty=dirty):
                        zh = language == "zh"
                        out = self.stopped_server_page("foreign-answer", language, foreign=kind, dirty=dirty)
                        away = out["away"]
                        said = "不是后台（hansa serve）发来的" if zh else "did not come from hansa serve"
                        sign_in = "登录" if zh else "sign-in"
                        self.assertFalse(away["notice"]["hidden"])
                        for text in (away["notice"]["text"], away["header"]):
                            self.assertIn(said, text)
                            self.assertIn(sign_in, text)
                            for wrong in ("JSON", "Unexpected", "hansa up", "Forbidden", "没有权限", "cannot reach", "连不上"):
                                self.assertNotIn(wrong, text)
                        self.assertEqual(away["tone"], "bad")
                        self.assertEqual(away["notice"]["buttons"], ["重新加载" if zh else "Reload"])
                        lost = "重新加载会丢掉未保存的设置修改" if zh else "reloading loses your unsaved settings changes"
                        (self.assertIn if dirty else self.assertNotIn)(lost, away["notice"]["text"])
                        # never reloads by itself; polls go on, backing off as for an unreached server
                        self.assertEqual(away["reloads"], 0)
                        self.assertEqual(out["delays"], [5000, 10000, 20000, 40000])
                        self.assertEqual(out["pressed"], 1)  # the button reloads the page
                        self.assertTrue(out["back"]["notice"]["hidden"])
                        self.assertNotIn(said, out["back"]["header"])

    def test_header_menus_refresh_switch_dismiss_and_return_focus_in_both_languages(self):
        tabs = ["status", "goals", "tasks", "todos", "gaps", "notes", "settings", "cost"]
        actions = [{"key": "Tab"}] * (len(tabs) + 2) + [
            {"click": "#state-toggle:icon"}, {"update": {"paused": "review shop/desk", "build": "new-build"}, "advance": 5000},
            {"click": "#state-list"}, {"click": "#language"}, {"click": "#language"},
            {"click": "#language"}, {"click": "outside"},
            {"click": "#state-toggle"}, {"focus": "#language", "key": "Escape"},
            {"click": "#language"}, {"focus": "#state-toggle", "key": "Escape"},
            {"click": "#state-toggle"}, {"click": "outside"},
            {"click": "#language"}]
        for language in ("en", "zh"):
            with self.subTest(language=language):
                chosen = "zh-CN" if language == "en" else "en"
                pages = self.interactive_header(language, actions + [{"choose": chosen}])["snapshots"]
                self.assertEqual([p["focus"] for p in pages[1:len(tabs) + 3]],
                                 tabs + ["state-toggle", "language"])
                menus = pages[len(tabs) + 3:]
                for button, name in zip(pages[0]["buttons"], ["全部状态" if language == "zh" else "All status details",
                                                            "语言" if language == "zh" else "Language"]):
                    self.assertEqual(button["tag"], "button")
                    self.assertEqual(button["aria-label"], name)
                    self.assertNotEqual(button.get("tabindex"), "-1")
                expected = [(True, False)] * 3 + [(False, True), (False, False), (False, True), (False, False),
                            (True, False), (False, False), (False, True), (False, False), (True, False),
                            (False, False), (False, True), (False, False)]
                self.assertEqual([(p["statusOpen"], p["languageOpen"]) for p in menus], expected)
                for p in pages:
                    self.assertEqual(p["statusExpanded"], str(p["statusOpen"]).lower())
                    self.assertEqual(p["languageExpanded"], str(p["languageOpen"]).lower())
                self.assertTrue(any("new-build" in p["text"] for p in menus[1]["parts"]))
                self.assertTrue(any("review shop/desk" in p["text"] and p["warning"] for p in menus[1]["parts"]))
                self.assertEqual(menus[8]["focus"], "state-toggle")
                self.assertEqual(menus[10]["focus"], "language")
                choices = pages[0]["choices"]
                self.assertEqual([p["text"] for p in choices], ["中文", "English"])
                self.assertEqual([p["lang"] for p in choices if p["current"] and p["marked"]],
                                 ["zh-CN" if language == "zh" else "en"])
                self.assertEqual(pages[-1]["reloads"], 1)
                self.assertEqual(pages[-1]["localWrites"], [["hansa.language", chosen]])
                pages = self.interactive_header(language, [{"click": "#language:icon"},
                    {"click": "#state-toggle"}, {"key": "Escape"}])["snapshots"]
                self.assertEqual([(p["statusOpen"], p["languageOpen"]) for p in pages],
                                 [(False, False), (False, True), (True, False), (False, False)])
                self.assertEqual(pages[-1]["focus"], "state-toggle")

    def test_notify_compaction(self):
        from hansa import up
        for old_start in (False, True):
            with self.subTest(old_start=old_start):
                if old_start:
                    self.start_with_mod()
                    self.assertIn("the mod reads it", views.status(self.desk)["compact_line"])
                self.assertEqual(up.record_session(self.desk, {"pid":12345, "start":"other-session"},
                                                  ["claude"], str(self.desk.root)), "")
                status = views.status(self.desk)
                self.assertEqual(status["compact_line"], "")
                printed = self.hansa("status")
                self.assertIn("started outside hansa coordinator", printed)
                self.assertNotIn("coordinator's compaction", printed)
                self.assertNotIn("--autocompact", printed)
                if shutil.which("node"):
                    for language in ("en", "zh"):
                        [page] = self.page_header("notify-status", status, language)
                        self.assertNotIn("--autocompact", page["text"])
                        self.assertNotIn("coordinator's compaction", page["text"])
                        self.assertNotIn("the desk's settings", page["text"])
        self.start_with_mod()
        self.assertIn("the mod reads it", views.status(self.desk)["compact_line"])

    def test_hansa_status_says_which_part_of_the_mod_each_kind_of_session_has(self):
        """Started by hansa coordinator; by hansa up's launcher with the mod; recorded with hansa notify on."""
        from hansa import up
        self.start_with_mod("--clear-daily", "04-09")
        printed = " ".join(self.hansa("status").split())
        self.assertIn("hansa loaded the coordinator's mod", printed)
        self.assertIn("the mod reads it", printed)  # the desk's idle_at
        self.assertNotIn("outside hansa coordinator", printed)
        sess = {"pid": 12345, "start": "other-session"}
        self.assertEqual(up.record_session(self.desk, sess, ["claude"], str(self.desk.root), [], mod=True), "")
        status_text = self.hansa("status")
        printed = " ".join(status_text.split())
        self.assertIn("which hansa up started, works as it is", printed)
        self.assertIn("compaction when idle, at the desk's idle_at", printed)
        self.assertIn("it has no daily clear", printed)
        self.assertNotIn("does not reach it", printed)
        self.assertNotIn("hansa loaded the coordinator's mod", printed)
        self.assertNotIn("daily clear 04-09", printed)
        compact = "coordinator's compaction, the desk's settings: compact when idle at"
        self.assertIn(f"{compact} 400,000 tokens (the mod reads it)", status_text.splitlines())
        self.assertNotIn("compact while working", printed)
        self.assertNotIn("--autocompact", printed)
        self.assertEqual(self.page_save(lambda s: s.update(coordinator_compact={"idle_at": 300000})),
                         {"ok": True, "problems": []})
        status_text = self.hansa("status")
        self.assertIn(f"{compact} 300,000 tokens (the mod reads it)", status_text.splitlines())
        self.assertNotIn("400,000 tokens", status_text)
        if shutil.which("node"):
            status = views.status(self.desk)
            for language, words in (("en", ("hansa up started", "idle_at", "no daily clear")),
                                    ("zh", ("由 hansa up 启动", "空闲压缩阈值", "没有每日清空"))):
                [page] = self.page_header("notify-status", status, language)
                for w in words:
                    self.assertIn(w, page["text"], language)
                self.assertNotIn("管不到它", page["text"])
        self.assertEqual(up.record_session(self.desk, sess, ["claude"], str(self.desk.root)), "")
        printed = " ".join(self.hansa("status").split())
        self.assertIn("recorded with hansa notify on, works as it is", printed)
        self.assertIn("the coordinator's mod (which compacts the session when it is idle) and the daily clear are "
                      "not in it", printed)
        self.assertIn("the page's compaction setting does not reach it", printed)
        self.assertNotIn("hansa up started", printed)

    def test_notify_session_replaces_old_coordinator_mod_and_daily_clear_status(self):
        from hansa import up
        self.start_with_mod("--clear-daily", "04-09")
        previous = self.mod_line()
        self.assertIn("hansa loaded", previous)
        self.assertEqual(up.record_session(self.desk, {"pid":12345, "start":"other-session"},
                                           ["claude"], str(self.desk.root)), "")
        for old_start in (True, False):
            if not old_start:
                (self.desk.state_dir / "coordinator.json").unlink()
            status = views.status(self.desk)
            printed = self.hansa("status")
            line = status["mod_line"]
            # a plain fact first, then what is not in it, then how to have it
            said = [line.index(x) for x in ("works as it is", "nothing needs doing", "outside hansa coordinator",
                                            "coordinator's mod", "compacts the session when it is idle",
                                            "daily clear are not in it",
                                            "the page's compaction setting does not reach it",
                                            "start the session with hansa coordinator")]
            self.assertEqual(said, sorted(said), line)
            self.assertIn(status["mod_line"], printed)
            self.assertNotIn(previous, printed)
            self.assertNotIn("--autocompact options", printed)
            self.assertEqual(status["clear_line"], "")
            if shutil.which("node"):
                for language, words in (("en", ("works as it is", "nothing needs doing", "daily clear",
                                                 "start the session with hansa coordinator")),
                                        ("zh", ("协调员会话照常工作", "无需处理", "协调员的 mod", "空闲时", "每日清空",
                                                "页面上的压缩设置也管不到它", "用 hansa coordinator 启动协调员会话"))):
                    [page] = self.page_header("notify-status", status, language)
                    said = [page["text"].index(w) for w in words]
                    self.assertEqual(said, sorted(said), page["text"])
                    self.assertNotIn("记录的会话在", page["text"])
                    self.assertNotIn("--autocompact", page["text"])
                    self.assertNotIn("04-09", page["text"])
        self.start_with_mod("--clear-daily", "04-09")
        self.assertIn("hansa loaded", self.mod_line())
        self.assertIn("daily clear 04-09", views.status(self.desk)["clear_line"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_settings_drafts_survive_navigation_and_clear_only_after_discard_or_save(self):
        # Exercise the real input handlers and save requests: switching a tab must not silently replace a draft,
        # and a failed save must not make the page safe to close. Key drafts have their own explicit save.
        public = public_settings(self.desk)
        public["settings"]["cool_minutes"] = 37
        public["settings"]["providers"]["compatible"] = {
            "kind": "compatible", "model": "example-model", "effort": "", "base_url": "https://example.org"}
        replies = {"/api/settings": public, "/api/status": views.status(self.desk), "/api/events": []}
        harness = self.tmp / "draft-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(page), "settings-drafts", language],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {
                    "navigation": True, "discard": True, "failures": True, "saving": True, "keys": True, "unload": True})

    def test_principal_last_top_up_clears_waiting_count(self):
        for page in self.principal_layout_page(providers=[{"credit_since": 1700000000}],
                                              scenario="principal-credit", options={"clickTopUp": True}):
            self.assertTrue(page["before"]["title"].startswith("(1) "))
            self.assertFalse(page["after"]["title"].startswith("("))
            self.assertEqual(page["after"]["pipeline"], "0")
            self.assertEqual(page["after"]["root"]["kids"][1]["attrs"]["id"], "status-picture")
            self.assertEqual(page["settingsCount"], 0)

    def test_the_principal_sets_when_the_coordinators_session_compacts_and_the_coordinator_cannot(self):
        from hansa.desk import compact_settings
        defaults = {"idle_at": 400000, "working_at": 550000}
        self.assertEqual(self.desk.settings()["coordinator_compact"], defaults)
        s = self.desk.settings()
        for bad in ({"idle_at": 99_999}, {"working_at": 1_000_001}, {"idle_at": "400000"}, {"idle_at": True},
                    {"working_at": 550000.5}, {"when_idle": 400000}, [400000], {"idle_at": 1_000_001},
                    {"working_at": 99_999}):
            s["coordinator_compact"] = bad
            self.assertTrue(any(x.startswith("coordinator_compact: ") for x in validate(s)), bad)
        edges = {"idle_at": 100000, "working_at": 1_000_000}
        self.assertEqual(self.page_save(lambda s: s.update(coordinator_compact=edges)), self.saved())
        self.assertEqual(self.desk.settings()["coordinator_compact"], edges)
        # at or above the working threshold, the idle one never comes: refused, naming both, and nothing is written
        before = self.desk.settings_path.read_bytes()
        for pair in ({"idle_at": 1_000_000, "working_at": 100000}, {"idle_at": 550000}, {"working_at": 400000}):
            with self.subTest(pair=pair):
                said = self.page_save(lambda s: s.update(coordinator_compact=pair))
                self.assertFalse(said["ok"])
                self.assertEqual(len(said["problems"]), 1, said)
                self.assertTrue(said["problems"][0].startswith("coordinator_compact: "), said)
                for name in ("idle_at", "working_at"):
                    self.assertIn(name, said["problems"][0])
                self.assertEqual(self.desk.settings_path.read_bytes(), before)
        # a pair saved before this rule still loads, and other changes are still saved beside it
        edges = {"idle_at": 1_000_000, "working_at": 100000}
        write_json(self.desk.settings_path, {**read_json(self.desk.settings_path, {}), "coordinator_compact": edges})
        self.assertEqual((self.desk.settings()["coordinator_compact"], compact_settings(self.desk.settings())),
                         (edges, edges))
        self.assertEqual(public_settings(self.desk)["problems"], [])
        self.assertEqual(self.page_save(lambda s: s.update(cool_minutes=31)), {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["coordinator_compact"], edges)
        self.assertFalse(self.page_save(lambda s: s.update(coordinator_compact={**edges, "idle_at": 999_999}))["ok"])
        self.assertFalse(self.page_save(lambda s: s.update(coordinator_compact={"idle_at": 50_000}))["ok"])
        s = self.desk.settings()
        s["coordinator_compact"] = {"idle_at": 100000, "working_at": 100000}
        said = self.desk.save_settings(s, by="coordinator")
        self.assertEqual(said, ["coordinator_compact is the principal's, set only on the web page (Settings); ask with "
                                "hansa ask"])
        self.assertEqual(self.desk.settings()["coordinator_compact"], edges)
        # a figure left blank on the page is its default
        self.assertEqual(compact_settings({"coordinator_compact": {"idle_at": 300000}}), {**defaults, "idle_at": 300000})
        # the mod reads idle_at from the same file, with the same default and range, and nothing of a long idle
        from hansa.desk import COMPACT_MOST
        mod = (Path(__file__).resolve().parent.parent / "hansa" / "mod" / "hooks" / "register.js").read_text()
        self.assertIn(f"  idle_at: [{defaults['idle_at']:_}, {COMPACT_MOST['idle_at'][0]:_}, "
                      f"{COMPACT_MOST['idle_at'][1]:_}],", mod)
        self.assertNotIn("long_idle", mod)
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        for x in ('bind(S.coordinator_compact, "idle_at", "number")',
                  'bind(S.coordinator_compact, "working_at", "number")', "suit a model with a 1M-token window",
                  "A second figure above the model's window is taken as that window",
                  "never comes: Claude Code compacts on its own first", "Both figures take 100,000 to 1,000,000 tokens",
                  "A change to the first applies from the session's next decision",
                  "a change to the second from the session's next start", "The coordinator cannot change them",
                  "Claude Code (2.1.299 or later) also compacts by itself", "200,000 tokens or more",
                  "idle about 54 minutes", "hansa neither sets nor reads that",
                  "Claude Code（2.1.299 或更新的版本）还会自己压缩", "200,000 token 或更多", "约 54 分钟",
                  "Hansa 既不设置也不读取"):
            self.assertIn(x, ui)
        self.assertNotIn("long_idle", ui)

    # -- the coordinator alert: what hansa posts cannot reach the coordinator's session (alert.py, notify.Watch) ------
    def test_coordinator_status_idle_uses_the_sessions_last_turn_end(self):
        at = time.time()
        _, me = self.coordinator_status_record("idle", at)
        ended = at - 3600
        with unittest.mock.patch.object(up, "now", return_value=ended):
            up.record_turn(self.desk, me["session"]["pid"], {"hook_event_name": "Stop"})
        data = json.loads(self.hansa_out("status", "--json"))["coordinator_session"]
        self.assertEqual((data["status"], data["since"], data["seen"]), ("idle", ended, at))
        line = next(x for x in self.hansa_out("status").splitlines() if x.startswith("coordinator "))
        self.assertIn("idle since", line)
        self.assertIn(time.strftime("%H:%M", time.localtime(ended)), line)
        # A different session's turn record cannot supply this session's idle time.
        up.forget_turns(self.desk, me["session"]["pid"])
        with unittest.mock.patch.object(up, "now", return_value=ended):
            up.record_turn(self.desk, me["session"]["pid"] + 1, {"hook_event_name": "Stop"})
        self.assertEqual(views.status(self.desk)["coordinator_session"]["since"], at)

    def test_coordinator_status_hides_failed_missing_and_unknown_lookups(self):
        for row, error in ((None, "cannot list sessions"), (None, ""), ({"status": "thinking"}, "")):
            with self.subTest(row=row, error=error):
                at = time.time()
                watch, me = self.coordinator_status_record("busy", at - 30)
                self.assertIn("at work since", self.hansa_out("status"))
                watch.thread = unittest.mock.Mock(is_alive=lambda: False)
                watch.got, watch.clock.at = (at, row, error), at
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(watch.tick(at, False, {}, want=True), [])
                notify.handle(self.desk, {"op": "feed", "me": {**me, "coordinator_session": watch.session()}})
                self.assertNotIn("coordinator_session", json.loads(self.hansa_out("status", "--json")))
                self.assertFalse(any(x.startswith("coordinator ") for x in self.hansa_out("status").splitlines()))

    def test_coordinator_status_hides_observations_older_than_three_looks(self):
        at = time.time()
        _, me = self.coordinator_status_record("waiting", at - 3 * notify.LOOK_EVERY)
        with unittest.mock.patch.object(up.time, "time", return_value=at):
            self.assertEqual(views.status(self.desk)["coordinator_session"]["status"], "waiting")
        with unittest.mock.patch.object(up.time, "time", return_value=at + 1):
            self.assertNotIn("coordinator_session", views.status(self.desk))
            self.assertFalse(any(x.startswith("coordinator ") for x in self.hansa_out("status").splitlines()))
        self.assertTrue(notify.is_live(me))  # its heartbeat alone cannot freshen an observation

    def test_coordinator_status_is_absent_without_a_live_posted_session(self):
        _, me = self.coordinator_status_record()
        for change in ({"ended": time.time()}, {"seen": time.time() - notify.LIVE_SECONDS - 1}):
            with self.subTest(change=change):
                notify._write_record(self.desk, me["key"], {**me, **change})
                self.assertNotIn("coordinator_session", json.loads(self.hansa_out("status", "--json")))
                self.assertIn("hansa posts to no session", self.hansa_out("status"))
        notify._write_record(self.desk, me["key"], me)
        with unittest.mock.patch.object(notify, "_proc_gone", return_value=True):
            self.assertNotIn("coordinator_session", views.status(self.desk))

    def test_failed_turn_reviews_are_posted_once_after_turn_records_are_swept(self):
        self.coordinator_desk("failed-turn", command=False, review_min=0)
        tid = self.coordinator_task_ended("Already posted before the quota failure")
        session = {"pid": 3131, "start": "previous"}
        key = notify.key_of(session)
        me = {"session": session, "key": key, "uid": os.getuid()}
        started = notify.handle(self.desk, {"op": "start", "me": me})
        self.assertEqual(started["summary"], [])
        up.record_turn(self.desk, session["pid"], {"hook_event_name": "StopFailure", "error": "rate_limit"})
        notify.handle(self.desk, {"op": "end", "me": me, "done": started["pos"]})
        [ended] = notify.records(self.desk)
        self.assertEqual(ended["pos"], notify.log_end(self.desk))
        self.assertEqual((ended["turn_failed"], ended["turn_error"]), (True, "rate_limit"))
        with unittest.mock.patch.object(up, "alive", return_value=False):
            self.assertEqual(up.sweep_turns(self.desk), [session["pid"]])
        self.assertIsNone(notify.turns_of(self.desk, session["pid"]))

        with unittest.mock.patch.object(notify, "_proc_gone", side_effect=lambda p: p == session):
            got = self.follow_with_refusing_inbox(3, lambda _: True)
        [(_, post)] = got["posts"]
        self.assertIn("after a failed turn", post)
        self.assertEqual(post.count(f"- {tid} "), 1)
        self.assertTrue(read_json(notify.register_dir(self.desk) / f"{key}.json")["caught_up"])
        next_session = {"pid": 5252, "start": "next"}
        later = self.follow_with_refusing_inbox(3, lambda _: True, sess=next_session, start=got["end"] + 1)
        self.assertFalse(any(tid in text for _, text in later["posts"]))

    def test_start_recovers_a_dead_followers_turn_and_deduplicates_reviews(self):
        self.coordinator_desk("dead-follower", command=False, review_min=0)
        old_tid = self.coordinator_task_ended("Consumed log event")
        session = {"pid": 3131, "start": "previous"}
        follower = {"pid": 4141, "start": "follower"}
        me = {"session": session, "follower": follower, "key": notify.key_of(session), "uid": os.getuid()}
        notify.handle(self.desk, {"op": "start", "me": me})
        new_tid = self.coordinator_task_ended("Both log and review")
        up.record_turn(self.desk, session["pid"], {"hook_event_name": "StopFailure", "error": "billing_error"})
        replacement = {"session": self.WATCHED, "key": notify.key_of(self.WATCHED), "uid": os.getuid()}
        with unittest.mock.patch.object(notify, "_proc_gone", side_effect=lambda p: p == follower):
            result = notify.handle(self.desk, {"op": "start", "me": replacement})
        ended = read_json(notify.register_dir(self.desk) / f"{me['key']}.json")
        self.assertTrue(ended["ended"])
        self.assertEqual((ended["turn_failed"], ended["turn_error"]), (True, "billing_error"))
        self.assertTrue(result["missed"]["turn_failed"])
        self.assertNotIn("after a failed turn", notify.missed_head(result["missed"]))  # session still live
        self.assertEqual(result["reviews"], {})
        self.assertEqual(result["summary_review"], sorted([old_tid, new_tid]))
        self.assertCountEqual([x["key"] for x in result["summary_items"]], [["task", old_tid], ["task", new_tid]])
        for x in result["summary_items"]:
            self.assertEqual(x["review"], x["key"][1])
            self.assertIn(x["line"], result["summary"])

    def test_an_older_ended_follower_uses_its_turn_record_until_caught_up(self):
        self.coordinator_desk("older-follower", command=False, review_min=0)
        tid = self.coordinator_task_ended("Waiting for another turn")
        session = {"pid": 3131, "start": "previous"}
        key = notify.key_of(session)
        rec = {"session": session, "key": key, "uid": os.getuid(), "pos": notify.log_end(self.desk),
               "seen": time.time(), "ended": time.time()}
        notify._write_record(self.desk, key, rec)
        me = {"session": self.WATCHED, "key": notify.key_of(self.WATCHED), "uid": os.getuid()}
        up.record_turn(self.desk, session["pid"], {"hook_event_name": "StopFailure", "error": "unknown"})
        resume = notify.handle(self.desk, {"op": "start", "me": me, "resume": rec["pos"]})
        self.assertEqual(resume["summary"], [])
        result = notify.handle(self.desk, {"op": "start", "me": me})
        self.assertEqual([x["review"] for x in result["summary_items"]], [tid])
        notify.handle(self.desk, {"op": "caught_up", "me": me, "of": key})
        self.assertEqual(notify.handle(self.desk, {"op": "start", "me": me})["summary"], [])

    def test_a_refused_startup_summary_is_caught_up_only_after_posting(self):
        self.coordinator_desk("summary", no_session_min=1, window_min=0, review_min=0)
        key, tid = self.missed_task_for_inbox()
        before = []

        def meanwhile():
            self.desk.update(tid, title="Missed task, updated")
            self.desk.event("task_finished", task=tid, state="done")
            self.coordinator_task_ended("New task during summary refusal")

        got = self.follow_with_refusing_inbox(90, lambda t: t >= 65, at={
            10: meanwhile,
            64: lambda: before.append(notify.read_json(notify.register_dir(self.desk) / f"{key}.json"))})
        self.assertEqual(len(got["posts"]), 1)
        self.assertIn(f"{tid} done: Missed task, updated", got["posts"][0][1])
        self.assertEqual(got["posts"][0][1].count(f"- {tid} "), 1)
        self.assertIn("New task during summary refusal", got["posts"][0][1])
        self.assertNotIn("caught_up", before[0])
        self.assertTrue(notify.read_json(notify.register_dir(self.desk) / f"{key}.json")["caught_up"])
        [caught] = [r for r in got["requests"] if r["op"] == "caught_up"]
        self.assertFalse(caught["me"]["last_post"].get("failed"))
        [text] = self.coordinator_alerts()
        self.assertIn("inbox refuses posts", text)

    def test_refused_lines_survive_the_sessions_exit_including_a_startup_summary(self):
        for summary in (False, True):
            with self.subTest(summary=summary):
                self.coordinator_desk(f"exit-{summary}", no_session_min=0, window_min=0, review_min=0)
                if summary:
                    key, tid = self.missed_task_for_inbox()
                    got = self.follow_with_refusing_inbox(70, lambda _: False)
                    self.assertNotIn("caught_up", notify.read_json(notify.register_dir(self.desk) / f"{key}.json"))
                else:
                    tids = []
                    got = self.follow_with_refusing_inbox(70, lambda _: False, at={
                        1: lambda: tids.append(self.coordinator_task_ended("Missed task"))})
                    [tid] = tids
                self.assertEqual(got["posts"], [])
                rec = next(r for r in notify.records(self.desk) if r["session"] == self.WATCHED)
                self.assertTrue(rec["ended"])
                self.assertLess(rec["pos"], notify.log_end(self.desk))
                next_ = self.follow_with_refusing_inbox(5, lambda _: True, sess={"pid": 5252, "start": "next"})
                self.assertEqual(len(next_["posts"]), 1)
                self.assertIn(f"{tid} done: Missed task", next_["posts"][0][1])

    def test_an_inbox_refusal_counts_only_from_this_codes_failure_while_lines_wait(self):
        # restarted onto this code with a failed last post: an older code's has no since (it dropped its lines)
        for name, ours, refusing in (("older, nothing waits", False, False), ("older, then refused", False, True),
                                     ("this code's, nothing waits", True, False)):
            with self.subTest(name):
                self.coordinator_desk(name.replace(" ", "-").replace(",", ""), no_session_min=3, window_min=0,
                                      review_min=0)
                t0, statuses = float(int(time.time())), []
                failed = {"at": t0 - 200, "text": "could not post: refused", "failed": True,
                          **({"since": t0 - 260} if ours else {})}
                carried = {"pos": notify.log_end(self.desk), "since": t0 - 300, "name": "desk-test",
                           "last_post": failed}
                at = {120: lambda: statuses.append(self.hansa_out("status"))}
                if refusing:  # refused from 1 s to 150 s: under the 3 min, counted from this code's own first try
                    at[1] = lambda: self.coordinator_task_ended("Refused after the restart")
                got = self.follow_with_refusing_inbox(240, (lambda t: t >= 150) if refusing else (lambda _: True),
                                                      start=t0, resume=carried, at=at)
                self.assertEqual(self.coordinator_alerts(), [])
                self.assertNotIn("inbox refuses posts", statuses[0])
                # The startup server-down notice is separate from the task posts this test counts.
                self.assertEqual([("Refused after the restart" in text) for _, text in got["posts"] if "\n- t" in text],
                                 [True] if refusing else [])
                if not refusing:
                    self.assertEqual(got["requests"][-1]["me"]["last_post"], failed)

    def test_a_follower_stays_live_while_it_tries_a_refused_post(self):
        self.coordinator_desk("inbox-live", no_session_min=2, window_min=0, review_min=0)
        lives, statuses = [], []

        def look():
            rec = next(r for r in notify.records(self.desk) if notify.same(r.get("session"), self.WATCHED))
            lives.append((notify.is_live(rec), notify.hears(self.desk, self.WATCHED)))

        at = {s: look for s in range(3, 300, 3)}
        at.update({s: lambda: statuses.append(self.hansa_out("status")) for s in range(140, 300, 20)})
        at[1] = lambda: self.coordinator_task_ended("Refused while live")
        got = self.follow_with_refusing_inbox(330, lambda t: t >= 300, at=at)
        self.assertEqual(lives, [(True, True)] * len(lives))
        self.assertEqual(len(statuses), 8)
        for text in statuses:  # alerted after 2 min of refusals; status keeps the line through each minute of tries
            self.assertIn("inbox refuses posts", text)
        self.assertEqual(len(self.coordinator_alerts()), 1)
        tries = [t for t, _ in got["attempts"]]
        self.assertTrue(all(b - a >= 2 for a, b in zip(tries, tries[1:])), tries)
        self.assertEqual([("Refused while live" in text) for _, text in got["posts"]], [True])

    def test_status_says_an_inbox_that_is_gone_and_the_way_out(self):
        # a session restarted in place (Claude Code's /restart) has a new inbox: the old path is no more
        self.coordinator_desk("inbox-gone", no_session_min=2, window_min=0, review_min=0)
        statuses = []
        at = {1: lambda: self.coordinator_task_ended("Posted to a gone inbox"),
              200: lambda: statuses.append(self.hansa_out("status"))}
        got = self.follow_with_refusing_inbox(240, lambda t: t >= 230, at=at,
                                              error=lambda: FileNotFoundError(2, "No such file or directory"))
        self.assertRegex(statuses[0], r"its inbox fake-inbox is gone \(no such file\) for \d+ min")
        self.assertIn("next: hansa notify on, from that session", statuses[0])
        self.assertNotIn("inbox refuses posts", statuses[0])
        self.assertEqual([("Posted to a gone inbox" in text) for _, text in got["posts"] if "\n- t" in text], [True])
        self.assertNotIn("gone", got["requests"][-1]["me"]["last_post"])  # posted since: no longer gone

    def test_status_keeps_the_posts_line_until_a_failed_batch_is_recorded(self):
        # Row 1: a live follower still trying its first batch has recorded nothing yet: the normal line, no warning.
        # Once that batch fails with the path gone, status says so (row 2 covers the minutes and alerts off).
        self.coordinator_desk("inbox-recorded", no_session_min=0, window_min=0, review_min=0)
        statuses = {}
        at = {1: lambda: self.coordinator_task_ended("Posted to a gone inbox"),
              30: lambda: statuses.setdefault("trying", self.hansa_out("status")),
              70: lambda: statuses.setdefault("failed", self.hansa_out("status")),
              200: lambda: statuses.setdefault("posted", self.hansa_out("status"))}
        self.follow_with_refusing_inbox(240, lambda t: t >= 150, at=at,
                                        error=lambda: FileNotFoundError(2, "No such file or directory"))
        self.assertIn("hansa posts to: pid 4242 (desk-test)", statuses["trying"])
        self.assertNotIn("is gone (no such file)", statuses["trying"])
        self.assertNotIn("inbox refuses posts", statuses["trying"])
        self.assertRegex(statuses["failed"], r"its inbox fake-inbox is gone \(no such file\) for \d+ min")
        self.assertNotIn("inbox refuses posts", statuses["failed"])
        self.assertIn("hansa posts to: pid 4242 (desk-test)", statuses["posted"])
        self.assertNotIn("is gone (no such file)", statuses["posted"])  # posted since: the warning went
        self.assertEqual(self.coordinator_alerts(), [])

    def test_a_refused_inbox_keeps_the_generic_way_until_its_path_is_gone(self):
        # Row 4: a socket that exists but refuses posts keeps the generic behavior: quiet below the alert's minutes,
        # and hansa notify on with the same socket does not replace its follower. Once the path itself is gone,
        # status says so at once, below those minutes too.
        self.coordinator_desk("inbox-refused-gone", no_session_min=10, window_min=0, review_min=0)
        p, _ = self.session()
        sess = {"pid": p.pid, "start": notify.proc_start(p.pid)}
        key = notify.key_of(sess)
        gone, statuses, said = [False], {}, []

        def error():
            return (FileNotFoundError(2, "No such file or directory") if gone[0]
                    else ConnectionRefusedError("test inbox refuses posts"))

        at = {1: lambda: self.coordinator_task_ended("Waiting in the refused inbox"),
              200: lambda: statuses.setdefault("refused", self.hansa_out("status")),
              201: lambda: said.append(self.hansa_out("notify", "on")),
              210: lambda: gone.__setitem__(0, True),
              330: lambda: statuses.setdefault("gone", self.hansa_out("status"))}
        with self.in_session(p, "fake-inbox"):  # the helper's inbox is the one it posts to
            self.follow_with_refusing_inbox(400, lambda t: t >= 360, at=at, sess=sess, error=error)
        self.assertIn("already notifies this session", said[0])
        self.assertEqual(notify.read_json(notify.private_dir(self.desk) / f"{key}.state.json")["socket"], "fake-inbox")
        self.assertNotIn("inbox refuses posts", statuses["refused"])  # below the 10 minutes: quiet, as before
        self.assertNotIn("is gone (no such file)", statuses["refused"])
        self.assertRegex(statuses["gone"], r"its inbox fake-inbox is gone \(no such file\) for \d+ min")
        self.assertIn("next: hansa notify on, from that session", statuses["gone"])
        self.assertNotIn("inbox refuses posts", statuses["gone"])
        self.assertEqual(self.coordinator_alerts(), [])

    def test_notify_on_moves_a_gone_inbox_and_clears_the_status_warning(self):
        # Row 5: hansa notify on run from the session with its new inbox replaces the follower of the old one; the
        # new follower first posts what the old could not, and status stops saying the inbox is gone.
        self.coordinator_desk("inbox-moved", command=False)
        a, sa = self.session()
        new = sa.replace(".sock", "-restarted.sock")
        sess = {"pid": a.pid, "start": notify.proc_start(a.pid)}
        key = notify.key_of(sess)
        old, _ = self.session()  # the follower of the old inbox: a process hansa notify on can stop
        write_json(notify.private_dir(self.desk) / f"{key}.state.json",
                   {"pid": old.pid, "start": notify.proc_start(old.pid), "nonce": "old", "session": sess,
                    "socket": sa, "since": time.time() - 700})
        pos = notify.log_end(self.desk)
        notify._write_record(self.desk, key, {
            "key": key, "session": sess, "name": "desk-test", "socket": sa, "uid": os.getuid(), "pos": pos,
            "seen": time.time(), "ended": None, "follower": {"pid": old.pid, "start": notify.proc_start(old.pid)},
            "last_post": {"at": time.time() - 400, "text": "could not post: no such file", "failed": True,
                          "since": time.time() - 700, "gone": True},
            "coordinator": {}})
        tid = self.coordinator_task_ended("Missed while the inbox was gone")
        before = self.hansa_out("status")
        self.assertIn(f"hansa posts to: pid {a.pid} (desk-test)", before)
        self.assertRegex(before, rf"its inbox {re.escape(sa)} is gone \(no such file\) for 11 min")
        self.assertIn("next: hansa notify on, from that session", before)
        threading.Thread(target=old.wait, daemon=True).start()  # reaped when its SIGTERM comes, so alive() says gone
        with self.in_session(a, new):
            said = self.hansa_out("notify", "on")
        self.assertIn(f"earlier inbox, {sa}, which it no longer has", said)
        self.assertIn(f"it posts to {new} now", said)
        self.assertIn("what the earlier one could not post", said)
        self.assertIn(f"- {tid} done: Missed while the inbox was gone",
                      self.soon(lambda: [x for x in self.posts(new) if tid in x], timeout=60)[0])
        after = self.hansa_out("status")
        self.assertIn(f"hansa posts to: pid {a.pid} ", after)
        self.assertNotIn("is gone (no such file)", after)

    def test_several_followers_share_one_review_stretch_as_tasks_join(self):
        self.coordinator_desk("review-followers", window_min=0, review_min=3)
        self.agents_say({"4242": "idle", "4343": "idle"})
        self.follow_on_a_clock(12, also=[4343], at={
            0.5: lambda: [self.coordinator_task_ended("First"), self.coordinator_task_ended("Second")],
            5: lambda: self.coordinator_task_ended("Third")})
        alerts = self.coordinator_alerts()
        self.assertEqual(len(alerts), 1, alerts)
        self.assertIn("2 tasks", alerts[0])

    def test_the_review_status_line_holds_only_while_the_session_is_idle(self):
        self.coordinator_desk("review-status", window_min=0, review_min=3)
        self.agents_say({"4242": "idle"})
        shown = {}
        self.follow_on_a_clock(10, at={0.5: lambda: self.coordinator_task_ended("Add a"),
                                       5: lambda: shown.__setitem__("idle", self.hansa_out("status")),
                                       6: lambda: self.agents_say({"4242": "busy"}),
                                       8.5: lambda: shown.__setitem__("busy", self.hansa_out("status"))})
        self.assertEqual(len(self.coordinator_alerts()), 1)
        line = "waiting for review while the coordinator's session pid 4242 (desk-4242) is idle: t0001"
        self.assertIn(line, shown["idle"])
        self.assertNotIn(line, shown["busy"])

    def test_a_task_does_not_wait_for_review_while_a_verification_the_coordinator_ordered_runs(self):
        self.coordinator_desk("review-verify", window_min=0, review_min=3)
        self.agents_say({"4242": "idle"})
        tids, before = [], []

        def verify():  # as hansa verify leaves it
            vid = self.desk.new_task("Verify t0001", kind="verify", parent=tids[0], lane="a", title="Verify t0001")
            self.desk.update(tids[0], verify=vid)
            tids.append(vid)
            self.assertFalse(notify.waits_review(self.desk, tids[0]))

        def verdict():
            self.desk.update(tids[1], state="done", verdict="holds", finished=time.time())
            self.desk.event("task_finished", task=tids[1], state="done")
        log = self.follow_on_a_clock(12, at={0.5: lambda: tids.append(self.coordinator_task_ended("Add a")), 1: verify,
                                             6: lambda: before.append(list(self.coordinator_alerts())), 7: verdict})[0]
        self.assertEqual(before, [[]], log)
        alerts = self.coordinator_alerts()  # once the verdict is in, it waits for review again
        self.assertEqual(len(alerts), 1, (alerts, log))
        self.assertIn("is idle while t0001 has waited for review for 3 min", alerts[0])

    # -- the coordinator's turns end with API errors (notify.Turns) --------------------------------------------------
    def test_turns_a_failure_that_waiting_may_cure_is_posted_again_at_2_10_and_30_minutes_at_most_3_times(self):
        for error in notify.TURN_WAIT:
            with self.subTest(error=error):
                turns = self.turns_after_a_post()
                fail = lambda m, n: self.turn(self.T0 + m * 60, error=error, since=self.T0, last_ok=self.T0 - 200,
                                              fails=n)
                self.assertEqual(self.at_minutes(turns, fail(0, 1), [0, 1, 1.9], turn_min=0), [])
                repost, _ = turns.tick(self.T0 + 120, fail(0, 1), "idle", self.T0 + 110, 0)
                self.assertEqual((repost["why"], repost["error"], repost["at"], repost["lines"], repost["go_on"]),
                                 ("wait", error, self.T0, ["t0001 done: Add a"], False))
                turns.went(self.T0 + 121, "wait")
                # one per failed turn: the same failure is not posted again, however long it stays the last
                self.assertEqual(self.at_minutes(turns, fail(0, 1), [3, 10, 30, 60], turn_min=0), [])
                self.assertEqual(self.at_minutes(turns, fail(3, 2), [4, 9, 10, 11], turn_min=0), [(10, "wait", [])])
                self.assertEqual(self.at_minutes(turns, fail(11, 3), [12, 29, 30, 31], turn_min=0), [(30, "wait", [])])
                # the fourth failure, and later ones: no more reposts in this stretch; turn_min 0: no alert
                self.assertEqual(self.at_minutes(turns, fail(31, 4), [32, 60, 600], turn_min=0), [])
                self.assertEqual(self.at_minutes(turns, fail(601, 5), [602, 1200], turn_min=0), [])
                self.assertEqual(turns.reposts, 3)

    def test_turns_nothing_unhandled_is_not_posted_again(self):
        turns = notify.Turns()
        turns.tick(self.T0 - 200, self.turn(self.T0 - 200, ok=True), "idle", self.T0 - 200, 30)
        turns.posted_lines(self.T0 - 300, [("x", "old line")])  # posted before the ok turn: handled
        turns.tick(self.T0 - 100, self.turn(self.T0 - 100, ok=True), "idle", self.T0 - 100, 30)
        self.assertEqual(turns.unhandled, {})
        turns.posted = self.T0 - 50  # posted, then handled: the failure is still hansa's turn
        self.assertEqual(self.at_minutes(turns, self.turn(self.T0, last_ok=self.T0 - 100), [2, 10, 30], turn_min=0),
                         [])

    def test_turns_a_failure_of_a_turn_the_principal_started_is_not_posted_again(self):
        for error in ("overloaded", "rate_limit", notify.TURN_LONG, "billing_error"):
            with self.subTest(error=error):
                turns = self.turns_after_a_post(posted=-300)  # the last post came before the turn before ended
                rec = self.turn(self.T0, error=error, last_ok=self.T0 - 200)
                self.assertEqual(self.at_minutes(turns, rec, [0.1, 2, 10, 29.9]), [])
                self.assertEqual(self.at_minutes(turns, rec, [30, 31]), [(30, None, ["turn"])])
                turns = self.turns_after_a_post(posted=-300)  # an ok turn within turn_min: none
                self.assertEqual(self.at_minutes(turns, rec, [0.1, 2, 10]), [])
                self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 900, ok=True), [16, 30, 60]), [])
        with self.subTest("a later failure in that stretch, of a turn hansa started, is posted again"):
            turns = self.turns_after_a_post(posted=-300)
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0, last_ok=self.T0 - 200), [1]), [])
            turns.posted_lines(self.T0 + 90, [("y", "t0002 done: Add b")])
            rec = self.turn(self.T0 + 100, since=self.T0, fails=2)
            self.assertEqual(self.at_minutes(turns, rec, [2, 3], turn_min=0), [(2, "wait", [])])

    def test_turns_a_failure_of_the_principals_own_request_is_said_as_such_without_minutes_counting(self):
        from hansa import alert
        turns = self.turns_after_a_post(posted=-300)  # nothing posted since the turn before: the principal's turn
        rec = self.turn(self.T0, last_ok=self.T0 - 200)
        self.assertEqual(self.at_minutes(turns, rec, [1, 29]), [])
        _, cases = turns.tick(self.T0 + 30 * 60, rec, "idle", self.T0 + 30 * 60 - 10, 30)
        [(case, fields)] = cases  # the principal's rule: the alert after 30 minutes stays
        self.assertEqual(case, "turn")
        at, later = time.strftime("%H:%M", time.localtime(self.T0)), self.T0 + 2 * 86400
        who = "pid 4242 (desk-4242)"
        text, zh = alert.turn_text(fields, who, who, self.T0 + 30 * 60)
        said = f"the principal's own request ended with an API error (overloaded) at {at} and was not done"
        self.assertIn(f"the coordinator's session {who}: {said}", text)
        self.assertIn("type it again in that session", text)
        self.assertNotIn("cannot work", text)
        self.assertNotIn(" min", text)
        self.assertIn(f"{at} 因 API 错误（overloaded）结束，没有完成", zh)
        self.assertNotIn("分钟", zh)
        self.assertEqual(self.at_minutes(turns, rec, [60, 2 * 1440]), [])
        line = alert.turn_line(turns.holds(), who, later, True)
        self.assertIn(f"the coordinator's session {who}: {said}", line)
        self.assertIn("type it again", line)
        self.assertNotIn("2880", line)
        self.assertNotIn(" min", line)
        turns.tick(later + 60, self.turn(later + 30, ok=True), "idle", later + 50, 30)  # the next turn ends well
        self.assertEqual(alert.turn_line(turns.holds(), who, later + 60, True), "")

    def test_turns_a_due_repost_waits_while_the_session_is_busy_or_waiting(self):
        for status in ("busy", "waiting", "shell", ""):
            with self.subTest(status=status):
                turns = self.turns_after_a_post()
                rec = self.turn(self.T0, last_ok=self.T0 - 200)
                self.assertEqual(self.at_minutes(turns, rec, [2, 5, 9], status=status, turn_min=0), [])
                self.assertEqual(self.at_minutes(turns, rec, [9.5], turn_min=0), [(9.5, "wait", [])])
        turns = self.turns_after_a_post()  # idle, but as seen before the failure: not yet
        repost, _ = turns.tick(self.T0 + 120, self.turn(self.T0, last_ok=self.T0 - 200), "idle", self.T0 - 5, 0)
        self.assertIsNone(repost)
        self.assertTrue(turns.wants())  # so the Watch looks the status up

    def test_turns_without_a_record_know_nothing_and_do_nothing(self):
        turns = self.turns_after_a_post()
        for rec in (None, {}, [], "x", {"ok": False}, {"at": "soon", "ok": False}):
            self.assertEqual(turns.tick(self.T0 + 3600, rec, "idle", self.T0 + 3590, 1), (None, []))
        self.assertFalse(turns.wants())
        self.assertEqual(len(turns.unhandled), 1)

    def test_status_says_while_the_coordinators_turns_keep_failing_and_not_after_an_ok_turn(self):
        from hansa import alert
        self.coordinator_desk("turn-status", no_session_min=0, window_min=0, review_min=0, turn_min=30)
        self.agents_say({"4242": "idle"})
        t0 = float(int(time.time()))
        record = self.desk.state_dir / "coordinator-turns" / "4242.json"
        seen = {}

        def write(rec):
            record.parent.mkdir(exist_ok=True)
            write_json(record, rec)

        def look(at):
            return lambda: seen.__setitem__(at, [x for x in alert.coordinator_lines(self.desk, self.desk.settings())
                                                 if "API error" in x])
        self.follow_on_a_clock(9, start=t0, at={
            0.2: lambda: self.coordinator_task_ended("Add a"), 1: lambda: write(self.turn(t0 + 60, last_ok=t0 - 100)),
            1.5: look("before"), 4: look("during"), 6: lambda: write(self.turn(t0 + 350, ok=True)), 8: look("after")})
        since = time.strftime("%H:%M", time.localtime(t0 + 60))
        [line] = seen["during"]
        self.assertIn(f"the coordinator's session pid 4242 (desk-4242): its turns end with an API error (overloaded) "
                      f"since {since}", line)
        self.assertIn("hansa posted again what waits 1 time(s)", line)
        self.assertIn("the principal is not alerted yet", line)
        self.assertEqual(len(seen["before"]), 1)
        self.assertIn("0 time(s)", seen["before"][0])
        self.assertEqual(seen["after"], [], "a turn ended normally: no such line")
        # as hansa status shows it, with the alert told, or off
        rec = {"session": dict(self.WATCHED), "name": "desk-4242",
               "coordinator": {"turn": {"error": "billing_error", "since": t0, "reposts": 0, "told": t0 + 5}}}
        with unittest.mock.patch.object(notify, "live_records", return_value=[rec]):
            text = views.status_text(views.status(self.desk))
            self.assertIn("its turns end with an API error (billing_error) since "
                          f"{time.strftime('%H:%M', time.localtime(t0))}", text)
            self.assertIn("the principal was alerted at " + time.strftime("%H:%M", time.localtime(t0 + 5)), text)
            self.assertEqual(self.page_save(lambda s: s["coordinator_alert"].update(turn_min=0)),
                             {"ok": True, "problems": []})
            rec["coordinator"]["turn"]["told"] = 0.0
            self.assertIn("the principal is not alerted: turn alerts are off",
                          views.status_text(views.status(self.desk)))
            rec["coordinator"] = {}
            self.assertNotIn("API error", views.status_text(views.status(self.desk)))

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------

    def test_turn_advice_covers_every_error_a_turn_can_end_with(self):
        from hansa import alert
        self.assertEqual(set(alert.TURN_ADVICE), set(up.TURN_ERRORS))
        fix = (*notify.TURN_PRINCIPAL, notify.TURN_LOGIN)
        for error in up.TURN_ERRORS:
            with self.subTest(error=error):
                en, zh = alert.TURN_ADVICE[error]
                if error in fix:
                    self.assertNotIn("hansa tries again", en)
                else:
                    self.assertIn("hansa tries again", en)
                    self.assertIn("会再试", zh)
        for error, en, zh in (("billing_error", "add credit", "充值"), ("authentication_failed", "log in again", "重新登录"),
                              ("account_on_hold", "the account is on hold", "账号被暂停"),
                              ("model_not_found", "/model", "/model"), ("verification_required", "verif", "验证")):
            with self.subTest(error=error):
                text, text_zh = alert.turn_text({"error": error, "since": time.time() - 60, "count": 1}, "pid 1",
                                                "pid 1", time.time())
                self.assertIn(en, text)
                self.assertIn(zh, text_zh)
