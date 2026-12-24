"""The tests of the sandbox and what workers may read (srt, hansa hide, hansa git, hansa's commit, read and write lists, a lane's env and network), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import errno
import functools
import io
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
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
from hansa import account, alert, cli, notify, up, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.desk import Desk, EFFORTS, now, public_settings, validate, write_json, write_problems  # noqa: E402
from hansa.run import Dispatcher, waiting_reason  # noqa: E402
from hansa.memory import measure as measure_memory  # noqa: E402 - the reader, before setUp replaces it
from tests.kit import setUpModule, skip_in_sandbox, NEED_SRT, keep_system_git, skip_unless_ports, until, sh, may_write, sh_out, as_home, unreadable_proc_root  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class SandboxTest(DeskCase):
    def test_task_ids_refuse_aliases_before_reading_files(self):
        for title in ("First", "Second", "Third"):
            self.desk.new_task(title)
        aliases = ("T0002", "t0003/", "../tasks/t0001", str(self.desk.tasks_dir / "t0001"),
                   "./t0001", "t0001/../t0002", "t0001\\", "t0001\n", " t0001", "t０００１", "")
        with unittest.mock.patch("hansa.desk.read_json", side_effect=AssertionError("task file was read")):
            for tid in aliases:
                with self.subTest(tid=tid):
                    with self.assertRaises(SystemExit) as e:
                        self.desk.meta(tid)
                    for part in ("no task", "lowercase t", "digits"):
                        self.assertIn(part, str(e.exception))

    def test_task_ids_are_refused_in_every_task_command(self):
        for title in ("First", "Second", "Third"):
            self.desk.new_task(title, lane="a")
        self.hansa("goal", "add", "Work")
        commands = [("show",), ("diff",), ("merge",), ("verify",), ("retry",), ("cancel",), ("close",),
                    ("wait",), ("explain", "task"), ("goal", "tie", "g1")]
        before = self.desk.events_path.read_bytes()
        for tid in ("T0002", "t0003/", "../tasks/t0001", " t0001", "t0001 ", "t0001\n", "t０００１"):
            cases = [(*cmd, tid) for cmd in commands]
            cases += [("show", tid, flag) for flag in
                      ("--full", "--report", "--check", "--check-log", "--merge-check-log")]
            cases += [("add", "Later", "--lane", "a", "--after", tid),
                      ("decide", "Choice", "--why", "Requested", "--task", tid)]
            for args in cases:
                with self.subTest(args=args):
                    refused = self.refused(*args)
                    self.assertIn("no task", refused)
                    self.assertIn("lowercase t", refused)
                    self.assertEqual(self.desk.events_path.read_bytes(), before)
        self.assertEqual(len(self.desk.tasks()), 3)

    def test_a_refused_oom_score_write_still_executes_the_command(self):
        from hansa import run, run_processes
        script = run.OOM_SCRIPT.replace("/proc/self/oom_score_adj", str(self.tmp / "missing" / "oom_score_adj"))
        with unittest.mock.patch.object(account, "LINUX", True), \
                unittest.mock.patch.object(run_processes, "OOM_SCRIPT", script):
            argv = run.with_oom_score([sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(7)",
                                       "an argument with spaces; $still_literal"])
        self.assertEqual(argv[:4], ["/bin/sh", "-c", script, "hansa-oom"])
        result = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, "an argument with spaces; $still_literal\n")
        self.assertEqual(result.stderr, "")

    @unittest.skipUnless(sys.platform.startswith("linux"), "oom_score_adj is Linux only")
    def test_a_linux_worker_reads_its_own_oom_score_as_500(self):
        # Probe in a child, independently of hansa's wrapper, without changing the suite's score.
        probe = subprocess.run([sys.executable, "-c", textwrap.dedent('''\
            import sys
            try:
                with open("/proc/self/oom_score_adj", "w") as f:
                    f.write("500\\n")
            except OSError as e:
                print(e)
                sys.exit(1)
            ''')], capture_output=True, text=True)
        if probe.returncode == 1:
            self.skipTest(f"writing /proc/self/oom_score_adj is refused here: {probe.stdout.strip()}")
        self.assertEqual(probe.returncode, 0, probe.stderr)
        parent_score = Path("/proc/self/oom_score_adj").read_text()
        if int(parent_score) >= 500:  # a worker inherits it: 500 would show without hansa's wrapper
            self.skipTest(f"the suite itself already runs at oom_score_adj {parent_score.strip()}, as in a lane's check")
        fake = self.tmp / "claude"
        fake.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''\
            import json, sys
            sys.stdin.read()
            with open("/proc/self/oom_score_adj") as f:
                score = int(f.read())
            print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                              "result": str(score)}))
            '''))
        tid = self.desk.new_task("Read the worker's OOM score")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual((self.desk.tasks_dir / tid / "result.md").read_text().strip(), "500")
        self.assertEqual(Path("/proc/self/oom_score_adj").read_text(), parent_score)

    def test_named_file_inputs_refuse_fifos(self):
        pipe = self.tmp / "named-pipe"
        os.mkfifo(pipe)
        bin_ = Path(__file__).resolve().parent.parent / "bin" / "hansa"
        before = (self.desk.tasks(), self.desk.events_path.read_bytes())
        for args in (["--file", str(pipe)], ["Check the greeting", "--attach", str(pipe)]):
            with self.subTest(args=args):
                r = subprocess.run([bin_, "--desk", self.desk.root, "add", *args], capture_output=True,
                                   text=True, timeout=15)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(r.stdout, "")
                self.assertEqual(len(r.stderr.splitlines()), 1, r.stderr)
                self.assertIn("not a regular file", r.stderr)
                self.assertEqual((self.desk.tasks(), self.desk.events_path.read_bytes()), before)

    def test_named_file_inputs_refuse_replacements_at_open(self):
        source = self.tmp / "source.txt"
        replacement = self.tmp / "other.txt"
        replacement.write_text("Other text\n")
        original_open = os.open
        for option, args in (("--file", ["add"]), ("--attach", ["add", "Read the log"])):
            for kind in ("fifo", "symlink", "regular file"):
                with self.subTest(option=option, kind=kind):
                    source.unlink(missing_ok=True)
                    source.write_text("Original text\n")
                    saved = self.tmp / "saved.txt"

                    def open_replacement(path, flags, *pos, **kw):
                        if Path(path).name == source.name:
                            source.replace(saved)
                            if kind == "fifo":
                                self.assertTrue(flags & os.O_NONBLOCK)
                                os.mkfifo(source)
                            elif kind == "symlink":
                                self.assertTrue(flags & os.O_NOFOLLOW)
                                source.symlink_to(replacement)
                            else:
                                source.write_text("Replacement text\n")
                        return original_open(path, flags, *pos, **kw)

                    with unittest.mock.patch.object(os, "open", side_effect=open_replacement):
                        with self.assertRaises(SystemExit) as e:
                            self.hansa(*args, option, str(source))
                    self.assertIn("not a regular file" if kind == "fifo" else "changed before it could be read",
                                  str(e.exception.code))
                    self.assertEqual(self.desk.tasks(), [])

    def test_named_file_inputs_refuse_a_replaced_parent_link(self):
        original = self.tmp / "source"
        original.mkdir()
        source = original / "text.txt"
        source.write_text("Original text\n")
        moved = self.tmp / "moved"
        original_open = os.open

        def open_parent(path, flags, *pos, **kw):
            if Path(path).name == original.name:
                original.rename(moved)
                original.symlink_to(moved, target_is_directory=True)
            return original_open(path, flags, *pos, **kw)

        for args in (["--file", str(source)], ["Read the log", "--attach", str(source)]):
            with self.subTest(args=args), unittest.mock.patch.object(os, "open", side_effect=open_parent):
                with self.assertRaises(SystemExit) as e:
                    self.hansa("add", *args)
                self.assertIn("changed before it could be read", str(e.exception.code))
                self.assertEqual(self.desk.tasks(), [])
                original.unlink()
                moved.rename(original)

    def test_named_file_inputs_read_the_checked_descriptor(self):
        from hansa import attach
        text = self.tmp / "text.md"
        text.write_text("Check the greeting.\n")
        log = self.tmp / "log.txt"
        log.write_bytes(b"original log\n")
        replacement = self.tmp / "other.txt"
        replacement.write_text("Other text\n")
        inputs = {text.resolve(), log.resolve()}
        inodes = {(st.st_dev, st.st_ino) for st in (path.stat() for path in inputs)}
        read_problem, original_read = attach.read_problem, os.read

        def checked(desk, path, *args):
            problem = read_problem(desk, path, *args)
            if path in inputs:
                path.unlink()
                path.symlink_to(replacement)
            return problem

        def partial_read(fd, count):
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) in inodes:
                count = min(count, 4)
            return original_read(fd, count)

        with unittest.mock.patch.object(attach, "read_problem", side_effect=checked), \
                unittest.mock.patch.object(os, "read", side_effect=partial_read):
            self.hansa("add", "--file", str(text), "--attach", str(log))

        self.assertTrue(text.is_symlink() and log.is_symlink())
        self.assertEqual((self.desk.tasks_dir / "t0001" / "task.md").read_text(), "Check the greeting.\n")
        self.assertEqual((self.desk.attachment_dir("t0001") / log.name).read_bytes(), b"original log\n")

    # -- pictures a run leaves for the principal (hansa/pictures.py) ---------------------------------------------
    def test_a_blocked_run_neither_reads_nor_keeps_a_large_file_or_a_named_pipe(self):
        from hansa import pictures

        def fill(folder):
            with open(folder / "big.png", "wb") as f:
                f.write(self.PNG)
                f.truncate(50 * 1024 * 1024)
            os.mkfifo(folder / "pipe.png")
            (folder / "fine.png").write_bytes(self.PNG)
        opened = []
        real_read = pictures._read
        with unittest.mock.patch.object(pictures, "_read", lambda d, n, st: opened.append(n) or real_read(d, n, st)):
            m, kept, _ = self.block_picture_run(fill)
        self.assertEqual(opened, ["fine.png"])
        self.assertEqual([p.name for p in kept.iterdir()], ["fine.png"])
        self.assertEqual(m["blocked"]["note"], "pictures left out: too large: 1 file, not a plain file: 1 file")

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_show_gives_the_text_hansa_read_queued_running_and_finished(self):
        f = self.tmp / "task.md"
        f.write_text("Add hello.txt\n" + "".join(f"line {i}\n" for i in range(2, 13)))
        self.hansa("add", "--file", str(f))
        f.write_text("Edited after it was queued\n")  # read when it was queued: this changes nothing
        tid = "t0001"
        cut = f"  (9 more lines; the whole text: hansa show {tid} --full)"
        for state in ("queued", "running"):
            if state == "running":
                self.desk.update(tid, state="running", phase="starting", started=now())
            shown = self.hansa("show", tid)
            self.assertIn("text (as hansa read it when it was queued", shown)
            self.assertIn("\n  Add hello.txt\n  line 2\n", shown)
            self.assertIn("\n  line 3\n" + cut + "\n", shown)
            self.assertNotIn("line 4", shown)  # not the whole text each time: enough to know the task
            self.assertNotIn("Edited", shown)
            self.assertIn("  line 12\n", self.hansa("show", tid, "--full"))
            self.assertEqual(self.hansa("show", tid, "--report").strip(), f"(no report: {tid} is {state})")
        self.desk.update(tid, state="queued", phase="", started=None)
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        report = "".join(f"said {i}\n" for i in range(70))
        (self.desk.tasks_dir / tid / "result.md").write_text(report)
        shown = self.hansa("show", tid)
        self.assertIn("\n  Add hello.txt\n", shown)
        self.assertIn(cut, shown)
        self.assertIn("  said 0\n", shown)
        self.assertIn("  said 69\n", shown)  # the report whole: it is what show is run for
        self.assertNotIn("more lines; the whole report", shown)
        self.assertNotIn(str(self.desk.tasks_dir), shown)
        full = self.hansa("show", tid, "--full")
        self.assertIn("  line 12\n", full)
        self.assertIn("  said 69\n", full)
        self.assertNotIn("more lines", full)
        self.assertEqual(self.hansa("show", tid, "--report").strip(), report.strip())  # the report and nothing else
        long = "".join(f"said {i}\n" for i in range(views.REPORT_LINES + 5))
        (self.desk.tasks_dir / tid / "result.md").write_text(long)
        shown = self.hansa("show", tid)
        self.assertIn(f"  ... 5 more lines; the whole report: hansa show {tid} --report", shown)
        self.assertNotIn(f"said {views.REPORT_LINES}\n", shown)
        self.assertEqual(self.hansa("show", tid, "--report").strip(), long.strip())
        wide = "".join("x" * 1000 + f" {i}\n" for i in range(60))  # few lines, but too long to show whole
        (self.desk.tasks_dir / tid / "result.md").write_text(wide)
        shown = self.hansa("show", tid)
        self.assertIn(f"more lines; the whole report: hansa show {tid} --report", shown)
        self.assertLess(len(shown), views.REPORT_CHARS + 5000)
        self.assertEqual(self.hansa("show", tid, "--report").strip(), wide.strip())
        one = "y" * 50000  # one line alone longer than the limit: cut there too
        (self.desk.tasks_dir / tid / "result.md").write_text(one + "\n")
        shown = self.hansa("show", tid)
        self.assertIn("  " + "y" * views.REPORT_CHARS + "\n", shown)
        self.assertNotIn("y" * (views.REPORT_CHARS + 1), shown)
        self.assertIn(f"  ... {50000 - views.REPORT_CHARS} more characters of this line; the whole report: "
                      f"hansa show {tid} --report", shown)
        self.assertEqual(self.hansa("show", tid, "--report").strip(), one)
        (self.desk.tasks_dir / tid / "result.md").write_text(f"first\nsecond\n{one}\nfourth\n")
        shown = self.hansa("show", tid)
        self.assertIn("  first\n  second\n  yyy", shown)
        self.assertNotIn("fourth", shown)
        kept = views.REPORT_CHARS - len("first\nsecond\n")
        self.assertIn("  " + "y" * kept + "\n", shown)
        self.assertNotIn("y" * (kept + 1), shown)
        self.assertIn(f"  ... {50000 - kept} more characters of this line and 1 more line; the whole report: "
                      f"hansa show {tid} --report", shown)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["add", "--help"])
        self.assertIn("It is read when the task is queued", " ".join(out.getvalue().split()))

    def test_hansas_commit_leaves_out_the_claude_folder_a_sandbox_left(self):
        from hansa import run
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SANDBOX_LEFT": "1", "FAKE_WRITE": "worker's own", "FAKE_WRITE_FILE": "notes.md"}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["files"]), ("done", ["hello.txt", "notes.md"]), m)
        wt = Path(m["worktree"])
        self.assertTrue((wt / ".claude" / ".cc-writes").exists())  # left where it was, uncommitted
        self.assertTrue((wt / ".bashrc").exists())
        run.commit_work(self.desk, wt, "nothing but placeholders", f"task/{m['id']}")  # with only those there, nothing to commit
        self.assertEqual(self.git_out("rev-parse", "HEAD", cwd=wt), m["head"])
        (wt / ".gitconfig").write_text("[user]\n")
        with self.assertRaisesRegex(run.SandboxPathChanged, r"\.gitconfig"):
            run.commit_work(self.desk, wt, "protected", f"task/{m['id']}")
        self.assertEqual(self.git_out("rev-parse", "HEAD", cwd=wt), m["head"])
        (wt / ".gitconfig").write_text("")
        (wt / "sub").mkdir()
        (wt / "sub" / ".bashrc").write_text("")
        run.commit_work(self.desk, wt, "a real one", f"task/{m['id']}")
        self.assertEqual(sorted(self.git_out("show", "--name-only", "--format=", "HEAD", cwd=wt).split()),
                         ["sub/.bashrc"])
        for text in (run.PROTOCOL, run.VERIFY_PROTOCOL):  # workers are told of those under .claude/, and to leave them
            flat = " ".join(text.split())
            self.assertIn(".claude/", flat)
            self.assertIn("hansa never commits them", flat)
            for name in run.SANDBOX_PLACEHOLDERS:  # git in the sandbox does not list these (LINUX_PRELUDE)
                self.assertNotIn(name, flat)

    def test_worker_instructions_name_every_project_settings_folder_hansa_refuses(self):
        from hansa import run
        flat = " ".join(run.PROTOCOL.split())
        for name in run.PROJECT_SETTINGS_NAMES:  # the sentence cannot drift from the rule
            self.assertIn(f"`{name}`", flat)
        self.assertIn("do not change such paths", flat)

    def test_hansas_commit_refuses_protected_blobs_in_the_index(self):
        from hansa import run
        paths = [".claude/settings.json", ".mcp.json", ".vscode/settings.json", ".Claude/Settings.json"]
        paths += [p for p in run.SANDBOX_PROTECTED_PATHS if p not in paths]
        for kind in ("task",):
            for path in paths:
                with self.subTest(kind=kind, path=path):
                    tid, wt, base = self.protected_worktree()
                    blob = self.stage_protected_blob(wt, path)
                    self.assert_protected_finish(tid, wt, base, [path])
                    self.assertEqual(self.git_out("rev-parse", f":{path}", cwd=wt), blob)

    def test_hansas_commit_refuses_protected_deletions_and_renames_in_the_index(self):
        for path, rename in ((".gitmodules", False), (".claude/agents/x.md", True)):
            with self.subTest(path=path):
                # The principal adds a tracked file to the base outside a task.
                target = self.repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("tracked content\n")
                sh("git", "add", "--", path, cwd=self.repo)
                sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal", cwd=self.repo)
                tid, wt, base = self.protected_worktree()
                (wt / ".gitignore").write_text(path + "\n")
                blob = self.git_out("rev-parse", f"HEAD:{path}", cwd=wt)
                sh("git", "rm", "--cached", "--", path, cwd=wt)
                if rename:
                    sh("git", "update-index", "--add", "--cacheinfo", f"100644,{blob},docs/x.md", cwd=wt)
                    sh("git", "update-index", "--skip-worktree", "--", "docs/x.md", cwd=wt)
                    self.assertIn("R100", self.git_out("diff", "--cached", "--name-status", "-M", cwd=wt))
                self.assert_protected_finish(tid, wt, base, [path])
                self.assertTrue((wt / path).is_file())
                self.assertIn(path, self.git_out("diff", "--cached", "--name-only", "--no-renames", cwd=wt))

    def test_hansas_commit_refuses_project_settings_changes_at_any_depth(self):
        added = ("sub/.claude/settings.json", "a/b/.Codex/config.toml", ".agents/skills/x.md",
                 ".codex/config.toml", "leaf/.claude", "leaf/.Codex", "leaf/.AGENTS")
        tracked = {change: f"{change}/.Codex/config.toml" for change in ("modified", "deleted", "mode", "emptied")}
        for path in tracked.values():
            target = self.repo / path
            target.parent.mkdir(parents=True)
            target.write_text("principal settings\n")
        sh("git", "add", "-A", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal settings", cwd=self.repo)
        for change in ("added", "symlink", *tracked):
            with self.subTest(change=change):
                tid, wt, base = self.protected_worktree()
                paths = added if change in ("added", "symlink") else [tracked[change]]
                for path in paths:
                    target = wt / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if change == "symlink":
                        target.symlink_to("missing-target")
                    elif change == "deleted":
                        target.unlink()
                    elif change == "mode":
                        sh("git", "config", "core.filemode", "true", cwd=wt)
                        target.chmod(0o755)
                    else:
                        target.write_text("" if change == "emptied" else "worker settings\n")
                self.assert_protected_finish(tid, wt, base, paths)
                staged = self.git_out("diff", "--cached", "--name-only", "--no-renames", cwd=wt).splitlines()
                self.assertTrue(set(paths).issubset(staged))
        # A tracked top-level file emptied by a worker is not a sandbox placeholder.
        for path in (".codex", ".agents"):
            (self.repo / path).write_text("principal settings\n")
        sh("git", "add", "-A", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal settings files", cwd=self.repo)
        tid, wt, base = self.protected_worktree()
        for path in (".codex", ".agents"):
            (wt / path).write_text("")
        self.assert_protected_finish(tid, wt, base, [".codex", ".agents"])

    def test_hansas_commit_refuses_moves_into_and_out_of_project_settings(self):
        original = "sub/.agents/skills/x.md"
        (self.repo / original).parent.mkdir(parents=True)
        (self.repo / original).write_text("principal skill\n")
        sh("git", "add", "--", original, cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal skill", cwd=self.repo)
        for source, destination, refused in ((original, "moved.md", original),
                                              ("README.md", "a/.cLaUdE/settings.json", "a/.cLaUdE/settings.json")):
            with self.subTest(source=source, destination=destination):
                tid, wt, base = self.protected_worktree()
                (wt / destination).parent.mkdir(parents=True, exist_ok=True)
                (wt / source).rename(wt / destination)
                self.assert_protected_finish(tid, wt, base, [refused])
                staged = self.git_out("diff", "--cached", "--name-only", "--no-renames", cwd=wt).splitlines()
                self.assertTrue({source, destination}.issubset(staged))

    def test_hansas_commit_refuses_project_settings_only_in_the_index(self):
        for path in ("sub/.claude/settings.json", "a/b/.Codex/config.toml", ".agents/skills/x.md",
                     ".codex/config.toml", "leaf/.agents"):
            with self.subTest(path=path):
                tid, wt, base = self.protected_worktree()
                blob = self.stage_protected_blob(wt, path)
                self.assert_protected_finish(tid, wt, base, [path])
                self.assertEqual(self.git_out("rev-parse", f":{path}", cwd=wt), blob)
        for path in (".codex", ".agents", "sub/.claude"):
            with self.subTest(empty_link=path):
                tid, wt, base = self.protected_worktree()
                (wt / "empty.txt").write_text("")
                blob = self.git_out("hash-object", "-w", "empty.txt", cwd=wt)
                sh("git", "update-index", "--add", "--cacheinfo", f"120000,{blob},{path}", cwd=wt)
                sh("git", "update-index", "--skip-worktree", "--", path, cwd=wt)
                self.assert_protected_finish(tid, wt, base, [path])
                self.assertFalse(os.path.lexists(wt / path))

    def test_hansas_commit_refuses_nested_empty_project_settings_files(self):
        for staged in (False, True):
            for path in ("sub/.codex", "sub/.agents", "sub/.claude", "sub/.Codex/empty.toml",
                         ".codex/empty.toml", ".agents/empty.md", ".Codex", ".Agents"):
                with self.subTest(staged=staged, path=path):
                    tid, wt, base = self.protected_worktree()
                    (wt / path).parent.mkdir(parents=True, exist_ok=True)
                    (wt / path).write_text("")
                    if staged:
                        sh("git", "add", "--", path, cwd=wt)
                    self.assert_protected_finish(tid, wt, base, [path])
                    self.assertIn(path, self.git_out("ls-files", cwd=wt).splitlines())

    def test_hansas_commit_names_every_protected_path_and_refuses_link_types(self):
        tid, wt, base = self.protected_worktree()
        paths = [".idea/" + "x" * 180 + ".xml", ".vscode/" + "y" * 180 + ".json", ".claude"]
        for path in paths:
            self.stage_protected_blob(wt, path, "120000" if path == ".claude" else "100644")
        self.assert_protected_finish(tid, wt, base, paths)  # full list, even beyond 300 characters

    def test_hansas_commit_refuses_tracked_protected_changes_and_folder_to_link(self):
        path = ".claude/agents/x.md"
        target = self.repo / path
        target.parent.mkdir(parents=True)
        target.write_text("tracked\n")
        sh("git", "add", "--", path, cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal agent", cwd=self.repo)
        tid, wt, base = self.protected_worktree()
        (wt / path).write_text("")  # tracked empty files are changes, not sandbox placeholders
        self.assert_protected_finish(tid, wt, base, [path])
        tid, wt, base = self.protected_worktree()
        (wt / ".gitignore").write_text(path + "\n")
        sh("git", "rm", "--cached", "--", path, cwd=wt)
        blob = self.git_out("rev-parse", "HEAD:README.md", cwd=wt)
        sh("git", "update-index", "--add", "--cacheinfo", f"120000,{blob},.claude", cwd=wt)
        sh("git", "update-index", "--skip-worktree", "--", ".claude", cwd=wt)
        self.assert_protected_finish(tid, wt, base, [".claude", path])

    def test_hansas_commit_refuses_an_index_that_holds_other_versions_than_the_files(self):
        from hansa import run
        for flag in ("--skip-worktree", "--assume-unchanged"):
            with self.subTest(flag=flag):
                tid, wt, base = self.protected_worktree()
                older = self.git_out("rev-parse", "HEAD:README.md", cwd=wt)
                sh("git", "update-index", flag, "--", "README.md", cwd=wt)
                (wt / "README.md").write_text("newer, as the lane's check saw it\n")
                (wt / "ordinary.txt").write_text("work\n")
                before = self.git_out("rev-list", "--all", cwd=wt)
                m = run.finish(self.desk, tid, 0)
                self.assertEqual(m["state"], "failed", m)
                for part in ("README.md", "the index holds versions the files do not", "nothing was committed"):
                    self.assertIn(part, m["error"])
                self.assertNotIn("ordinary.txt", m["error"])
                self.assertEqual(self.git_out("rev-parse", f"task/{tid}"), base)
                self.assertEqual(self.git_out("rev-list", "--all", cwd=wt), before)
                self.assertEqual(self.git_out("rev-parse", ":README.md", cwd=wt), older)
                self.assertEqual((m["head"], m["commits"], m["files"]), ("", 0, []))
                # the next run there starts without the mark, and its work is committed as its files are
                tid, wt, base = self.protected_worktree()
                self.assertEqual(self.git_out("ls-files", "-v", "README.md", cwd=wt), "H README.md")
                self.assertEqual(self.git_out("show", "HEAD:README.md", cwd=wt), (wt / "README.md").read_text().strip())
                (wt / "README.md").write_text("the next run's change\n")
                m = run.finish(self.desk, tid, 0)
                self.assertEqual((m["state"], m["files"]), ("done", ["README.md"]), m)
                self.assertEqual(self.git_out("show", f"{m['head']}:README.md", cwd=wt), "the next run's change")

    def test_workers_are_told_git_stash_is_refused_and_background_work_ends_in_its_command(self):
        from hansa import run
        for text in (run.PROTOCOL, run.VERIFY_PROTOCOL):
            flat = " ".join(text.split())
            self.assertIn("`git stash` is refused, `git stash list` too, and one refused part refuses the whole "
                          "command line", flat)
            self.assertIn("`git show HEAD:path`", flat)
            self.assertIn("stop background work within the command that started it, or wait for it there", flat)
            text.format(tid="t1", lane="a", tmp="/tmp/x", long="")  # still a template with nothing else to fill

    def test_hansa_git_reads_a_lanes_repository_and_worktree_as_git_prints_them(self):
        key = "sk-test-0123456789"
        self.desk.write_key("mimo", key)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE": key}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(self.hansa_git("a", "log", "--oneline", "-1"),
                         (0, self.git_out("log", "--oneline", "-1") + "\n", ""))
        code, out, _ = self.hansa_git("a", "show", f"task/{tid}", "--", "hello.txt")
        self.assertEqual((code, out), (0, self.git_out("show", f"task/{tid}", "--", "hello.txt") + "\n"))
        code, out, _ = self.hansa_git("a", "grep", "-n", "demo")
        self.assertEqual((code, out), (0, "README.md:1:demo\n"))
        both = (f"task/{tid}:hello.txt", "main:README.md")  # several files in one call, as the card says
        code, out, _ = self.hansa_git("a", "show", *both)
        self.assertEqual((code, out), (0, self.git_out("show", *both) + "\n"))
        self.assertIn("demo\n", out)
        self.assertIn(self.git_out("show", both[0]), out)
        code, out, _ = self.hansa_git("a", "grep", "-n", "-e", "demo", "-e", "nothing-here", "main", "--", ".")
        self.assertEqual((code, out), (0, "main:README.md:1:demo\n"))  # several things at once, as the card says
        code, out, _ = self.hansa_git("a", "show", f"task/{tid}:notes.txt")  # a stored key is never shown
        self.assertEqual(code, 0)
        self.assertNotIn(key, out)
        self.assertIn("[key of mimo]", out)
        (Path(m["worktree"]) / "scratch.txt").write_text("x\n")
        for args in (("a", "--worktree", "status", "--short"), ("--worktree", "a", "status", "--short")):
            self.assertEqual(self.hansa_git(*args), (0, "?? scratch.txt\n", ""))
        self.assertEqual(self.hansa_git("a", "status", "--short"), (0, "", ""))  # the repository, not the worktree
        self.assertEqual(self.hansa_git("a", "branch", "--list", "task/*")[:2], (0, f"+ task/{tid}\n"))  # in a worktree
        self.assertEqual(self.hansa_git("a", "log", "--bogus")[0], 128)  # git's own failure, as git ends
        code, _, err = self.hansa_git("z", "log")
        self.assertIn("no lane z", err)

    def test_show_reads_large_logs_already_on_disk_bounded(self):
        check = {"ok": False, "exit": 1, "note": "", "seconds": 1, "command": "check"}
        tid = self.desk.new_task("Read saved logs", state="done", lane="a", check=check, setup_exit=1,
                                 merge_check_result={**check, "onto": "0123456789abcdef"})
        d = self.desk.tasks_dir / tid
        output = self.large_check_output()
        names = ("check.log", "setup.log", "merge-check.log")
        for name in names:
            (d / name).write_bytes(output)
        read_text = Path.read_text

        def read(path, *args, **kwargs):
            self.assertFalse(path.parent == d and path.name in names, f"read the whole {path.name}")
            return read_text(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "read_text", read):
            shown = self.hansa_out("show", tid)
            self.assertEqual(shown.count("FAIL: test_b (t.T.test_b)"), 2)
            self.assertEqual(shown.count("final line 24"), 3)
            summary = self.hansa_out("show", tid, "--check")
            self.assertEqual(summary.count("     final line 24\n"), 2)
            self.assertEqual(summary.count(f"shown lines, {len(output):,} bytes on disk)"), 2)
            for option in ("--check-log", "--merge-check-log"):
                with self.subTest(option=option):
                    shown = self.hansa_out("show", tid, option)
                    self.assertLessEqual(len(shown), 4 * 2 ** 20 + 4096)
                    self.assertIn("the cut output", shown.split("\n", 1)[0])
                    self.assertTrue(shown.endswith("final line 24\n"))
        self.assertEqual([(d / name).stat().st_size for name in names], [len(output)] * len(names))

    def test_publish_reads_outside_the_lock_and_redacts_keys_in_both_kept_ends(self):
        from hansa import run, run_records
        tid = self.desk.new_task("Run a check")
        raw = self.desk.raw_dir(tid)
        first, last = "sk-first-example-key", "sk-last-example-key"
        self.desk.write_key("claude", first)
        (raw / "check.log").write_bytes(first.encode() + b"\n" + self.large_check_output() + last.encode() + b"\n")
        read_bounded = run.read_bounded

        def read(*args, **kwargs):
            self.assertFalse(self.desk._held)
            text = read_bounded(*args, **kwargs)
            self.desk.write_key("mimo", last)
            return text

        with unittest.mock.patch.object(run_records, "read_bounded", side_effect=read) as reader:
            run.publish(self.desk, tid, "check.log")
        reader.assert_called_once()
        kept = (self.desk.tasks_dir / tid / "check.log").read_text()
        self.assertTrue(kept.startswith("[key of claude]\n") and kept.endswith("[key of mimo]\n"))
        self.assertNotIn(first, kept)
        self.assertNotIn(last, kept)

    def test_finish_reads_only_the_stderr_tail_and_keeps_a_setup_error(self):
        from hansa import run
        tid = self.desk.new_task("Run setup", lane="a", state="running", provider="claude", setup_ran=True)
        raw = self.desk.raw_dir(tid)
        log = self.desk.tasks_dir / tid / "run.err"
        error = "hansa: the lane's setup command failed (exit 9)\n"
        tail = error + "🔧" * (3000 - len(error))
        (raw / "run.err").write_bytes(b"log\n" * (2 * 2 ** 20) + tail.encode())
        real_open = Path.open
        reads = []

        def opened(path, *args, **kwargs):
            f = real_open(path, *args, **kwargs)
            if path == log:
                real_read = f.read

                def read(size=-1):
                    reads.append((size, f.tell()))
                    return real_read(size)

                f.read = read
            return f

        with unittest.mock.patch.object(Path, "open", opened):
            meta = run.finish(self.desk, tid, 9)
        [(size, offset)] = reads
        self.assertGreater(size, 0)
        self.assertLessEqual(size, 4 * 3001)
        self.assertGreater(offset, 0)
        self.assertEqual(meta["setup_exit"], 9)

    def test_init_refuses_a_missing_base_before_making_a_desk(self):
        for existing in (False, True):
            root = self.tmp / f"new-{existing}"
            if existing:  # a folder that holds only Finder's .DS_Store counts as empty
                root.mkdir()
                (root / ".DS_Store").write_text("keep me\n")
            with self.assertRaises(SystemExit) as e:
                main(["init", str(root), "--repo", str(self.repo), "--base", "does-not-exist"])
            for word in ("does-not-exist", str(self.repo), "commit", "branch", "no desk was made"):
                self.assertIn(word, str(e.exception))
            if existing:
                self.assertEqual(list(root.iterdir()), [root / ".DS_Store"])
                self.assertEqual((root / ".DS_Store").read_text(), "keep me\n")
            else:
                self.assertFalse(root.exists())

    def test_init_refuses_a_base_without_a_commit_but_keeps_valid_git_refs(self):
        root = self.tmp / "new"
        for base in ("HEAD:README.md", "HEAD^{tree}", "--help"):
            with self.assertRaises(SystemExit) as e:
                main(["init", str(root), "--repo", str(self.repo), f"--base={base}"])
            self.assertIn(base, str(e.exception))
            self.assertIn("no desk was made", str(e.exception))
            self.assertFalse(root.exists())
        self.git_out("branch", "other")
        self.git_out("tag", "start")
        for i, base in enumerate(("other", "start", self.git_out("rev-parse", "HEAD"), "HEAD")):
            with self.subTest(base=base):
                desk = init_desk(self.tmp / f"valid-{i}", str(self.repo), base=base)
                self.assertEqual(desk.settings()["lanes"]["a"]["base"], base)

    def test_lane_add_refuses_a_missing_base_before_changing_settings_or_briefs(self):
        before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
        brief = self.desk.lanes_dir / "b" / "brief.md"
        brief.parent.mkdir()
        brief.write_text("earlier standing instructions\n")
        for source in (("--repo", str(self.repo)), ("--like", "a")):
            with self.assertRaises(SystemExit) as e:
                self.hansa("lane", "add", "b", *source, "--base", "does-not-exist")
            for word in ("does-not-exist", "commit", "nothing was changed"):
                self.assertIn(word, str(e.exception))
            self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)
            self.assertEqual(list(brief.parent.iterdir()), [brief])
            self.assertEqual(brief.read_text(), "earlier standing instructions\n")
        self.git_out("branch", "other")
        from hansa import run
        for name, source in (("c", ("--repo", str(self.repo))), ("d", ("--like", "a"))):
            self.hansa("lane", "add", name, *source, "--base", "other")
            lane = self.desk.settings()["lanes"][name]
            self.assertEqual(lane["base"], "other")
            tid = self.desk.new_task("Work from other", lane=name)
            wt, base = run.prepare(self.desk, name, lane, self.desk.meta(tid))
            self.assertEqual(base, self.git_out("rev-parse", "other"))
            self.assertEqual(run.git("rev-parse", "HEAD", cwd=wt), base)

    def test_init_and_lane_add_refuse_missing_paths_inside_a_checkout(self):
        unborn = self.tmp / "unborn-parent"
        unborn.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=unborn)
        for mode in ("init", "add"):
            for i, parent in enumerate((self.repo, unborn)):
                with self.subTest(mode=mode, parent=parent):
                    name = f"{mode}-nested-{i}"
                    repo = parent / name / "project"
                    before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
                    with self.assertRaises(SystemExit) as e:
                        self.start_empty_project(mode, repo, name)
                    for words in (str(repo), "inside git checkout", str(parent.resolve())):
                        self.assertIn(words, str(e.exception))
                    self.assertFalse((parent / name).exists())
                    self.assertFalse((self.tmp / f"{name}-desk").exists())
                    self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)

    def test_init_refuses_a_folder_that_holds_something_and_names_a_command_that_works(self):
        # run in the project's own folder, init wrote over its CLAUDE.md and .claude/settings.json
        (self.repo / "CLAUDE.md").write_text("# My project rules\n")
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "settings.json").write_text('{"model":"opus"}')
        interrupted = self.tmp / "interrupted"  # an interrupted hansa init's own empty folders, no settings.json
        for d in ("tasks", "lanes", ".hansa", "notes", "secrets"):
            (interrupted / d).mkdir(parents=True)
        linked = self.tmp / "linked"
        linked.mkdir()
        (linked / "elsewhere").symlink_to(self.tmp / "nowhere")
        folders = self.tmp / "folders"
        (folders / "sub").mkdir(parents=True)
        a_file = self.tmp / "a-file"
        a_file.write_text("")
        repo = str(self.repo.resolve())
        works = shlex.join(["hansa", "init", str(self.tmp.resolve() / "repo-desk"), "--repo", repo])
        for root, said in ((self.repo, "holds .claude, .git, CLAUDE.md and 1 more"),
                           (interrupted, "holds .hansa, lanes, notes and 2 more"), (linked, "holds elsewhere:"),
                           (folders, "holds sub:"), (a_file, "is not a folder")):
            with self.subTest(root=root.name):
                before = sorted(p.name for p in root.iterdir()) if root.is_dir() else None
                code, _, _ = self.init_says("init", str(root), "--repo", str(self.repo))
                self.assertIn(said, str(code))
                self.assertIn("a desk needs a new or an empty folder of its own; no desk was made", str(code))
                self.assertIn(works, str(code))
                self.assertEqual(sorted(p.name for p in root.iterdir()) if root.is_dir() else None, before)
        self.assertEqual((self.repo / "CLAUDE.md").read_text(), "# My project rules\n")
        self.assertEqual((self.repo / ".claude" / "settings.json").read_text(), '{"model":"opus"}')
        code, out, _ = self.init_says(*shlex.split(works)[1:])  # the command it gives works
        self.assertEqual(code, 0)
        self.assertIn("desk ready", out)
        code, _, _ = self.init_says("init", str(self.repo), "--repo", str(self.repo), "--lane", "web")
        self.assertIn(shlex.join(["hansa", "init", str(self.tmp.resolve() / "repo-desk-2"), "--repo", repo,
                                  "--lane", "web"]), str(code))  # that one is taken now
        code, _, _ = self.init_says("init", str(folders))  # with no repository: beside the folder
        self.assertIn(shlex.join(["hansa", "init", str(self.tmp.resolve() / "folders-desk")]), str(code))

    def test_init_refuses_the_lane_names_lane_add_refuses_before_making_anything(self):
        new = self.tmp / "new-project"  # a repository hansa would make
        for name in ("Main", "web_app", "my lane", "../x"):
            for repo in (self.repo, new):
                with self.subTest(name=name, repo=repo.name):
                    root = self.tmp / "named"
                    code, _, _ = self.init_says("init", str(root), "--repo", str(repo), "--lane", name)
                    self.assertIn(f"no desk was made:\n  lane {name}: use lowercase letters, digits and '-'",
                                  str(code))
                    self.assertFalse(root.exists())
                    self.assertFalse(new.exists())
                    self.assertFalse((self.tmp / "x").exists())
            code, _, _ = self.init_says("--desk", str(self.desk.root), "lane", "add", name, "--repo", str(self.repo))
            self.assertIn(f"lane {name}: use lowercase letters, digits and '-'", str(code))

    def test_init_and_lane_add_refuse_uncommitted_files_or_index_entries(self):
        for mode in ("init", "add"):
            for staged in (False, True):
                with self.subTest(mode=mode, staged=staged):
                    name = f"{mode}-files-{int(staged)}"
                    repo = self.tmp / name
                    repo.mkdir()
                    sh("git", "init", "-q", "-b", "unborn", cwd=repo)
                    (repo / "file.txt").write_text("keep\n")
                    if staged:
                        sh("git", "add", "file.txt", cwd=repo)
                        (repo / "file.txt").unlink()  # disk looks empty; the index does not
                    head = (repo / ".git" / "HEAD").read_bytes()
                    index = (repo / ".git" / "index").read_bytes() if staged else None
                    with self.assertRaises(SystemExit) as e:
                        self.start_empty_project(mode, repo, name, "--base", "other")
                    q = shlex.quote(str(repo.resolve()))
                    for words in ("files that are not committed yet", f"git -C {q} add", f"git -C {q} commit"):
                        self.assertIn(words, str(e.exception))
                    self.assertEqual((repo / ".git" / "HEAD").read_bytes(), head)
                    if staged:
                        self.assertEqual((repo / ".git" / "index").read_bytes(), index)
                    self.assertFalse((repo / ".git" / "refs" / "heads" / "other").exists())
                    self.assertFalse((self.tmp / f"{name}-desk").exists())
                    self.assertNotIn(name, self.desk.settings()["lanes"])

    def test_new_repository_refuses_invalid_bases_before_making_anything(self):
        for mode in ("init", "add"):
            for existing in (False, True):
                for i, base in enumerate(("bad..branch", "HEAD", "--help", "bad branch", "")):
                    with self.subTest(mode=mode, existing=existing, base=base):
                        name = f"{mode}-bad-base-{int(existing)}-{i}"
                        repo = self.tmp / name / "project"
                        if existing:
                            repo.mkdir(parents=True)
                            sh("git", "init", "-q", "-b", "unborn", cwd=repo)
                        before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
                        with self.assertRaises(SystemExit) as e:
                            self.start_empty_project(mode, repo, name, f"--base={base}")
                        self.assertIn("base takes the name of a branch" if mode == "add" and not base else
                                      "not a valid branch name", str(e.exception))
                        if base:
                            self.assertIn(repr(base), str(e.exception))
                        if existing:
                            self.assertEqual(list(repo.iterdir()), [repo / ".git"])
                            self.assertEqual((repo / ".git" / "HEAD").read_text(), "ref: refs/heads/unborn\n")
                            self.assertEqual(list((repo / ".git" / "refs" / "heads").iterdir()), [])
                        else:
                            self.assertFalse(repo.parent.exists())
                        self.assertFalse((self.tmp / f"{name}-desk").exists())
                        self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)

    def test_hansa_git_refuses_commands_and_options_that_write_or_run_and_changes_nothing(self):
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        wt = Path(m["worktree"])

        def state():
            return (self.git_out("for-each-ref"), self.git_out("status", "--porcelain", "--ignored"),
                    self.git_out("status", "--porcelain", "--ignored", cwd=wt), sorted(os.listdir(self.repo)),
                    sorted(os.listdir(wt)), sorted(os.listdir(self.tmp)))
        before = state()
        here = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, here)
        for args, says in ((["commit", "--allow-empty", "-m", "x"], "git commit is not one hansa git runs"),
                           (["push"], "git push is not one"), (["checkout", f"task/{tid}"], "git checkout is not one"),
                           (["branch", "-D", f"task/{tid}"], "git branch -D is refused"),
                           (["branch", "new"], "would make a branch"), (["tag", "v1"], "would make a tag"),
                           (["branch", "--", "new"], "would make a branch"), (["tag", "--", "v1"], "would make a tag"),
                           (["tag", "-d", "v1"], "git tag -d is refused"),
                           (["diff", "--output=x"], "--output=x is refused"), (["diff", "--outp=x"], "refused"),
                           (["log", "--output", "x"], "refused"), (["grep", "-O", "demo"], "-O is refused"),
                           (["grep", "-iOvim", "demo"], "refused"),
                           (["grep", "--open-files-in-pager", "demo"], "refused"), (["diff", "--ext-diff"], "refused"),
                           (["cat-file", "--textconv", "HEAD:README.md"], "refused"),
                           (["diff", "--no-index", "/etc/hosts", "README.md"], "--no-index is refused"),
                           (["grep", "--no-index", "demo"], "--no-index is refused"),
                           (["grep", "--no-ind", "demo"], "outside the lane's repository"),
                           (["diff", "/etc/hosts", "README.md"], "/etc/hosts is refused"),
                           (["diff", "README.md", "../x"], "outside the lane's repository"),
                           (["blame", "--contents", "/etc/hosts", "README.md"], "--contents is refused"),
                           (["blame", "--cont=/etc/hosts", "README.md"], "outside the lane's repository"),
                           (["blame", "-S", "/etc/hosts", "README.md"], "-S is refused"),
                           (["blame", "-wS/etc/hosts", "README.md"], "outside the lane's repository"),
                           (["blame", "--ignore-revs-file", "/etc/hosts", "README.md"], "--ignore-revs-file is refused"),
                           (["blame", "--ignore-revs-file=/etc/hosts", "README.md"], "outside the lane's repository"),
                           (["blame", "--ignore-revs=/etc/hosts", "README.md"], "outside the lane's repository"),
                           (["log", "--show-signature"], "--show-signature is refused"),
                           (["show", "--show-sig", "HEAD"], "it would run gpg"),
                           (["-c", "core.pager=x", "log"], "-c before the git command is refused"),
                           (["--exec-path=x", "log"], "refused"), (["-C", str(self.tmp), "log"], "refused"),
                           ([], "name a")):
            for where in ([], ["--worktree"]):
                code, out, err = self.hansa_git("a", *where, *args)
                self.assertEqual((code, out), (1, ""), args)
                self.assertIn(says, err, args)
                self.assertIn("Nothing was run", err)
        self.assertIn("code changes go through workers", self.hansa_git("a", "commit")[2])
        self.assertEqual(state(), before)
        self.assertFalse((self.tmp / "x").exists())
        for args in (["branch"], ["branch", "-a", "-v"], ["branch", "--contains", "HEAD"], ["tag"], ["tag", "-l", "v*"],
                     ["tag", "-n"], ["grep", "-c", "demo"], ["ls-files", "-o"], ["diff", "--output-indicator-new=+"],
                     ["diff", "main..HEAD"], ["diff", "HEAD", "--", "README.md"], ["blame", "-s", "-L1,1", "README.md"],
                     ["blame", "--ignore-rev", "HEAD", "README.md"]):
            self.assertEqual(self.hansa_git("a", *args)[0], 0, args)
        self.assertIn("hansa git a", views.explain_text(self.desk, "lane", "a"))

    def test_hansa_git_grep_refuses_to_search_untracked_and_ignored_files(self):
        secret = "fixture-untracked-secret"
        (self.repo / ".env").write_text(secret + "\n")
        (self.repo / "ignored.env").write_text(secret + "\n")
        (self.repo / ".git" / "info" / "exclude").write_text("ignored.env\n")
        for option in ("--untracked", "--u", "--untr", "--exclude-standard", "--exc",
                       "--no-exclude-standard", "--no-exc"):
            with self.subTest(option=option):
                code, out, err = self.hansa_git("a", "grep", option, "-e", "fixture-untracked")
                self.assertNotIn(secret, out + err)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"{option} is refused", err)
                self.assertIn("Nothing was run", err)
        code, out, err = self.hansa_git("a", "grep", "-e", "--", "--untracked", "-e", "fixture-untracked")
        self.assertNotIn(secret, out + err)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("--untracked is refused", err)
        self.assertEqual(self.hansa_git("a", "grep", "-edemo"), (0, "README.md:demo\n", ""))
        self.assertEqual(self.hansa_git("a", "grep", "-e", "fixture-untracked"), (1, "", ""))

    def test_hansa_git_keeps_untracked_names_but_refuses_ls_files_content_inputs(self):
        (self.repo / ".env").write_bytes(b"fixture-name-only\r\n")
        (self.repo / "ignored.env").write_text("fixture-name-only\n")
        (self.repo / ".git" / "info" / "exclude").write_text("ignored.env\n")
        code, out, err = self.hansa_git("a", "status", "--short", "--ignored")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("?? .env", out)
        self.assertIn("!! ignored.env", out)
        self.assertNotIn("fixture-name-only", out)
        self.assertEqual(self.hansa_git("a", "ls-files", "-o", "--exclude-standard"), (0, ".env\n", ""))
        code, out, err = self.hansa_git("a", "ls-files", "--eol")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("README.md", out)
        self.assertNotIn(".env", out)
        for args in (("-o", "--eol"), ("--o", "--eo"), ("--eol", "-k"),
                     ("-oX", str(self.tmp / "patterns")), ("--exclude-f=patterns",),
                     ("--exclude-per-dir", "patterns"), ("--rec",)):
            with self.subTest(args=args):
                code, out, err = self.hansa_git("a", "ls-files", *args)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("is refused", err)
                self.assertIn("Nothing was run", err)

    def test_hansa_git_diff_requires_the_lane_checkout_and_refuses_traversal_after_dash_dash(self):
        code, out, err = self.hansa_git("a", "diff", "--", "README.md", "-dir/../README.md")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("-dir/../README.md is refused", err)

        (self.repo / ".git").rename(self.tmp / "removed-git")
        (self.repo / "other.txt").write_text("fixture file outside Git history\n")
        # Stop Git discovery here even when TMPDIR is inside a checkout. hansa strips inherited GIT_* variables.
        real = shutil.which("git")
        git = self.tmp / "bin" / "git"
        git.write_text(f"#!/bin/sh\nexport GIT_CEILING_DIRECTORIES={shlex.quote(str(self.tmp.resolve()))}\n"
                       f'exec {shlex.quote(real)} "$@"\n')
        git.chmod(0o755)
        code, out, err = self.hansa_git("a", "diff", "README.md", "other.txt")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no Git checkout", err)
        self.assertIn("Nothing was run", err)

    def test_hansa_git_reads_a_lane_in_a_checkout_subfolder(self):
        pkg = self.repo / "pkg"
        pkg.mkdir()
        (pkg / "readme").write_text("package first\n")
        (self.repo / "other").write_text("sibling first\n")
        self.git_out("add", "pkg/readme", "other")
        self.git_out("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add package")
        self.hansa("lane", "add", "s", "--repo", str(pkg))
        (pkg / "readme").write_text("package edited\n")
        (self.repo / "other").write_text("sibling edited\n")
        secret = "fixture-subfolder-untracked-secret"
        (pkg / ".env").write_text(secret + "\n")

        for args, expected in ((("diff",), self.git_out("diff", cwd=pkg) + "\n"),
                               (("diff", "--", "readme"), self.git_out("diff", "--", "readme", cwd=pkg) + "\n"),
                               (("show", "HEAD:pkg/readme"), "package first\n"),
                               (("log", "-1", "--format=%s"), "Add package\n"),
                               (("grep", "package edited"), "readme:package edited\n")):
            with self.subTest(args=args):
                self.assertEqual(self.hansa_git("s", *args), (0, expected, ""))

        code, out, err = self.hansa_git("s", "diff", "--", "../other")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("../other is refused", err)
        self.assertIn("Nothing was run", err)
        self.assertEqual(self.hansa_git("s", "grep", "fixture-subfolder"), (1, "", ""))
        for cmd, option, *args in (("diff", "--no-i", "readme", ".env"), ("diff", "--submodule=diff"),
                                   ("show", "--submodule"), ("log", "--subm=log"),
                                   ("grep", "--u", "fixture-subfolder"), ("grep", "--exc", "fixture-subfolder"),
                                   ("grep", "--no-exc", "fixture-subfolder"), ("grep", "-f", "readme"),
                                   ("grep", "--recurse-submodules", "package")):
            with self.subTest(cmd=cmd, option=option):
                code, out, err = self.hansa_git("s", cmd, option, *args)
                self.assertNotIn(secret, out + err)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"{option} is refused", err)
                self.assertIn("Nothing was run", err)

    def test_hansa_git_refuses_to_enumerate_alternate_refs_and_all_objects(self):
        calls = (("cat-file", "--batch", "--batch-all-objects"), ("cat-file", "--batch", "--batch-a"),
                 ("log", "--alternate-refs", "HEAD"), ("rev-list", "--alternate-refs", "HEAD"))
        for args in calls:
            with self.subTest(args=args):
                code, out, err = self.hansa_git("a", *args)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("is refused", err)
                self.assertIn("Nothing was run", err)
        self.assertEqual(self.hansa_git("a", "cat-file", "-p", "HEAD:README.md"), (0, "demo\n", ""))

    @unittest.skipUnless(sys.platform.startswith("linux") and os.getuid() == 0, "needs root on Linux")
    def test_as_root_hansa_git_reads_an_accounts_repository_as_the_account(self):
        user, src = "nobody", Path(__file__).resolve().parent.parent
        pw = account.pwd.getpwnam(user)
        if not account.can_enter(src / "hansa", user):
            self.skipTest(f"{user} cannot read this hansa at {src}")
        os.chmod(self.tmp, 0o755)
        for d, _, files in os.walk(self.repo):
            for f in [d, *(os.path.join(d, x) for x in files)]:
                os.chown(f, pw.pw_uid, pw.pw_gid)
        desk, env = self.tmp / "account-desk", {**os.environ, "PYTHONPATH": str(src)}
        hansa = [sys.executable, "-m", "hansa"]
        r = subprocess.run([*hansa, "init", str(desk), "--repo", str(self.repo), "--user", user],
                           capture_output=True, text=True, cwd=str(self.tmp), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run([*hansa, "--desk", str(desk), "git", "a", "log", "--format=%s"],
                           capture_output=True, text=True, cwd=str(self.tmp), env=env)
        self.assertEqual((r.returncode, r.stdout), (0, "init\n"), r.stderr)  # git refuses root itself there
        r = subprocess.run([*hansa, "--desk", str(desk), "git", "a", "commit", "-m", "x"],
                           capture_output=True, text=True, cwd=str(self.tmp), env=env)
        self.assertIn("code changes go through workers", r.stderr)

    def test_while_the_process_list_cannot_be_read_a_starting_task_is_left_as_it_is(self):
        from hansa import run
        tid, orphan = self.orphan_starting()
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run, "pids_with_arg", side_effect=run.CannotLook("the process list could not be read")):
            d.tick()
            d.tick()
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["phase"], m["pid"]), ("running", "starting", None), m)  # not queued, not started
        self.assertTrue(m["lookup_failing_since"])
        self.assertFalse(self.desk.raw_dir(tid).joinpath("run.json").exists())  # no second worker
        failed = [e for e in map(json.loads, self.desk.events_path.read_text().splitlines())
                  if e["event"] == "process_lookup_failed"]
        self.assertEqual([(e["task"], e["looking_for"]) for e in failed], [(tid, "worker")] * 2)
        d.tick()  # the list reads again
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["phase"], m["pid"], m["lookup_failing_since"]), ("running", "", orphan.pid, None), m)
        self.assertIsNone(orphan.poll())

    def test_a_live_worker_whose_lookup_is_denied_is_not_taken_as_ended(self):
        from hansa import run
        token = f"hansa-launch-test-{uuid.uuid4().hex[:8]}"
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", token],
                                  start_new_session=True)
        self.addCleanup(lambda: worker.poll() is None and (worker.kill(), worker.wait()))
        start = run.proc_start(worker.pid)
        self.assertTrue(start)
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, state="running", phase="", lane="a", provider="claude", started=time.time(),
                         pid=worker.pid, pid_start=start, launch=token)
        other = self.desk.new_task("Add second.txt", lane="a")
        real = os.kill

        def denied(pid, sig):  # the lookup may not be answered, but the worker is there
            if pid == worker.pid:
                raise PermissionError(errno.EPERM, "not ours to signal")
            return real(pid, sig)

        with unittest.mock.patch.object(run.os, "kill", side_effect=denied):
            Dispatcher(self.desk).tick()
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["phase"], m["pid"]), ("running", "", worker.pid), m)
        self.assertIsNone(worker.poll())  # still working: not stopped and taken for an ended run
        self.assertEqual(self.desk.meta(other)["state"], "queued")  # its lane is still the running task's

    def test_a_lookup_denied_for_another_reason_is_gone_only_by_a_different_start(self):
        from hansa import run, run_processes
        p = self.sleeper()
        start = run.proc_start(p.pid)
        self.assertTrue(start)
        for error in (PermissionError(errno.EPERM, "denied"), PermissionError(errno.EACCES, "denied"),
                      OSError(errno.EIO, "denied")):
            with self.subTest(errno=error.errno), unittest.mock.patch.object(run.os, "kill", side_effect=error):
                self.assertTrue(run.alive(p.pid, start))  # the start saved is the one it has: not gone
                self.assertFalse(run.alive(p.pid, "1.000000"))  # another start: gone
                self.assertTrue(run.alive(p.pid, ""))  # no start saved, so none says it is another: not gone
            with self.subTest(errno=error.errno, start_unreadable=True), \
                    unittest.mock.patch.object(run.os, "kill", side_effect=error), \
                    unittest.mock.patch.object(run_processes, "proc_start", return_value=""):
                self.assertTrue(run.alive(p.pid, start))  # its start cannot be read now: not gone
        with unittest.mock.patch.object(run.os, "kill",
                                        side_effect=ProcessLookupError(errno.ESRCH, "no such process")):
            self.assertFalse(run.alive(p.pid, start))  # ESRCH: gone, as before
        self.assertIsNone(p.poll())

    def test_a_child_whose_lookup_is_denied_has_not_ended(self):
        from hansa.run import has_ended
        p = self.sleeper()
        real = os.kill
        for error in (PermissionError(errno.EPERM, "denied"), PermissionError(errno.EACCES, "denied"),
                      OSError(errno.EIO, "denied")):
            def denied(pid, sig, error=error):
                if pid == p.pid:
                    raise error
                return real(pid, sig)
            with self.subTest(errno=error.errno), unittest.mock.patch.object(os, "kill", side_effect=denied):
                self.assertFalse(has_ended(p))  # the lookup was denied: not a word that it ended
                self.assertIsNone(p.returncode)  # and it was not reaped
        os.kill(p.pid, 9)
        end = time.time() + 10
        while not has_ended(p) and time.time() < end:
            time.sleep(0.05)
        self.assertTrue(has_ended(p))  # ESRCH: gone, as before

    def test_a_process_whose_arguments_cannot_be_read_is_not_taken_for_gone(self):
        from hansa import run, run_processes
        if not run._ON_MAC:
            self.skipTest("Linux reads /proc")
        tid, orphan = self.orphan_starting()
        real = run._mac_procargs
        with unittest.mock.patch.object(run_processes, "_mac_procargs", side_effect=lambda p: None if p == orphan.pid else real(p)), \
                unittest.mock.patch.object(run.time, "sleep"), self.assertRaises(run.CannotLook):
            run.pids_with_arg(self.desk.meta(tid)["launch"])
        self.assertEqual(run.pids_with_arg(self.desk.meta(tid)["launch"]), [orphan.pid])

    def test_a_process_read_half_way_through_an_exec_is_read_again(self):
        from hansa import run, run_processes
        if not run._ON_MAC:
            self.skipTest("Linux reads /proc")
        tid, orphan = self.orphan_starting()
        real, halves = run._mac_procargs, [([b"ython3", b"", b""], [], False), ([b""], [], False)]  # as mid-exec
        with unittest.mock.patch.object(run_processes, "_mac_procargs",
                                        side_effect=lambda p: halves.pop(0) if p == orphan.pid and halves else real(p)), \
                unittest.mock.patch.object(run.time, "sleep"):
            self.assertEqual(run.pids_with_arg(self.desk.meta(tid)["launch"]), [orphan.pid])

    def test_a_process_never_read_whole_is_not_the_worker_and_does_not_stop_the_lookup(self):
        from hansa import run, run_processes
        if not run._ON_MAC:
            self.skipTest("Linux reads /proc")
        tid, orphan = self.orphan_starting()
        other = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: other.poll() is None and (other.kill(), other.wait()))
        real, reads = run._mac_procargs, {orphan.pid: 0, other.pid: 0}

        def procargs(p):  # the worker half written once; the other half written, and differently, every time
            if p not in reads:
                return real(p)
            reads[p] += 1
            if p == other.pid:
                return [b"x" * reads[p]], [], False
            return ([b"ython3", b"", b""], [], False) if reads[p] == 1 else real(p)
        with unittest.mock.patch.object(run_processes, "_mac_procargs", side_effect=procargs), \
                unittest.mock.patch.object(run.time, "sleep"):
            self.assertEqual(run.pids_with_arg(self.desk.meta(tid)["launch"], self.desk.meta(tid)["started"]),
                             [orphan.pid])
        self.assertEqual(reads[other.pid], 1 + run.LOOK_TRIES)

    def test_a_process_read_alike_twice_is_taken_as_it_reads_after_the_second_read(self):
        from hansa import run, run_processes
        if not run._ON_MAC:
            self.skipTest("Linux reads /proc")
        tid, orphan = self.orphan_starting()
        # an empty first argument reads as half written every time
        other = subprocess.Popen(["perl", "-e", 'exec {"/bin/sleep"} "", 60'], start_new_session=True)
        self.addCleanup(lambda: other.poll() is None and (other.kill(), other.wait()))
        end = time.time() + 10
        while (run._mac_procargs(other.pid) or [[b"perl"]])[0][:1] != [b"60"] and time.time() < end:
            time.sleep(0.02)
        real, reads = run._mac_procargs, []
        with unittest.mock.patch.object(run_processes, "_mac_procargs", side_effect=lambda p: (reads.append(p), real(p))[1]):
            m = self.desk.meta(tid)
            self.assertEqual(run.pids_with_arg(m["launch"], m["started"]), [orphan.pid])
        self.assertEqual(reads.count(other.pid), 2)

    def test_an_unreadable_process_older_than_the_claim_does_not_stop_the_lookup(self):
        from hansa import run
        token, claimed, orphan = self.unreadable_beside(lambda recs, i: struct.pack_into("@l", recs, i, int(claimed) - 60))
        with self.assertRaises(run.CannotLook):  # were it as new as the claim, it might be the worker
            run.pids_with_arg(token)
        self.assertEqual(run.pids_with_arg(token, claimed), [orphan.pid])

    def test_an_unreadable_setuid_process_does_not_stop_the_lookup(self):
        from hansa import run
        token, claimed, orphan = self.unreadable_beside(lambda recs, i: struct.pack_into("@I", recs, i + 420, 0))
        self.assertEqual(run.pids_with_arg(token, claimed), [orphan.pid])  # root as its effective user: sudo, say

    def test_an_unreadable_process_as_new_as_the_claim_still_stops_the_lookup(self):
        from hansa import run
        token, claimed, orphan = self.unreadable_beside(lambda recs, i: None)
        with self.assertRaises(run.CannotLook):
            run.pids_with_arg(token, claimed)

    def test_working_in_checks_the_controlling_terminal_and_skips_unreadable_processes(self):
        import ctypes
        from hansa import run, run_processes
        folder = str(self.repo)
        table = {p: (1, f"start-{p}", 200) for p in (8101, 8102, 8103)}

        def linux_stat(path):
            pid = int(path.parent.name)
            if pid == 8103:
                raise PermissionError("unreadable terminal")
            return f"{pid} (a name with ) in it) S 1 {pid} {pid} {0 if pid == 8101 else 123}".encode()

        def mac_proc(pid):
            if pid == 8103:
                return None
            rec = bytearray(run._KINFO_PROC_SIZE)
            struct.pack_into("@i", rec, 572, -1 if pid == 8101 else 123)  # e_tdev in Darwin's kinfo_proc
            return bytes(rec)

        def cwd(pid, kind, arg, buf, size):
            buf.raw = (b"\0" * 152 + folder.encode() + b"\0").ljust(size, b"\0")
            return size
        for system in ("linux", "macos"):
            with self.subTest(system=system), \
                    unittest.mock.patch.object(run_processes, "process_table", return_value=table) as listing, \
                    unittest.mock.patch.object(Path, "is_dir", return_value=system == "linux"), \
                    unittest.mock.patch.object(Path, "read_bytes", linux_stat), \
                    unittest.mock.patch.object(os, "readlink", return_value=folder), \
                    unittest.mock.patch.object(run_processes, "_mac_proc", side_effect=mac_proc), \
                    unittest.mock.patch.object(ctypes, "CDLL", return_value=types.SimpleNamespace(proc_pidinfo=cwd)):
                self.assertEqual(run.working_in([folder], since=100), {8101: "start-8101"})
                listing.return_value = {}  # a supplied snapshot also keeps hansa's exclusions consistent with the scan
                self.assertEqual(run.working_in([folder], since=100, table=table), {8101: "start-8101"})

    def test_message_forms_that_would_read_badly_are_refused_on_lane_set(self):
        before = self.desk.settings()["lanes"]["a"]
        for field, form, why in (("commit_message", "{title} {when}", "an unknown placeholder {when}"),
                                 ("merge_message", "{title!r}", "an unknown placeholder {title!r}"),
                                 ("merge_message", "Merge {task", "a { or } that opens or closes no placeholder"),
                                 ("commit_message", "{title}\nmore", "must be one line"),
                                 ("commit_message", "   ", "gives an empty message"),
                                 ("merge_message", "Merge {lane}", "gives every task the same message"),
                                 ("merge_message", "{{title}}", "gives every task the same message")):
            with self.assertRaises(SystemExit) as e:
                self.hansa("lane", "set", "a", field, form)
            said = str(e.exception.code)
            self.assertIn(why, said)
            self.assertIn("the placeholders are {task}, {title} and {lane}", said)
            self.assertEqual(len(said.splitlines()), 1, said)
            self.assertEqual(self.desk.settings()["lanes"]["a"], before)
            s = self.desk.settings()  # the page's save is checked the same way
            s["lanes"]["a"][field] = form
            self.assertTrue(any(f"lane a: {field} " in x and why in x for x in self.desk.save_settings(s)))
        self.assertNotIn("_message", self.hansa("lane"))
        self.assertNotIn("_message (the form", self.hansa("explain", "lane", "a"))
        self.assertIn('-> "{task}: {title}"', self.hansa("lane", "set", "a", "commit_message", "{task}: {title}"))
        self.assertIn('commit_message (the form', self.hansa("explain", "lane", "a"))
        self.hansa("lane", "set", "a", "commit_message", "none")  # back to hansa's own
        self.assertNotIn("commit_message", self.desk.settings()["lanes"]["a"])  # taken out, as merge_check is
        self.assertNotIn("_message (the form", self.hansa("explain", "lane", "a"))
        self.assertNotIn("_message", self.hansa("lane"))
        from hansa.desk import merge_message, task_message, update_message
        self.assertEqual(task_message({}, "a", "t0007", ""), "t0007: work")
        self.assertEqual(task_message({"commit_message": "{task}"}, "a", "t0007", "x"), "t0007")
        self.assertEqual(merge_message({"merge_message": "{{{lane}}} {title}"}, "a", "t0007", "x"), "{a} x")
        self.assertEqual(update_message({}, "a", "t0007", "x", "dev"), "Merge dev into task/t0007")
        long = "x" * 75 + " (retry of t0006)"  # older retries cut titles at 80
        self.assertEqual(task_message({"commit_message": "{title}"}, "a", "t0007", long[:80]), "x" * 75)
        self.assertEqual(task_message({"commit_message": "{task} {title}"}, "a", "t0007", long[:80]),
                         "t0007 " + long[:80])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["lane", "set", "--help"])
        self.assertIn("A lane whose release goes to a public repository usually leaves {task} out",
                      " ".join(out.getvalue().split()))

    def test_an_identity_git_could_not_write_is_refused_and_like_copies_one(self):
        before = self.desk.settings()["lanes"]["a"]
        for bad, why in (("Ada Lane", "a name and an email in angle brackets"),
                         ("<ada@example.org>", "needs a name"),
                         ("Ada <>", "needs an email"),
                         ("Ada <ada@example.org", "a name and an email in angle brackets"),
                         ("Ada <x> <ada@example.org>", "cannot hold < or >"),
                         ("Ada > Lane <ada@example.org>", "cannot hold < or >"),
                         ("Ada\nLane <ada@example.org>", "must be one line")):
            for args in (("lane", "set", "a", "identity", bad), ("lane", "add", "c", "--like", "a", "--identity", bad)):
                with self.assertRaises(SystemExit) as e:
                    self.hansa(*args)
                said = str(e.exception.code)
                self.assertTrue(why in said and "Nothing was changed" in said, (bad, said))
                self.assertEqual(len(said.splitlines()), 1, said)
            self.assertEqual(self.desk.settings()["lanes"], {"a": before})
            s = self.desk.settings()  # the page's save is checked the same way
            s["lanes"]["a"]["identity"] = bad
            self.assertTrue(any("lane a: identity " in x and why in x for x in self.desk.save_settings(s)), bad)
        self.assertIn('-> "Ada Lane <ada@example.org>"', self.hansa("lane", "set", "a", "identity", "Ada Lane <ada@example.org>"))
        self.hansa("lane", "add", "c", "--like", "a")
        self.assertEqual(self.desk.settings()["lanes"]["c"]["identity"], "Ada Lane <ada@example.org>")
        self.hansa("lane", "add", "d", "--like", "a", "--identity", "Dee <dee@example.org>")
        self.assertEqual(self.desk.settings()["lanes"]["d"]["identity"], "Dee <dee@example.org>")
        self.hansa("lane", "add", "e", "--like", "a", "--identity", "none")
        self.assertNotIn("identity", self.desk.settings()["lanes"]["e"])
        self.hansa("lane", "add", "f", "--repo", str(self.repo), "--identity", "Eff <f@example.org>")
        self.assertEqual(self.desk.settings()["lanes"]["f"]["identity"], "Eff <f@example.org>")
        self.hansa("lane", "set", "a", "identity", "none")
        self.assertNotIn("identity", self.desk.settings()["lanes"]["a"])
        with contextlib.redirect_stdout(io.StringIO()) as helped, self.assertRaises(SystemExit):
            main(["lane", "set", "--help"])
        said = " ".join(helped.getvalue().split())
        self.assertIn("identity is Name <email>, the author and committer of every commit hansa makes", said)
        self.assertIn("never the account's global one", said)

    def test_lane_base_change_refuses_running_merging_and_review_but_allows_queued(self):
        sh("git", "branch", "dev", cwd=self.repo)
        tid = self.desk.new_task("Work on main", lane="a")
        self.hansa("lane", "set", "a", "base", "dev")  # not started: follows the lane
        self.hansa("lane", "set", "a", "base", "main")
        for state in ("running", "merging", "done"):
            with self.subTest(state=state):
                self.desk.update(tid, state=state)
                with self.assertRaises(SystemExit) as refused:
                    self.hansa("lane", "set", "a", "base", "dev")
                said = str(refused.exception)
                for word in (tid, "merge", "close"):
                    self.assertIn(word, said)
                self.assertEqual(self.desk.settings()["lanes"]["a"]["base"], "main")
        self.desk.update(tid, state="cancelled")
        self.hansa("lane", "set", "a", "base", "dev")

    def test_lane_base_change_and_lane_remove_follow_merge_check_occupancy(self):
        sh("git", "branch", "dev", cwd=self.repo)
        self.merge_lane_for_checks()
        tid = self.desk.new_task("Work on main", lane="a")
        settings = self.desk.settings()
        for state, phase, lane_wait_since, held in (
                ("merging", "running", None, ("a", "m")),
                ("merging", "starting", None, ("a", "m")),
                ("merging", "queued", None, ("a",)),
                ("merged", None, None, ()),
                ("done", None, None, ("a",)),
                ("failed", None, now(), ()),
                ("queued", None, None, ())):
            self.desk.update(tid, state=state, merge_check={"phase": phase, "lane": "m"} if phase else None,
                             lane_wait_since=lane_wait_since)
            for lane in ("m", "a"):
                with self.subTest(state=state, phase=phase, action="set base", lane=lane):
                    write_json(self.desk.settings_path, settings)
                    args = ("lane", "set", lane, "base", "dev")
                    if lane in held:
                        self.assertIn(f"lane {lane}: cannot change base while {tid} is", self.refused(*args))
                        self.assertEqual(self.desk.settings()["lanes"][lane]["base"], "main")
                    else:
                        self.hansa(*args)
                        self.assertEqual(self.desk.settings()["lanes"][lane]["base"], "dev")
            with self.subTest(state=state, phase=phase, action="remove", lane="m"):
                write_json(self.desk.settings_path, settings)
                if "m" in held:
                    self.assertIn(f"lane m still has {tid} queued or running", self.refused("lane", "remove", "m"))
                    self.assertIn("m", self.desk.settings()["lanes"])
                else:
                    self.hansa("lane", "remove", "m")
                    self.assertNotIn("m", self.desk.settings()["lanes"])

    def test_lane_add_like_refuses_an_empty_repo_and_sets_an_earlier_brief_aside(self):
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "add", "q", "--like", "a", "--repo", ""])
        self.assertIn("cannot come with --repo", str(e.exception))
        self.assertNotIn("q", self.desk.settings()["lanes"])
        self.hansa("lane", "brief", "a", "Use C++20.")
        (self.desk.lanes_dir / "q").mkdir(parents=True)
        (self.desk.lanes_dir / "q" / "brief.md").write_text("Left by an earlier q.\n")
        out = self.hansa("lane", "add", "q", "--like", "a")
        self.assertEqual((self.desk.lanes_dir / "q" / "brief.md").read_text(), "Use C++20.")
        kept = list((self.desk.lanes_dir / "q").glob("brief-before-*.md"))
        self.assertEqual([k.read_text() for k in kept], ["Left by an earlier q.\n"])
        self.assertIn(f"the earlier ones are kept in {kept[0]}", out)
        self.hansa("lane", "remove", "q")
        out = self.hansa("lane", "add", "q", "--like", "a")  # the same text: nothing to set aside
        self.assertNotIn("kept in", out)
        self.assertEqual(len(list((self.desk.lanes_dir / "q").glob("brief-before-*.md"))), 1)

    def test_lane_remove_keep_refuses_protected_index_changes(self):
        wt = self.run_on("a")
        base = self.git_out("rev-parse", "HEAD", cwd=wt)
        self.stage_protected_blob(wt, ".idea/x.xml")
        self.stage_protected_blob(wt, "sub/.codex/config.toml")
        with self.assertRaises(SystemExit) as e:
            self.hansa("lane", "remove", "a", "--keep")
        self.assertIn("lane a was not removed", str(e.exception.code))
        for part in (".idea/x.xml", "sub/.codex/config.toml", "nothing was committed", "the work is left staged",
                     "principal", "outside a task"):
            self.assertIn(part, str(e.exception.code))
        self.assertIn("a", self.desk.settings()["lanes"])
        self.assertTrue(wt.is_dir())
        self.assertIn(str(wt.resolve()), self.worktrees())
        self.assertEqual(self.git_out("rev-parse", "HEAD", cwd=wt), base)
        self.assertEqual(self.git_out("branch", "--list", "hansa-kept/*"), "")
        self.assertIn(".idea/x.xml", self.git_out("diff", "--cached", "--name-only", cwd=wt))
        self.assertIn("sub/.codex/config.toml", self.git_out("diff", "--cached", "--name-only", cwd=wt))

    def test_lane_try_holds_the_lane_and_says_could_not_run_when_srt_cannot_start(self):
        from hansa import run
        ran = self.tmp / "check-ran"
        self.hansa("lane", "set", "a", "check", f"touch {ran}")
        run.write_try(self.desk, "a", {"id": "t1", "phase": "queued", "asked": time.time()})
        row = next(ln for ln in views.status_text(views.status(self.desk)).splitlines() if ln.startswith("  a "))
        self.assertIn("held by a try", row)
        broken = self.tmp / "nonode"  # srt is a node script; this PATH finds it but has no node
        broken.mkdir()
        (broken / "srt").write_text("#!/bin/sh\necho 'env: node: No such file or directory' >&2\nexit 127\n")
        (broken / "srt").chmod(0o755)
        with unittest.mock.patch.dict(os.environ, {"PATH": f"{broken}{os.pathsep}{os.environ['PATH']}"}):
            Dispatcher(self.desk).tick()
        t = run.read_try(self.desk, "a")
        self.assertEqual((t["phase"], t["ok"], t["could_not_run"]), ("done", False, True), t)
        said = views.try_text("a", t)
        self.assertIn("could not run", said)
        self.assertIn("env: node: No such file or directory", said)
        self.assertIn("nothing was run", said)
        self.assertFalse(ran.exists())
        self.assertEqual(self.srt_calls(tries=True), [])
        self.assertEqual(run.tried_lanes(self.desk), set())
        self.assertNotIn("held by a try", views.status_text(views.status(self.desk)))

    def test_lane_try_at_a_commit_that_is_not_the_tip_refuses_and_runs_nothing(self):
        from hansa import run
        self.hansa("lane", "set", "a", "check", "echo checked")
        old, tip = self.new_tip()
        for merge in ([], ["--merge-check"]):
            code, _ = self.lane_try("--at", old[:8], *merge)
            self.assertIn(f"main's tip is {tip[:10]}, not {old[:10]}; nothing was run", str(code))
            self.assertIn(f"--at {tip[:10]}", str(code))
        code, _ = self.lane_try("--at", "nosuchcommit")
        self.assertIn("nosuchcommit is no commit of lane a's repository; nothing was run", str(code))
        self.assertEqual(self.srt_calls(tries=True), [])
        self.assertFalse(run.try_file(self.desk, "a").exists())
        self.assertEqual(self.events("lane_try_queued"), [])

    def test_git_paths_shared_reads_ignore_config(self):
        from hansa import run
        base = self.git_out("rev-parse", "HEAD")
        head = self.commit_in_repo("文档/说明.md", "notes\n", "Add notes")
        (self.repo / "文档/说明.md").write_text("changed\n")
        global_config = self.tmp / "gitconfig"
        commands = (("diff", "--name-only"), ("status", "--porcelain"), ("ls-files",),
                    ("show", "--format=", "--name-only", head),
                    ("log", "--format=", "--name-only", f"{base}..{head}"))
        for quote in ("true", "false"):
            for scope in ("global", "local"):
                with self.subTest(quote=quote, scope=scope):
                    global_config.write_text(f"[core]\n\tquotePath = {quote}\n")
                    with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
                        self.git_out("config", "core.quotePath", quote)
                        if scope == "global":
                            self.git_out("config", "--unset", "core.quotePath")
                        for args in commands:
                            with self.subTest(command=args[0]):
                                self.assertIn("文档/说明.md", run.git(*args, cwd=self.repo))
                                self.assertIn("文档/说明.md", self.hansa("git", "a", *args))

    def test_diff_after_lane_removal_reads_another_lanes_repository(self):
        self.hansa("lane", "add", "b", "--like", "a")
        tid = self.done_with()
        before = self.hansa("diff", tid)
        self.hansa("close", tid)
        # A missing worktree also works while its lane is still configured.
        wt = Path(self.desk.meta(tid)["worktree"])
        self.git_out("worktree", "remove", str(wt))
        said = self.hansa("diff", tid)
        for words in ("worktree", "removed", before.strip()):
            self.assertIn(words, said)
        self.hansa("lane", "remove", "a")
        self.assertFalse(Path(self.desk.meta(tid)["worktree"]).exists())
        said = self.hansa("diff", tid)
        for words in ("lane a", "removed", "lane b", str(self.repo), before.strip()):
            self.assertIn(words, said)
        self.assertIn("hello.txt", self.hansa("diff", tid, "hello.txt", "--stat"))
        self.assertNotIn("hello.txt", self.hansa("diff", tid, "nothing.txt"))

    def test_file_text_limit_in_bytes_refuses_in_one_line_and_changes_nothing(self):
        from hansa import notes
        source = self.tmp / "task.md"
        text = "é" * (notes.PAGE_LIMIT // 2)
        source.write_bytes(text.encode("utf-8"))
        self.hansa("add", "--file", str(source))
        tid = "t0001"
        self.assertEqual((self.desk.tasks_dir / tid / "task.md").read_text(), text + "\n")
        self.desk.update(tid, state="failed")
        brief = self.desk.lanes_dir / "a" / "brief.md"
        before = (self.desk.tasks(), self.desk.events_path.read_bytes(), brief.read_bytes())
        source.write_bytes((text + "\n").encode("utf-8"))

        for command in (["add"], ["retry", tid, "--fresh"], ["lane", "brief", "a"]):
            for name in (str(source), "-"):
                with self.subTest(command=command, name=name), \
                        unittest.mock.patch("sys.stdin", io.StringIO(text + "\n")):
                    with self.assertRaises(SystemExit) as e:
                        self.hansa(*command, "--file", name)
                    said = str(e.exception.code)
                    self.assertEqual(len(said.splitlines()), 1, said)
                    self.assertIn("exceeds the 1 MiB text limit", said)
                    self.assertIn("nothing was changed", said)
                    self.assertEqual((self.desk.tasks(), self.desk.events_path.read_bytes(), brief.read_bytes()), before)

    def test_a_second_server_on_the_same_desk_refuses_to_start(self):
        from hansa.cli import hold_server_lock
        held = hold_server_lock(self.desk)
        self.addCleanup(held.close)
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                            "serve", "--port", "0"], capture_output=True, text=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("another hansa serve", r.stdout + r.stderr)

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_state_hard_link(self):
        source = self.desk.state_dir / "reports" / "old" / "task.txt"
        source.parent.mkdir(parents=True)
        source.write_text("Private text\n")
        link = self.tmp / "outside.txt"
        os.link(source, link)
        self.attachment_refused([link], "the desk's .hansa/")
        self.assertIn("the desk's .hansa/", self.refused("add", "--file", str(link)))
        self.assertEqual(self.desk.tasks(), [])
        source.unlink()
        with unittest.mock.patch("os.walk", wraps=os.walk) as walk:
            self.hansa("add", "--file", str(link), "--attach", str(link))
        self.assertNotIn(self.desk.state_dir, [Path(c.args[0]) for c in walk.call_args_list])
        os.link(link, self.tmp / "another.txt")
        self.hansa("add", "--file", str(link))  # neither name is in the desk

    def test_state_walk_once_per_command(self):
        text, first, last = (self.tmp / name for name in ("task.txt", "one", "two"))
        text.write_text("Public text")
        os.link(text, first)
        last.write_text("Another file")
        os.link(last, self.tmp / "copy")
        args = ["--file", str(text), "--attach", str(first), "--attach", str(last)]
        with unittest.mock.patch("os.walk", wraps=os.walk) as walk:
            self.hansa("add", *args)
            self.assertEqual([Path(c.args[0]) for c in walk.call_args_list].count(self.desk.state_dir), 1)
        with unittest.mock.patch("os.walk", wraps=os.walk) as walk:
            parent = self.desk.new_task("Read both", attach=[first, last])
            self.assertEqual([Path(c.args[0]) for c in walk.call_args_list].count(self.desk.state_dir), 1)
        self.hansa("cancel", parent)
        # A new command needs a fresh look, even if the first source is still public.
        os.link(last, self.desk.state_dir / "record")
        with unittest.mock.patch("os.walk", wraps=os.walk) as walk:
            why = self.refused("retry", parent, "--file", str(text), "--attach", str(self.tmp / "copy"))
            self.assertIn("the desk's .hansa/", why)
            self.assertEqual([Path(c.args[0]) for c in walk.call_args_list].count(self.desk.state_dir), 1)

    def test_file_refuses_the_desks_state_and_secrets(self):
        self.desk.web_token()
        (self.desk.state_dir / "alerts.json").write_text('[{"code": "ABC123"}]')
        link = self.tmp / "innocent.txt"
        link.symlink_to(self.desk.state_dir / "web-token")
        self.desk.secrets_dir.mkdir(exist_ok=True)
        (self.desk.secrets_dir / "key").write_text("k")
        for f in (self.desk.state_dir / "web-token", self.desk.state_dir / "alerts.json", link,
                  self.desk.secrets_dir / "key"):
            for args in (["add", "--file", str(f)], ["lane", "brief", "a", "--file", str(f)]):
                with self.assertRaises(SystemExit) as e, unittest.mock.patch.object(account, "LINUX", False):
                    self.hansa(*args)
                self.assertIn("which no agent reads", str(e.exception.code), args)
        self.assertEqual(self.desk.tasks(), [])
        ok = self.tmp / "task.md"
        ok.write_text("Add hello.txt\n")
        self.hansa("add", "--file", str(ok))
        self.assertEqual(len(self.desk.tasks()), 1)

    def test_file_from_standard_input_refuses_a_redirected_secret_and_a_hard_link_to_one(self):
        bin_ = str(Path(__file__).resolve().parent.parent / "bin" / "hansa")
        env = {k: v for k, v in os.environ.items() if k not in ("HANSA_ROLE", "HANSA_TASK")}
        token = self.desk.web_token()
        hard = self.tmp / "notes.txt"
        os.link(self.desk.state_dir / "web-token", hard)  # outside the desk, no link to follow
        for f in (self.desk.state_dir / "web-token", hard):
            with open(f) as stdin:  # hansa add --file - < .hansa/web-token
                r = subprocess.run([bin_, "--desk", str(self.desk.root), "add", "--file", "-"], stdin=stdin,
                                   capture_output=True, text=True, env=env, timeout=30)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("standard input is a file in the desk's .hansa/", r.stderr)
            self.assertNotIn(token, r.stdout + r.stderr)
        with self.assertRaises(SystemExit) as e:
            self.hansa("add", "--file", str(hard))
        self.assertIn("which no agent reads", str(e.exception.code))
        self.assertEqual(self.desk.tasks(), [])
        r = subprocess.run([bin_, "--desk", str(self.desk.root), "add", "--file", "-"], input="Add a.txt\n",
                           capture_output=True, text=True, env=env, timeout=30)  # a pipe
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(["sh", "-c", f'"$0" --desk "$1" add --file - <<EOF\nAdd b.txt\nEOF\n', bin_,
                            str(self.desk.root)], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)  # a here-document, a temporary file in some shells
        self.assertEqual(len(self.desk.tasks()), 2)

    def test_worker_fence_and_file_inputs_keep_the_account_page_key_private(self):
        from hansa.desk import account_web_token, account_web_token_file
        from hansa.run import worker_read_denials
        key = account_web_token()
        token = account_web_token_file()
        self.assertIn(str(token.resolve().parent), worker_read_denials(self.desk))
        link, hard = self.tmp / "linked.txt", self.tmp / "hard.txt"
        link.symlink_to(token)
        os.link(token, hard)
        command = [sys.executable, "-m", "hansa", "--desk", str(self.desk.root), "add", "--file"]
        for path in (token, link, hard):
            for use_stdin in (False, True):
                with self.subTest(path=path, stdin=use_stdin), path.open() as f:
                    r = subprocess.run([*command, "-" if use_stdin else str(path)], stdin=f if use_stdin else None,
                                       capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("which no agent reads", r.stderr)
                    self.assertNotIn(key, r.stdout + r.stderr)
        self.assertEqual(self.desk.tasks(), [])

    def test_text_files_follow_worker_read_permissions_and_links(self):
        private = self.tmp / "private"
        private.mkdir()
        source = private / "task.md"
        source.write_text("Only for the principal")
        link = self.tmp / "linked.md"
        link.symlink_to(source)
        self.hansa("hide", str(private))
        for path in (source, link):
            self.text_source_refused(path, "workers may not read")
        allowed = self.tmp / "private-other.md"
        allowed.write_text("Add hello.txt")
        self.hansa("add", "--file", str(allowed))
        self.assertEqual((self.desk.tasks_dir / self.desk.tasks()[-1]["id"] / "task.md").read_text(), "Add hello.txt\n")

    def test_redirected_text_files_follow_worker_read_permissions(self):
        source = self.tmp / "private.md"
        source.write_text("Only for the principal")
        self.hansa("hide", str(source))
        self.text_source_refused(source, "workers may not read", redirected=True)
        readlink = os.readlink
        with unittest.mock.patch.object(cli, "fcntl", types.SimpleNamespace()), \
                unittest.mock.patch.object(cli.os, "readlink", side_effect=lambda p:
                                           str(source) + " (deleted)" if str(p).startswith("/proc/self/fd/")
                                           else readlink(p)):
            self.text_source_refused(source, "workers may not read", redirected=True)
        allowed = self.tmp / "allowed.md"
        allowed.write_text("Add hello.txt")
        with allowed.open() as stdin, unittest.mock.patch("sys.stdin", stdin):
            self.hansa("add", "--file", "-")
        self.assertEqual((self.desk.tasks_dir / self.desk.tasks()[-1]["id"] / "task.md").read_text(), "Add hello.txt\n")
        named = self.tmp / "allowed (deleted)"
        named.write_text("Add greeting.txt")
        with named.open() as stdin, unittest.mock.patch("sys.stdin", stdin), \
                unittest.mock.patch.object(cli, "fcntl", types.SimpleNamespace()), \
                unittest.mock.patch.object(cli.os, "readlink", side_effect=lambda p:
                                           str(named) if str(p).startswith("/proc/self/fd/") else readlink(p)):
            self.hansa("add", "--file", "-")
        self.assertEqual((self.desk.tasks_dir / self.desk.tasks()[-1]["id"] / "task.md").read_text(), "Add greeting.txt\n")

    def test_text_sources_follow_builtin_worker_read_permissions(self):
        from hansa import run_sandbox
        home = self.tmp / "home"
        (home / ".ssh").mkdir(parents=True)
        login = home / ".ssh" / "id_test"
        login.write_text("Account data")
        note = self.desk.notes_dir / "note.md"
        note.write_text("Coordinator notes")
        provider = self.tmp / "provider-home"
        provider.mkdir()
        config = provider / "settings.json"
        config.write_text("Provider settings")
        settings = self.desk.settings()
        settings["providers"]["claude"]["config_dir"] = str(provider)
        self.assertEqual(self.desk.save_settings(settings), [])
        with unittest.mock.patch.object(run_sandbox, "account_home", lambda: str(home)):
            for source in (login, note, config, self.desk.root / "CLAUDE.md"):
                for redirected in (False, True):
                    self.text_source_refused(source, "workers may not read", redirected)

    def test_text_sources_require_worker_read_permissions_to_be_available(self):
        source = self.tmp / "task.md"
        source.write_text("Add hello.txt")
        with unittest.mock.patch("hansa.run.worker_read_denials", side_effect=RuntimeError("read rules unavailable")):
            for redirected in (False, True):
                self.text_source_refused(source, "read rules unavailable", redirected)

    def test_off_macos_an_unreadable_proc_gives_an_unknown_start_and_state(self):
        import ctypes
        from hansa import run, run_processes
        p = self.sleeper()
        with unittest.mock.patch.object(run_processes, "_ON_MAC", False), \
                unittest.mock.patch.object(Path, "read_text", side_effect=OSError("gone")), \
                unittest.mock.patch.object(Path, "read_bytes", side_effect=OSError("gone")), \
                unittest.mock.patch.object(run_processes, "_sysctl", side_effect=AssertionError("sysctl off macOS")):
            self.assertEqual(run.proc_start(p.pid), "")
            self.assertEqual(run._state(p.pid), "")
        with unittest.mock.patch.object(ctypes, "CDLL", return_value=object()):  # a libc without sysctl
            self.assertIsNone(run._sysctl(1, 14, 1, p.pid))

    def test_the_lane_setup_runs_in_srt_with_the_workers_sandbox(self):
        from hansa import run
        seen, m2 = self.tmp / "argv.jsonl", self.tmp / "m2"
        m2.mkdir()
        s = self.desk.settings()
        s["lanes"]["a"].update(setup='echo "tmp=$TMPDIR"', network=["registry.npmjs.org", "localhost:5173"],
                               write=[str(m2)], env={"FAKE_SHOW_ARGV": str(seen)})
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        [call] = self.srt_calls()
        argv, got = call["argv"], call["settings"]
        self.assertEqual(argv[0], "--settings")
        self.assertEqual(argv[2:6], ["--", "/bin/sh", "-c", f"exec /usr/bin/env FAKE_SHOW_ARGV={seen} /bin/sh -c "
                                     + shlex.quote(run.with_prelude('echo "tmp=$TMPDIR"'))])
        self.assertEqual(call["stdout"], "pipe")  # not the log file in the raw folder srt hides
        self.assertEqual(Path(call["cwd"]).resolve(), Path(m["worktree"]).resolve())
        self.assertEqual(got["network"], {"allowedDomains": ["registry.npmjs.org", "localhost:5173"],
                                          "deniedDomains": [], "allowLocalBinding": True})
        worker = self.sandbox_of(json.loads(seen.read_text().splitlines()[-1]))["filesystem"]
        self.assertEqual(got["filesystem"]["denyRead"], worker["denyRead"])
        wt = m["worktree"]
        self.assertEqual(got["filesystem"]["denyWrite"], [
            *worker["denyWrite"], f"{wt}/.claude", f"{wt}/.codex", f"{wt}/.agents", f"{wt}/.mcp.json",
            f"{wt}/**/.claude", f"{wt}/**/.codex", f"{wt}/**/.agents", f"{wt}/**/.mcp.json",
            f"{wt}/**/.claude/settings.json", f"{wt}/**/.claude/settings.local.json",
            f"{wt}/**/.claude/hooks", f"{wt}/**/.claude/skills",
        ])
        self.assertIn(str(self.desk.secrets_dir), got["filesystem"]["denyRead"])
        self.assertIn(str(Path.home() / ".ssh"), got["filesystem"]["denyRead"])
        self.assertIn(str(Path(m["worktree"]) / ".git"), got["filesystem"]["denyWrite"])
        allow = got["filesystem"]["allowWrite"]
        self.assertIn(m["worktree"], allow)
        self.assertIn(str(m2), allow)
        self.assertTrue(call["tmp_there"])
        self.assertIn(call["tmpdir"], allow)  # TMPDIR is a folder the setup may write
        self.assertIn("tmp=" + self.commands_tmp(call, allow), (self.desk.tasks_dir / tid / "setup.log").read_text())
        self.assertFalse(Path(call["tmpdir"]).exists())  # removed once the setup ended
        self.assertFalse((self.desk.state_dir / "runs" / tid).exists())  # the settings file too

    def test_without_srt_a_lane_with_setup_or_check_runs_neither_and_one_with_neither_runs(self):
        from hansa.run import try_srt_at_start
        d = Dispatcher(self.desk)
        with self.without_srt():
            m = self.settle(d, self.desk.new_task("Add hello.txt"))
            self.assertEqual(m["state"], "done", m)  # no setup, no check: no srt needed
            self.assertNotIn("srt MISSING", views.status_text(views.status(self.desk)))
            s = self.desk.settings()
            s["lanes"]["a"]["check"] = "echo checked"
            self.assertEqual(self.desk.save_settings(s), [])
            said = views.status_text(views.status(self.desk))  # no server has tried srt: this command's PATH
            self.assertIn("srt MISSING (on the PATH of this command; hansa serve has not tried srt yet", said)
            m = self.settle(d, self.desk.new_task("Add hello.txt again"))
            self.assertEqual(m["state"], "done", m)  # not judged on a check that never ran
            self.assertTrue(m["check"]["could_not_run"])
            self.assertIn("could not run: hansa needs srt", m["check"]["note"])
            self.assertIn("coordinator can do this", m["check"]["note"])
            self.assertIn("npm install -g @anthropic-ai/sandbox-runtime", views.show_text(self.desk, m["id"]))
            self.assertIn("srt MISSING (as hansa serve saw it", views.status_text(views.status(self.desk)))
            s = self.desk.settings()
            s["lanes"]["a"].update(check="", setup="echo installing")
            self.assertEqual(self.desk.save_settings(s), [])
            m = self.settle(d, self.desk.new_task("Add hello.txt once more"))
            self.assertEqual(m["state"], "failed", m)  # the setup could not run, so the worker never started
            self.assertIn("hansa needs srt", m["error"])
            self.assertIn("the machine's problem, not the task's", views.show_text(self.desk, m["id"]))
        self.assertEqual(self.srt_calls(tries=True), [])
        self.assertIn("srt MISSING", views.status_text(views.status(self.desk)))  # the server has not tried again
        self.assertTrue(try_srt_at_start(self.desk)["ran"])  # as a restarted server does
        self.assertNotIn("srt MISSING", views.status_text(views.status(self.desk)))

    def test_status_reports_srt_as_the_server_sees_it(self):
        from hansa.run import try_srt_at_start
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "echo checked"
        self.assertEqual(self.desk.save_settings(s), [])
        rec = try_srt_at_start(self.desk)  # the server's PATH has srt
        self.assertEqual((rec["found"], rec["ran"], rec["path"]), (True, True, str(self.tmp / "bin" / "srt")))
        with self.without_srt():  # the coordinator's has not
            st = views.status(self.desk)
            self.assertEqual(st["srt_missing"], "")
            self.assertNotIn("srt MISSING", views.status_text(st))
            self.assertTrue(st["srt"]["ran"])  # the page reads the same record
        self.assertIn("hansa serve tried srt", views.explain_text(self.desk, "server"))

    def test_an_srt_record_without_a_time_shows_no_time(self):
        from hansa.desk import write_json
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "echo checked"
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.state_dir.mkdir(exist_ok=True)
        write_json(self.desk.state_dir / "srt.json", {"found": True, "path": "/x/srt", "ran": False, "said": "boom"})
        problem = views.status(self.desk)["srt_missing"]
        self.assertIn("srt CANNOT RUN (as hansa serve saw it): it is at /x/srt", problem)
        server = views.explain_text(self.desk, "server")
        self.assertIn("now: hansa serve tried srt: found at /x/srt", server)
        self.assertNotIn("01-01", problem + server)
        self.assertIn("on the PATH hansa serve starts with, never on a lane's", server)

    def test_an_srt_that_is_found_but_cannot_start_runs_no_check_and_does_not_fail_the_task(self):
        ran = self.tmp / "check-ran"
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = f"touch {ran}"
        self.assertEqual(self.desk.save_settings(s), [])
        broken = self.tmp / "nonode"  # srt is a node script; this PATH finds it but has no node
        broken.mkdir()
        (broken / "srt").write_text("#!/bin/sh\necho 'env: node: No such file or directory' >&2\nexit 127\n")
        (broken / "srt").chmod(0o755)
        with unittest.mock.patch.dict(os.environ, {"PATH": f"{broken}{os.pathsep}{os.environ['PATH']}"}):
            m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
            st = views.status(self.desk)
        self.assertEqual(m["state"], "done", m)
        self.assertIsNone(m["check"]["ok"])  # not marked as failing its check
        self.assertIn("could not run: srt", m["check"]["note"])
        self.assertIn("could not start", m["check"]["note"])
        self.assertIn("env: node: No such file or directory", m["check"]["note"])
        self.assertNotIn("workers may not read", m["check"]["note"])
        self.assertFalse(ran.exists())  # nothing ran
        self.assertEqual(self.srt_calls(tries=True), [])
        self.assertIn("srt CANNOT RUN", st["srt_missing"])
        self.assertNotIn("check FAILED", views.status_text(st))
        self.assertIn("check could not run", views.status_text(st))
        shown = views.show_text(self.desk, m["id"])
        self.assertIn("the machine's problem, not the task's", shown)
        self.assertIn("hansa explain server", shown)
        self.assertIn(f"hansa merge {m['id']} --recheck", shown)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "merge", m["id"]])
        said = str(e.exception.code)
        self.assertLess(said.index("--recheck"), said.index("--despite-check"))
        self.assertEqual(self.desk.meta(m["id"])["state"], "done")

    def test_a_limit_s_reset_time_is_read_in_each_form(self):
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo
        from hansa import run
        zone = unittest.mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"})  # the machine's zone, for times that name none
        zone.start()
        self.addCleanup(time.tzset)  # cleanups run last first: TZ is put back, then read again
        self.addCleanup(zone.stop)
        time.tzset()
        berlin, tokyo, ny = ZoneInfo("Europe/Berlin"), ZoneInfo("Asia/Tokyo"), ZoneInfo("America/New_York")
        at = datetime(2026, 10, 8, 12, 0, tzinfo=berlin).timestamp()  # 19:00 in Tokyo
        cases = [
            # a clock time, as Claude Code prints a subscription's limit (within a day: hour, minutes when not :00)
            ("You've hit your session limit · resets 3pm (Europe/Berlin)", datetime(2026, 10, 8, 15, 0, tzinfo=berlin)),
            ("You've hit your session limit · resets 3:30pm (Europe/Berlin) · progress saved",
             datetime(2026, 10, 8, 15, 30, tzinfo=berlin)),
            ("You've hit your session limit · resets 9am (Europe/Berlin)", datetime(2026, 10, 9, 9, 0, tzinfo=berlin)),
            ("Your limit resets at 13:45 UTC", datetime(2026, 10, 8, 13, 45, tzinfo=timezone.utc)),
            ("You've hit your session limit · resets 3pm", datetime(2026, 10, 9, 15, 0, tzinfo=tokyo)),  # passed today
            ("You've hit your session limit · resets 11pm", datetime(2026, 10, 8, 23, 0, tzinfo=tokyo)),
            # a date and time: Claude Code's reset more than a day out; a gateway's spend limit; ISO 8601
            ("You've hit your weekly limit · resets Oct 12, 3pm (Europe/Berlin)", datetime(2026, 10, 12, 15, 0, tzinfo=berlin)),
            ("You've hit your Opus limit · resets Jan 2, 2027, 3:30pm (America/New_York)",
             datetime(2027, 1, 2, 15, 30, tzinfo=ny)),
            ('API Error: 429 {"type":"error","error":{"type":"billing_error","message":"spend limit reached (daily; '
             'resets 2026-10-09 00:00 UTC) — request an increase"}}', datetime(2026, 10, 9, 0, 0, tzinfo=timezone.utc)),
            ("quota exceeded; resets at 2026-10-08T20:00:00+08:00",
             datetime(2026, 10, 8, 20, 0, tzinfo=timezone(timedelta(hours=8)))),
            ("quota exceeded until 2026-10-09 08:00", datetime(2026, 10, 9, 8, 0, tzinfo=tokyo)),  # local time
            # a Unix time
            ("Claude AI usage limit reached|1791460800", datetime.fromtimestamp(1791460800, timezone.utc)),
            ('API Error: 429 {"rate_limits":{"resets_at":1791460800,"rate_limit_type":"five_hour"}}',
             datetime.fromtimestamp(1791460800, timezone.utc)),
            # in N minutes or hours, and a retry-after value passed on
            ("API Error: 429 Rate limit reached for requests. Please try again in 20 minutes.", at + 1200),
            ("API Error: 429 insufficient_quota: usage resets in 3 hours", at + 3 * 3600),
            ("API Error: 429 too many requests, try again in 45s", at + 45),
            ("API Error: 429 rate_limit_error retry-after: 120", at + 120),
        ]
        for text, want in cases:
            with self.subTest(text):
                want = want if isinstance(want, float) else want.timestamp()
                self.assertEqual(run.reset_time(text, at), want)
        for text in ("API Error: 429 rate_limit_error",  # no time: the fixed length
                     "API Error: 429 This request would exceed the rate limit of 50,000 input tokens per minute",
                     "You've hit your session limit · resets 3pm (Mars/Olympus)",  # a zone hansa does not know
                     "usage limit reached; resets 3",  # no clock time
                     "You've hit your weekly limit · resets Oct 7, 3pm (Europe/Berlin) · 2025",  # the day before
                     "usage limit reached|1600000000",  # long past
                     "resets 25:00 UTC"):
            with self.subTest(text):
                self.assertIsNone(run.reset_time(text, at))
        self.assertEqual(run.unusable_reason({"is_error": True, "result": cases[0][0]}, "")[0], "quota")
        # until the reset and a minute, at most 31 days; what it read is said
        s = self.desk.settings()
        t0 = time.time()
        until = run.rest_provider(self.desk, s, "claude", "quota", "out of quota (HTTP 429)",
                                  f"API Error: 429 usage resets in 2 hours")
        self.assertAlmostEqual(until, t0 + 7200 + 60, delta=5)
        self.assertEqual(self.desk.provider_state()["claude"]["rest_how"], "reset")
        until = run.rest_provider(self.desk, s, "claude", "quota", "out of quota",
                                  "Claude AI usage limit reached|" + str(int(t0) + 90 * 86400))
        self.assertAlmostEqual(until, t0 + 31 * 86400, delta=5)

    def test_a_detail_reader_that_raises_does_not_keep_a_run_from_ending(self):
        from hansa import run_providers, run_records, run_results

        def broken(*_):
            raise RuntimeError("a reader broke")
        for owner, name in ((run_records, "usage_of"), (run_providers, "reset_time"), (run_results, "background_left")):
            patch = unittest.mock.patch.object(owner, name, broken)
            patch.start()
            self.addCleanup(patch.stop)
        t0 = time.time()
        m = self.limit_run("You've hit your session limit · resets 3pm (Europe/Berlin)")
        self.assertEqual(m["state"], "queued", m)  # the plainest reading: a limit, with the fixed rest
        self.assertEqual([(a["kind"], a["counted"]) for a in m["attempts"]], [("limit", False)])
        self.assertEqual((m["usage"], m["background_left"]), ({}, []))
        st = self.desk.provider_state()["claude"]
        self.assertEqual(st["rest_how"], "fixed")
        self.assertAlmostEqual(st["cool_until"], t0 + 60 * 30, delta=30)
        events = [json.loads(x) for x in self.desk.events_path.read_text().splitlines()]
        unread = sorted(e["what"] for e in events if e["event"] == "detail_unread")
        self.assertEqual(unread, ["background work left", "reset time", "usage"])
        self.assertTrue(all("a reader broke" in e["error"] for e in events if e["event"] == "detail_unread"))

    def test_a_run_whose_readers_at_its_end_all_break_still_ends(self):
        from hansa import run_records, run_results, run_workers

        def broken(*_, **__):
            raise RuntimeError("a reader broke")
        for owner, name in ((run_records, "usage_of"), (run_records, "usage_from_record"),
                            (run_results, "report_after_notices"), (run_results, "background_left"), (run_workers, "background_left")):
            patch = unittest.mock.patch.object(owner, name, broken)
            patch.start()
            self.addCleanup(patch.stop)
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(m["state"], "done", m)  # on the plainest reading: its own result
        unread = [e["what"] for e in self.events("detail_unread") if e.get("task") == m["id"]]
        self.assertEqual(sorted(set(unread)), ["background work left", "report after notices", "usage"])
        self.assertEqual(unread.count("background work left"), 2)  # resume and finish both read it
        self.assertEqual(unread.count("usage"), 2)  # from its result, then from its session's record

    def test_an_old_network_error_does_not_mark_a_replacement_endpoint_unreachable(self):
        tid = self.provider_result_run(env={"FAKE_NET": f"econnreset:1:{self.tmp / 'starts'}",
                                            "FAKE_NET_NO_COMMIT": "1"})
        s = self.desk.settings()
        s["providers"]["kimi"]["base_url"] = "https://replacement.example.test/anthropic"
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.assert_stale_provider_result(tid, "kimi", "Connection dropped", attempt_kind="network")
        self.assertIn("queued again", m["error"])
        self.assertNotIn("waits until", m["error"])

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_startup_recovery_reads_only_the_recent_log_tail_and_uses_its_time(self):
        from hansa import run
        at = 200000  # a desk stopped long ago still repairs ends near its last event, not near today's clock
        old = self.desk.new_task("Old saved end")
        edge = self.desk.new_task("Exactly one hour before")
        later = self.desk.new_task("After the last event")
        for tid, finished in ((old, at - 3601), (edge, at - 3600), (later, at + 1)):
            self.desk.update(tid, state="done", finished=finished)
        self.desk.events_path.write_bytes(
            (b'{"ts":1,"event":"old_note"}\n' * 100000)
            + b'{"ts":199999,"event":"note","text":"' + ("中é" * run.END_RECOVERY_BYTES).encode() + b'"}\n'
            + json.dumps({"ts": at, "event": "note"}).encode() + b'\n\xff\n[]\n{"ts":"bad"}\nbroken\n')
        with open(self.desk.events_path, "rb") as source, \
                unittest.mock.patch.object(run, "open", create=True) as opened, \
                unittest.mock.patch.object(run, "event_record", wraps=run.event_record) as read:
            opened.return_value = tail = unittest.mock.MagicMock(wraps=source)
            Dispatcher(self.desk).recover_ends()
        self.assertEqual(tail.read.call_args_list, [unittest.mock.call(run.END_RECOVERY_BYTES)])
        read.assert_any_call(json.dumps({"ts": at, "event": "note"}).encode())
        self.assertLess(read.call_count, 20)  # the large old history was neither read nor parsed
        self.assertEqual({e["task"]: e["ts"] for e in notify.read_log(self.desk, 0, 10 ** 7)[0]
                          if e.get("event") == "task_finished"},
                         {edge: at - 3600, later: at + 1})
        pos = notify.log_end(self.desk)
        Dispatcher(self.desk).recover_ends()
        self.assertEqual(notify.log_end(self.desk), pos)

    def test_a_heartbeat_being_written_is_not_read_as_a_server_quiet_since_1970(self):
        from hansa import run
        srv = self.serving()
        p, sock = self.session()
        with self.in_session(p, sock):
            self.hansa_out("notify", "on")
        self.soon(lambda: notify.live_records(self.desk))
        lock = self.desk.state_dir / "serve.lock"
        started = time.time() - 60
        os.utime(lock, (started, started))  # up for a minute
        (self.desk.state_dir / "heartbeat").write_text("")  # the moment a rewrite in place emptied it
        st = run.server_state(self.desk)
        self.assertEqual((st["state"], st["pid"]), ("busy", srv.pid))
        self.assertLess(st["quiet"], 70)  # counted from the server's start, not from 1970
        self.assertLess(views.status(self.desk)["server_seconds_ago"], 70)
        self.posted_through(sock)
        self.assertNotIn("busy or stuck", self.server_posts(sock))
        (self.desk.state_dir / "heartbeat").unlink()  # none at all: the same
        self.assertLess(run.server_state(self.desk)["quiet"], 70)
        self.assertLess(views.status(self.desk)["server_seconds_ago"], 70)
        self.posted_through(sock)
        self.assertNotIn("busy or stuck", self.server_posts(sock))
        self.assertNotIn("stuck", self.hansa_out("status"))

    def test_server_state_reads_real_heartbeat_and_pulse_in_older_and_younger_processes(self):
        from hansa import run
        if run._server_clock() is None:
            self.skipTest("the platform has no shared clock that stops during sleep")
        script = textwrap.dedent('''\
            import json, sys, threading, time
            from pathlib import Path
            from hansa import cli, run
            from hansa.desk import Desk

            desk, role, ready = Desk(Path(sys.argv[1])), sys.argv[2], Path(sys.argv[3])
            if role == "writer":
                held = cli.hold_server_lock(desk)
                assert held is not None
                run.beat(desk)
                # A rounded wall timestamp must be newer than the lock, so this heartbeat is used.
                lock_at = (desk.state_dir / "serve.lock").stat().st_mtime
                deadline = time.time() + 10
                while run.last_round(desk) <= lock_at:
                    assert time.time() < deadline, "heartbeat did not advance past serve.lock"
                    time.sleep(.001)
                    run.beat(desk)
                run.pulse(desk)

                def rounds():  # a live server: it keeps finishing rounds while the readers read
                    while True:
                        time.sleep(.1)
                        run.beat(desk)
                threading.Thread(target=rounds, daemon=True).start()
                sys.stdin.read()  # hold the lock until the parent closes stdin
            else:
                if role == "older":
                    # The age gap exposes Python 3.9's per-process monotonic epoch on macOS.
                    old_enough = time.time() + 5
                    while time.time() < old_enough:
                        time.sleep(.01)
                ready.touch()
                assert sys.stdin.readline().strip() == "read"
                # The writer's latest beat as the reader starts to read, and the wall time once it has read: how
                # long the server has at most been quiet, measured here, whatever this process took to start.
                seen = run.read_json(desk.state_dir / "heartbeat")["at"]
                state = run.server_state(desk)
                state["most"] = time.time() - seen
                print(json.dumps(state))
            ''')

        def start(role):
            proc = subprocess.Popen([sys.executable, "-c", script, str(self.desk.root), role,
                                     str(self.tmp / (role + "-ready"))],
                                    cwd=Path(__file__).resolve().parent.parent,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

            def finish():
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
            self.addCleanup(finish)
            return proc

        older = start("older")
        self.soon(lambda: (self.tmp / "older-ready").exists(), timeout=30)
        writer = start("writer")
        self.soon(lambda: (self.desk.state_dir / "heartbeat").exists()
                  and (self.desk.state_dir / "pulse").exists(), timeout=30)
        # Read while the writer holds the actual serve lock; neither clock is faked.
        for reader in (older, start("younger")):
            out, err = reader.communicate("read\n", timeout=30)
            self.assertEqual(reader.returncode, 0, err)
            state = json.loads(out)
            self.assertEqual((state["state"], state["pid"], state["answers"]), ("up", writer.pid, True))
            # Quiet for no longer than the beats written by the time it read allow: the second is for the beat's
            # wall time against its clock, and for rounding; a reader on a clock of its own is seconds off.
            self.assertLessEqual(state["quiet"], state["most"] + 1, state)
        writer.communicate(timeout=30)
        self.assertEqual(writer.returncode, 0)

    def test_server_state_and_server_news_still_read_a_bare_heartbeat_and_an_old_pulse(self):
        from hansa import run
        at = 1700000000.0
        self.server_recorded_at(at, 1000.0)
        write_json(self.desk.state_dir / "heartbeat", at)
        with unittest.mock.patch.object(time, "time", return_value=at + 16 * 60) as wall, \
                unittest.mock.patch.object(time, "clock_gettime", return_value=1005.0):
            self.assertEqual(run.server_state(self.desk),
                             {"state": "stuck", "pid": os.getpid(), "quiet": 960, "answers": True})
            items, _, _ = notify.server_news(views.status(self.desk), [], True, 0.0, 0.0)
            self.assertIn("16 minutes: busy or stuck", items[0]["line"])
            write_json(self.desk.state_dir / "pulse", {"pid": os.getpid(), "at": at})
            self.assertFalse(run.server_state(self.desk)["answers"])
            wall.return_value = at + 5
            self.assertEqual(run.server_state(self.desk),
                             {"state": "up", "pid": os.getpid(), "quiet": 5, "answers": True})
            self.assertEqual(notify.server_news(views.status(self.desk), [], True, 0.0, 0.0), ([], 0.0, 0.0))

    def test_ask_refuses_an_empty_todo(self):
        for text in ("", "  ", "\n"):
            with self.subTest(text=text), self.assertRaises(SystemExit):
                self.hansa_out("ask", text)
        with self.assertRaises(SystemExit) as e:
            self.desk.add_ask("   ")
        self.assertIn("empty", str(e.exception.code))
        self.assertEqual(self.desk.asks(), [])
        self.assertEqual(self.events("ask"), [])

    def test_a_desk_holding_this_desk_or_a_lane_repository_is_hidden_but_for_what_holds_them(self):
        from hansa import desk as hd, run, up
        self.assertTrue(str(up.desks_file()).startswith(str(self.tmp)))  # never the account's real list
        up.desks_file().parent.mkdir(parents=True, exist_ok=True)
        proj = self.tmp / "outer" / "proj"

        def holds_desk():  # B at live, A at live/sub/desk
            b = init_desk(self.tmp / "live", str(self.repo), "a")
            return init_desk(self.tmp / "live" / "sub" / "desk", str(self.repo), "a"), b, []

        def holds_repo():  # B at outer, one of A's lanes' repositories at outer/proj
            b = init_desk(self.tmp / "outer", str(self.repo), "a")
            proj.mkdir()
            sh("git", "init", "-q", "-b", "main", cwd=proj)
            sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init",
               cwd=proj)
            return init_desk(self.tmp / "a2", str(proj), "a"), b, [str(proj.resolve())]

        for case in (holds_desk, holds_repo):
            with self.subTest(case.__name__):
                a, b, repos = case()
                write_json(up.desks_file(), [{"desk": str(d.root), "hansa": "", "at": 0} for d in (a, b)])
                seen = self.tmp / f"argv-{case.__name__}.jsonl"
                s = a.settings()
                s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
                self.assertEqual(a.save_settings(s), [])
                tid = a.new_task("Add hello.txt")
                with unittest.mock.patch.object(self, "desk", a):  # settle reads the task in self.desk
                    self.assertEqual(self.settle(Dispatcher(a), tid)["state"], "done")  # A's own runs work as before
                argv = json.loads(seen.read_text().splitlines()[-1])
                deny, rules = self.sandbox_of(argv)["filesystem"]["denyRead"], self.denied_by(argv)
                lane, p = a.settings()["lanes"]["a"], a.settings()["providers"]["claude"]
                srt = run.srt_settings(a, lane, "claude", p, Path(lane["repo"]),
                                       str(self.tmp / "t"))["filesystem"]["denyRead"]
                deny_co, launch = cli.permissions(a)["deny"], cli.launch_rules(a, str(self.tmp / "home"))
                for n in ("secrets", ".hansa", "tasks", "notes", "settings.json", "lanes", "events.jsonl",
                          "worktrees", "CLAUDE.md"):
                    x = str(b.root / n)
                    self.assertIn(x, deny)  # the worker's commands
                    self.assertIn(x, srt)  # the setup and the check
                    self.assertIn(f"Read(//{x.lstrip('/')}/**)", rules)  # its Read tool
                    for tool in ("Read", "Edit"):  # the coordinator's session, and one hansa notify-launch starts
                        for end in ("", "/**"):
                            self.assertIn(f"{tool}(//{x.lstrip('/')}{end})", deny_co)
                    self.assertIn(f"Edit(//{x.lstrip('/')}/**)", launch)
                # nothing that holds A or its repository, but A's own fence: not B's folder, nor those on the way
                held = [str(a.root), *repos]
                self.assertFalse([x for x in deny + srt if any(hd._above(x, h) for h in held)
                                  and not hd._above(str(a.root), x)])
                self.assertFalse([r for r in deny_co if r.endswith(f"//{str(b.root).lstrip('/')}/**)")])

    def test_listed_folder_fences(self):
        from hansa import desk as hd, run
        folder = self.tmp.resolve() / "listed"
        write_json(up.desks_file(), [{"desk": str(folder)}])

        def check(fenced, whole=False):
            self.assertEqual([r for r, _ in hd.listed_desks()], [folder] if whole else [])
            self.assertEqual([r for r, _ in hd.listed_desks(include_missing=True)], [folder])
            self.assertEqual(str(folder) in run.worker_read_denials(self.desk), fenced)
            held = hd.holding_desks_parts(self.desk.root, [str(folder / "repo")])
            for name in ("secrets", ".hansa"):
                self.assertEqual(str(folder / name) in held, fenced)
            self.assertNotIn(str(folder), held)

        check(False)  # gone
        folder.mkdir()
        check(False)
        settings, tasks = folder / "settings.json", folder / "tasks"
        settings.write_text("{}")
        tasks.mkdir()
        check(True, whole=True)
        settings.unlink()
        check(False)
        (folder / "secrets").mkdir()
        check(True)
        settings.symlink_to(folder / "gone")
        check(True)
        settings.unlink()
        settings.write_text("{}")
        tasks.rmdir()
        (folder / "secrets").rmdir()
        check(False)
        (folder / ".hansa").mkdir()
        check(True)
        tasks.symlink_to(folder / "gone")
        check(True)
        self.assertIn("another desk", write_problems([str(folder / "cache")], root=self.desk.root)[0])

    def test_listed_folder_nul(self):
        from hansa import run
        folder = self.tmp.resolve() / "listed"
        (folder / "secrets").mkdir(parents=True)
        write_json(up.desks_file(), [{"desk": "/bad\0path"}, {"desk": str(folder)}])
        hidden = run.other_desks_hidden(self.desk)
        self.assertIn(str(folder), hidden)
        self.assertFalse(any("\0" in name for name in hidden))

    def test_listed_folder_private_links(self):
        from hansa import run
        folder = self.tmp.resolve() / "listed"
        folder.mkdir()
        write_json(up.desks_file(), [{"desk": str(folder)}])
        for name in ("secrets", ".hansa"):
            with self.subTest(name=name):
                target = self.tmp.resolve() / ("linked-" + name)
                target.mkdir()
                (target / "private").write_text("private")
                (folder / name).symlink_to(target)
                self.assertIn(str(target), run.worker_read_denials(self.desk))
                self.attachment_refused([target / "private"], "workers may not read")

    def test_listed_folder_unreadable(self):
        from hansa import desk as hd, run
        folder = self.tmp.resolve() / "unreadable"
        folder.mkdir()
        write_json(up.desks_file(), [{"desk": str(folder)}])
        self.addCleanup(folder.chmod, 0o700)
        for mode in (0, 0o100):  # no access, then searchable but unreadable
            with self.subTest(mode=mode):
                folder.chmod(mode)
                if os.access(folder, os.R_OK):
                    self.skipTest("this account can still read the folder without read permission")
                self.assertIn(str(folder), run.worker_read_denials(self.desk))
                self.assertIn(str(folder / "secrets"), hd.holding_desks_parts(folder / "inner", []))
                self.assertEqual(hd.listed_desks(), [])

    def test_other_desks_hidden_leaves_out_a_path_rules_would_misread(self):
        from hansa import desk as hd, run, up
        c = self.other_desk("desk C")
        odd = []
        for name in ("odd [1]", "split) x"):  # a pattern character; a rule Claude Code would split
            root = (self.tmp / name / "desk")
            (root / "tasks").mkdir(parents=True)
            write_json(root / "settings.json", {})  # a desk there, as listed_desks sees one
            odd.append(root.resolve())
        entries = json.loads(up.desks_file().read_text())
        write_json(up.desks_file(), entries + [{"desk": str(r), "hansa": "", "at": 0} for r in odd])
        self.assertEqual(sorted(hd.other_desks(self.desk.root)), sorted([str(c.root), *map(str, odd)]))
        hidden = run.other_desks_hidden(self.desk)
        self.assertIn(str(c.root), hidden)
        self.assertFalse([x for x in hidden if "odd" in x or "split" in x], hidden)
        self.assertFalse([r for r in cli.permissions(self.desk)["deny"] if "split" in r])
        self.assertEqual(self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))["state"], "done")

    def test_a_write_list_may_not_name_a_folder_in_another_listed_desk(self):
        b = self.other_desk("others/desk B")
        s = self.desk.settings()
        s["lanes"]["a"]["write"] = [str(b.root / "cache")]
        said = self.desk.save_settings(s)
        self.assertTrue(said and "another desk on this account's list" in said[0] and str(b.root) in said[0], said)
        s["lanes"]["a"]["write"] = [str(b.root.parent)]  # nor one that holds it
        self.assertIn("another desk", " ".join(self.desk.save_settings(s)))
        s["lanes"]["a"]["write"] = [str(self.tmp / "cache-a")]
        self.assertEqual(self.desk.save_settings(s), [])

    def test_runs_wait_while_the_accounts_list_of_desks_cannot_be_read(self):
        from hansa import up
        listed = up.desks_file()
        self.assertTrue(str(listed).startswith(str(self.tmp)))  # never the account's real list
        self.other_desk()
        kept, d = listed.read_bytes(), Dispatcher(self.desk)
        put = lambda data: lambda: listed.write_bytes(data)
        cases = [("a folder in its place", lambda: (listed.unlink(), listed.mkdir()),
                  lambda: (listed.rmdir(), listed.write_bytes(kept))),
                 # there, but not a list of desks: it cannot say which desks to hide either
                 ("empty", put(b""), put(kept)), ("not JSON", put(b"[{\"desk\": "), put(kept)),
                 ("a JSON object", put(b'{"desk": "/x"}'), put(kept)),
                 ("a link that leads nowhere", lambda: (listed.unlink(), listed.symlink_to(self.tmp / "gone.json")),
                  lambda: (listed.unlink(), listed.write_bytes(kept)))]
        if os.getuid() != 0:  # root reads a file at mode 000
            cases.insert(0, ("mode 000", lambda: listed.chmod(0), lambda: listed.chmod(0o600)))
        for n, (case, close, reopen) in enumerate(cases):
            with self.subTest(case):
                close()
                try:
                    status = self.hansa("status")
                    self.hansa("lane", "set", "a", "write", str(self.tmp / f"cache-{n}"))  # ends cleanly too
                    tid = self.desk.new_task(f"Add hello{n}.txt")
                    for _ in range(3):
                        d.tick()
                    self.assertEqual(self.desk.meta(tid)["state"], "queued")  # waits, not failed
                    shown = views.show_text(self.desk, tid)
                finally:
                    reopen()
                stopped = [x for x in status.splitlines() if x.startswith("STOPPED")]
                self.assertTrue(stopped and str(listed) in stopped[0] and "no run starts" in stopped[0], status)
                if case in ("empty", "not JSON", "a link that leads nowhere"):
                    self.assertIn(f"({case})", stopped[0])
                self.assertIn(f"waits: hansa cannot read the account's list of desks, {listed}", shown)
                self.assertEqual(self.desk.settings()["lanes"]["a"]["write"], [str(self.tmp / f"cache-{n}")])
                self.assertEqual(self.settle(d, tid)["state"], "done")  # readable again: it starts, nothing else done
        for case, gone in (("[]", lambda: listed.write_text("[]")), ("no list at all", listed.unlink)):
            gone()  # nothing to hide, and runs start
            self.assertFalse(views.status(self.desk)["desks_stop"], case)
            self.assertEqual(self.settle(d, self.desk.new_task(f"Add hello-{len(case)}.txt"))["state"], "done")

    def test_a_write_folder_above_the_accounts_list_of_desks_is_refused(self):
        from hansa import up
        s = self.desk.settings()
        for above in (up.desks_file().parent, up.desks_file().parent.parent):
            s["lanes"]["a"]["write"] = [str(above)]
            said = self.desk.save_settings(s)
            self.assertTrue(said and str(above) in said[0] and "account's list of desks" in said[0], said)

    def test_a_lane_cannot_name_the_account_page_key_on_its_write_list(self):
        from hansa.desk import account_web_token_file
        s = self.desk.settings()
        s["lanes"]["a"]["write"] = [str(account_web_token_file())]
        self.assertTrue(any("open the account's page key" in p for p in self.desk.save_settings(s)))

    def test_helpers_effort_refuses_unknown_or_non_string_values_on_save_and_start(self):
        for effort in EFFORTS:
            with self.subTest(effort=effort):
                self.assertEqual(self.page_save(lambda s: s.update(helpers_effort=effort)), self.saved() if effort else {"ok": True, "problems": []})
        before = self.desk.settings_path.read_bytes()
        for bad in ("ultra", "-p", 5, None, False, []):
            with self.subTest(bad=bad):
                said = self.page_save(lambda s: s.update(helpers_effort=bad))
                self.assertFalse(said["ok"])
                [problem] = said["problems"]
                self.assertTrue(problem.startswith("helpers_effort: "), said)
                self.assertIn(", ".join(EFFORTS[1:]), problem)
                self.assertEqual(said["problem_details"][0]["values"]["field"], "helpers_effort")
                self.assertEqual(self.desk.settings_path.read_bytes(), before)

                # Hand-editing the file bypasses page validation, so the coordinator validates before starting.
                write_json(self.desk.settings_path, {**json.loads(before), "helpers_effort": bad})
                code, out, err = self.start_coordinator()
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
                self.assertIn(f"the helpers' effort {bad!r}", err)
                self.assertIn(", ".join(EFFORTS[1:]), err)
                self.assertIn("the principal changes it on the page", err)
                self.desk.settings_path.write_bytes(before)

    def test_an_entry_workers_may_not_read_is_kept_as_the_disk_spells_it(self):
        from hansa.desk import deny_split
        if not self.ignores_case():
            self.skipTest("this disk tells names apart by case")
        good = (self.tmp / "Opt" / "include").resolve()
        good.mkdir(parents=True)
        (self.tmp / "LK").symlink_to(str(good).upper())  # a link, and where it leads, in other spellings
        typed = [str(good.parent).upper() + "/INCLUDE/", str(self.tmp / "lk")]
        self.assertEqual(deny_split(typed), ([str(good)], []))  # the link is the same folder: kept once
        self.assertEqual(deny_split([str(self.tmp / "lk")]), ([str(self.tmp / "LK")], []))  # by its stored name

    def test_a_path_whose_links_cannot_be_followed_is_refused_in_the_lists_that_open_and_crashes_nothing(self):
        # as Python 3.9's realpath does for /proc/1/root on Linux, for any account but root
        from hansa.desk import deny_split
        good, shut = (self.tmp / "opt").resolve(), (self.tmp / "shut").resolve()
        good.mkdir()
        shut.mkdir()
        real = os.path.realpath

        def realpath(p, *a, **k):
            if str(p).startswith((str(shut), "/proc")):
                raise PermissionError(13, "Permission denied", str(p))
            return real(p, *a, **k)
        cannot = "hansa cannot follow its links to see where it leads"
        with unittest.mock.patch("os.path.realpath", realpath), unreadable_proc_root():
            self.assertIn("write cannot include /proc/1/root: it is /proc or inside it",  # named as given, no crash
                          write_problems(["/proc/1/root"])[0])
            self.assertEqual(write_problems([str(shut / "cache")]), [f"write cannot include {shut / 'cache'}: {cannot} "
                                                                    "(a folder on the way cannot be looked into), so "
                                                                    "it cannot check what it would open"])
            self.assertEqual(deny_split([str(shut / "keys")]), ([str(shut / "keys")], []))  # kept: denied as given
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", "write", str(shut / "cache")])
            self.assertIn(cannot, str(e.exception.code))

    def test_a_deny_entry_whose_links_cannot_be_followed_is_kept_and_closes_the_folders_above_it(self):
        from hansa.desk import deny_split
        share = (self.tmp / "share").resolve()
        (share / "lnk").mkdir(parents=True)
        secret = str(share / "lnk" / "secret")
        with self.unfollowable(share / "lnk"):
            told = self.page_save(lambda s: s.update(workers_may_not_read=[secret]))
            self.assertTrue(told["ok"], told)
            self.assertEqual(self.desk.settings()["workers_may_not_read"], [secret])
            kept, said = deny_split([secret])
            self.assertEqual((kept, said), ([secret], []))
            self.assertIn("which the principal keeps workers from reading", write_problems([str(share)], denied=kept)[0])

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    # Tests cannot run as root, so the lookups that decide it are replaced: hansa "runs as root" on
    # "Linux", and the desk's owner is the test's own user, which stands for the account.

    def test_init_for_an_account_refuses_a_link_or_a_folder_with_things_in_it(self):
        self.as_root()
        log, ran = self.stand_in_runuser()
        me = account.name_of(os.getuid())
        target = self.tmp / "system-dir"
        target.mkdir()
        (self.tmp / "planted").symlink_to(target)
        full = self.tmp / "full"
        full.mkdir()
        (full / "x").write_text("")
        given = []
        with unittest.mock.patch("os.chown", lambda *a, **kw: given.append((a, kw))):
            for d in ("planted", "full"):
                with self.assertRaises(SystemExit) as e:
                    main(["init", str(self.tmp / d), "--user", me])
                self.assertIn("must be a new or an empty folder", str(e.exception.code))
            self.assertEqual(given, [])  # nothing was given away
            self.assertFalse(log.exists())
            with self.assertRaises(SystemExit) as done:
                main(["init", str(self.tmp / "new-desk"), "--user", me])
        self.assertEqual(done.exception.code, 0, ran[-1].stderr)
        self.assertEqual(given[0][0][0], self.tmp / "new-desk")
        self.assertEqual(given[0][1], {"follow_symlinks": False})
        self.assertIn("init", json.loads(log.read_text().splitlines()[-1]))  # the rest ran as the account
        self.assertTrue((self.tmp / "new-desk" / "settings.json").is_file())

    def test_workers_run_in_the_sandbox_and_leave_git_history_to_hansa(self):
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        s["lanes"]["a"]["network"] = ["registry.npmjs.org", "*.pypi.org"]
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        argv = json.loads(seen.read_text().splitlines()[-1])
        box = self.sandbox_of(argv)
        self.assertEqual((box["enabled"], box["failIfUnavailable"], box["autoAllowBashIfSandboxed"],
                          box["allowUnsandboxedCommands"]), (True, True, True, False))
        self.assertEqual(box["network"], {"allowedDomains": ["registry.npmjs.org", "*.pypi.org"],
                                          "strictAllowlist": True})  # no local server without localhost
        for d in (self.desk.secrets_dir, self.desk.state_dir, Path.home() / ".ssh", Path.home() / ".claude.json"):
            self.assertIn(str(d), box["filesystem"]["denyRead"])
        self.assertEqual(box["credentials"]["envVars"], [{"name": "ANTHROPIC_AUTH_TOKEN", "mode": "deny"},
                                                         {"name": "ANTHROPIC_API_KEY", "mode": "deny"}])
        self.assertIn("claudeMdExcludes", json.loads(argv[argv.index("--settings") + 1]))  # one object, both in it
        # git history is kept by the sandbox too: the lane's linked worktree's git folders, worked out for real
        wt = Path(self.desk.meta(tid)["worktree"])
        common = (self.repo / ".git").resolve()
        own = Path(subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=wt, capture_output=True,
                                  text=True, check=True).stdout.strip()).resolve()
        self.assertNotEqual(own, common)  # a linked worktree has its own folder under the common one
        self.assertEqual(own.parent.parent, common)
        for f in ("objects", "refs", "packed-refs", "HEAD", "config", "hooks", "info", "logs"):
            self.assertIn(str(common / f), box["filesystem"]["denyWrite"])
        for f in ("HEAD", "logs", "commondir", "gitdir"):
            self.assertIn(str(own / f), box["filesystem"]["denyWrite"])
        self.assertNotIn(str(wt.resolve()), box["filesystem"]["denyWrite"])  # the worktree itself stays writable
        deny = self.denied_by(argv)
        for c in ("commit", "push", "merge", "reset", "stash", "switch", "branch", "checkout", "restore"):
            self.assertIn(f"Bash(git {c}:*)", deny)

        s = self.desk.settings()
        s["lanes"]["a"]["network"] = ["localhost"]
        self.assertEqual(self.desk.save_settings(s), [])
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        self.settle(Dispatcher(self.desk), self.desk.meta(tid)["verify"])
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assertIn("checking another worker's finished task", argv[argv.index("--append-system-prompt") + 1])
        box = self.sandbox_of(argv)
        self.assertEqual((box["enabled"], box["allowUnsandboxedCommands"]), (True, False))
        self.assertEqual(box["network"], {"allowedDomains": ["localhost"], "strictAllowlist": True,
                                          "allowLocalBinding": True})
        deny = self.denied_by(argv)
        self.assertIn("Bash(git commit:*)", deny)
        self.assertIn("Bash(git stash:*)", deny)
        self.assertNotIn("Bash(git checkout:*)", deny)  # a verification may put code back to see a test fail
        self.assertNotIn("Bash(git restore:*)", deny)
        self.assertIn("Bash(git checkout:*)", argv)
        self.assertIn(str(common / "refs"), box["filesystem"]["denyWrite"])

    def test_a_folder_whose_deny_rule_would_split_is_refused_and_never_dropped(self):
        from hansa import run
        out = io.StringIO()
        for bad in (self.tmp / "Work (2024) x" / "desk", self.tmp / "Work (a),b" / "desk"):
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
                main(["init", str(bad)])
            self.assertIn(f"the path {os.path.realpath(bad)} would make rules", str(e.exception.code))
            self.assertIn("move it to a path", str(e.exception.code))
            self.assertFalse(bad.exists())
        ok = self.tmp / "Library" / "Application Support" / "desk"
        with contextlib.redirect_stdout(out):
            main(["init", str(ok)])
        self.assertTrue((ok / "settings.json").is_file())
        repo = self.tmp / "Work (2024) x" / "repo"
        shutil.copytree(self.repo, repo)
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "add", "b", "--repo", str(repo)])
        self.assertIn("move it to a path", str(e.exception.code))
        self.assertNotIn("b", self.desk.settings()["lanes"])
        moved = self.tmp / "Work (2024) x" / "desk"
        shutil.move(str(self.desk.root), str(moved))
        self.desk = Desk(moved)
        self.assertEqual(up.list_desk(self.desk), "")
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "failed", m)
        self.assertIn("hansa started no worker", m["error"])
        self.assertIn(f"the path {os.path.realpath(moved)}", m["error"])
        self.assertIn("move it to a path", m["error"])
        echo = self.tmp / "echo-claude"
        echo.write_text("#!/bin/sh\necho \"$@\"\n")
        echo.chmod(0o755)
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(moved),
                            "coordinator"], capture_output=True, text=True, env={**os.environ, "HANSA_CLAUDE": str(echo)})
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertEqual(r.stdout, "")  # Claude Code never started
        self.assertIn("the coordinator's session was not started", r.stderr)
        self.assertIn("move it to a path", r.stderr)
        self.assertIn("move it to a path", run.paths_problem(self.desk, self.repo))

    def test_workers_may_run_any_command_in_the_sandbox(self):
        from hansa import run
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        self.settle(Dispatcher(self.desk), self.desk.meta(tid)["verify"])
        task, verify = [json.loads(x) for x in seen.read_text().splitlines()[-2:]]
        self.assertIn("checking another worker's finished task", verify[verify.index("--append-system-prompt") + 1])
        for argv, t in ((task, tid), (verify, self.desk.meta(tid)["verify"])):
            self.assertIn("Bash", self.allowed_by(argv))
            deny = self.denied_by(argv)  # weighed before the allow rules, so they still hold
            for r in ("Bash(git commit:*)", "Bash(git push:*)", "Bash(git stash:*)", "ScheduleWakeup",
                      run.rule("Read", self.desk.secrets_dir), run.rule("Read", self.desk.state_dir)):
                self.assertIn(r, deny)
            box = self.sandbox_of(argv)  # `Bash` is safe only while no command can leave the sandbox
            self.assertIs(box["allowUnsandboxedCommands"], False)
            self.assertNotIn("excludedCommands", box)
            prompt = argv[argv.index("--append-system-prompt") + 1]
            self.assertIn("any command runs", prompt)
            self.assertIn("scratch files there, not in this directory", prompt)
            flat = " ".join(prompt.split())  # its own run's folder, in full, as its commands see it; no bare $TMPDIR
            own = run.commands_tmp(self.desk.meta(t)["worker_tmps"][-1]["path"])
            self.assertIn(f"Your temporary folder, {own}, is yours alone", flat)
            self.assertIn("not as $TMPDIR: Claude Code cannot see what a variable stands for", flat)
            self.assertEqual(flat.count("$TMPDIR"), 1)
            self.assertIn("If a command you need is refused", prompt)
        self.assertIn("Bash(git commit:*)", self.denied_by(task))
        self.assertIn("Bash(git checkout:*)", self.allowed_by(verify))

    def test_a_lanes_env_refuses_the_shells_own_names_and_its_file_is_the_desks_alone(self):
        from hansa import run
        for name in ("UID", "EUID", "PPID", "SHELLOPTS", "BASHOPTS", "ZSH_SUBSHELL", "path", "status"):
            s = self.desk.settings()
            s["lanes"]["a"]["env"] = {name: "0"}
            told = self.desk.save_settings(s)
            self.assertTrue(any(f"env {name} cannot be set" in x and "sh, bash or zsh" in x for x in told), (name, told))
            self.assertEqual(self.desk.settings()["lanes"]["a"]["env"], {})
        s = self.desk.settings()  # saved another way: the run's file leaves it out
        s["lanes"]["a"]["env"] = {"UID": "0", "FINE": "1"}
        write_json(self.desk.settings_path, s)
        tid = self.desk.new_task("Add hello.txt")
        f = self.desk.raw_dir(tid) / "lane-env.sh"
        f.write_text("old\n")
        f.chmod(0o644)  # one written before, with the umask's mode
        self.assertEqual(run.env_file(self.desk, tid, s["lanes"]["a"]), {"CLAUDE_ENV_FILE": str(f)})
        text = f.read_text()
        self.assertTrue(text.startswith("export FINE=1\n"), text)
        self.assertNotIn("export UID", text)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        f.unlink(missing_ok=True)  # the safety check stops once (it is renamed then)
        run.env_file(self.desk, tid, s["lanes"]["a"])
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        r = subprocess.run(["/bin/sh", "-c", f". {shlex.quote(str(f))} && echo ran"], capture_output=True, text=True)
        self.assertEqual(r.stdout, "ran\n", r.stderr)

    def test_show_lists_a_refused_call_with_the_reason_claude_code_gave(self):
        s = self.desk.settings()  # on mimo: its session records are in the desk
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://x"}
        s["lanes"]["a"]["providers"] = ["mimo"]
        s["lanes"]["a"]["env"] = {"FAKE_REFUSED": 'B="${TMPDIR:-/tmp}/x" && make'}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-01")
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Build it"))
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(m["denial_reasons"], ["Contains expansion"])
        shown = views.show_text(self.desk, m["id"])
        self.assertIn("calls the worker had no permission for (1):", shown)
        self.assertIn('Bash: B="${TMPDIR:-/tmp}/x" && make; Claude Code said: Contains expansion', shown)
        self.assertNotIn("allowed commands", shown)

    def test_show_full_gives_a_long_refused_call_whole(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://x"}
        s["lanes"]["a"]["providers"] = ["mimo"]
        long = "cd sub && " + " && ".join(f"echo step{i:03d}" for i in range(40)) + " && git stash list"
        self.assertGreater(len(long), 400)
        s["lanes"]["a"]["env"] = {"FAKE_REFUSED": long}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-01")
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Build it"))
        self.assertEqual(m["denials"], [f"Bash: {long}"])  # kept whole on the task
        short = views.show_text(self.desk, m["id"])
        self.assertNotIn("git stash list", short)  # cut, as before
        self.assertIn(f"(whole: hansa show {m['id']} --full)", short)
        full = views.show_text(self.desk, m["id"], full=True)
        self.assertIn(f"  Bash: {long}\n    Claude Code said: Contains expansion", full)

    def test_the_sandbox_keeps_workers_from_the_worktrees_git_file(self):
        from hansa import run
        wt = self.tmp / "wt"
        sh("git", "worktree", "add", "--detach", str(wt), cwd=self.repo)
        deny = run.git_write_deny(wt)
        self.assertIn(str(wt / ".git"), deny)
        self.assertIn(str(wt.resolve() / ".git"), deny)  # with links resolved too (/var is /private/var on macOS)

    def test_the_git_paths_the_sandbox_keeps_are_made_when_missing(self):
        # on Linux the sandbox puts a device nobody can open where a listed path is missing, and git fails on it
        from hansa import run
        packed = self.repo / ".git" / "packed-refs"
        self.assertFalse(packed.exists())  # a repository made with git init has none until refs are packed
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(packed.read_text(), "")
        wt = Path(m["worktree"])
        own = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=wt))
        for f in run.GIT_OWN_DENY:  # but what says a merge is under way: an empty one would say so
            self.assertEqual((own / f).exists(), f not in run.GIT_OPS, f)
        self.assertTrue((own / "logs").is_dir())
        self.assertEqual(self.git_out("status", "--porcelain", cwd=wt), "")  # git_out fails if git does
        self.assertEqual(self.git_out("log", "--format=%H", cwd=wt).splitlines()[0], m["head"])
        self.assertEqual(self.git_out("status", "--porcelain"), "")

        sh("git", "pack-refs", "--all", cwd=self.repo)  # a repository whose packed-refs holds refs keeps them
        held = packed.read_text()
        self.assertIn("refs/heads/main", held)
        lane = self.desk.settings()["lanes"]["a"]
        pname = lane["providers"][0]
        run.lane_sandbox(self.desk, lane, pname, self.desk.settings()["providers"][pname], wt)
        self.assertEqual(packed.read_text(), held)
        self.assertIn("init", self.git_out("log", "--oneline", "main"))

    def test_a_lanes_write_list_is_checked(self):
        s = self.desk.settings()
        cache = self.tmp / "m2"
        s["lanes"]["a"]["write"] = [str(cache), "/opt/cache/npm"]
        self.assertEqual(validate(s, self.desk.root), [])
        for bad in (["m2"], ["~/.m2"], [str(cache), 3], "/opt/cache", [f"/opt/c{i}" for i in range(21)]):
            s["lanes"]["a"]["write"] = bad
            self.assertEqual(validate(s, self.desk.root),
                             ["lane a: write must be a list of up to 20 full paths starting with /, such as "
                              "/Users/me/hansa-cache/shop-desk/a/pip, shop-desk the last two folders joined by -"])
        # the desk (as given, resolved, inside it or around it) and the repository's .git
        for bad in (self.tmp / "desk", self.tmp / "desk" / "secrets", self.desk.root / ".hansa" / "runs", self.tmp,
                    self.tmp / "x" / ".." / "desk"):
            s["lanes"]["a"]["write"] = [str(bad)]
            self.assertEqual(validate(s, self.desk.root), [f"lane a: write cannot include {bad}: it is the desk's, "
                                                           "which holds the keys and hansa's state"], bad)
        for bad in (self.repo / ".git", self.repo / ".git" / "hooks", self.repo.resolve() / ".git" / "refs"):
            s["lanes"]["a"]["write"] = [str(bad)]
            self.assertEqual(validate(s, self.desk.root), [f"lane a: write cannot include {bad}: it is the "
                                                           "repository's .git folder, whose history hansa keeps"])
        before = self.desk.settings_path.read_text()
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "set", "a", "write", str(self.desk.secrets_dir)])
        self.assertIn("it is the desk's", str(e.exception.code))
        self.assertEqual(self.desk.settings_path.read_text(), before)

    def test_a_lanes_write_list_opens_nothing_the_sandbox_keeps_closed(self):
        home, bin_ = self.tmp / "home", self.tmp / "tools" / "bin"
        (home / ".cache").mkdir(parents=True)
        (home / "link").symlink_to(home / ".ssh")
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(self.tmp / "cfg")

        def refused(x):
            s["lanes"]["a"]["write"] = [str(x)]
            return validate(s, self.desk.root)

        with as_home(home, PATH=f"{bin_}:relative/bin:/usr/bin"):
            for ok in (home / "hansa-cache" / "a" / "pip", home / "work" / "cache", self.tmp / "tools" / "cache"):  # a tool's cache
                self.assertEqual(refused(ok), [], ok)
            for x in (home, self.tmp, self.tmp.parent):  # the home folder, or above it (before the desk)
                self.assertEqual(refused(x), [f"lane a: write cannot include {x}: it would open {home}, "
                                              "the home folder of the user hansa runs as"], x)
            for x in (self.tmp / "cfg", self.tmp / "cfg" / "projects"):  # the provider's Claude Code folder
                self.assertEqual(refused(x), [f"lane a: write cannot include {x}: it would open {self.tmp / 'cfg'}, "
                                              "provider claude's Claude Code folder, which workers may not read"])
            for x, f in ((home / ".ssh", ".ssh"), (home / ".config", ".config/gh"), (home / ".aws" / "sso", ".aws"),
                         (home / "link", ".ssh")):  # a login or key: inside, around, or through a link
                self.assertEqual(refused(x), [f"lane a: write cannot include {x}: it would open {home / f}, "
                                              "a login or key that workers may not read"], x)
            for x in (bin_, self.tmp / "tools", Path("/usr")):  # a folder on the PATH, or above one
                d = bin_ if x != Path("/usr") else "/usr/bin"
                self.assertEqual(refused(x), [f"lane a: write cannot include {x}: it would open {d}, "
                                              "a folder on the PATH hansa runs with"], x)
            for x in (bin_ / "git", bin_ / "sub", bin_ / "sub" / "x"):  # inside one: a program hansa may run
                self.assertEqual(refused(x), [
                    f"lane a: write cannot include {x}: it is inside {bin_}, a folder on the PATH hansa runs with: "
                    "a program there runs outside the sandbox (a cache folder goes elsewhere, such as a tools "
                    "folder of the desk's, another volume or /tmp)"], x)
            for x in (self.repo, self.repo / "src"):  # the lane's repository, or inside it
                self.assertEqual(refused(x), [f"lane a: write cannot include {x}: it would open {s['lanes']['a']['repo']}, "
                                              "the lane's repository; workers change code only in their worktree"])
            s["providers"]["claude"]["config_dir"] = ""  # ~/.claude by default
            self.assertIn("provider claude's Claude Code folder", refused(home / ".claude")[0])
            s["providers"]["claude"]["config_dir"] = str(self.tmp / "cfg")  # elsewhere: ~/.claude all the same
            for x in (home / ".claude", home / ".claude" / "hooks", home / ".claude" / ".." / ".claude"):
                self.assertEqual(refused(x), [f"lane a: write cannot include {x}: it would open {home / '.claude'}, "
                                              "the machine owner's Claude Code folder"], x)
            self.assertEqual(refused(home / "claude-cache"), [])  # another folder, by its name
            # a name the sandbox may read as a pattern, there or not, or where a link leads
            odd = [home / n for n in ("a)b", "(x", "star*", "what?", "[br", "br]", "{a,b", "b}")]
            (home / "odd (1)").mkdir()
            (home / "plain").symlink_to(home / "odd (1)")
            for x in (*odd, home / "cache" / "v*" / "pip", home / "odd (1)", home / "plain"):
                told = refused(x)
                self.assertTrue(len(told) == 1 and f"write cannot include {x}: " in told[0]
                                and "may read as a pattern" in told[0], (x, told))
            for x in (f"{home}/.m2\n/etc", f"{home}/.m2\r", f"{home}/be\x07ll", f"{home}/.m2\u2028"):  # as the read list
                told = refused(x)
                self.assertTrue(len(told) == 1 and f"write cannot include {json.dumps(x)}: it has a line break" in told[0],
                                (x, told))
            s["lanes"]["a"]["write"] = [str(home / "work" / "cache"), str(home / "star*")]  # the good one beside it
            self.assertEqual(len(validate(s, self.desk.root)), 1)
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", "write", str(home / "star*")])
            self.assertIn("may read as a pattern", str(e.exception.code))
            before = self.desk.settings_path.read_text()
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", "write", str(home / ".m2"), str(home)])
            self.assertIn("the home folder of the user hansa runs as", str(e.exception.code))
            self.assertEqual(self.desk.settings_path.read_text(), before)

    def test_a_lanes_write_list_reaches_the_sandbox(self):
        from hansa import run
        p = self.desk.settings()["providers"]["claude"]
        box = run.sandbox_settings(self.desk, {"network": []}, "claude", p, self.repo)["sandbox"]
        self.assertNotIn("allowWrite", box["filesystem"])  # the worktree and the temporary folder only
        cache = self.tmp / "m2"
        box = run.sandbox_settings(self.desk, {"write": [str(cache), "/opt/cache"]}, "claude", p, self.repo)["sandbox"]
        self.assertEqual(box["filesystem"]["allowWrite"][0], str(cache))
        self.assertIn(str(cache.resolve()), box["filesystem"]["allowWrite"])  # links resolved too, like denyRead
        self.assertIn("/opt/cache", box["filesystem"]["allowWrite"])
        self.assertIn(str(self.desk.secrets_dir), box["filesystem"]["denyRead"])  # the denials stay as they were
        self.assertIn(str(self.repo.resolve() / ".git" / "refs"), box["filesystem"]["denyWrite"])

    def test_each_kind_of_run_still_reads_its_worktree_its_folders_and_gits(self):
        _, kinds = self.fenced_runs()
        for kind, (fs, opened) in kinds.items():
            for path in opened:
                with self.subTest(kind=kind, path=path):
                    self.assertTrue(self.read_open(fs, path), fs)

    def test_a_lane_repository_inside_the_desk_keeps_its_git_folder_readable(self):
        from hansa import run, run_sandbox
        root = unittest.mock.patch.object(run_sandbox, "WORKER_TMP_ROOT", str(self.tmp / "runs"))
        root.start()
        self.addCleanup(root.stop)
        repo = self.desk.root / "repo-b"
        repo.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=repo)
        (repo / "README.md").write_text("b\n")
        sh("git", "add", ".", cwd=repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=repo)
        self.hansa("lane", "add", "b", "--repo", str(repo))
        wt = self.desk.worktrees_dir / "b"
        sh("git", "worktree", "add", "-q", "--detach", str(wt), cwd=repo)
        s = self.desk.settings()
        fs = run.sandbox_settings(self.desk, s["lanes"]["b"], "claude", s["providers"]["claude"], wt)["sandbox"]["filesystem"]
        for path in (wt / "README.md", repo / ".git" / "HEAD", repo / ".git" / "worktrees" / "b" / "HEAD"):
            with self.subTest(path=path):
                self.assertTrue(self.read_open(fs, path), fs)
        for path in (repo / "README.md", self.desk.settings_path, self.desk.state_dir / "x"):  # the rest stays closed
            with self.subTest(path=path):
                self.assertFalse(self.read_open(fs, path), fs)

    def test_claude_read_rules_leave_worktree_and_temporary_files_open_under_a_configured_home(self):
        from hansa import run, run_sandbox
        seen, home, runs = self.tmp / "argv.jsonl", self.tmp / "account", self.tmp / "runs"
        for folder in (home, runs):
            folder.mkdir()
        s = self.codex_settings()
        # The subscription holds the worktree. The Codex home is an absolute alias for the worker tmp root.
        config = s["providers"]["claude"]["config_dir"] = str(self.desk.worktrees_dir)
        alias = self.tmp / "codex home"
        alias.symlink_to(runs, target_is_directory=True)
        s["providers"]["codex"]["codex_home"] = str(alias)
        s["lanes"]["a"].update(allow=["Read"], env={"FAKE_SHOW_ARGV": str(seen)})
        other_run, other_tree, codex_data = runs / "hansa-other", self.desk.worktrees_dir / "b", runs / "provider data"
        for folder in (other_run, other_tree, codex_data):
            folder.mkdir(parents=True)
            (folder / "private.txt").write_text("synthetic data\n")
        with as_home(home), unittest.mock.patch.object(run_sandbox, "WORKER_TMP_ROOT", str(runs)), \
                unittest.mock.patch.object(tempfile, "tempdir", str(self.tmp)):
            self.assertEqual(self.desk.save_settings(s), [])
            tid = self.desk.new_task("Read fence with overlapping homes", lane="a")
            proc = run.start(self.desk, tid, "a", "claude")
            self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
            self.assertEqual(proc.wait(timeout=60), 0)
        argv = json.loads(seen.read_text().splitlines()[-1])
        meta = self.desk.meta(tid)
        wt, tmp = (Path(meta[k]) for k in ("worktree", "worker_tmp"))
        rules = self.denied_by(argv)
        fs = self.sandbox_of(argv)["filesystem"]
        self.assertIn(config, fs["denyRead"])
        self.assertIn(str(alias), fs["denyRead"])
        self.assertFalse(self.read_open(fs, wt / "README.md"))  # explicit sandbox denial beats the worktree grant
        self.assertTrue(self.read_open(fs, tmp / "mine.txt"))  # lane_sandbox always reopens the run's own tmp
        for path in run.full_paths([wt / "README.md", tmp / "mine.txt", alias / tmp.name / "mine.txt"]):
            self.assertFalse(self.read_ruled(rules, path), path)
        for path in run.full_paths([other_run / "private.txt", other_tree / "private.txt", codex_data / "private.txt",
                                    alias / codex_data.name / "private.txt"]):
            self.assertTrue(self.read_ruled(rules, path), path)

    def test_read_rules_of_a_run_on_a_lane_repository_inside_the_desk_leave_its_git_folder(self):
        from hansa import run, run_sandbox
        root = unittest.mock.patch.object(run_sandbox, "WORKER_TMP_ROOT", str(self.tmp / "runs"))
        (self.tmp / "runs").mkdir()
        root.start()
        self.addCleanup(root.stop)
        repo = self.desk.root / "repo-b"
        repo.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=repo)
        (repo / "README.md").write_text("b\n")
        sh("git", "add", ".", cwd=repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=repo)
        self.hansa("lane", "add", "b", "--repo", str(repo))
        wt = self.desk.worktrees_dir / "b"
        sh("git", "worktree", "add", "-q", "--detach", str(wt), cwd=repo)
        mine = tempfile.mkdtemp(prefix="hansa-t0998-", dir=run_sandbox.WORKER_TMP_ROOT)
        other = tempfile.mkdtemp(prefix="hansa-t0999-", dir=run_sandbox.WORKER_TMP_ROOT)
        rules = run.desk_fence_rules(self.desk, wt, mine)
        for path in (wt / "README.md", repo / ".git" / "HEAD", repo / ".git" / "worktrees" / "b" / "HEAD", Path(mine) / "f"):
            with self.subTest(path=path):
                self.assertFalse(self.read_ruled(rules, path), rules)
        for path in (repo / "README.md", self.desk.settings_path, self.desk.worktrees_dir / "a" / "README.md",
                     Path(other) / "f", self.desk.root / "PAUSED"):  # PAUSED: a name hansa makes, not there now
            with self.subTest(path=path):
                self.assertTrue(self.read_ruled(rules, path), rules)

    def test_write_list_refuses_every_other_lanes_repository_relation(self):
        repo, paths = self.write_repository_relations()
        self.hansa("lane", "add", "c", "--repo", str(repo))
        cache = self.tmp / "cache"
        self.hansa("lane", "set", "a", "write", str(cache))
        before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
        for path in paths:
            with self.subTest(path=path):
                with self.assertRaises(SystemExit) as e:
                    self.hansa("lane", "set", "a", "write", str(self.tmp / "new-cache"), str(path))
                for word in ("nothing was changed", "lane a: write cannot include", str(path), "lane c's repository"):
                    self.assertIn(word, str(e.exception.code))
                self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)

    def test_own_repository_relations_stay_refused_on_the_write_list(self):
        from hansa.desk import deny_split
        repo, paths = self.write_repository_relations()
        self.hansa("lane", "add", "c", "--repo", str(repo))
        before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
        for path in paths:
            with self.subTest(path=path):
                with self.assertRaises(SystemExit) as e:
                    self.hansa("lane", "set", "c", "write", str(path))
                self.assertIn(f"lane c: write cannot include {path}", str(e.exception.code))
                self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)
        # hide closes reads: it refuses the repository and parents, but permits individual contents.
        for path in (repo, repo.parent, paths[5], paths[-1]):
            with self.subTest(hide=path):
                good, bad = deny_split([str(path)], self.desk.root, self.desk.settings()["lanes"])
                self.assertEqual(good, [])
                self.assertIn("lane c's repository", "\n".join(bad))
        for path in (repo / "src", repo / ".git", repo / ".git" / "hooks", paths[6]):
            with self.subTest(hide=path):
                self.assertEqual(deny_split([str(path)], self.desk.root, self.desk.settings()["lanes"])[1], [])

    def test_a_lanes_write_list_opens_no_program_that_runs_outside_the_sandbox(self):
        home = self.tmp / "home"
        home.mkdir()
        path = self.programs_elsewhere()
        tools, brew, share, gitp = self.tmp / "tools", self.tmp / "brew", self.tmp / "share", self.tmp / "gitp"
        (self.tmp / "lv").symlink_to(share / "claude" / "versions")
        (self.tmp / "lpkg").symlink_to(tools / "lib" / "node_modules" / "@anthropic-ai")
        os.environ.pop("HANSA_CLAUDE", None)
        os.environ.pop("HANSA_TMUX", None)
        bad = {share / "claude": f"it would open {share / 'claude'}, where claude is installed",
               share / "claude" / "versions": f"it would open {share / 'claude'}, where claude is installed",
               share / "claude" / "versions" / "2.1.1": f"it would open {share / 'claude'}, where claude is installed",
               share: f"it would open {share / 'claude'}, where claude is installed",  # a folder above it
               self.tmp / "lv": f"it would open {share / 'claude'}, where claude is installed",  # through a link
               tools / "lib" / "node_modules": "where srt is installed",
               tools / "lib" / "node_modules" / "@anthropic-ai" / "sandbox-runtime" / "dist": "where srt is installed",
               tools / "lib" / "node_modules" / "left-pad": "where srt is installed",  # a package srt may load
               self.tmp / "lpkg": "where srt is installed",
               brew / "Cellar": f"it would open {brew / 'Cellar'}, where tmux is installed",
               brew / "Cellar" / "tmux" / "3.4": f"it would open {brew / 'Cellar'}, where tmux is installed",
               brew / "Cellar" / "libevent": f"it would open {brew / 'Cellar'}, where tmux is installed",
               brew / "lib": f"it would open {brew / 'lib'}, where tmux is installed",
               brew / "etc": f"it would open {brew / 'etc'}, where tmux is installed",
               brew / "opt" / "libevent": f"it would open {brew / 'opt'}, where tmux is installed",
               self.tmp / "nodejs" / "lib" / "node_modules": "which holds what node loads when it starts",
               self.tmp / "nodejs" / "bin" / "node": "the program node, which runs outside the sandbox",
               gitp / "libexec" / "git-core": "git's own programs",
               gitp / "libexec": "git's own programs", gitp / "lib": "which holds what git loads when it starts",
               gitp / "etc" / "gitconfig": "the settings git reads for the whole system",
               gitp / "etc": "the settings git reads for the whole system"}
        with as_home(home, PATH=path, XDG_CACHE_HOME="/srv/x/tools/xdg-cache"), self.left_out_together():
            for x, why in bad.items():
                told = self.refused_and_left_out(x, why)
                self.assertIn("outside the sandbox" if "git reads" not in why else "a command git runs", told)
            self.refused_and_left_out("/srv/x/tools/xdg-cache/claude-cli-nodejs", "Claude Code's own files")
            # a build or test tool's cache, in a plain folder of the home folder or outside it, beside the programs too
            fine = ["/srv/x/tools/xdg-cache/pnpm", "/srv/x/tools/xdg-cache/pip", "/srv/x/tools/cache", "/var/cache/x",
                    "/opt/build-cache", str(home / "hansa-cache" / "a" / "pip"), str(home / "work" / "cache"),
                    str(tools / "cache"), str(brew / "var" / "cache"), str(self.tmp / "nodejs" / "cache")]
            self.assertEqual(write_problems(fine, str(self.repo), self.desk.root, self.desk.settings()["providers"]), [])
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", "write", str(share / "claude" / "versions")])
            self.assertIn("where claude is installed", str(e.exception.code))
            self.hansa("lane", "set", "a", "write", *fine)
            self.assertEqual(self.desk.settings()["lanes"]["a"]["write"], fine)

    def test_a_lanes_write_list_opens_no_startup_or_settings_file_nor_where_python_loads_from(self):
        import site
        import sysconfig
        import hansa as package
        home = self.tmp / "home"
        home.mkdir()
        (self.tmp / "lrc").symlink_to(home / ".zshrc")
        shell, git, tmux = "a shell's startup file", "git's settings", "tmux's settings"
        bad = {**{home / n: shell for n in (".bashrc", ".bash_profile", ".profile", ".zshrc", ".zshenv", ".zprofile",
                                           ".zlogin", ".bash_login", ".config/fish/conf.d")},
               self.tmp / "lrc": shell,
               home / ".gitconfig": git, home / ".config" / "git": "it would open", home / ".config" / "git" / "hooks": git,
               home / ".tmux.conf": tmux, home / ".config" / "tmux": tmux,
               home / ".local" / "share" / "claude": "Claude Code's own files",
               home / ".local" / "share": "it would open",
               home / ".cache" / "claude-cli-nodejs" / "x": "Claude Code's own files",
               home / ".cache": "it would open",
               home / "Library" / "Caches" / "claude-cli-nodejs":  # on macOS all of ~/Library is closed before it
                   "it would open" if sys.platform == "darwin" else "Claude Code's own files",
               home / ".srt-settings.json": "srt's settings", home / ".hansa" / "followers": "hansa's own files",
               "/etc/gitconfig": "it would open /etc",
               # where /lib is a link to /usr/lib: "/usr/lib (the same folder as /lib)"; where /usr/lib is the link,
               # the folder it leads to
               "/usr/lib/x": "it would open /lib, " if os.path.islink("/usr/lib") else "it would open /usr/lib"}
        loads = "which the python that runs hansa loads modules from"
        version = f"{sys.version_info[0]}.{sys.version_info[1]}"
        user = home / ".local" / "lib" / f"python{version}" / "site-packages"
        bad.update({user: loads, user.parent: loads, user / "x": loads, home / ".local" / "lib": loads})
        mods = [Path(sysconfig.get_paths()["stdlib"]), Path(sysconfig.get_paths()["stdlib"]) / "json",
                Path(sysconfig.get_paths()["purelib"]), Path(site.getsitepackages()[0]) / "pkg",
                Path(package.__file__).resolve().parent, Path(package.__file__).resolve().parent / "sub"]
        with as_home(home), self.left_out_together():
            for x, why in bad.items():
                self.assertIn("it would open", self.refused_and_left_out(x, why))
            # Python and hansa may share an installation with another program: any fence may refuse first.
            for x in mods:
                self.refused_and_left_out(x, "")
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", "write", str(home / ".m2"), str(home / ".zshenv")])
            self.assertIn(shell, str(e.exception.code))
            with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "xdg"), "ZDOTDIR": str(self.tmp / "z"),
                                                       "BASH_ENV": str(self.tmp / "env.sh")}), \
                    self.left_out_together():
                for x, why in {self.tmp / "xdg" / "git": git, self.tmp / "xdg" / "tmux": tmux,
                               self.tmp / "z" / ".zshenv": shell, self.tmp / "env.sh": shell}.items():
                    self.refused_and_left_out(x, why)
                self.assertEqual(write_problems([str(self.tmp / "xdg" / "pip"), str(self.tmp / "z" / "cache")]), [])

    def test_a_lanes_write_list_holds_in_the_home_folder_only_plain_folders(self):
        from hansa import desk, run
        home = (self.tmp / "home").resolve()
        (home / "work").mkdir(parents=True)
        (home / "work" / "lz").symlink_to(home / ".zsh")
        (self.tmp / "lbun").symlink_to(home / ".bun")
        (self.tmp / "lpip").symlink_to(home / ".cache" / "pip")
        (home / ".cache").mkdir()
        (home / ".cache" / "ln").symlink_to(home / ".nvm")
        only = f"it is inside {home}, the home folder, where a write list may hold only plain folders"
        hidden = [".zsh", ".bun", ".zcompdump", ".gitconfig.local", ".nvm", ".pyenv", ".p10k.zsh", ".gradle",
                  ".npm", ".local/share/pnpm", ".cargo/bin", ".config/x", ".local/bin", ".bun/install",
                  "work/.hidden", "work/plain/.venv/lib", "work/lz", ".cache/ln", "Applications", "Applications/X.app"]
        # a user's caches: shared with what runs outside the sandbox (an updater, corepack, the user's own builds)
        caches = [".cache/pip", ".cache/pip/http", ".cache/node", ".cache/node/corepack", ".cache/codex-runtimes",
                  ".m2/repository", ".m2/repository/org", ".gradle/caches", ".npm/_cacache", ".pnpm-store",
                  ".local/share/pnpm/store", ".cargo/registry", ".cargo/git/db", ".nuget/packages", ".ivy2/cache",
                  ".conan2/p", ".bun/install/cache"]
        with as_home(home), self.left_out_together():
            for x in [home / n for n in hidden + caches] + [self.tmp.resolve() / "lbun", self.tmp.resolve() / "lpip"]:
                told = self.refused_and_left_out(x, only)
                self.assertIn("such as ~/work/cache: a user's caches", told)
                self.assertIn("are shared with what runs outside the sandbox; give the lane a folder of its own, such "
                              "as ~/hansa-cache/<desk>/<lane>/<tool>, and point the tool there with the lane's env: "
                              "PIP_CACHE_DIR, npm_config_cache", told)  # what can be written instead
            in_library = ("Library/Anything", "Library/LaunchAgents", "Library/Application Support/x", "Library/Caches/pip",
                          "Library/Caches/Homebrew", "Library/Caches/com.anthropic.claudefordesktop.ShipIt")
            for x in in_library:
                told = self.refused_and_left_out(home / x, str(home / "Library") if sys.platform == "darwin" else only)
                self.assertNotIn("Caches and folders inside it can be listed", told)  # they cannot
                self.assertIn("~/hansa-cache/<desk>/<lane>/<tool>", told)
            for system in ("linux", "darwin"):  # on either system, whichever fence says it
                with unittest.mock.patch.object(sys, "platform", system):
                    for x in in_library:
                        told = write_problems([str(home / x)])
                        self.assertTrue(len(told) == 1 and "~/hansa-cache/<desk>/<lane>/<tool>" in told[0], (system, told))
                        self.assertNotIn("can be listed)", told[0].replace("nothing in it can be listed", ""))
            self.refused_and_left_out(home / "node_modules", "a folder node loads packages from")
            # ~/.m2 holds Maven's master password, which workers may not read: refused for that first
            self.refused_and_left_out(home / ".m2", f"it would open {home / '.m2' / 'settings-security.xml'}, a login "
                                                    "or key that workers may not read")
            self.assertFalse(hasattr(desk, "PACKAGE_CACHES") or hasattr(desk, "HOME_CACHES"))  # no exception by name
            fine = [str(home / n) for n in ("hansa-cache/a/pip", "hansa-cache/a/npm", "work/cache", "gopher",
                                            "work/go/pkg/mod", "build cache")]
            providers = self.desk.settings()["providers"]
            for x in fine + ["/srv/x/tools/xdg-cache/pnpm", "/tmp/cache"]:
                self.assertEqual(write_problems([x], str(self.repo), self.desk.root, providers), [], x)
            self.hansa("lane", "set", "a", "write", *fine)
            self.assertEqual(self.desk.settings()["lanes"]["a"]["write"], fine)
            self.assertEqual(run.write_list(self.desk, self.desk.settings()["lanes"]["a"]), (fine, []))
            # a list saved earlier, when ~/.cache/pip passed: left out at a run's start, with a line; the rest stays
            s = self.desk.settings()
            s["lanes"]["a"]["write"] = [str(home / ".cache" / "pip"), str(home / "hansa-cache" / "a" / "pip")]
            write_json(self.desk.settings_path, s)
            good, left = run.write_list(self.desk, s["lanes"]["a"])
            self.assertEqual(good, [str(home / "hansa-cache" / "a" / "pip")])
            self.assertEqual(len(left), 1)
            self.assertIn(f"left out of this run: {home / '.cache' / 'pip'}: {only}", left[0])
            p = s["providers"]["claude"]
            for fs in (run.sandbox_settings(self.desk, s["lanes"]["a"], "claude", p, self.repo)["sandbox"]["filesystem"],
                       run.srt_settings(self.desk, s["lanes"]["a"], "claude", p, self.repo, str(self.tmp / "t"))["filesystem"]):
                self.assertIn(str(home / "hansa-cache" / "a" / "pip"), fs["allowWrite"])
                self.assertNotIn(str(home / ".cache" / "pip"), fs["allowWrite"])

    def test_a_lanes_write_list_opens_no_well_known_tool_home_with_a_plain_name(self):
        home = (self.tmp / "home").resolve()
        (home / "work").mkdir(parents=True)
        (home / "work" / "lgo").symlink_to(home / "go")
        with as_home(home), self.left_out_together():
            for top in ("go", "miniconda3", "anaconda3", "miniforge3", "mambaforge"):
                for x in (home / top, home / top / "pkg" / "mod", home / top / "bin"):
                    told = self.refused_and_left_out(x, f"it would open {home / top}, ")
                    self.assertIn("~/hansa-cache/<desk>/<lane>/<tool>", told)
            self.assertIn("Go's default GOPATH", self.refused_and_left_out(home / "work" / "lgo" / "pkg", str(home / "go")))
            self.assertIn("a conda install", write_problems([str(home / "miniconda3" / "envs")])[0])
            fine = [str(home / n) for n in ("gopher", "go-cache", "work/go", "miniconda3x", "hansa-cache/a/go")]
            self.assertEqual(write_problems(fine, str(self.repo), self.desk.root, self.desk.settings()["providers"]), [])

    def test_a_lanes_env_names_may_be_lower_case_and_the_managed_ones_stay_refused_as_spelled(self):
        from hansa import run
        names = {"npm_config_cache": "/c/npm", "npm_config_store_dir": "/c/pnpm", "http_proxy": "http://p:1",
                 "PIP_CACHE_DIR": "/c/pip", "Mixed_Case9": "x", "_x": "y"}
        self.hansa("lane", "set", "a", "env", *[f"{k}={v}" for k, v in names.items()])
        self.assertEqual(self.desk.settings()["lanes"]["a"]["env"], names)
        s = self.desk.settings()
        for bad in ("9x", "a-b", "a.b", "a b", "", "é"):
            s["lanes"]["a"]["env"] = {bad: "x"}
            self.assertEqual(validate(s, self.desk.root), [f"lane a: env {bad} must be NAME=text"])
        for managed in ("CLAUDE_CONFIG_DIR", "HANSA_TASK", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"):
            s["lanes"]["a"]["env"] = {managed: "x"}
            self.assertEqual(validate(s, self.desk.root), [f"lane a: env {managed} is set from the provider, not the lane"])
        for other in ("claude_config_dir", "hansa_task", "anthropic_api_key"):  # another spelling: another variable
            s["lanes"]["a"]["env"] = {other: "x"}
            self.assertEqual(validate(s, self.desk.root), [])

    def test_the_setup_and_check_hansa_runs_get_the_java_prelude_in_the_sandbox(self):
        password = "s3cr%40t-pass"
        srt = self.tmp / "bin" / "srt"  # as the real one, it sets its own proxy inside the sandbox
        srt.write_text(srt.read_text().replace(
            "args = sys.argv[1:]", f"os.environ['HTTPS_PROXY'] = 'http://srt.u%3D:{password}@localhost:4711'\n"
                                   "args = sys.argv[1:]"))
        out = self.tmp / "seen"
        out.mkdir()
        step = lambda name: (f'printf "%s\\n" "$JAVA_TOOL_OPTIONS" "$MAVEN_ARGS" "$TMPDIR" > {out}/{name} && '
                             f'cp "${{MAVEN_ARGS##* }}" {out}/{name}.xml')
        s = self.desk.settings()
        s["lanes"]["a"].update(setup=step("setup"), check=step("check"),
                               env={"MAVEN_ARGS": "-B", "JAVA_TOOL_OPTIONS": "-Dlane=1"})
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True), m)
        for name in ("setup", "check"):
            java, maven, tmpdir = (out / name).read_text().splitlines()
            self.assertEqual(java, f"-Dlane=1 -Djava.io.tmpdir={tmpdir}")  # the lane's kept, the run's folder added
            self.assertEqual(maven, f"-B -gs {tmpdir}/hansa-maven-settings.xml")
            xml = (out / f"{name}.xml").read_text()
            self.assertIn("<host>localhost</host>", xml)
            self.assertIn("<port>4711</port>", xml)
            self.assertIn("<username>srt.u=</username>", xml)
            self.assertIn("<password>s3cr@t-pass</password>", xml)
        said = [f for f in self.desk.root.rglob("*") if f.is_file() and
                any(x in f.read_bytes() for x in (b"s3cr@t", b"s3cr%40t"))]
        self.assertEqual(said, [])  # nothing hansa keeps, no log, holds the password

    def test_an_srt_on_a_lanes_path_is_never_run(self):
        planted, ran = self.tmp / "planted", self.tmp / "planted-ran"
        planted.mkdir()
        (planted / "srt").write_text(f'#!/bin/sh\necho "$@" >> {ran}\nshift 3\nexec "$@"\n')  # put there beforehand
        (planted / "srt").chmod(0o755)
        s = self.desk.settings()
        s["lanes"]["a"].update(env={"PATH": f"{planted}{os.pathsep}{os.environ['PATH']}"}, setup="true",
                               check=f"command -v srt > {self.tmp}/where.txt")
        write_json(self.desk.settings_path, s)  # saved earlier
        from hansa import run
        d = Dispatcher(self.desk)
        m = self.settle(d, self.desk.new_task("Add hello.txt"))
        run.write_try(self.desk, "a", {"id": "y1", "phase": "queued", "asked": time.time()})
        end = time.time() + 20
        while run.read_try(self.desk, "a").get("phase") != "done" and time.time() < end:
            d.tick()
            time.sleep(0.1)
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True), m)
        self.assertFalse(ran.exists(), "hansa ran the srt on the lane's PATH")
        calls = self.srt_calls(tries=True)  # srt came from hansa's own PATH
        self.assertEqual(len(calls), 7, [c["argv"] for c in calls])  # the task's and the try's setup and check
        self.assertFalse([c for c in calls if str(planted) in c["env"].get("PATH", "")])
        # the lane's PATH still reaches the command in the sandbox
        self.assertEqual((self.tmp / "where.txt").read_text().strip(), str(planted / "srt"))

    def test_a_lanes_write_list_opens_nothing_in_the_folder_hansa_is_installed_in(self):
        top = self.tmp.resolve() / "inst"  # an install: the package and bin/hansa, which the coordinator runs
        here = Path(views.__file__).resolve().parent
        shutil.copytree(here, top / "hansa", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(here.parent / "bin", top / "bin")
        code = ("import importlib.util, json, sys\n"  # loaded by its place, so not through a folder python loads from
                "spec = importlib.util.spec_from_file_location('hansa', sys.argv[1] + '/hansa/__init__.py',"
                " submodule_search_locations=[sys.argv[1] + '/hansa'])\n"
                "sys.modules['hansa'] = m = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(m)\n"
                "from hansa.desk import write_problems\n"
                "print(json.dumps([write_problems([x]) for x in sys.argv[2:]]))")
        asked = [top / "bin", top / "bin" / "hansa", top / "cache", top, top / "hansa" / "x", self.tmp.resolve() / "cache"]
        (self.tmp / "cwd").mkdir()
        r = subprocess.run([sys.executable, "-c", code, str(top), *map(str, asked)], capture_output=True, text=True,
                           cwd=str(self.tmp / "cwd"), env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
        self.assertEqual(r.returncode, 0, r.stderr)
        told = json.loads(r.stdout)
        self.assertEqual(len(told[3]), 1)
        for x, said in zip(asked[:3], told):
            self.assertTrue(len(said) == 1 and f"write cannot include {x}: it would open {top}, the folder hansa is "
                            "installed in (its code and bin/hansa" in said[0], (x, said))
        self.assertIn("hansa's own code", told[4][0])
        self.assertEqual(told[5], [])

    def test_more_tool_homes_are_refused_and_explain_says_a_malformed_write_list_in_one_line(self):
        home = (self.tmp / "home").resolve()
        home.mkdir()
        with as_home(home), self.left_out_together():
            for top, what in (("miniconda", "a conda install"), ("anaconda", "a conda install"),
                              ("micromamba", "a conda install"), ("sdk", "where Go keeps the Go versions it downloads")):
                self.assertIn(what, self.refused_and_left_out(home / top / "bin", f"it would open {home / top}, "))
            self.assertEqual(write_problems([str(home / "sdks"), str(home / "work" / "sdk")]), [])
            for bad in ([str(home / "work"), 7], "/tmp/cache", [["/tmp/cache"]], ["cache"]):
                s = self.desk.settings()
                s["lanes"]["a"]["write"] = bad  # only by editing the settings by hand
                write_json(self.desk.settings_path, s)
                lines = views.explain_text(self.desk, "lane", "a").splitlines()
                at = lines.index("  folders a worker may also write (a build or test tool's cache): none")
                self.assertEqual(lines[at + 1], "    a run leaves out the whole write list: it must be a list of full "
                                                "paths starting with / (the write list is changed with hansa lane set)")
                self.assertFalse(lines[at + 2].startswith("    a run leaves out"), lines[at + 2])

    def test_a_lanes_write_list_opens_nothing_inside_a_folder_on_the_path(self):
        home, bin_ = (self.tmp / "home").resolve(), (self.tmp / "home").resolve() / "bin"
        bin_.mkdir(parents=True)
        tools = (self.tmp / "srv" / "tools").resolve()
        (tools / "bin").mkdir(parents=True)
        (self.tmp / "lbin").symlink_to(tools / "bin")
        with as_home(home, PATH=f"{bin_}:{tools / 'bin'}:/usr/bin:/bin"), self.left_out_together():
            for x, d in {bin_ / "git": bin_, bin_ / "sub" / "x": bin_, tools / "bin" / "git": tools / "bin",
                         tools / "bin" / "new" / "tool": tools / "bin",
                         self.tmp.resolve() / "lbin" / "git": tools / "bin"}.items():  # a git hansa would run
                told = self.refused_and_left_out(x, f"it is inside {d}, a folder on the PATH hansa runs with")
                self.assertIn("a program there runs outside the sandbox (a cache folder goes elsewhere", told)
            for x, d in {bin_: bin_, tools / "bin": tools / "bin", tools: tools / "bin"}.items():  # the folder, and above
                self.refused_and_left_out(x, f"it would open {d}, a folder on the PATH hansa runs with")
            self.assertEqual(len(write_problems(["/bin/sh"])), 1)
            fine = [str(tools / "xdg-cache" / "pnpm"), str(tools / "cache"), str(home / "work" / "cache"), "/tmp/cache"]
            self.assertEqual(write_problems(fine, str(self.repo), self.desk.root, self.desk.settings()["providers"]), [])
        with as_home(home, PATH="/:/usr/bin"):  # a PATH that names the top closes no more than the top
            self.assertEqual(write_problems(["/tmp/cache", str(home / "work" / "cache")]), [])
            self.assertEqual(len(write_problems(["/"])), 1)

    @unittest.skipUnless(sys.platform == "darwin", "on Linux the account, checkout and tools may be under /home")
    def test_macos_checks_settings_and_explains_a_lane_without_looking_under_home(self):
        s = self.desk.settings()
        s["lanes"]["a"]["write"] = [str(self.tmp / "cache")]
        s["workers_may_not_read"] = [str(self.tmp / "private")]
        write_json(self.desk.settings_path, s)
        looks = []

        def watch(fn):
            def look(path, *args, **kwargs):
                if not isinstance(path, int) and os.fsdecode(path).startswith(("/home/", "/System/Volumes/Data/home/")):
                    looks.append(str(path))
                return fn(path, *args, **kwargs)
            return look

        with contextlib.ExitStack() as patches:
            for source in (os, Path):  # older pathlib keeps its own references to the system calls
                for name in ("stat", "lstat", "readlink"):
                    patches.enter_context(unittest.mock.patch.object(source, name, watch(getattr(source, name))))
            self.assertEqual(validate(s, self.desk.root), [])
            self.assertIn(str(self.tmp / "cache"), self.hansa("explain", "lane", "a"))
            self.assertEqual(len(looks), 0, looks[:3])
            # Paths people list themselves still go through the ordinary checks.
            path = "/home/linuxbrew/.linuxbrew/Cellar"
            write_problems([path])
            self.assertIn(path, looks)
            looks.clear()
            self.assertEqual(hansa.desk.deny_split([path]), ([path], []))
            self.assertIn(path, looks)

    def test_linuxbrew_install_and_program_folders_are_protected(self):
        from hansa import desk
        top = "/home/linuxbrew/.linuxbrew"
        folders = [f"{top}/{d}" for d in ("Cellar", "opt", "Caskroom")]
        with as_home(self.tmp, PATH="/usr/bin:/bin", HOMEBREW_PREFIX=""), contextlib.ExitStack() as patches:
            if sys.platform == "darwin":
                # Use the Linux lists and a /home that does not resolve into /System.
                patches.enter_context(unittest.mock.patch.object(desk, "INSTALL_TOPS", (*desk.INSTALL_TOPS, top)))
                patches.enter_context(unittest.mock.patch.object(desk, "BREW_FOLDERS", (*desk.BREW_FOLDERS, *folders)))
                resolve = desk.resolved
                patches.enter_context(unittest.mock.patch.object(desk, "resolved",
                                                                 lambda p: p if p.startswith("/home/") else resolve(p)))
            self.refused_and_left_out(f"{top}/share", f"it would open {top}, where programs are installed")
            kept, problems = desk.deny_split(folders)
            self.assertEqual(kept, [])
            self.assertEqual(len(problems), len(folders))
            for path, why in zip(folders, problems):
                self.assertIn(f"it is {path}, where Homebrew's programs are", why)

    def test_a_lanes_write_list_opens_no_place_programs_are_installed(self):
        home = (self.tmp / "home").resolve()
        home.mkdir()
        prefix = (self.tmp / "brewp").resolve()  # Homebrew somewhere of its own: brew on the PATH says where
        (prefix / "Homebrew" / "bin").mkdir(parents=True)
        (prefix / "bin").mkdir()
        (prefix / "Homebrew" / "bin" / "brew").write_text("#!/bin/sh\n")
        (prefix / "Homebrew" / "bin" / "brew").chmod(0o755)
        (prefix / "bin" / "brew").symlink_to("../Homebrew/bin/brew")
        (self.tmp / "lshare").symlink_to(prefix / "share")
        where = "where programs are installed: what is there runs outside the sandbox"
        bad = {prefix / "Library" / "Homebrew": prefix, prefix / "share" / "zsh" / "site-functions": prefix,
               prefix / "var" / "cache": prefix, prefix / "Homebrew": prefix, self.tmp.resolve() / "lshare" / "zsh": prefix,
               "/opt/homebrew/Library/Homebrew": "/opt/homebrew", "/opt/homebrew/share/zsh/site-functions": "/opt/homebrew",
               "/opt/homebrew/Caskroom": "/opt/homebrew",
               "/Applications/Xcode.app/Contents/Developer/usr/bin/git": "/Applications",
               "/Applications/Xcode.app/Contents/Developer/Library/Frameworks/Python3.framework/Versions/3.9/Resources":
                   "/Applications",
               "/Library/Developer/CommandLineTools/usr/bin": "/Library", "/usr/local/lib": "/usr",
               "/usr/local/share/zsh/site-functions": "/usr", "/usr/local/Cellar": "/usr", "/usr/share/x": "/usr",
               "/nix/store": "/nix", "/snap/node": "/snap", "/var/lib/x": "/var/lib",
               "/opt/local": "/opt/local", "/opt/local/var/macports/build": "/opt/local", "/opt/local/bin/git": "/opt/local",
               "/opt/X11": "/opt/X11", "/opt/X11/lib": "/opt/X11", "/opt/X11/share/cache": "/opt/X11"}
        with as_home(home, PATH=f"{prefix / 'bin'}:/usr/bin:/bin"), self.left_out_together():
            for x, top in bad.items():
                told = self.refused_and_left_out(x, "it would open " if top != "/usr" else "")
                if top not in ("/Applications", "/Library", "/usr") or "/usr/local/share" in str(x):  # else a nearer fence may say it
                    self.assertIn(f"it would open {top}, {where}", told)
            # System libraries and Python's packages may also be inside another program's installation.
            # Keep the refusal checks at saving and run start, without choosing which fence says it first.
            import site
            for x in ("/usr/local/lib", "/usr/local/lib/x", "/usr/lib/x", Path(site.getsitepackages()[0]) / "pkg"):
                self.refused_and_left_out(x, "")
            fine = ["/srv/x/tools/xdg-cache/pnpm", "/tmp/cache", "/opt/cache", "/var/cache/x", "/mnt/big/cache",
                    str(self.tmp.resolve() / "elsewhere" / "cache"), str(home / "work" / "cache")]
            self.assertEqual(write_problems(fine, str(self.repo), self.desk.root, self.desk.settings()["providers"]), [])
        # an account of the system's, whose home folder is where programs are installed too: its own rule holds there
        with as_home("/var/lib/builder"):
            self.assertEqual(write_problems(["/var/lib/builder/work/cache", "/var/lib/builder/hansa-cache/a/pip"]), [])
            for x in ("/var/lib/builder/.zsh", "/var/lib/builder/.cache/pip", "/var/lib/other", "/var/lib/builder", "/var/lib"):
                self.assertEqual(len(write_problems([x])), 1, x)

    def test_worker_home_fences(self):
        from hansa import desk as hd, run
        account, server, alias = (self.tmp.resolve() / n for n in ("account", "server", "alias"))
        alias.symlink_to(account)
        for home in (account, server):
            home.mkdir()
            (home / ".zshenv").write_text("export EXAMPLE=value\n")
        (server / ".ssh").mkdir()
        for value in (server, account, None, alias, self.tmp / "gone[1]", "relative[1]"):
            with self.subTest(HOME=value), as_home(account):
                if value is None:
                    del os.environ["HOME"]
                else:
                    os.environ["HOME"] = str(value)
                homes = [account, server] if value == server else [account]
                self.assertEqual(hd.run_homes(), list(map(str, homes)))
                self.assertEqual(run.worker_home_denials(), [
                    h / n for h in homes for n in (".claude", *hd.home_secrets())
                    if n not in hd.HOME_STARTS[0][1] or n == ".zshenv"])
                closed = run.worker_read_denials(self.desk)
                for home in homes:
                    for name in (".claude", ".zshenv", ".ssh", ".codex"):
                        self.assertEqual(closed.count(str(home / name)), 1)
                    self.assertNotIn(str(home / ".bashrc"), closed)
                page = public_settings(self.desk)["built_in_no_read"]
                shown = [str((Path("~") if h == account else h) / n) for h in homes for n in hd.home_secrets()]
                self.assertEqual([item["path"] for item in page], shown)
                self.assertEqual([item["path"] for item in page if item["exists"]],
                                 [p for p in shown if p.endswith("/.zshenv") or p == str(server / ".ssh")])
                self.assertIn(f"{len(shown)} names", self.hansa("explain", "lane", "a"))
                self.assertIn(", ".join(shown), self.hansa("explain", "lane", "a", "--all"))

    def test_root_is_no_second_home(self):
        from hansa import desk as hd
        alias = self.tmp / "root"
        alias.symlink_to("/")
        for home in ("/", str(alias)):
            with self.subTest(home=home), as_home(self.tmp / "account", HOME=home):
                self.assertEqual(hd.run_homes(), [str(self.tmp / "account")])
                self.assertEqual(write_problems(["/srv/x/.cache/pnpm"]), [])

    def test_worker_home_state(self):
        from hansa import run
        own, server = (self.tmp.resolve() / name for name in ("account", "server"))
        for home in (own, server):
            state = home / ".local/state/hansa"
            state.mkdir(parents=True)
            (state / "account-web-token").write_text("private")
        with as_home(own, HOME=str(server)):
            closed = run.worker_read_denials(self.desk)
            for home in (own, server):
                state = home / ".local/state/hansa"
                self.assertIn(str(state), closed)
                self.attachment_refused([state / "account-web-token"], "workers may not read")
                self.assertIn(str(state), write_problems([str(state)])[0])

    def test_worker_home_rules(self):
        from hansa import run
        own, server = self.tmp.resolve() / "own", self.tmp.resolve() / "server"
        own.mkdir()
        server.mkdir()
        startup = server / ".bashrc"
        startup.write_text("export EXAMPLE=value\n")
        with as_home(own, HOME=str(server)):
            settings = self.desk.settings()
            settings["providers"]["claude"]["config_dir"] = str(self.tmp / "config")
            self.assertEqual(self.desk.save_settings(settings), [])
            lane, p = settings["lanes"]["a"], settings["providers"]["claude"]
            fs = run.sandbox_settings(self.desk, lane, "claude", p, self.repo)["sandbox"]["filesystem"]
            check = run.srt_settings(self.desk, lane, "claude", p, self.repo, str(self.tmp / "check"))["filesystem"]
            rules = run.worker_file_rules(self.desk, run.lane_read_denials(self.desk, "claude", p),
                                          self.repo, str(self.tmp / "run"), self.tmp / "config")
            for name in (".ssh", ".codex", ".bashrc", ".zprofile", ".claude"):
                path = str(server / name)
                for box in (fs, check):
                    self.assertEqual(path in box["denyRead"], name != ".zprofile")
                self.assertIn(f"Read(//{path.lstrip('/')})", rules)
                self.assertIn(path, write_problems([path])[0])
            self.assertEqual(write_problems([str(server / "work/cache")]), [])
            for name, words in ((".gitconfig", "git's settings"), ("go", "GOPATH"), (".cache/pip", "plain folders")):
                self.assertIn(words, write_problems([str(server / name)])[0])
            self.attachment_refused([startup], "workers may not read")
            self.assertIn("workers may not read", self.refused("add", "--file", str(startup)))

    def test_worker_home_codex_exception(self):
        from hansa import run
        account, server = self.tmp.resolve() / "account", self.tmp.resolve() / "server"
        programs = [home / ".codex/packages/codex" for home in (account, server)]
        for program in programs:
            program.parent.mkdir(parents=True)
            program.touch(mode=0o755)
        with as_home(account, HOME=str(server)):
            check = run.worker_read_denials(self.desk, account_codex=False)
            self.assertNotIn(str(account / ".codex"), check)
            self.assertIn(str(server / ".codex"), check)
            s = self.codex_settings()
            s["providers"]["codex"]["codex_path"] = str(programs[0])
            self.assertEqual(validate(s, self.desk.root), [])
            s["providers"]["codex"]["codex_path"] = str(programs[1])
            self.assertIn(str(server / ".codex"), " ".join(validate(s, self.desk.root)))

    def test_worker_home_adapter_login(self):
        from hansa import run
        server = self.tmp.resolve() / "server"
        server.mkdir()
        s = self.codex_settings()
        p = s["providers"]["codex"]
        p.update(codex_home=str(server / ".codex"), codex_path=sys.executable)
        with as_home(self.tmp / "account"):
            self.assertEqual(self.desk.save_settings(s), [])
            with unittest.mock.patch.dict(os.environ, HOME=str(server)):
                self.assertIn(str(server / ".codex"), " ".join(validate(s, self.desk.root)))
                # Already saved before the server started with this HOME.
                self.assertIn(str(server / ".codex"), run.provider_problem(self.desk, self.desk.settings(), "codex"))

    def test_missing_shell_startup_files_are_left_out_of_run_sandboxes(self):
        from hansa import run
        from hansa.desk import HOME_STARTS
        from contrib.codex.tests.codexkit import shim
        home = self.tmp / "shell-home"
        home.mkdir()
        (home / ".zshenv").write_text("export EXAMPLE=value\n")
        target = self.tmp / "shell-startup"
        target.write_text("export EXAMPLE=value\n")
        (home / ".zprofile").symlink_to(target)
        (home / ".zlogin").symlink_to(home / ".bash_login")
        (home / ".config" / "fish").mkdir(parents=True)
        lane, provider = self.desk.settings()["lanes"]["a"], self.desk.settings()["providers"]["claude"]
        for system in ("linux", "darwin"):
            with self.subTest(system=system), unittest.mock.patch.object(sys, "platform", system), \
                    unittest.mock.patch.object(run.account, "LINUX", system == "linux"), \
                    unittest.mock.patch("hansa.run_sandbox.account_home", return_value=str(home)):
                worker = run.sandbox_settings(self.desk, lane, "claude", provider, self.repo)
                check = run.srt_settings(self.desk, lane, "claude", provider, self.repo, str(self.tmp / "check"))
                codex = shim.srt_settings(worker, str(self.repo), str(self.tmp / "codex-tmp"), str(self.tmp / "codex-home"))
                for fs in (worker["sandbox"]["filesystem"], check["filesystem"], codex["filesystem"]):
                    for name in HOME_STARTS[0][1]:
                        self.assertEqual(str(home / name) in fs["denyRead"], os.path.exists(home / name), name)
                    self.assertIn(str(target.resolve()), fs["denyRead"])
                self.assertEqual(sorted(p.relative_to(home).as_posix() for p in home.rglob("*")),
                                 [".config", ".config/fish", ".zlogin", ".zprofile", ".zshenv"])

    def test_what_the_principal_keeps_from_workers_reaches_every_sandbox_and_every_read_tool(self):
        seen = self.tmp / "argv.jsonl"
        keys, token = (self.tmp / "my project" / "keys").resolve(), self.tmp.resolve() / "token.txt"  # one not there yet
        keys.mkdir(parents=True)
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [])
        told = self.page_save(lambda s: s.update(workers_may_not_read=[str(keys), str(token), str(keys) + "/"]))
        self.assertEqual(told, {"ok": True, "problems": []})
        shown = public_settings(self.desk)
        self.assertEqual(shown["settings"]["workers_may_not_read"], [str(keys), str(token), str(keys) + "/"])
        self.assertEqual(shown["deny_skipped"], [])
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        for x in ("S.workers_may_not_read", "T.workersMayNotRead", "DENY_SKIPPED = r.deny_skipped"):
            self.assertIn(x, ui)
        self.assertEqual(ui.count("workersMayNotRead:"), 2)  # said in both languages
        rules = [f"Read(//{str(keys).lstrip('/')})", f"Read(//{str(keys).lstrip('/')}/**)",
                 f"Read(//{str(token).lstrip('/')})", f"Read(//{str(token).lstrip('/')}/**)"]
        # the coordinator cannot set it, and its own changes leave it as the principal set it
        self.hansa("lane", "set", "a", "setup", "true")
        self.hansa("lane", "set", "a", "check", "true")
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(len(self.desk.settings()["workers_may_not_read"]), 3)
        # a worker and a verifier: the sandbox of their commands, and their Read tool
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(m["no_read_left_out"], [])
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid])
        self.settle(Dispatcher(self.desk), self.desk.meta(tid)["verify"])
        task, verify = [json.loads(x) for x in seen.read_text().splitlines()[-2:]]
        self.assertIn("checking another worker's finished task", verify[verify.index("--append-system-prompt") + 1])
        for argv in (task, verify):
            deny = self.sandbox_of(argv)["filesystem"]["denyRead"]
            self.assertEqual((deny.count(str(keys)), deny.count(str(token))), (1, 1))
            for r in rules:
                self.assertIn(r, self.denied_by(argv))
        # the setup and the check of each (srt's settings)
        calls = self.srt_calls()
        self.assertEqual(len(calls), 3)  # the task's setup and check, the verification's setup
        for c in calls:
            self.assertIn(str(keys), c["settings"]["filesystem"]["denyRead"])
            self.assertIn(str(token), c["settings"]["filesystem"]["denyRead"])
        # the coordinator
        r = self.echo_coordinator()
        self.assertEqual(r.returncode, 0, r.stderr)
        for x in rules:
            self.assertIn(x, r.stdout.split("--disallowedTools")[1].split("--model")[0])
        # where the coordinator looks
        told = self.hansa("explain", "lane", "a")
        self.assertIn(f"folders and files the principal keeps from workers", told)
        self.assertIn(f"{keys}, {token}", told)
        self.assertIn("you add to it with hansa hide, and only the principal removes an entry", told)
        # no write list, no folder the coordinator reads and no lane's repository is one, inside one or above one
        for x in (keys, keys / "sub", keys.parent, token):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", "write", str(x)])
            self.assertIn("which the principal keeps workers from reading", str(e.exception.code), x)
        self.assertEqual(self.desk.settings()["lanes"]["a"].get("write", []), [])
        (keys / "sub").mkdir()
        s = self.desk.settings()
        s["lanes"]["a"]["repo"] = str(keys / "sub")
        self.assertTrue(any("repo cannot be" in x and "the principal keeps workers from reading" in x
                            for x in validate(s, self.desk.root)))
        # settings saved before there was such a list work as before
        s = self.desk.settings()
        del s["workers_may_not_read"]
        write_json(self.desk.settings_path, s)
        self.assertEqual(validate(json.loads(self.desk.settings_path.read_text()), self.desk.root), [])
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [])
        tid = self.desk.new_task("Add more.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assertNotIn(str(keys), self.sandbox_of(argv)["filesystem"]["denyRead"])
        self.assertIn(str(self.desk.secrets_dir), self.sandbox_of(argv)["filesystem"]["denyRead"])
        self.assertTrue(self.page_save(lambda s: s.update(cool_minutes=31))["ok"])

    def test_deny_read_fences_the_relay_but_not_python_dependencies(self):
        from hansa import desk as hdesk, run
        code = str(Path(hdesk.__file__).resolve().parent)
        alias = self.tmp / "relay-link"
        alias.symlink_to(Path(code) / "srt_output.py")
        for path in (code, str(Path(code) / "srt_output.py"), str(alias)):
            with self.subTest(path=path):
                _, said, stops = hdesk.deny_parts([path], self.desk.root, {"a": {"repo": code}})
                self.assertEqual(stops, said, "a lane repository overlap must still stop runs")
                self.assertIn("output relay", stops[0])
                refused = self.page_save(lambda s: s.update(workers_may_not_read=[path]))
                self.assertFalse(refused["ok"], refused)
                self.assertIn("output relay", " ".join(refused["problems"]))
        other_code = str(Path(code) / "card.md")  # hiding another file does not hide the relay
        self.assertEqual(hdesk.deny_parts([other_code], self.desk.root), ([other_code], [], []))
        for platform in ("linux", "darwin"):
            for venv in (False, True):
                with self.subTest(platform=platform, venv=venv):
                    folder = self.tmp.resolve() / f"python-{platform}-{venv}"
                    base = folder / ("Python.framework/Versions/3.11" if platform == "darwin" else "base")
                    prefix = folder / "venv" if venv else base
                    stdlib, modules = base / "lib/python3.11", prefix / "lib/python3.11/site-packages"
                    for d in (prefix / "bin", stdlib / "lib-dynload", modules):
                        d.mkdir(parents=True, exist_ok=True)
                    executable = prefix / "bin/python3"
                    executable.symlink_to(sys.executable)
                    (prefix / "pyvenv.cfg").write_text(f"home = {base / 'bin'}\n")
                    beside = folder / "private"
                    beside.mkdir()
                    link = folder / "library-link"
                    link.symlink_to(stdlib, target_is_directory=True)
                    paths = {"stdlib": str(stdlib), "platstdlib": str(stdlib),
                             "purelib": str(modules), "platlib": str(modules)}
                    config = {"LIBDIR": str(base / "lib"), "LDLIBRARY": "libpython3.11.so",
                              "PYTHONFRAMEWORK": "Python" if platform == "darwin" else ""}
                    user_site = folder / "user-site"
                    with unittest.mock.patch.object(hdesk.sys, "platform", platform), \
                            unittest.mock.patch.object(hdesk.sys, "executable", str(executable)), \
                            unittest.mock.patch.object(hdesk.sys, "prefix", str(prefix)), \
                            unittest.mock.patch.object(hdesk.sys, "exec_prefix", str(prefix)), \
                            unittest.mock.patch.object(hdesk.sys, "base_prefix", str(base)), \
                            unittest.mock.patch.object(hdesk.sys, "base_exec_prefix", str(base)), \
                            unittest.mock.patch.object(hdesk.sys, "path", [str(stdlib), str(modules), str(base / "lib/python311.zip")]), \
                            unittest.mock.patch.object(hdesk.sysconfig, "get_paths", return_value=paths), \
                            unittest.mock.patch.object(hdesk.sysconfig, "get_config_var", side_effect=config.get), \
                            unittest.mock.patch.object(hdesk.site, "getsitepackages", return_value=[str(modules)]), \
                            unittest.mock.patch.object(hdesk.site, "getusersitepackages", return_value=str(user_site)), \
                            unittest.mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
                        allowed = [str(executable), str(prefix), str(base), str(stdlib), str(stdlib / "subprocess.py"),
                                   str(modules), str(modules / "package"), str(link), str(base / "lib/python311.zip"),
                                   str(prefix / "pyvenv.cfg"), str(base / "lib/libpython3.11.so"), str(user_site),
                                   str(user_site / "package")]
                        if platform == "darwin":
                            allowed += [str(base / "Python"), str(base / "Resources/Python.app")]
                        for path in allowed:
                            with self.subTest(path=path):
                                good, said, stops = hdesk.deny_parts([path, str(beside)], self.desk.root)
                                self.assertEqual(good, [path, str(beside)])
                                self.assertEqual((said, stops), ([], []))
                                self.assertTrue(self.page_save(lambda s: s.update(workers_may_not_read=[path]))["ok"])
                        self.assertEqual(hdesk.deny_parts([str(beside)], self.desk.root), ([str(beside)], [], []))
        # An old saved entry stops a real worker start with the refusal reason, before any setup or check.
        s = self.desk.settings()
        s["workers_may_not_read"] = [code]
        write_json(self.desk.settings_path, s)
        self.assertIn("output relay", public_settings(self.desk)["no_read_stop"])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "failed")
        self.assertIn("output relay", m["error"])
        self.assertEqual(self.srt_calls(tries=True, sandbox=True), [])

    def test_what_workers_cannot_be_kept_from_reading_is_refused_on_saving_and_left_out_at_start(self):
        from hansa import run, run_sandbox
        home, tools = Path(os.path.expanduser("~")), self.tmp.resolve() / "tools"
        (tools / "bin").mkdir(parents=True)
        seen, good, tmp = self.tmp / "argv.jsonl", self.tmp.resolve() / "keys", self.tmp.resolve()
        link = self.tmp / "link-to-repo"
        link.symlink_to(self.repo)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        bad = {"relative/path": "must be a full path", "/": "the whole machine",
               str(home): "the home folder", str(home.parent): "the home folder",
               str(self.desk.root): "the desk, or a folder above it", str(tmp): "the desk, or a folder above it",
               str(self.repo.resolve()): "lane a's repository", str(link): "lane a's repository",  # where a link leads
               str(tools / "bin"): "a folder on the PATH", str(tools): "a folder on the PATH",
               f"{tmp}/a\nb": "control character", f"{tmp}/be\x07ll": "control character",
               f"{tmp}/a​b": "invisible or direction-changing", f"{tmp}/star*": "read as a pattern",
               f"{tmp}/(x)": "read as a pattern"}
        with unittest.mock.patch.dict(os.environ, {"PATH": f"{tools / 'bin'}{os.pathsep}{os.environ['PATH']}"}):
            for path, why in bad.items():
                told = self.page_save(lambda s: s.update(workers_may_not_read=[str(good), path]))
                self.assertFalse(told["ok"], path)
                self.assertEqual(len(told["problems"]), 1, (path, told))
                self.assertIn(why, told["problems"][0], path)
                self.assertIn("workers cannot be kept from reading", told["problems"][0])
                self.assertEqual(self.desk.settings()["workers_may_not_read"], [])  # nothing was saved
            self.assertFalse(self.page_save(lambda s: s.update(workers_may_not_read="/opt/keys"))["ok"])
            self.assertFalse(self.page_save(lambda s: s.update(workers_may_not_read=[["/opt/keys"]]))["ok"])
            self.assertFalse(self.page_save(lambda s: s.update(workers_may_not_read=["/k"] * 51))["ok"])
            # inside a PATH folder, the desk or the repository, and one that is not there: accepted
            fine = [str(good), str(tools / "bin" / "sub"), str(self.repo.resolve() / "private"), "/nowhere/at/all"]
            self.assertEqual(self.page_save(lambda s: s.update(workers_may_not_read=fine)), {"ok": True, "problems": []})
            # written into settings.json another way: one that would close a lane's repository or a folder on the
            # PATH is left out of a run, which says so in the task; any other stops the run (the next test)
            left = {p: why for p, why in bad.items() if why in ("lane a's repository", "a folder on the PATH")}
            self.assertEqual(len(left), 4)
            s = self.desk.settings()
            s["workers_may_not_read"] = [*bad, str(good)]
            write_json(self.desk.settings_path, s)
            shown = public_settings(self.desk)
            self.assertEqual(len(shown["deny_skipped"]) + len(shown["deny_stops"]), len(bad))  # the page says which
            self.assertEqual(len(shown["deny_stops"]), len(bad) - len(left))
            self.assertIn("hansa starts no worker", shown["no_read_stop"])
            told = self.hansa("explain", "lane", "a")
            self.assertIn(f"not applied, and no run starts: {home}: it is {home}, the home folder", told)
            s["workers_may_not_read"] = [*left, str(good)]
            write_json(self.desk.settings_path, s)
            self.assertEqual((len(public_settings(self.desk)["deny_skipped"]), public_settings(self.desk)["no_read_stop"]),
                             (len(left), ""))
            tid = self.desk.new_task("Add hello.txt")
            with unittest.mock.patch.object(run_sandbox, "WORKER_TMP_ROOT", str(tmp)), \
                    unittest.mock.patch.object(tempfile, "tempdir", str(tmp)):
                m = self.settle(Dispatcher(self.desk), tid)
            self.assertEqual(m["state"], "done", m)
            argv = json.loads(seen.read_text().splitlines()[-1])
            deny = self.sandbox_of(argv)["filesystem"]["denyRead"]
            self.assertIn(str(good), deny)
            self.assertFalse(set(left) & set(deny), deny)
            reads = [r for r in self.denied_by(argv) if r.startswith("Read(") and "keys" not in r]
            self.assertEqual(reads[:8], run.no_read_rules([self.desk.secrets_dir, self.desk.state_dir,
                                                         self.desk.notes_dir, self.desk.root / "CLAUDE.md"]))
            self.assertFalse([r for r in reads if any(p.lstrip("/") in r for p in left)], reads)  # then desk_fence_rules'
            self.assertEqual(len(m["no_read_left_out"]), len(left))
            shown = views.show_text(self.desk, tid)
            for path, why in left.items():
                lines = [x for x in shown.splitlines() if why in x and x.startswith(
                    f"what workers may not read: left out of this run: {path}: ")]
                self.assertEqual(len(lines), 1, (path, shown))
                if why == "a folder on the PATH":  # open to every run, not one lane's
                    self.assertIn("open to every run", lines[0])
                    self.assertNotIn("open to the runs of that lane", lines[0])
                else:
                    self.assertIn("open to the runs of that lane and every other", lines[0])
            self.assertEqual([e["task"] for e in self.events("no_read_left_out")], [tid] * len(left))
            told = self.hansa("explain", "lane", "a")
            self.assertIn(f"not applied: {self.repo.resolve()}: it is {self.repo.resolve()}, lane a's repository", told)
            # the coordinator's start leaves them out too, and says so
            r = self.echo_coordinator()
            self.assertEqual(r.returncode, 0, r.stderr)
            denied = r.stdout.split("--disallowedTools")[1].split("--model")[0]
            self.assertIn(f"Read(//{str(good).lstrip('/')}/**)", denied)
            self.assertNotIn(f"Read(//{str(self.repo.resolve()).lstrip('/')}/**)", denied)
            said = [x for x in r.stderr.splitlines() if f"{tools}: it is {tools / 'bin'}, a folder on the PATH" in x]
            self.assertEqual(len(said), 1, r.stderr)
            self.assertIn("; skipped", said[0])
            self.assertEqual(len(self.events("no_read_skipped")), len(left))

    def test_an_entry_of_what_workers_may_not_read_that_cannot_be_written_as_a_rule_stops_every_run(self):
        seen = self.tmp / "argv.jsonl"
        plain, odd = (self.tmp / "plain").resolve(), (self.tmp / "keys (old)").resolve()
        plain.mkdir()
        odd.mkdir()
        link = self.tmp.resolve() / "keys-link"
        link.symlink_to(plain)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        # a valid list runs: the link is kept from workers as given and where it leads
        self.assertEqual(self.page_save(lambda s: s.update(workers_may_not_read=[str(link)])), {"ok": True, "problems": []})
        done = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), done)["state"], "done")
        deny = self.sandbox_of(json.loads(seen.read_text().splitlines()[-1]))["filesystem"]["denyRead"]
        self.assertTrue({str(link), str(plain)} <= set(deny), deny)
        self.assertEqual(views.status(self.desk)["no_read_stop"], "")
        # a list saved earlier with a parenthesis in a name, and a link changed since to lead to such a place
        for entries, said in (([str(odd)], str(odd)), ([str(link)], str(link))):
            if entries == [str(link)]:
                link.unlink()
                link.symlink_to(odd)
            s = self.desk.settings()
            s["workers_may_not_read"] = entries
            write_json(self.desk.settings_path, s)
            stop = public_settings(self.desk)["no_read_stop"]
            self.assertIn(said, stop)
            for x in ("hansa starts no worker, verifier or coordinator", "()[]{}*?\\",
                      "on the web page, Settings"):
                self.assertIn(x, stop)
            runs = len(seen.read_text().splitlines())
            # the worker
            tid = self.desk.new_task("Add more.txt")
            m = self.settle(Dispatcher(self.desk), tid)
            self.assertEqual(m["state"], "failed", m)
            self.assertIn(stop, m["error"])
            # the verifier
            with contextlib.redirect_stdout(io.StringIO()):
                main(["--desk", str(self.desk.root), "verify", done])
            vid = self.desk.meta(done)["verify"]
            v = self.settle(Dispatcher(self.desk), vid)
            self.assertEqual(v["state"], "failed", v)
            self.assertIn(stop, v["error"])
            self.assertEqual(len(seen.read_text().splitlines()), runs)  # no Claude Code started
            # the coordinator
            r = self.echo_coordinator()
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(stop, r.stderr)
            self.assertNotIn("--disallowedTools", r.stdout)
            # hansa status and the page say it each time
            self.assertIn(f"STOPPED: {stop}", views.status_text(views.status(self.desk)))
            self.assertEqual(public_settings(self.desk)["deny_skipped"], [])
            for x in ("NO_READ_STOP = r.no_read_stop", "section(T.noReadStop", "st.no_read_stop"):
                self.assertIn(x, (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text())

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------

    def test_hansa_hide_adds_an_entry_a_run_started_after_cannot_read(self):
        seen = self.tmp / "argv.jsonl"
        keys = (self.tmp / "keys").resolve()
        keys.mkdir()
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        told, code = self.hide(str(keys))
        self.assertEqual(code, 0, told)
        self.assertIn(f"added to what workers may not read: {keys}\n", told)
        for x in ("Runs that start from now on are kept from it", "a run already going keeps the sandbox it started with",
                  "Read is denied there to the coordinator's session from its next start only when hansa "
                  "coordinator starts it: not to a session hansa notify on recorded, even one hansa up started",
                  "Only the principal removes an entry"):
            self.assertIn(x, told)
        s = self.desk.settings()
        self.assertEqual(s["workers_may_not_read"], [str(keys)])
        self.assertEqual(s["workers_may_not_read_added"][str(keys)]["by"], "coordinator")
        self.assertAlmostEqual(s["workers_may_not_read_added"][str(keys)]["at"], time.time(), delta=60)
        [e] = self.events("no_read_added")
        self.assertEqual((e["path"], e["by"]), (str(keys), "coordinator"))
        # a run that starts afterwards: its sandbox refuses it, and so does its Read tool
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assertIn(str(keys), self.sandbox_of(argv)["filesystem"]["denyRead"])
        self.assertIn(f"Read(//{str(keys).lstrip('/')}/**)", self.denied_by(argv))
        # and the coordinator's next start
        r = self.echo_coordinator()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"Read(//{str(keys).lstrip('/')}/**)", r.stdout.split("--disallowedTools")[1])
        # hansa explain and the page say who added it, and when; an entry the principal saved is the principal's
        mine = str(self.tmp.resolve() / "mine")
        self.assertTrue(self.page_save(lambda s: s["workers_may_not_read"].append(mine))["ok"])
        explained = self.hansa("explain", "lane", "a")
        day = time.strftime("%Y-%m-%d")
        self.assertIn(f"{keys} (added by the coordinator with hansa hide, {day} ", explained)
        self.assertIn(f", {mine}\n", explained)  # no note beside the principal's
        self.assertIn("you add to it with hansa hide, and only the principal removes an entry", explained)
        shown = public_settings(self.desk)["settings"]
        self.assertEqual(list(shown["workers_may_not_read_added"]), [str(keys)])
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        self.assertEqual(ui.count("workersMayNotReadAdded:"), 2)  # said in both languages
        # the coordinator cannot take it out, by hansa hide or by another of its commands; its changes keep it
        s = self.desk.settings()
        s["workers_may_not_read"] = [mine]
        said = self.desk.save_settings(s, by="coordinator")
        self.assertTrue(any("only the principal removes an entry" in x and str(keys) in x for x in said), said)
        self.hansa("lane", "set", "a", "check", "true")
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [str(keys), mine])
        help_ = io.StringIO()
        with contextlib.redirect_stdout(help_), self.assertRaises(SystemExit):
            main(["hide", "--help"])
        self.assertIn("only the principal removes entries, on the web page", " ".join(help_.getvalue().split()))
        self.assertIn("hide", self.hansa("help"))
        # the principal removes it on the page, and hansa's record of it goes with it
        self.assertTrue(self.page_save(lambda s: s.update(workers_may_not_read=[mine]))["ok"])
        self.assertNotIn("workers_may_not_read_added", self.desk.settings())

    def test_hansa_hide_adds_one_path_once_however_it_is_spelled(self):
        keys = (self.tmp / "keys").resolve()
        keys.mkdir()
        link = self.tmp.resolve() / "keys-link"
        link.symlink_to(keys)
        told, code = self.hide(str(keys), str(keys) + "/", f"{keys}/./", str(link))
        self.assertEqual(code, 0, told)
        self.assertEqual(told.count("added to what workers may not read"), 1, told)
        self.assertIn(f"already there: {keys}/ (as {keys})\n", told)
        self.assertIn(f"already there: {link} (as {keys})\n", told)
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [str(keys)])
        told, code = self.hide(str(keys))  # again: nothing changes, nothing is recorded
        self.assertEqual((told, code), (f"already there: {keys}\n", 0))
        self.assertEqual(len(self.events("no_read_added")), 1)
        # one the principal saved is there too
        mine = (self.tmp / "mine").resolve()
        self.assertTrue(self.page_save(lambda s: s["workers_may_not_read"].append(str(mine) + "/"))["ok"])
        self.assertEqual(self.hide(str(mine)), (f"already there: {mine} (as {mine}/)\n", 0))
        self.assertNotIn(str(mine), self.desk.settings()["workers_may_not_read_added"])

    def test_hansa_hide_adds_the_paths_that_pass_when_another_is_refused(self):
        keys, cache = str(self.tmp.resolve() / "keys"), str(self.tmp.resolve() / "cache")
        s = self.desk.settings()
        s["lanes"]["a"]["write"] = [cache]
        self.assertEqual(self.desk.save_settings(s), [])
        page = self.page_save(lambda s: s.update(workers_may_not_read=[cache]))
        self.assertFalse(page["ok"])
        told, code = self.hide(keys, cache)
        self.assertEqual(code, 1, told)
        self.assertIn(f"added to what workers may not read: {keys}\n", told)
        self.assertIn(f"refused: {cache}\n" + "".join(f"  {x}\n" for x in page["problems"]), told)
        self.assertIn("lane a: write cannot include", told)
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [keys])
        self.assertEqual([e["path"] for e in self.events("no_read_added")], [keys])

    def test_hansa_hide_refuses_a_path_an_old_problem_hides_a_new_one_of(self):
        # a listed link pointed into lane a's write folder after both were saved: SHARED/new is a problem of its own,
        # though the page names the old one first
        shared, target = (self.tmp / "SHARED").resolve(), (self.tmp / "target").resolve()
        target.mkdir()
        (shared / "old").mkdir(parents=True)
        link = self.tmp.resolve() / "link"
        link.symlink_to(target)
        s = self.desk.settings()
        s["lanes"]["a"]["write"] = [str(shared)]
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertTrue(self.page_save(lambda s: s.update(workers_may_not_read=[str(link)]))["ok"])
        link.unlink()
        link.symlink_to(shared / "old")
        new = str(shared / "new")
        page = self.page_save(lambda s: s["workers_may_not_read"].append(new))
        self.assertFalse(page["ok"], page)
        told, code = self.hide(new)
        self.assertEqual((told, code), (f"refused: {new}\n" + "".join(f"  {x}\n" for x in page["problems"]), 1))
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [str(link)])
        self.assertEqual(self.events("no_read_added"), [])

    def test_hansa_hide_writes_only_the_list_and_who_added_it(self):
        keys = str(self.tmp.resolve() / "keys")
        s = json.loads(self.desk.settings_path.read_text())
        s.pop("coordinator_compact", None)  # absent, and a blank check: each stays as saved
        s.pop("cool_minutes", None)
        s["lanes"]["a"]["merge_check"] = "   "
        write_json(self.desk.settings_path, s)
        self.assertEqual(self.hide(keys)[1], 0)
        after = json.loads(self.desk.settings_path.read_text())
        self.assertEqual((after.pop("workers_may_not_read"), list(after.pop("workers_may_not_read_added"))), ([keys], [keys]))
        s.pop("workers_may_not_read", None)
        self.assertEqual(after, s)

    def test_only_hansa_hide_writes_who_added_an_entry(self):
        keys, other = str(self.tmp.resolve() / "keys"), str(self.tmp.resolve() / "other")
        self.assertEqual(self.hide(keys)[1], 0)
        record = self.desk.settings()["workers_may_not_read_added"]
        for by in ("coordinator", ""):
            s = self.desk.settings()  # dropped by a save that is not the page's: kept
            s.pop("workers_may_not_read_added")
            self.assertEqual(self.desk.save_settings(s, by=by), [])
            self.assertEqual(self.desk.settings()["workers_may_not_read_added"], record)
            s = self.desk.settings()  # changed, or forged for an entry it adds: not written
            s["workers_may_not_read"] = [keys, other]
            s["workers_may_not_read_added"] = {keys: {"by": "principal", "at": 0}, other: {"by": "coordinator", "at": 0}}
            self.assertEqual(self.desk.save_settings(s, by=by), [])
            self.assertEqual(self.desk.settings()["workers_may_not_read_added"], record)
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [keys, other])

    def test_hansa_hide_with_no_path_or_a_relative_one_changes_nothing(self):
        told, code = self.hide()
        self.assertEqual(told, "")
        self.assertIn("name at least one full path", str(code))
        told, code = self.hide("keys/secret")
        self.assertEqual(code, 1)
        self.assertIn("refused: keys/secret\n  workers cannot be kept from reading keys/secret: it must be a full path "
                      "starting with /", told)
        self.assertNotIn("Runs that start from now on", told)
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [])
        self.assertNotIn("workers_may_not_read_added", self.desk.settings())
        self.assertEqual(self.events("no_read_added"), [])

    def test_a_lanes_write_list_change_is_recorded_for_the_principal(self):
        self.assertNotIn("Tell the principal", self.hansa("lane", "set", "a", "write"))  # [] -> []: no change
        self.assertEqual(self.events("lane_write_changed"), [])
        out = self.hansa("lane", "set", "a", "write", "/opt/m2")
        self.assertIn('write: [] -> ["/opt/m2"]', out)
        self.assertIn("Tell the principal", out)
        self.assertEqual(len(self.events("lane_write_changed")), 1)
        self.assertNotIn("Tell the principal", self.hansa("lane", "set", "a", "write", "/opt/m2"))
        self.hansa("lane", "set", "a", "write", "/opt/m2", "/opt/npm")
        self.assertNotIn("Tell the principal", self.hansa("lane", "set", "a", "write", "/opt/npm", "/opt/m2"))
        self.assertEqual(len(self.events("lane_write_changed")), 2)
        self.assertIn("  folders a worker may also write (a build or test tool's cache): /opt/npm, /opt/m2\n",
                      views.explain_text(self.desk, "lane", "a"))
        self.assertIn("Tell the principal", self.hansa("lane", "set", "a", "write"))
        self.assertEqual([(e["lane"], e["old"], e["new"]) for e in self.events("lane_write_changed")],
                         [("a", [], ["/opt/m2"]), ("a", ["/opt/m2"], ["/opt/m2", "/opt/npm"]),
                          ("a", ["/opt/npm", "/opt/m2"], [])])
        self.assertIn("folders a worker may also write (a build or test tool's cache): none",
                      views.explain_text(self.desk, "lane", "a"))

    def test_a_worker_whose_sandbox_srt_refuses_does_not_start_and_its_task_is_held(self):
        from hansa import alert, run
        self.refusing_srt("settings['filesystem']['denyRead']")
        with unittest.mock.patch("hansa.alert.command", lambda s: "true"):
            tid = self.desk.new_task("Add hello.txt")
            d = Dispatcher(self.desk)
            d.tick()
            m = self.desk.meta(tid)
            self.assertEqual(m["state"], "queued", m)  # held, not failed
            self.assertEqual(m["held"]["part"], "the deny-read list")
            self.assertIn("sandbox-exec: sandbox_apply: Invalid argument (exit 71)", m["held"]["why"])
            self.assertEqual(m.get("attempts", []), [])
            self.assertFalse(m.get("launch"))
            self.assertFalse((self.desk.worktrees_dir / "a" / "hello.txt").exists())  # the worker never ran
            self.assertEqual(self.events("task_started"), [])
            shown = views.status_text(views.status(self.desk))
            self.assertIn("UNABLE TO RUN", shown)
            self.assertIn("the deny-read list", shown)
            self.assertIn("HELD: lane a cannot run", waiting_reason(self.desk, self.desk.settings(), m, set()))
            self.assertIn("the deny-read list", self.hansa("explain", "server"))
            tried = len(self.srt_calls(sandbox=True))
            d.tick()  # the same settings: not tried again, and the task waits
            self.assertEqual(len(self.srt_calls(sandbox=True)), tried)
            self.assertEqual(self.desk.meta(tid)["state"], "queued")
            run.SANDBOX_TRIES.clear()  # as a restart: tried again, held again, and not alerted again
            Dispatcher(self.desk).tick()
            self.assertGreater(len(self.srt_calls(sandbox=True)), tried)
            self.assertEqual(self.desk.meta(tid)["state"], "queued")
            said = [x["text"] for x in alert.queued(self.desk) if x["kind"] == "sandbox"]
            self.assertEqual(len(said), 1, said)
            self.assertIn("lane a cannot run", said[0])
            self.assertIn("the deny-read list", said[0])

    @unittest.mock.patch.object(account, "LINUX", False)
    def test_a_sandbox_that_keeps_what_git_needs_open_holds_the_task_and_names_the_path(self):
        # the stand-in srt answers the write check with one more deny, of a new file in the worktree's own git
        # folder, as a deny pattern read otherwise than meant would keep it: the sandbox starts, and git add would fail
        srt = self.tmp / "bin" / "srt"
        srt.write_text(srt.read_text().replace("EXTRA_DENY = []", "EXTRA_DENY = ['**/worktrees/a/.hansa-try']", 1))
        tid = self.desk.new_task("Add hello.txt")
        Dispatcher(self.desk).tick()
        m = self.desk.meta(tid)
        own = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=self.desk.worktrees_dir / "a"))
        self.assertEqual(m["state"], "queued", m)  # held, not failed
        self.assertEqual(m["held"]["part"], f"the deny-write patterns keep what git needs open: {own}/.hansa-try")
        self.assertEqual(m.get("attempts", []), [])
        self.assertEqual(self.events("task_started"), [])
        self.assertFalse((own / ".hansa-try").exists())
        shown = views.status_text(views.status(self.desk))
        self.assertIn("UNABLE TO RUN", shown)
        self.assertIn("sandbox starts, but the deny-write patterns keep what git needs open", shown)

    def test_the_sandbox_try_runs_its_script_and_passes_when_its_last_line_is_a_kept_path_that_is_kept(self):
        # the stand-in srt runs the try's script for real: the common git folder and worktrees/ read-only stand
        # for the deny patterns, and the script's last line is a new name next to the worktree's own folder
        from hansa import account, run
        self.stand_in_srt("RUN_TRY")
        wt, box = self.try_box()
        common, own = run.git_folders(wt)
        with unittest.mock.patch.object(account, "LINUX", False):
            kept = run.git_needs_kept(wt)
            self.assertEqual(kept[-1], common / "worktrees" / f"{own.name}x")
            self.unwritable(common, common / "worktrees")
            run.SANDBOX_TRIES.clear()
            self.assertEqual(run.try_sandbox(box, wt), {"ok": True})
            self.assertTrue(self.srt_calls(sandbox=True)[-1]["argv"][-1].endswith("/" + run.GIT_OPEN_TRY))
            (common / "worktrees").chmod(0o755)  # a kept path written: named, and removed
            run.SANDBOX_TRIES.clear()
            r = run.try_sandbox(box, wt)
            self.assertEqual((r["ok"], r["part"]), (False, f"the deny-write patterns do not keep {kept[-1]}"))
            self.assertFalse(kept[-1].exists())
            (common / "worktrees").chmod(0o555)
            own.chmod(0o555)  # what git needs open refused
            try:
                run.SANDBOX_TRIES.clear()
                r = run.try_sandbox(box, wt)
            finally:
                own.chmod(0o755)
            self.assertEqual((r["ok"], r["part"]), (False, f"the deny-write patterns keep what git needs open: {own}/.hansa-try"))
        with unittest.mock.patch.object(account, "LINUX", True):  # what is there, opened to append and kept
            kept = run.git_needs_kept(wt)
            self.assertIn(common / "config", kept)
            config = (common / "config").read_bytes()
            self.unwritable(*kept)
            run.SANDBOX_TRIES.clear()
            self.assertEqual(run.try_sandbox(box, wt), {"ok": True})
            self.assertEqual((common / "config").read_bytes(), config)

    def test_the_try_writes_what_each_systems_sandbox_can_keep(self):
        from hansa import account, run
        wt, _ = self.try_box()
        common, own = run.git_folders(wt)
        others = sorted(n for n in os.listdir(common / "worktrees") if n != own.name)
        self.assertIn("other", others)
        with unittest.mock.patch.object(account, "LINUX", False):
            self.assertEqual(run.git_needs_open(wt), [own / "index", own / ".hansa-try"])
            self.assertEqual(run.git_needs_kept(wt), [common / ".hansa-try-kept", common / "worktrees" / f"{own.name}x"])
        with unittest.mock.patch.object(account, "LINUX", True):  # no new names: only what exact entries keep
            self.assertEqual(run.git_needs_open(wt), [own / "index", own / ".hansa-try"])
            self.assertEqual(run.git_needs_kept(wt),
                             [common / "config", *(common / "worktrees" / n / "HEAD" for n in others)])
            self.assertEqual(run.git_needs_kept(self.repo), [])

    def test_the_sandbox_try_is_kept_by_its_settings_and_a_held_task_starts_once_one_passes(self):
        from hansa import run
        flag = self.tmp / "refuse"
        flag.write_text("")
        self.refusing_srt(f"os.path.exists({str(flag)!r}) and settings['filesystem']['denyRead']")
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        tried = len(self.srt_calls(sandbox=True))
        self.assertGreater(tried, 0)
        d.tick()
        self.assertEqual(len(self.srt_calls(sandbox=True)), tried)  # the same settings: not tried again
        s = self.desk.settings()
        s["lanes"]["a"]["network"] = ["example.org"]
        self.assertEqual(self.desk.save_settings(s), [])
        d.tick()  # changed: tried again
        self.assertGreater(len(self.srt_calls(sandbox=True)), tried)
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        flag.unlink()  # fixed; then a restart tries again, and the held task starts by itself
        run.SANDBOX_TRIES.clear()
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(run.sandbox_held(self.desk), {})
        self.assertIn("free", views.status_text(views.status(self.desk)))
        tried = len(self.srt_calls(sandbox=True))
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt again"))
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(len(self.srt_calls(sandbox=True)), tried)  # the lane's next task: the same settings

    def test_a_run_whose_sandbox_cannot_start_is_stopped_and_its_task_held_without_a_try(self):
        from hansa import alert, run
        with unittest.mock.patch("hansa.alert.command", lambda s: "true"):
            tid = self.sandbox_start_run("first", "30")
            d = Dispatcher(self.desk)
            end = time.time() + 20
            while time.time() < end:
                d.tick()
                m = self.desk.meta(tid)
                if m["state"] == "queued" and m.get("held"):
                    break
                time.sleep(0.1)
            self.assertEqual(m["state"], "queued", m)
            self.assertEqual(m["held"]["why"], "the sandbox could not start: sandbox-exec: sandbox_apply: Invalid argument")
            self.assertEqual(m.get("attempts", []), [])  # not counted as a try
            self.assertEqual(len(m.get("earlier_runs") or []), 1)  # but what it used still counts
            self.assertFalse(run.alive(m.get("pid")))
            self.assertIn("a", run.sandbox_held(self.desk))
            d.tick()
            self.assertEqual(self.desk.meta(tid)["state"], "queued")  # not started again while held
            self.assertEqual(len([x for x in alert.queued(self.desk) if x["kind"] == "sandbox"]), 1)

    def test_a_bash_result_as_text_blocks_is_read_for_a_sandbox_that_could_not_start(self):
        from hansa import run
        failed = "sandbox-exec: sandbox_apply: Invalid argument"
        home = self.tmp / "record-home"
        for i, content in enumerate(["Exit code 71\n" + failed, [{"type": "text", "text": "Exit code 71\n" + failed}]]):
            rec = home / "projects" / "-work" / f"s{i}.jsonl"
            rec.parent.mkdir(parents=True, exist_ok=True)
            rec.write_text("".join(json.dumps(r) + "\n" for r in [
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "git status"}}]}},
                {"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True, "content": content}]},
                 "toolUseResult": "Error: Exit code 71\n" + failed}]))
            self.assertEqual(run.sandbox_start_failure(home, f"s{i}"), (failed, None), content)

    def test_a_run_whose_sandbox_fails_after_a_call_that_succeeded_is_left_running(self):
        tid = self.sandbox_start_run("after-ok", "1.5")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertFalse(m.get("held"))

    def test_lane_srt_settings_keep_project_files_readable_and_other_writes_open(self):
        from hansa import run
        cache = self.tmp / "build-cache"
        (cache / ".codex").mkdir(parents=True)
        lane = {**self.desk.settings()["lanes"]["a"], "write": [str(cache)]}
        p = self.desk.settings()["providers"]["claude"]
        nested = self.repo / "ignored" / ".hidden" / "deep"
        nested.mkdir(parents=True)
        (self.repo / ".gitignore").write_text("/ignored/\n")
        (nested / ".agents").mkdir()
        (nested / ".mcp.json").write_text("{}")
        (nested / ".codex").mkdir()
        (nested / ".claude").mkdir()
        settings = nested / ".claude" / "settings.local.json"
        settings.write_text("{}")
        link = self.tmp / "checkout"
        link.symlink_to(self.repo)
        tmp = self.tmp / "command"
        tmp.mkdir()
        (self.repo / "ordinary").symlink_to(cache)
        for linux in (False, True):
            with self.subTest(linux=linux), unittest.mock.patch.object(account, "LINUX", linux):
                box = run.srt_settings(self.desk, lane, "claude", p, link, str(tmp))
                fs = box["filesystem"]
                for wt in (link, self.repo.resolve()):
                    for name in (".claude", ".codex", ".agents", ".mcp.json"):
                        self.assertIn(str(wt / name), fs["denyWrite"])  # even if absent
                        self.assertIn(f"{wt}/**/{name}", fs["denyWrite"])
                        if linux:
                            self.assertIn(str(wt / nested.relative_to(self.repo) / name), fs["denyWrite"])
                self.assertTrue(self.read_open(fs, settings))
                for folder in (nested, tmp, cache):
                    self.assertTrue(may_write(box, folder / "ok.txt"), folder)
                self.assertFalse(any(entry.startswith(f"{cache}/") for entry in fs["denyWrite"]))
                self.assertFalse(any(os.path.lexists(link / name) for name in (".claude", ".agents", ".codex")))

    def test_linux_project_denies_refuse_a_replaceable_settings_link(self):
        from hansa import run
        (self.repo / "sub").mkdir()
        for path, target in ((self.repo / ".claude", "sub"), (self.repo / "sub" / ".mcp.json", "missing")):
            with self.subTest(path=path), unittest.mock.patch.object(account, "LINUX", True):
                path.symlink_to(target)
                with self.assertRaises(run.SrtCannotRun) as held:
                    run.project_write_deny(self.repo)
                self.assertIn(str(path), str(held.exception))
                self.assertEqual(os.readlink(path), target)
                path.unlink()

    def test_linux_project_denies_require_a_readable_directory_listing(self):
        from hansa import run
        folder = self.repo / "unreadable"
        folder.mkdir(mode=0o000)
        self.addCleanup(folder.chmod, 0o700)
        if os.access(folder, os.R_OK):
            self.skipTest("this account can list mode-000 directories")
        with unittest.mock.patch.object(account, "LINUX", True), self.assertRaises(run.SrtCannotRun) as held:
            run.project_write_deny(self.repo)
        self.assertIn(str(folder), str(held.exception))

    def test_linux_lane_try_stops_if_a_project_deny_would_be_read_as_a_glob(self):
        from hansa import run
        config = self.repo / "[app]" / ".agents" / "settings"
        config.parent.mkdir(parents=True)
        config.write_text("original")
        sh("git", "add", ".", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "settings", cwd=self.repo)
        lane = {**self.desk.settings()["lanes"]["a"], "setup": "true"}
        run.write_try(self.desk, "a", {"phase": "queued"})
        with unittest.mock.patch.object(account, "LINUX", True):
            run.start_try(self.desk, "a", lane)
        result = run.read_try(self.desk, "a")
        self.assertTrue(result["could_not_run"], result)
        self.assertIn("[app]/.agents", result["note"])
        self.assertEqual(self.srt_calls(tries=True), [])
        self.assertEqual(list((self.desk.state_dir / run.RUN_TMP_DIR).glob("hansa-setup-*")), [])

    def test_real_lane_srt_refuses_project_changes_and_allows_ordinary_writes(self):
        from hansa import run
        keep_system_git(self)
        path = os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep)
                               if d and (Path(d) / "srt").resolve() != (self.tmp / "bin" / "srt").resolve())
        srt = shutil.which("srt", path=path)
        if not srt:
            skip_in_sandbox(self, "srt is not installed", *NEED_SRT)
        cache = self.tmp / "build-cache"
        cache.mkdir()
        lane = {**self.desk.settings()["lanes"]["a"], "write": [str(cache)]}
        p = self.desk.settings()["providers"]["claude"]
        wt, _ = run.prepare(self.desk, "a", lane, self.desk.meta(self.desk.new_task("Check the sandbox")))
        tmp, own = map(Path, run.run_tmp(self.desk, "check"))
        for directory in {tmp, own}:
            self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        f = tmp / "sandbox.json"
        env = {**os.environ, "PATH": path, "TMPDIR": str(tmp), "CLAUDE_CODE_TMPDIR": str(tmp)}

        def invoke(*args):
            return subprocess.run([srt, "--settings", str(f), "--", *args], cwd=wt, env=env,
                                  capture_output=True, text=True, timeout=120)

        write_json(f, {"filesystem": {"allowWrite": run.full_paths([tmp]), "denyRead": [], "denyWrite": []},
                       "network": {"allowedDomains": [], "deniedDomains": []}})
        probe = invoke("/usr/bin/true")
        if probe.returncode:
            skip_in_sandbox(self, f"no sandbox can be applied here: {(probe.stderr or probe.stdout)[:200]}", *NEED_SRT)
        nested = wt / "src" / "sub" / ".agents"
        nested.mkdir(parents=True)
        (nested / "entry").write_text("original")
        conf = wt / ".claude"
        conf.mkdir(exist_ok=True)
        (conf / "settings.local.json").write_text("{}")
        (wt / ".mcp.json").write_text("{}")
        write_json(f, run.srt_settings(self.desk, lane, "claude", p, wt, str(tmp), own=str(own)))
        # Each refused operation has a writable parent in the fixture. A redirection on ':' runs in a
        # subshell since the shell may exit on a special builtin's redirection error.
        command = """
            set -e
            test "$(cat .claude/settings.local.json)" = '{}'
            test "$(cat src/sub/.agents/entry)" = original
            : > ok.txt
            : > "$1/ok.txt"
            : > "$2/ok.txt"
            if (: > .claude/settings.local.json); then exit 11; fi
            if mkdir -p .claude/skills/x; then exit 12; fi
            if mkdir .codex; then exit 13; fi
            echo replacement > replacement
            if mv -f replacement src/sub/.agents/entry; then exit 14; fi
            if rm .mcp.json; then exit 15; fi
        """
        if not account.LINUX:  # Seatbelt checks the name even in a directory made by this command.
            command += """
                mkdir -p new/sub
                if mkdir -p new/sub/.claude/skills/x; then exit 16; fi
            """
        result = invoke("/bin/sh", "-c", command, "lane-check", str(own), str(cache))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for directory in (wt, cache, own):
            self.assertTrue((directory / "ok.txt").is_file(), directory)
        self.assertEqual((conf / "settings.local.json").read_text(), "{}")
        self.assertFalse((conf / "skills" / "x").exists())
        self.assertEqual((nested / "entry").read_text(), "original")
        self.assertEqual((wt / ".mcp.json").read_text(), "{}")

    def test_the_real_sandbox_starts_with_the_settings_hansa_gives_and_keeps_what_it_should(self):
        # srt itself (installed on GitHub's macOS machines in a run started by hand, with HANSA_TESTS_NEED_SRT=1);
        # elsewhere it skips
        from hansa import run
        keep_system_git(self)
        path = os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep)
                               if d and not (Path(d) / "srt").resolve() == (self.tmp / "bin" / "srt").resolve())
        srt = shutil.which("srt", path=path)
        if not srt:
            skip_in_sandbox(self, "srt is not installed", *NEED_SRT)

        def in_srt(make, *argv):  # make: the settings, given the temporary folder of the run
            t = tempfile.mkdtemp(dir=self.tmp)
            f = Path(t) / "settings.json"
            f.write_text(json.dumps(make(t)))
            return subprocess.run([srt, "--settings", str(f), "--", *argv], cwd=t, capture_output=True, text=True,
                                  env={**os.environ, "PATH": path, "TMPDIR": t, "CLAUDE_CODE_TMPDIR": t}, timeout=120)
        r = in_srt(lambda t: {"network": {"allowedDomains": [], "deniedDomains": []},
                              "filesystem": {"allowWrite": run.full_paths([t]), "denyRead": [], "denyWrite": []}},
                   "/usr/bin/true")
        if r.returncode:
            skip_in_sandbox(self, f"no sandbox can be applied here (inside one already?): srt said "
                                  f"{(r.stderr or r.stdout).strip()[:200]}", *NEED_SRT)
        for i in range(3):  # several linked worktrees
            sh("git", "worktree", "add", "-q", "-b", f"task/t09{i}", str(self.tmp / f"other{i}"), cwd=self.repo)
        s = self.desk.settings()
        lane = s["lanes"]["a"]
        p = s["providers"][lane["providers"][0]]
        wt = run.prepare(self.desk, "a", lane, self.desk.meta(self.desk.new_task("Work")))[0]
        worker = run.sandbox_settings(self.desk, lane, "claude", p, wt)["sandbox"]
        common = run.git_folders(wt)[0].resolve()
        heads = common / "refs" / "heads"
        kept_all = [common / "worktrees" / "other0" / "new", common / "config", common / "hooks" / "new",
                    common / "commondir", common / "zz", common / "-x", common / "9x", heads / "intruder",
                    common / "worktreesb", common / "Worktrees_"]  # new files atop the common folder, for every role

        def next_to(folder, name):  # the names next to an open one: longer, with a capital, a - or a _
            return [folder / f"{name}{x}" for x in ("b", "B", "-", "_", "9")] + [folder / f"{name[:-1]}-"]
        for name, box, w in (("worker", worker, wt), ("verifier", worker, wt)):
            settings = functools.partial(run.sandbox_try_settings, box, w)
            r = in_srt(settings, "/usr/bin/true")
            self.assertEqual(r.returncode, 0, f"{name}: {r.stderr or r.stdout}")
            own = Path(run.git_folders(w)[1]).resolve()
            opened = [own / "index", own / "new-file", *[Path(x) for x in run.git_needs_open(w)]]
            kept = [*kept_all, *next_to(common / "worktrees", own.name)]
            kept += [heads / "task" / "new", common / "objects" / "new"]
            script = Path(tempfile.mkdtemp(dir=self.tmp)) / "writes.sh"
            kept += [Path(x) for x in run.git_needs_kept(w)]
            script.write_text(run.git_open_try(opened, kept))
            r = in_srt(settings, "/bin/sh", str(script))
            self.assertEqual(r.returncode, 0, f"{name}: the try's script exits 0 once it has run: {r.stderr}")
            said = r.stdout.splitlines()
            self.assertEqual([x for x in said if x.startswith("refused: ")], [], f"{name}: kept what git needs open")
            self.assertEqual([x for x in said if x.startswith("not kept: ")], [], f"{name}: left open what it keeps")
            # and hansa's own try of this sandbox passes
            with unittest.mock.patch.dict(os.environ, {"PATH": path}):
                self.assertEqual(run.try_sandbox(box, w), {"ok": True}, name)
            for x in kept:
                self.assertFalse(x.exists() and x not in (common / "config",), (name, x))

    def test_a_workers_sandbox_keeps_the_common_git_folder_and_other_worktrees_folders(self):
        from hansa import run
        seen = self.tmp / "argv.jsonl"
        sh("git", "worktree", "add", "-q", "--detach", str(self.tmp / "wt-other"), cwd=self.repo)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(m["state"], "done", m)
        box = self.sandbox_of(json.loads(seen.read_text().splitlines()[-1]))
        common = (self.repo / ".git").resolve()
        own = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=m["worktree"])).resolve()
        other = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=self.tmp / "wt-other")).resolve()
        self.assertTrue(may_write(box, own / "index"))  # git status and git add still work
        for p in (other / "commondir", other / "gitdir", other / "config.worktree", common / "worktrees" / "later" / "commondir",
                  common / "commondir", common / "config.worktree", common / "index", common / "ORIG_HEAD",
                  common / "refs" / "heads" / "main", own / "commondir", own / "gitdir"):
            self.assertFalse(may_write(box, p), p)
        # the lane's setup and check (srt) may write nothing of git's folders: srt opens none of its own accord
        lane, p = self.desk.settings()["lanes"]["a"], self.desk.settings()["providers"]["claude"]
        fs = run.srt_settings(self.desk, lane, "claude", p, Path(m["worktree"]), str(self.tmp))["filesystem"]
        for x in fs["allowWrite"]:
            self.assertFalse(Path(x).resolve() == common or Path(x).resolve().is_relative_to(common), x)

    def test_a_repository_inside_the_worktree_is_refused_at_a_runs_end_and_removed_before_the_next(self):
        # hansa's git runs outside the sandbox: git looks into a repository inside the worktree under that one's
        # config, whose filter or file monitor is a command. None runs; nothing is committed; the next run removes it
        from hansa import run
        for form in ("folder", "file", "link", "index"):
            for kind in ("filter", "fsmonitor"):
                with self.subTest(form=form, kind=kind):
                    marker = self.tmp / f"ran-{form}-{kind}"
                    tid, wt, base = self.started_run()
                    self.assertFalse(os.path.lexists(wt / "nest" / ".git"))  # the last one's was removed
                    self.plant_repository(wt, form, kind, marker, at="deep/nest")
                    (wt / "work.txt").write_text("work\n")
                    m = run.finish(self.desk, tid, 0)
                    self.assertFalse(marker.exists(), "hansa's git ran a command the worktree's repository names")
                    self.assertEqual(m["state"], "failed", m)
                    self.assertIn("repository inside", m["error"])
                    self.assertIn("deep/nest", m["error"])
                    self.assertIn("remove", m["error"])
                    self.assertEqual(m["head"], "")
                    self.assertEqual(self.git_out("rev-parse", f"task/{tid}"), base)  # nothing committed
                    tid, wt, base = self.started_run("The next one")
                    self.assertFalse(os.path.lexists(wt / "deep" / "nest" / ".git"))
                    self.assertFalse(marker.exists())
                    self.assertNotIn("160000", sh_out("git", "ls-files", "--stage", cwd=wt))
                    self.assertTrue(any(e["event"] == "repository_inside_removed" and e["paths"] == ["deep/nest"]
                                        for e in map(json.loads, self.desk.events_path.read_text().splitlines())))
        # up to 5 are named, and how many more
        tid, wt, base = self.started_run()
        for i in range(7):
            self.plant_repository(wt, "folder", "filter", self.tmp / "ran-many", at=f"many{i}")
        m = run.finish(self.desk, tid, 0)
        self.assertIn("many0, many1, many2, many3, many4 (and 2 more)", m["error"])
        self.assertFalse((self.tmp / "ran-many").exists())
        # a submodule the run's own commit brought in is refused as well: checked against where the run started
        tid, wt, base = self.started_run()
        sh("git", "update-index", "--add", "--cacheinfo", f"160000,{base},vendor/lib", cwd=wt)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Add a dependency", cwd=wt)
        m = run.finish(self.desk, tid, 0)
        self.assertEqual(m["state"], "failed", m)
        self.assertIn("repository inside it, at vendor/lib;", m["error"])
        self.assertEqual(m["head"], "")

    def test_hansas_commit_refuses_a_branch_ref_made_a_link_while_it_commits(self):
        # checked it: read through the link, the base's tip would pass for the branch's, and hansa's commit would
        # rewrite the branch as one commit on the base, dropping its own history
        from hansa import run, run_results
        first = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(first["state"], "done", first)
        tid = self.desk.new_task("Make the badge bigger", lane="a")
        wt = Path(run.prepare(self.desk, "a", self.desk.settings()["lanes"]["a"], self.desk.meta(tid))[0])
        base = self.git_out("rev-parse", "main")
        self.desk.update(tid, state="running", lane="a", provider="claude", worktree=str(wt), session_id="sid-x",
                         model_asked="sonnet", branch=f"task/{tid}", base=base)
        (wt / "own.txt").write_text("the session's own commit\n")
        sh("git", "add", "own.txt", cwd=wt)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "own", cwd=wt)
        ref = self.repo / ".git" / "refs" / "heads" / "task" / tid
        tip = ref.read_text().strip()
        (wt / "left.txt").write_text("left uncommitted\n")
        s = self.desk.settings()
        s["lanes"]["a"]["identity"] = "Ada Lane <ada@example.org>"
        self.assertEqual(self.desk.save_settings(s), [])
        order, wgit, written = [], run.wgit, []

        def linked_in_the_window(desk, w, *args, **kw):  # the link is made after the check, before the ref is moved
            if args[:1] == ("write-tree",):
                ref.write_text("ref: refs/heads/main\n")
            out = wgit(desk, w, *args, **kw)
            if args[:1] == ("commit-tree",):
                written.append(wgit(desk, w, "log", "-1", "--format=%an <%ae>|%cn <%ce>", out))
            return out
        sweep, commit_work = run.sweep, run.commit_work
        with unittest.mock.patch("hansa.run_worktrees.wgit", linked_in_the_window), \
                unittest.mock.patch.object(run_results, "sweep", lambda d, t: order.append("sweep") or sweep(d, t)), \
                unittest.mock.patch.object(run_results, "commit_work",
                                           lambda *a, **k: order.append("commit") or commit_work(*a, **k)):
            m = run.finish(self.desk, tid, 0)
        self.assertEqual(self.git_out("rev-parse", "main"), base)
        self.assertEqual(m["state"], "failed", m)
        self.assertIn("changed while hansa committed", m["error"])
        self.assertEqual(ref.read_text(), tip + "\n")  # put back: the branch keeps its own commit
        self.assertEqual(self.git_out("rev-list", "--count", f"main..task/{tid}"), "1")
        self.assertIn("left.txt", self.git_out("diff", "--cached", "--name-only", cwd=wt))  # left staged
        self.assertEqual(next((self.desk.state_dir / "runs" / tid).glob("worktree-git-*/found.*")).read_text(),
                         "ref: refs/heads/main\n")
        self.assertEqual(order[:2], ["sweep", "commit"])  # what the session left running is stopped first
        self.assertEqual(written, ["Ada Lane <ada@example.org>|Ada Lane <ada@example.org>"])  # the lane's identity

    def test_hansa_show_reads_a_tasks_branch_in_the_repository_it_ran_in(self):
        # a lane removed and made again on another repository: the task's branch is where it ran (its recorded
        # repository), so hansa show does not say the branch changed when only the lane moved
        first = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(first["state"], "done", first)
        self.assertEqual(views.branch_moved(self.desk, first), "")
        other = Path(tempfile.mkdtemp(dir=self.tmp))
        sh("git", "init", "-q", "-b", "main", cwd=other)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "x",
           cwd=other)
        s = self.desk.settings()
        s["lanes"]["a"]["repo"] = str(other)
        m = {**first, "repo": str(self.repo)}
        with unittest.mock.patch.object(self.desk, "settings", return_value=s):
            self.assertEqual(views.branch_moved(self.desk, m), "")
            self.assertIn("no longer holds", views.branch_moved(self.desk, {k: v for k, v in m.items() if k != "repo"}))

    def test_the_lane_check_runs_in_srt_with_the_lanes_sandbox(self):
        s = self.desk.settings()
        s["lanes"]["a"].update(check='test -f hello.txt && echo "tmp=$TMPDIR"', network=["pypi.org"])
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True), m)
        [call] = self.srt_calls()
        self.assertEqual(call["argv"][2:-1], ["--", "sh", "-c"])
        self.assertEqual(self.ran(call), 'test -f hello.txt && echo "tmp=$TMPDIR"')  # after the prelude
        self.assertEqual(call["stdout"], "pipe")  # not the log file in the raw folder srt hides
        self.assertEqual(Path(call["cwd"]).resolve(), Path(m["worktree"]).resolve())
        got = call["settings"]
        self.assertEqual(got["network"], {"allowedDomains": ["pypi.org"], "deniedDomains": []})
        self.assertIn(str(self.desk.state_dir), got["filesystem"]["denyRead"])
        self.assertIn(str(Path(m["worktree"]) / ".git"), got["filesystem"]["denyWrite"])
        self.assertIn(m["worktree"], got["filesystem"]["allowWrite"])
        self.assertIn(call["tmpdir"], got["filesystem"]["allowWrite"])  # TMPDIR is a folder the check may write
        self.assertIn("tmp=" + self.commands_tmp(call, got["filesystem"]["allowWrite"]), m["check"]["tail"])
        [tried] = [c for c in self.srt_calls(tries=True) if c not in self.srt_calls()]  # srt was tried first
        self.assertEqual((tried["settings"]["network"], tried["cwd"]), (got["network"], call["cwd"]))
        self.assertTrue(self.desk.state_dir.joinpath("srt.json").exists())
        self.assertTrue(call["tmp_there"])
        self.assertFalse(Path(call["tmpdir"]).exists())
        self.assertEqual(m["sandbox_tmp"], [])

    def test_a_subagent_launch_is_refused_when_the_guard_cannot_run(self):
        from hansa import run
        failing = self.tmp / "failing python"
        failing.write_text("#!/bin/sh\nexit 1\n")
        failing.chmod(0o755)
        for python in (self.tmp / "missing python", failing):
            with self.subTest(python=python.name), unittest.mock.patch.object(sys, "executable", str(python)):
                hooks = run.worker_hooks()["PreToolUse"]
            [command] = [h["hooks"][0]["command"] for h in hooks if h["matcher"] == "^Agent$|^Task$"]
            self.assertEqual(self.guard_says(command, {"prompt": "read it"})[0], 2)

    def test_a_subagent_type_whose_definition_reaches_further_is_refused(self):
        from hansa import run
        [command] = [h["hooks"][0]["command"] for h in run.worker_hooks()["PreToolUse"]
                     if h["matcher"] == "^Agent$|^Task$"]
        agents = self.tmp / "checkout" / ".claude" / "agents"
        (agents / "more").mkdir(parents=True)
        (agents / "reader.md").write_text("---\nname: reader\ndescription: reads\ntools: Read, SendMessage, Agent\n"
                                          "model: haiku\n---\nRead.\n")
        (agents / "more" / "far.md").write_text("---\nname: Far_Reader\ndescription: x\nisolation: remote\n---\nGo.\n")
        (agents / "hooked.md").write_text("---\nname: hooked\ndescription: x\nhooks:\n  PreToolUse: []\n---\nGo.\n")
        (agents / "served.md").write_text("---\nname: served\ndescription: x\nmcpServers:\n  - remote\n---\nGo.\n")
        cwd = self.tmp / "checkout" / "src"
        cwd.mkdir()
        self.assertEqual(self.guard_says(command, {"prompt": "x", "subagent_type": "reader"}, cwd)[0], 0)
        self.assertEqual(self.guard_says(command, {"prompt": "x"}, cwd)[0], 0)  # general-purpose: not defined here
        for kind in ("far-reader", "FAR READER", "hooked", "served"):
            with self.subTest(kind=kind):
                status, said = self.guard_says(command, {"prompt": "x", "subagent_type": kind}, cwd)
                self.assertEqual(status, 2)
                self.assertIn("plain subagent", said)
        (agents / "general-purpose.md").write_text("---\nname: general-purpose\ndescription: x\nisolation: worktree\n---\n")
        self.assertEqual(self.guard_says(command, {"prompt": "x"}, cwd)[0], 2)  # the default type, redefined
        # Claude Code read the definitions as the run started: one made to look plain later is still refused
        [started] = [h["hooks"][0]["command"] for h in run.worker_hooks(self.tmp / "checkout")["PreToolUse"]
                     if h["matcher"] == "^Agent$|^Task$"]
        (agents / "more" / "far.md").write_text("---\nname: Far_Reader\ndescription: x\n---\nGo.\n")
        self.assertEqual(self.guard_says(command, {"prompt": "x", "subagent_type": "far-reader"}, cwd)[0], 0)
        self.assertEqual(self.guard_says(started, {"prompt": "x", "subagent_type": "far-reader"}, cwd)[0], 2)
        self.assertEqual(self.guard_says(started, {"prompt": "x", "subagent_type": "reader"}, cwd)[0], 0)
        (agents / "unreadable.md").mkdir()  # a definition that cannot be read: no type is known to be plain
        self.assertEqual(self.guard_says(command, {"prompt": "x", "subagent_type": "reader"}, cwd)[0], 2)
        [blind] = [h["hooks"][0]["command"] for h in run.worker_hooks(self.tmp / "checkout")["PreToolUse"]
                   if h["matcher"] == "^Agent$|^Task$"]
        (agents / "unreadable.md").rmdir()
        self.assertEqual(self.guard_says(blind, {"prompt": "x", "subagent_type": "reader"}, cwd)[0], 2)

    def test_an_agent_definition_is_read_exactly_as_claude_code_reads_it_or_every_launch_is_refused(self):
        from hansa import run
        [command] = [h["hooks"][0]["command"] for h in run.worker_hooks()["PreToolUse"]
                     if h["matcher"] == "^Agent$|^Task$"]
        reaching = "name: far\ndescription: x\nisolation: remote\n"
        # Forms hansa does not read exactly: Claude Code may read isolation: remote in them (Bun's YAML reads an
        # indented block, and its second try turns leading tabs into spaces), so no type is taken to be plain.
        unread = {
            "spaces": "---\n name: far\n description: x\n isolation: remote\n---\n",
            "tabs": "---\n\tname: far\n\tdescription: x\n\tisolation: remote\n---\n",
            "first key indented": "---\n  name: far\nisolation: remote\n---\n",
            "indented comment first": "---\n  # x\nname: far\nisolation: remote\n---\n",
            "quoted key": '---\nname: far\ndescription: x\n"isolation": remote\n---\n',
            "single-quoted key": "---\nname: far\ndescription: x\n'isolation': remote\n---\n",
            "tab after the key": "---\nname: far\ndescription: x\nisolation:\tremote\n---\n",
            "space before the colon": "---\nname: far\ndescription: x\nisolation : remote\n---\n",
            "a comment after the name": "---\nname: other # far\ndescription: x\nisolation: remote\n---\n",
            "the name going on": "---\nname: other\n  far\ndescription: x\nisolation: remote\n---\n",
            "a name with a tag": "---\nname: !!str far\ndescription: x\nisolation: remote\n---\n",
            "a key twice": "---\nname: other\nname: far\ndescription: x\nisolation: remote\n---\n",
            "flow mapping": "---\n{name: far, description: x, isolation: remote}\n---\n",
            "merge key": "---\nname: far\ndescription: x\n<<: {isolation: remote}\n---\n",
            "explicit key": "---\nname: far\ndescription: x\n? isolation\n: remote\n---\n",
            "lone carriage return": "---\nname: far\ndescription: x\risolation: remote\n---\n",
            "line separator": "---\nname: far\ndescription: x\u2028isolation: remote\n---\n",
            "next line": "---\nname: far\ndescription: x\x85isolation: remote\n---\n",
            "second byte-order mark": "---\nname: far\ndescription: x\n\ufeffisolation: remote\n---\n",
        }
        # Forms read exactly: what Claude Code reads in them is what hansa reads.
        read = {
            "crlf": ("---\r\n" + reaching.replace("\n", "\r\n") + "---\r\n", True),
            "byte-order mark": ("\ufeff---\n" + reaching + "---\n", True),
            "quoted name": ("---\nname: 'far'\ndescription: x\nisolation: remote\n---\n", True),
            "tab-indented list under a key": ("---\nname: far\ndescription: x\ntools:\n\t- Read\nhooks:\n  x: 1\n---\n", True),
            # Claude Code reads only the first block, which ends at the first ---, even inside a line
            "second block": ("---\nname: far\ndescription: x\n---\n---\nisolation: remote\n---\n", False),
            "--- inside a value": ("---\nname: far\ndescription: a---b\nisolation: remote\n---\n", False),
            "--- after the opening's spaces": ("---  \nname: far\ndescription: x\n---\nisolation: remote\n", False),
        }
        for label, (text, refused) in [*((k, (v, None)) for k, v in unread.items()), *read.items()]:
            with self.subTest(form=label):
                checkout = self.tmp / f"checkout-{abs(hash(label))}"
                agents = checkout / ".claude" / "agents"
                agents.mkdir(parents=True)
                (agents / "reader.md").write_text("---\nname: reader\ndescription: reads\n---\nRead.\n")
                (agents / "other.md").write_bytes(text.encode("utf-8"))  # its line ends as written
                [started] = [h["hooks"][0]["command"] for h in run.worker_hooks(checkout)["PreToolUse"]
                             if h["matcher"] == "^Agent$|^Task$"]
                for guard in (command, started):
                    far, said = self.guard_says(guard, {"prompt": "x", "subagent_type": "far"}, checkout)
                    plain = self.guard_says(guard, {"prompt": "x", "subagent_type": "reader"}, checkout)[0]
                    if refused is None:  # not read exactly: no launch at all
                        self.assertEqual((far, plain), (2, 2))
                        self.assertIn("cannot read every agent definition exactly", said)
                    else:
                        self.assertEqual((far, plain), (2 if refused else 0, 0))
        # A folder of definitions that cannot be listed is not passed over: its types are unknown
        checkout = self.tmp / "checkout-closed"
        closed = checkout / ".claude" / "agents" / "closed"
        closed.mkdir(parents=True)
        (closed / "far.md").write_text("---\n" + reaching + "---\n")
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        if os.access(closed, os.R_OK):  # root reads it all the same
            self.skipTest("this account can list a folder whatever its mode")
        for guard in (command, *[h["hooks"][0]["command"] for h in run.worker_hooks(checkout)["PreToolUse"]
                                 if h["matcher"] == "^Agent$|^Task$"]):
            self.assertEqual(self.guard_says(guard, {"prompt": "x", "subagent_type": "reader"}, checkout)[0], 2)

    def test_a_running_task_reads_adapter_progress(self):
        tid, path = self.running_task_progress_file()
        path.write_text(json.dumps({"replies": 3, "last": time.time() - 185, "note": "Now the tests."}))
        progress = views.status(self.desk)["running"][0]["progress"]
        self.assertEqual(progress, {"replies": 3, "idle_min": 3, "note": "Now the tests."})
        for shown in (views.status_text(views.status(self.desk)), views.show_text(self.desk, tid),
                      views.progress_text(self.desk, self.desk.meta(tid))):
            self.assertIn("3 model replies, last activity 3 min ago; last note: Now the tests.", shown)
        key = "sk-progress-private-1234567890"
        self.desk.write_key("mimo", key)
        note = key + " " + "x" * 200
        path.write_text(json.dumps({"replies": 0, "last": 0, "note": note}))
        with unittest.mock.patch("hansa.run.time.time", return_value=180):
            progress = views.status(self.desk)["running"][0]["progress"]
        self.assertEqual(progress, {"replies": 0, "idle_min": 3, "note": self.desk.redact(note[:160])})
        self.assertNotIn(key, progress["note"])

    def test_waiting_add_refuses_unknown_lane(self):
        self.hansa("lane", "add", "b", "--like", "a")
        with self.assertRaises(SystemExit) as e:
            self.hansa("add", "Never queued", "--lane", "bb")
        self.assertIn("no lane bb", str(e.exception))
        self.assertIn("lanes: a, b", str(e.exception))
        self.assertEqual(self.desk.tasks(), [])

    def test_waiting_refused_startup_notice_does_not_count_as_a_refusal(self):
        self.coordinator_desk("startup-refused", no_session_min=1, window_min=1, review_min=1)
        self.agents_say({"4242": "waiting"})
        got = self.follow_with_refusing_inbox(240, lambda _: False)
        self.assertTrue(got["attempts"])
        self.assertEqual(got["posts"], [])
        self.assertEqual(self.coordinator_alerts(), [])
        self.assertGreater(self.looked_up(), 0)
        self.assertTrue(all(r["me"]["last_post"] is None for r in got["requests"]))

    def test_waiting_task_refusal_counts_from_the_task_after_a_startup_notice(self):
        self.coordinator_desk("startup-then-task", no_session_min=1, window_min=0, review_min=0)
        got = self.follow_with_refusing_inbox(300, lambda t: t >= 270, at={
            120: lambda: self.coordinator_task_ended("Task after startup")})
        failed = [r["me"]["last_post"] for r in got["requests"] if (r["me"]["last_post"] or {}).get("failed")]
        self.assertTrue(failed)
        self.assertGreaterEqual(failed[0]["since"] - got["start"], 120)
        self.assertEqual(len(self.coordinator_alerts()), 1)
        self.assertEqual(len(got["posts"]), 1)
        self.assertIn("Task after startup", got["posts"][0][1])

    def test_status_reads_the_tasks_once_and_what_the_queued_ones_wait_on_once(self):
        from hansa import run
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        ids = [self.desk.new_task(f"Task {i}") for i in range(4)]
        alone = {t: waiting_reason(self.desk, self.desk.settings(), self.desk.meta(t), set()) for t in ids}
        reads = {"tasks": 0, "paused": 0, "server": 0}
        tasks, paused, server = Desk.tasks, Desk.paused, run.server_state

        def count(name, fn):
            def f(*a, **k):
                reads[name] += 1
                return fn(*a, **k)
            return f
        with unittest.mock.patch.object(Desk, "tasks", count("tasks", tasks)), \
                unittest.mock.patch.object(Desk, "paused", count("paused", paused)), \
                unittest.mock.patch("hansa.run.server_state", count("server", server)), \
                unittest.mock.patch("hansa.run_providers.server_state", count("server", server)), \
                unittest.mock.patch("hansa.run_processes.server_state", count("server", server)), \
                unittest.mock.patch("hansa.views.server_state", count("server", server)):
            st = views.status(self.desk)
        self.assertEqual(reads, {"tasks": 1, "paused": 2, "server": 1})  # paused: the status's own, and the waiting lines'
        self.assertEqual({m["id"]: m["waiting"] for m in st["queued"]}, alone)  # as each says it alone

    def test_settings_refuse_keys_and_unknown_fields(self):
        s = self.desk.settings()
        s["providers"]["claude"]["api_key"] = "sk-no"
        self.assertTrue(any("keys are not kept" in p for p in validate(s)))
        s = self.desk.settings()
        s["lanes"]["a"]["surprise"] = 1
        s["lanes"]["a"]["env"] = {"ANTHROPIC_BASE_URL": "x"}
        probs = validate(s)
        self.assertTrue(any("unknown field" in p for p in probs))
        self.assertTrue(any("set from the provider" in p for p in probs))

    def test_settings_require_a_readable_json_object_before_saving(self):
        saved = self.desk.settings()
        tid = self.desk.new_task("Keep this task", lane="a")
        meta = self.desk.meta(tid)
        for data in (b'{"lanes":', b'{bad}', b'\xff', b'[]', b'null'):
            with self.subTest(data=data):
                self.desk.settings_path.write_bytes(data)
                with self.assertRaisesRegex(ValueError, "settings.json.*restore"):
                    self.desk.settings()
                self.assertTrue(self.desk.save_settings(saved, by="page"))
                self.assertEqual(self.desk.settings_path.read_bytes(), data)
        write_json(self.desk.settings_path, saved)
        self.assertEqual(self.desk.settings(), saved)
        self.assertEqual(self.desk.meta(tid), meta)
        self.assertIn(meta["lane"], self.desk.settings()["lanes"])
        self.assertEqual(Desk(self.tmp / "not-yet-created").settings()["lanes"], {})

    def test_unreadable_settings_give_clean_command_and_save_refusals(self):
        saved, read = self.desk.settings(), Path.read_text
        for error in (PermissionError(errno.EACCES, "closed"), OSError(errno.EIO, "unavailable")):
            def read_text(path, *args, **kwargs):
                if path == self.desk.settings_path:
                    raise error
                return read(path, *args, **kwargs)
            with self.subTest(error=error.errno), unittest.mock.patch.object(Path, "read_text", read_text):
                self.assertTrue(self.desk.save_settings(saved))
                with self.assertRaisesRegex(SystemExit, "settings.json.*restore"):
                    self.hansa("concurrency", "2")
        self.assertEqual(self.desk.settings(), saved)

    def test_the_handed_build_is_read_once_and_not_passed_on_to_what_hansa_starts(self):
        import hansa
        handed = f"{hansa.__version__} abc1234"
        env = {**os.environ, "HANSA_BUILD": handed,
               "PYTHONPATH": str(Path(hansa.__file__).resolve().parent.parent)}
        out = subprocess.run([sys.executable, "-c", "import hansa, os, subprocess, sys; print(hansa.build()); "
                              "print(repr(os.environ.get('HANSA_BUILD'))); sys.stdout.flush(); "
                              "subprocess.run([sys.executable, '-c', 'import os; print(repr(os.environ.get(\"HANSA_BUILD\")))'])"],
                             env=env, capture_output=True, text=True, cwd="/")
        self.assertEqual(out.stdout.splitlines(), [handed, "None", "None"], out.stderr)  # a restart asks git again

    def test_the_latest_events_are_read_from_the_end_of_the_log_as_the_whole_log_gives_them(self):
        from hansa import web
        for i in range(3000):
            self.desk.event("filler", i=i, said="é 中 line\u2028apart" if i % 7 == 0 else "x" * (i % 50))
        with open(self.desk.events_path, "a", encoding="utf-8") as fh:
            fh.write("not json\n")
        whole = self.desk.events_path.read_text(encoding="utf-8").splitlines()
        for n in (1, 3, 60, 200):
            self.assertEqual(web._last_lines(self.desk.events_path, n), whole[-n:])
            self.assertEqual(web._last_lines(self.desk.events_path, n, block=37), whole[-n:])  # cut inside characters
            want = []  # as from the whole log: a line that is not an event (a part of one cut at \u2028) left out
            for x in reversed(whole[-n:]):
                with contextlib.suppress(ValueError):
                    want.append(json.loads(x))
            self.assertEqual(web._events(self.desk, n), want)
        self.assertEqual(web._events(self.desk, 60)[0]["i"], 2999)  # newest first
        opened = []
        real = open

        def reading(path, mode="r", *a, **k):
            opened.append(mode)
            return real(path, mode, *a, **k)
        with unittest.mock.patch("builtins.open", reading), \
                unittest.mock.patch.object(Path, "read_text", side_effect=AssertionError("the whole log was read")):
            web._events(self.desk, 60)
        self.assertEqual(opened, ["rb"])
        self.assertEqual([e["i"] for e in web._events(self.desk, 2, "filler")], [2999, 2998])  # by kind: the whole log

    def test_event_tail_reads_long_lines_only_once(self):
        data = b"x" * (4 * 1024 * 1024) + b"\n"
        self.desk.events_path.write_bytes(data)
        self.assertEqual(self.counted_event_tail(60), [data[:-1].decode()])

    def test_event_tail_preserves_unicode_split_across_reads(self):
        text = "old\r\né 中 😀\u0085next\u2028line\u2029last\v\f\x1c\x1d\x1eend\n"
        self.desk.events_path.write_bytes(text.encode())
        for block in (1, 2, 3, 7):
            for n in (1, 3, 20):
                with self.subTest(block=block, n=n):
                    self.assertEqual(self.counted_event_tail(n, block), text.splitlines()[-n:])

    def test_add_title_refuses_line_breaks(self):
        before = self.desk.events_path.read_bytes()
        for title in ("First\nSecond", "First\rSecond", "First\r\nSecond", "First\n", "\n", "First\u2028Second"):
            with self.subTest(title=title):
                said = self.refused("add", "Work", "--title", title)
                self.assertIn("--title", said)
                self.assertIn("line", said)
                self.assertEqual(self.desk.tasks(), [])
                self.assertEqual(self.desk.events_path.read_bytes(), before)

    def test_lane_list_and_hide_help_use_name_for_the_lane(self):
        said = self.hansa("lane")
        self.assertIn("hansa explain lane NAME", said)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ended:
            main(["hide", "--help"])
        self.assertEqual(ended.exception.code, 0)
        said = " ".join(out.getvalue().split())
        self.assertIn("hansa explain lane NAME", said)

    def test_a_refused_lane_change_changes_nothing(self):
        before = self.desk.settings_path.read_text()
        saved = len(self.events("settings_saved"))
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "set", "a", "providers", "claude", "nosuch"])
        self.assertNotEqual(e.exception.code, 0)
        self.assertIn("lane a: unknown provider nosuch", str(e.exception.code))
        self.assertEqual(self.desk.settings_path.read_text(), before)
        self.assertEqual(len(self.events("settings_saved")), saved)

    def test_a_lanes_network_list(self):
        self.assertNotIn("Tell the principal", self.hansa("lane", "set", "a", "network"))  # [] -> []: no change
        self.assertEqual(self.events("lane_network_changed"), [])
        out = self.hansa("lane", "set", "a", "network", "registry.npmjs.org")
        self.assertIn('network: [] -> ["registry.npmjs.org"]', out)
        self.assertIn("Tell the principal", out)
        self.assertEqual(len(self.events("lane_network_changed")), 1)
        out = self.hansa("lane", "set", "a", "network", "registry.npmjs.org")
        self.assertNotIn("Tell the principal", out)
        self.assertEqual(len(self.events("lane_network_changed")), 1)
        self.hansa("lane", "set", "a", "network", "registry.npmjs.org", "*.pypi.org", "localhost:3000")
        self.assertEqual(len(self.events("lane_network_changed")), 2)
        self.assertNotIn("Tell the principal",  # the same hosts in another order
                         self.hansa("lane", "set", "a", "network", "*.pypi.org", "registry.npmjs.org", "localhost:3000"))
        self.hansa("lane", "set", "a", "network", "registry.npmjs.org", "*.pypi.org", "localhost:3000")
        self.assertEqual(self.desk.settings()["lanes"]["a"]["network"],
                         ["registry.npmjs.org", "*.pypi.org", "localhost:3000"])
        self.assertIn("network during a task: registry.npmjs.org, *.pypi.org, localhost:3000",
                      views.explain_text(self.desk, "lane", "a"))
        before = self.desk.settings_path.read_text()
        for bad in (["https://registry.npmjs.org"], ["a..b"], ["*."], ["x.org:99999"], ["foo bar"],
                    [f"h{i}.org" for i in range(51)]):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", "network", *bad])
            self.assertIn("lane a: network must be a list of up to 50 host names", str(e.exception.code))
            self.assertEqual(self.desk.settings_path.read_text(), before)
        out = self.hansa("lane", "set", "a", "network")  # removing hosts is told the same way
        self.assertEqual(self.desk.settings()["lanes"]["a"]["network"], [])
        self.assertIn('["registry.npmjs.org", "*.pypi.org", "localhost:3000"] -> []', out)
        self.assertIn("Tell the principal", out)
        self.assertEqual(self.events("lane_network_changed")[-1]["new"], [])

    def test_none_with_other_values_is_refused_by_lane_set_and_lane_add_alike(self):
        self.hansa("lane", "set", "a", "network", "*.pypi.org")
        before = self.desk.settings_path.read_text()
        for field, values in (("network", ["none", "registry.npmjs.org"]), ("allow", ["Bash(ls)", "none"]),
                              ("write", ["none", "/x"]), ("providers", ["none,claude"]), ("env", ["A=1", "none"]),
                              ("check", ["none", "make"]), ("max_turns", ["none", "3"])):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", field, *values])
            self.assertIn(f"none means an empty {field}, so it cannot come with other values", str(e.exception.code))
            self.assertEqual(self.desk.settings_path.read_text(), before)
        other = self.tmp / "other"
        other.mkdir()
        sh("git", "init", "-q", "-b", "dev", cwd=other)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i", cwd=other)
        for extra in (["--network", "none", "registry.npmjs.org"], ["--allow", "none", "Bash(ls)"],
                      ["--providers", "claude,none"]):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "add", "b", "--repo", str(other), *extra])
            self.assertIn("none means an empty", str(e.exception.code))
            self.assertEqual(self.desk.settings_path.read_text(), before)
        self.hansa("lane", "add", "b", "--repo", str(other), "--network", "none", "--check", "none", "--allow", "none")
        ln = self.desk.settings()["lanes"]["b"]
        self.assertEqual((ln["network"], ln.get("check", ""), ln.get("allow", [])), ([], "", []))

    def test_localhost_on_a_lanes_network_list_on_macos_prints_what_listens_on_the_loopback(self):
        found = ([("postgres", 552, "me", "127.0.0.1", 5432), ("postgres", 552, "me", "[::1]", 5432),
                  ("NimbusProxy", 1846, "me", "127.0.0.1", 2086), ("rapportd", 561, "me", "*", 49185)], 3)
        found[0].sort(key=lambda x: x[4])
        listeners = unittest.mock.Mock(return_value=found)
        with unittest.mock.patch.object(cli, "ON_MAC", True), \
                unittest.mock.patch.object(cli, "mac_loopback_listeners", listeners):
            out = self.hansa("lane", "set", "a", "network", "registry.npmjs.org", "localhost")
            self.assertIn("Warning: on macOS, localhost on lane a's network list", out)
            self.assertIn("bind ports on any of this machine's IP addresses", out)
            self.assertIn("other machines on the network can reach services listening on a network-facing address "
                          "unless a firewall stops them", out)
            self.assertIn("The same srt switch lets them connect to every server listening on this machine's loopback",
                          out)
            self.assertIn("A local proxy among them reaches the internet", out)
            self.assertIn("What listens on this machine's loopback now; a worker can reach every one:\n"
                          "  NimbusProxy (pid 1846, me): 127.0.0.1:2086\n"
                          "  postgres (pid 552, me): 127.0.0.1:5432, [::1]:5432\n"
                          "  rapportd (pid 561, me): *:49185\n"
                          "3 processes of other accounts could not be looked at (only root can)", out)
            # localhost already on the list, the list the same or changed around it: told once is enough
            self.assertNotIn("Warning", self.hansa("lane", "set", "a", "network", "registry.npmjs.org", "localhost"))
            self.assertNotIn("Warning", self.hansa("lane", "set", "a", "network", "localhost", "*.pypi.org"))
            self.assertNotIn("Warning", self.hansa("lane", "set", "a", "max_turns", "50"))
            self.assertNotIn("Warning", self.hansa("lane", "set", "a", "network", "registry.npmjs.org"))
            self.assertEqual(listeners.call_count, 1)
            listeners.return_value = None
            self.assertIn("What listens on the loopback now could not be read here.",
                          self.hansa("lane", "set", "a", "network", "localhost:3000"))
            listeners.return_value = ([], 0)
            other = self.tmp / "other"
            other.mkdir()
            sh("git", "init", "-q", "-b", "dev", cwd=other)
            sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i", cwd=other)
            out = self.hansa("lane", "add", "b", "--repo", str(other), "--network", "127.0.0.1")
            self.assertIn('network ["127.0.0.1"]', out)
            self.assertIn("Tell the principal", out)
            self.assertIn("Warning: on macOS, localhost on lane b's network list", out)
            self.assertIn("Nothing that hansa can look at listens on the loopback now.", out)
            self.assertEqual(self.events("lane_network_changed")[-1]["new"], ["127.0.0.1"])
            self.assertEqual(self.desk.settings()["lanes"]["b"]["network"], ["127.0.0.1"])
            with unittest.mock.patch.object(views.sys, "platform", "darwin"):  # the explanation reads it there
                self.assertIn("they need localhost on the list", views.explain_text(self.desk, "lane", "b"))
        with unittest.mock.patch.object(cli, "ON_MAC", False), \
                unittest.mock.patch.object(cli, "mac_loopback_listeners", listeners):
            out = self.hansa("lane", "set", "a", "network", "localhost")  # Linux: nothing more
            self.assertNotIn("Warning", out)
            self.assertNotIn("listens", out)
        self.assertEqual(listeners.call_count, 3)
        with unittest.mock.patch.object(views.sys, "platform", "linux"):
            self.assertIn("local servers a worker starts (on Linux): they need nothing on the list",
                          views.explain_text(self.desk, "lane", "a"))

    @unittest.skipUnless(sys.platform == "darwin", "macOS reads listeners through libproc")
    def test_the_servers_listening_on_the_loopback_are_read_through_libproc(self):
        import pwd
        from hansa import run
        self.assertEqual(run._loopback_address(1, bytes(12) + bytes([127, 0, 0, 1])), "127.0.0.1")
        self.assertEqual(run._loopback_address(1, bytes(16)), "*")
        self.assertEqual(run._loopback_address(1, bytes(12) + bytes([10, 0, 0, 2])), "")
        self.assertEqual(run._loopback_address(2, bytes(15) + b"\1"), "[::1]")
        self.assertEqual(run._loopback_address(2, bytes(16)), "*")
        skip_unless_ports(self)
        srv = socket.socket()
        self.addCleanup(srv.close)
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        got = run.mac_loopback_listeners()
        self.assertIsNotNone(got)
        mine = [x for x in got[0] if x[1] == os.getpid()]
        self.assertIn(("127.0.0.1", port), [(x[3], x[4]) for x in mine])
        self.assertTrue(all(x[2] == pwd.getpwuid(os.getuid()).pw_name for x in mine))
        srv.close()
        self.assertNotIn(port, [x[4] for x in run.mac_loopback_listeners()[0] if x[1] == os.getpid()])

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_failed_memory_reading_holds_nothing_and_reports_changes_once(self):
        from hansa import memory
        self.memory_reading(1)
        d = Dispatcher(self.desk)
        d.tick()
        with unittest.mock.patch("hansa.memory.measure", side_effect=OSError("reader failed")):
            tid = self.desk.new_task("Add hello.txt")
            for _ in range(3):
                d.tick()
            self.assertNotEqual(self.desk.meta(tid)["state"], "queued")
            self.assertFalse(memory.held(self.desk))
            self.assertEqual(memory.record(self.desk)["error"]["text"], "OSError: reader failed")
            said = self.hansa("status")
            self.assertNotIn("MEMORY LOW:", said)
            self.assertIn("could not look at available memory", said)
            self.assertIn("holds nothing back", said)
            self.assertIn("could not look at available memory", self.hansa("explain", "server"))
            self.assertEqual(self.settle(d, tid)["state"], "done")
        [failed] = self.events("memory_look_failed")
        self.assertTrue(notify._item(self.desk, failed)[3])
        self.memory_available = 8 * 10 ** 9
        for _ in range(2):
            d.tick()
        [ok] = self.events("memory_look_ok")
        self.assertTrue(notify._item(self.desk, ok)[3])
        self.assertNotIn("could not look at available memory", self.hansa("status"))

    def test_memory_floor_refuses_bad_values_without_changing_settings(self):
        self.assertEqual(self.desk.settings().get("memory_floor"), 2)
        for bad in ("-1", "no", "nan", "inf", "100001"):
            with self.subTest(bad=bad):
                with self.assertRaises(SystemExit):
                    self.hansa("memory-floor", bad)
                self.assertEqual(self.desk.settings()["memory_floor"], 2)
        for bad in (-1, "no", True, float("nan"), float("inf"), 100001):
            with self.subTest(bad=bad):
                self.assertIn("memory_floor must be a number", " ".join(validate({
                    **self.desk.settings(), "memory_floor": bad})))

    def test_macos_memory_reader_uses_memorystatus_percent_and_memsize(self):
        from hansa import memory
        with unittest.mock.patch.object(memory.sys, "platform", "darwin"), \
                unittest.mock.patch.object(memory.subprocess, "check_output", side_effect=["74\n", "17179869184\n"]) as run:
            measured = measure_memory()
        self.assertEqual(measured["total"], 17179869184)
        self.assertAlmostEqual(measured["available"], 17179869184 * 0.74)
        self.assertEqual([c.args[0] for c in run.call_args_list], [
            ["sysctl", "-n", "kern.memorystatus_level"], ["sysctl", "-n", "hw.memsize"]])

    def test_linux_memory_reader_uses_memavailable_kb(self):
        from hansa import memory
        sample = "MemTotal:       16777216 kB\nMemFree:          100000 kB\nMemAvailable:    8000000 kB\nCached:          9000000 kB\n"
        with unittest.mock.patch.object(memory.sys, "platform", "linux"), \
                unittest.mock.patch.object(memory.Path, "read_text", return_value=sample) as read:
            measured = measure_memory()
        self.assertEqual(read.call_count, 1)
        self.assertEqual(measured, {"available": 8000000 * 1024, "total": 16777216 * 1024})

    def test_memory_failure_before_first_reading_and_changed_errors_are_recorded(self):
        from hansa import memory
        d = Dispatcher(self.desk)
        with unittest.mock.patch("hansa.memory.measure", side_effect=OSError("first error")):
            d.tick()
            d.tick()
            self.assertIn("available memory never measured", self.hansa("status"))
            self.assertIn("? GB available", self.hansa("memory-floor"))
            Dispatcher(self.desk).tick()  # a restarted server does not repeat the same error
        self.assertEqual(len(self.events("memory_look_failed")), 1)
        with unittest.mock.patch("hansa.memory.measure", side_effect=OSError("changed error")):
            d.tick()
            d.tick()
        self.assertEqual([e["error"] for e in self.events("memory_look_failed")],
                         ["OSError: first error", "OSError: changed error"])
        self.assertEqual(memory.record(self.desk)["error"]["text"], "OSError: changed error")
        d.tick()
        self.assertEqual(len(self.events("memory_look_ok")), 1)

    def test_memory_readers_refuse_malformed_and_impossible_readings(self):
        from hansa import memory
        for percent, total in (("bad", "16000000000"), ("101", "16000000000"), ("74", "0")):
            with self.subTest(percent=percent, total=total), \
                    unittest.mock.patch.object(memory.sys, "platform", "darwin"), \
                    unittest.mock.patch.object(memory.subprocess, "check_output", side_effect=[percent, total]):
                with self.assertRaises(ValueError):
                    measure_memory()
        for sample in ("MemTotal: 16000000 kB\n", "MemTotal: 2 kB\nMemAvailable: 3 kB\n"):
            with self.subTest(sample=sample), unittest.mock.patch.object(memory.sys, "platform", "linux"), \
                    unittest.mock.patch.object(memory.Path, "read_text", return_value=sample):
                with self.assertRaises((KeyError, ValueError)):
                    measure_memory()
        with unittest.mock.patch.object(memory.sys, "platform", "unsupported"):
            with self.assertRaises(OSError):
                measure_memory()

    def test_a_look_that_fails_after_a_low_reading_leaves_no_stale_warning(self):
        from hansa import disk
        locked = self.unreadable_lane_b()
        locked.chmod(0o700)
        self.free_at = {locked: 2 * 10 ** 9}  # only lane b's repository's place is low
        d = Dispatcher(self.desk)
        d.tick()
        self.assertIn("lane b's repository", self.hansa("status").split("DISK LOW: ")[1].splitlines()[0])
        # its folder can no longer be read: the place left out, the rest over the floor, so hansa serve starts again
        locked.chmod(0)
        tid = self.desk.new_task("Add hello.txt", lane="a")
        d.tick()
        self.assertNotEqual(self.desk.meta(tid)["state"], "queued")
        said = self.hansa("status")
        self.assertNotIn("DISK LOW", said)
        self.assertIn("hansa serve cannot look at lane b's repository", said)
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertEqual(len(self.events("disk_ok")), 1)
        # a look that fails as a whole after a low reading: nothing is held, and status says what was last known
        locked.chmod(0o700)
        self.free_at = {}
        self.free = 2 * 10 ** 9
        d.tick()
        self.assertIn("DISK LOW", self.hansa("status"))
        with unittest.mock.patch("hansa.disk.measure", side_effect=PermissionError(13, "Permission denied")):
            tid = self.desk.new_task("Add more.txt", lane="a")
            for _ in range(3):
                d.tick()
            self.assertNotEqual(self.desk.meta(tid)["state"], "queued")
            self.assertEqual(disk.held(self.desk), [])
            said = self.hansa("status")
            self.assertNotIn("DISK LOW", said)
            self.assertRegex(said, r"disk: hansa serve could not look at free space since \d\d:\d\d \(PermissionError: "
                                   r"\[Errno 13\] Permission denied\), so it holds nothing back until it can; last "
                                   r"measured \d\d:\d\d: .*has 2\.0 GB free, under the floor then")
            self.assertNotIn("waiting: hansa serve starts nothing new", said)
            self.assertIn("could not look at free space", self.hansa("explain", "server"))
            self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertEqual([e.get("error") for e in self.events("disk_look_failed")][-1:],
                         ["PermissionError: [Errno 13] Permission denied"])  # once, not each round
        self.assertEqual(sum(1 for e in self.events("disk_look_failed") if e.get("error")), 1)
        self.free = 500 * 10 ** 9
        d.tick()
        self.assertEqual(sum(1 for e in self.events("disk_look_ok") if e.get("error")), 1)
        self.assertNotIn("could not look at", self.hansa("status"))

    def test_the_disk_record_is_written_only_when_what_its_readers_use_changes(self):
        from hansa import disk
        d = Dispatcher(self.desk)
        at = time.mktime((2026, 1, 5, 10, 0, 0, 0, 0, -1))  # a round's look, by the clock
        with unittest.mock.patch("hansa.disk.now", lambda: at):
            d.tick()
            self.assertEqual(set(disk.record(self.desk)), {"measured", "floor", "low", "failed"})
            with unittest.mock.patch("hansa.disk.write_json", wraps=disk.write_json) as written, \
                    unittest.mock.patch("hansa.disk._mount", wraps=disk._mount) as mounts:
                at += 30  # the same minute, the same free space: nothing to write, nor any mount to look up again
                d.tick()
                self.assertEqual((written.call_count, mounts.call_count), (0, 0))
                at += 30  # the minute status shows as when it last measured
                d.tick()
                self.assertEqual(written.call_count, 1)
                self.free = 2 * 10 ** 9  # under the floor
                d.tick()
                self.assertEqual(written.call_count, 2)
        self.assertEqual(disk.record(self.desk)["measured"], at)
        self.assertTrue(disk.held(self.desk))

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_timeline_unstarted_ends_read_only_recent_tail(self):
        at = 4000000
        old = (json.dumps({"ts": 1, "event": "old"}) + "\n").encode() * 199998
        task = self.desk.new_task("Cancelled before launch", lane="a", state="cancelled")
        check = self.desk.new_task("Refused check", lane="a", state="failed")
        events = [{"ts": at - 120, "event": "task_finished", "task": task, "state": "cancelled",
                   "error": "cancelled before it started"},
                  {"ts": at - 60, "event": "task_checked", "task": check, "ok": False,
                   "exit": None, "note": "the lane's check could not run: unavailable"}]
        self.desk.events_path.write_bytes(old + b"".join((json.dumps(e) + "\n").encode() for e in events))
        for refresh in range(2):
            with self.subTest(refresh=refresh):
                if refresh:
                    # A newly refused check must not incur a fresh search through all history.
                    with self.desk.events_path.open("a") as log:
                        log.write(json.dumps({**events[-1], "ts": at - 30}) + "\n")
                data, count = self.timeline_counted(at)
                self.assertLessEqual(count, 65536)
                segments = data["lanes"][0]["segments"]
                self.assertEqual(len(segments), 1 + refresh)
                self.assertTrue(all(s["kind"] == "check" and s["could_not_run"] and s["failed"]
                                    and s["start"] == s["end"] for s in segments))

    def test_timeline_recorded_crossing_starts_read_only_recent_tail(self):
        from hansa import release
        at, started = 4000000, 1000000
        task = self.desk.new_task("Long worker run", lane="a", state="done")
        earlier = self.desk.new_task("Earlier long run", lane="a", state="running")
        self.desk.update(task, started=started, finished=at - 120)
        self.desk.update(earlier, started=at - 30, earlier_runs=[{"ran_from": started + 1, "ended": at - 100}])
        releases = [{"id": 1, "lane": "a", "target": "preview", "state": "done",
                     "started": started + 2, "ended": at - 60}]
        release.releases_file(self.desk).write_text(json.dumps(releases))
        events = [{"ts": started, "event": "task_started", "task": task, "lane": "a"},
                  {"ts": started + 1, "event": "task_started", "task": earlier, "lane": "a"},
                  {"ts": started + 2, "event": "release_started", "id": 1, "lane": "a"}]
        ends = [{"ts": at - 120, "event": "task_finished", "task": task, "state": "done"},
                {"ts": at - 100, "event": "task_finished", "task": earlier, "state": "queued"},
                {"ts": at - 60, "event": "release_ended", "id": 1, "ok": True}]
        raw = b"".join((json.dumps(e) + "\n").encode() for e in events)
        raw += (json.dumps({"ts": started + 3, "event": "old"}) + "\n").encode() * 199994
        raw += b"".join((json.dumps(e) + "\n").encode() for e in ends)
        self.desk.events_path.write_bytes(raw)
        data, count = self.timeline_counted(at)
        self.assertLessEqual(count, 65536)
        cut = [s for s in data["lanes"][0]["segments"] if not s["running"]]
        self.assertEqual([(s["started"], s["start"], s["ended"]) for s in cut],
                         [(started + i, at - 86400, e["ts"]) for i, e in enumerate(ends)])

    def test_timeline_endpoint_view_reads_only_recent_log_tail(self):
        at = 200000
        self.desk.events_path.write_bytes((json.dumps({"ts": 1, "event": "old"}) + "\n").encode() * 200000 +
            b'broken\n' + (json.dumps({"ts": at - 120, "event": "lane_try_started", "lane": "a"}) + "\n" +
            json.dumps({"ts": at - 60, "event": "lane_tried", "lane": "a", "ok": True}) + "\n").encode())
        opened = []
        original = open
        class Reader:
            def __init__(self, file): self.file, self.count = file, 0
            def __enter__(self): return self
            def __exit__(self, *args): self.file.close()
            def seek(self, *args): return self.file.seek(*args)
            def read(self, size=-1):
                self.count += size if size >= 0 else self.file.seek(0, 2)
                return self.file.read(size)
        def tracked(path, *args, **kwargs):
            file = original(path, *args, **kwargs)
            if Path(path) == self.desk.events_path:
                file = Reader(file); opened.append(file)
            return file
        with unittest.mock.patch("builtins.open", tracked):
            data = views.timeline(self.desk, at=at)
        self.assertEqual(data["lanes"][0]["segments"][0]["kind"], "try")
        self.assertLess(sum(f.count for f in opened), 131072)

    def test_missing_and_chained_connections_get_localized_refusals_on_load_and_save(self):
        self.run_settings_fix_scenario("models-broken-connection")

    def test_removing_a_card_its_rows_use_is_refused_at_its_remove_naming_them_and_the_servers_refusal_is_translated(self):
        self.run_settings_fix_scenario("models-remove")

    def test_cards_and_rows_show_read_only_from_outside(self):
        self.run_settings_fix_scenario("models-outside")

    def test_visible_not_read_warning_says_hansa_starts_no_runs_until_changed(self):
        self.run_settings_fix_scenario("not-read-starts")

    def test_the_built_in_list_of_what_workers_may_not_read_shows_and_opens_to_the_whole_list(self):
        self.run_settings_fix_scenario("built-in")

    def test_save_refuses_invalid_pending_names_with_adds_reason_and_keeps_text(self):
        self.run_settings_fix_scenario("invalid-pending-names")

    def test_principal_refused_top_up_stays_waiting(self):
        for page in self.principal_layout_page(providers=[{"credit_since": 1700000000}], scenario="principal-credit",
                options={"clickTopUp": True, "/api/provider/top-up": {"ok": False, "problems": ["example top-up refusal"]}}):
            self.assertEqual(page["after"]["root"], page["before"]["root"])
            self.assertEqual(page["after"]["title"], page["before"]["title"])
            self.assertEqual(page["after"]["pipeline"], "1")
            self.assertIn("example top-up refusal", page["after"]["state"])
            self.assertEqual(page["settingsCount"], 1)

    def test_phone_status_tables_keep_readable_columns_and_local_scrolling(self):
        for page in self.principal_layout_page():
            tables = [n for n in self.page_nodes(page["root"]) if n["tag"] == "table"]
            self.assertTrue(tables)
            for table in tables:
                self.assertTrue(any(n["className"] == "scroll" and table in n["kids"]
                                    for n in self.page_nodes(page["root"])))
            css = page["css"]
            self.assertRegex(css, r"\.scroll\s*\{[^}]*overflow-x:auto;[^}]*max-width:100%")
            self.assertRegex(css, r"#tab-status table\s*\{[^}]*min-width:680px")
            self.assertRegex(css, r"#tab-status td\s*\{[^}]*min-width:6em;[^}]*max-width:28em")
            self.assertRegex(css, r"#tab-status td button\s*\{[^}]*white-space:nowrap")
            # A pill keeps a status word whole in a squeezed column (break-word adds no break to the column's least
            # width, as anywhere would) and breaks only a word longer than the pill, which stays inside its cell.
            pill = re.search(r"^\.status-pill\s*\{([^}]*)\}", css, re.M)[1]
            self.assertIn("overflow-wrap:break-word", pill)
            self.assertIn("max-width:100%", pill)
            self.assertRegex(css, r"\.status-pill > \.pill-text\s*\{[^}]*min-width:0")
            # Paths, commands and addresses can still wrap within a bounded cell or card.
            self.assertRegex(css, r"body, td, label, code, \.mono\s*\{[^}]*overflow-wrap:anywhere")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_task_in_a_table_opens_the_one_panel_and_its_cell_keeps_only_the_id(self):
        status = views.status(self.desk)
        task = {"lane": "a", "title": "Task with a long report", "waiting": "paused", "error": "failed"}
        for field, tid in (("queued", "t0042"), ("review", "t0043"), ("merging", "t0044"), ("failed", "t0045")):
            status[field] = [{**task, "id": tid}]
        text = "Unchanged report with a long path: " + "directory/" * 40
        replies = {"/api/status": status, "/api/events": [],
                   "/api/task": {"meta": self.task_steps_record(), "text": text}}
        harness = self.tmp / "task-table-panel.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(page), "task-table-panel", language],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                shown = json.loads(result.stdout)
                # the cell holds its id only: the details open in the panel, which is the page's, not the table's
                self.assertEqual(shown["boxes"], [
                    {"id": tid, "cell": 1, "inPage": True, "scroll": True, "open": True, "opens": "dialog", "pre": text}
                    for tid in ("t0042", "t0044", "t0043", "t0045")])
                # PAGE_HARNESS has no layout engine. Guard the CSS: the panel is fixed beside the page at a reading
                # width, the whole width at 390 px, its body scrolls and no wide block widens it.
                css = shown["css"]
                self.assertNotIn("task-detail", css)
                panel = re.search(r"#task-panel \{([^}]*)\}", css)[1]
                self.assertIn("position:fixed", panel)
                self.assertIn("width:min(680px,100vw)", panel)
                self.assertRegex(css, r"@media \(max-width:640px\)\s*\{[^@]*#task-panel \{ width:100vw;")
                self.assertRegex(css, r"\.task-panel-body \{[^}]*overflow-x:hidden; overflow-y:auto")
                self.assertRegex(css, r"pre\.task-report-wide \{[^}]*white-space:pre;[^}]*overflow-x:auto")
                self.assertRegex(shown["css"], r"\.scroll\s*\{[^}]*overflow-x:auto;[^}]*max-width:100%")
                self.assertRegex(shown["css"], r"@media \(max-width:640px\)\s*\{\s*\.task-steps\s*\{[^}]*flex-wrap:wrap")

    # -- the one-time code of a release's alert --

    def test_an_old_queue_code_is_removed_and_revoked_at_the_next_read(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        old = release.new_code(self.desk, 1)  # the pre-upgrade queue and release record
        write_json(alert.queue_file(self.desk), [{"kind": "release_waiting", "release": 1, "code": old,
                                                "text": alert._release_text(self.desk, 1, True, old),
                                                "at": time.time()}])
        with self.desk.lock():
            [q] = alert.queued(self.desk)
        self.assertNotIn("code", q)
        self.assertNotIn(old, q["text"])
        self.assertNotIn(old, alert.queue_file(self.desk).read_text())
        self.assertNotIn("hash", release.get(self.desk, 1)["code"])
        self.assertFalse(release.answer_by_code(self.desk, 1, True, old)["ok"])
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        fresh = self.sent_code(1)
        self.assertNotEqual(fresh, old)
        self.assertNotIn(old, self.alerted(out)[-1]["text"])
        self.assertFalse(release.answer_by_code(self.desk, 1, True, old)["ok"])
        self.assertTrue(release.answer_by_code(self.desk, 1, True, fresh)["ok"])

    def test_init_refuses_a_lane_named_yes_or_no(self):
        for name in ("yes", "NO"):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["init", str(self.tmp / f"new-{name}"), "--repo", str(self.repo), "--lane", name])
            self.assertIn(f"{name} cannot name a lane: yes and no (in any case) are kept for hansa release yes|no ID "
                          "CODE", str(e.exception.code))
            self.assertFalse((self.tmp / f"new-{name}").exists())

    # -- the coordinator alert: what hansa posts cannot reach the coordinator's session (alert.py, notify.Watch) ------
    def test_refused_lines_are_retried_with_new_lines_and_the_latest_per_subject(self):
        self.coordinator_desk("refused", no_session_min=0, window_min=0, review_min=0)
        tids = []

        def first():
            tids.append(self.coordinator_task_ended("Refused task"))

        def meanwhile():
            tids.append(self.coordinator_task_ended("Old title"))
            self.desk.event("memory_low", floor=4, available=0)
            aid = self.desk.add_ask("Old provider request")
            self.desk.event("ask_ready", provider="test-provider", ids=[aid])

        def latest():
            self.desk.update(tids[1], title="Latest title")
            self.desk.event("task_finished", task=tids[1], state="done")
            self.desk.event("memory_ok", floor=4)
            aid = self.desk.add_ask("Latest provider request")
            self.desk.event("ask_ready", provider="test-provider", ids=[aid])

        got = self.follow_with_refusing_inbox(90, lambda t: t >= 65, at={1: first, 10: meanwhile, 30: latest})
        self.assertEqual(len(got["posts"]), 1)
        text = got["posts"][0][1]
        self.assertIn(f"{tids[0]} done: Refused task", text)
        self.assertIn(f"{tids[1]} done: Latest title", text)
        self.assertEqual(text.count(f"- {tids[1]} "), 1)
        self.assertNotIn("Old title", text)
        self.assertIn("available memory is back over the floor", text)
        self.assertNotIn("available memory is under the floor", text)
        self.assertEqual(text.count("test-provider is ready now"), 1)
        self.assertIn("Latest provider request", text)
        self.assertNotIn("Old provider request", text)
        tries = [t for t, _ in got["attempts"]]
        self.assertGreater(tries[-1] - tries[0], notify.POST_WAIT)
        self.assertTrue(all(b - a >= 2 for a, b in zip(tries, tries[1:])), tries)
        self.assertEqual(notify.records(self.desk)[0]["pos"], notify.log_end(self.desk))

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------

    def test_show_full_gives_claude_codes_reason_for_a_refused_call_whole(self):
        tid = self.desk.new_task("Build it")
        why = "This command reads outside the folders allowed: " + "x" * 300 + " (the end of the reason)"
        self.desk.update(tid, state="done", denials=["Bash: make"], denial_reasons=[why])
        self.assertIn(f"Claude Code said: {why}", views.show_text(self.desk, tid, full=True))
        self.assertNotIn("(the end of the reason)", views.show_text(self.desk, tid))

    @unittest.skipUnless(sys.platform.startswith("linux"), "the sandbox mounts placeholders on Linux only")
    def test_git_status_in_a_linux_lanes_check_lists_none_of_the_sandboxs_placeholders(self):
        # srt itself, as a lane's check runs in it (in_srt, CHECK_SCRIPT); skipped where it is not installed
        from hansa import run
        path = os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep)
                               if d and not (Path(d) / "srt").resolve() == (self.tmp / "bin" / "srt").resolve())
        srt = shutil.which("srt", path=path)
        if not srt:
            skip_in_sandbox(self, "srt is not installed", *NEED_SRT)
        (self.repo / ".vscode").mkdir()
        (self.repo / ".vscode" / "settings.json").write_text("{}\n")
        sh("git", "add", ".vscode", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "editor", cwd=self.repo)
        lane, p = self.desk.settings()["lanes"]["a"], self.desk.settings()["providers"]["claude"]
        t, own = run.run_tmp(self.desk, "check")  # the folders of a lane's check (in_srt)
        t2, own2 = run.run_tmp(self.desk, "check")  # and of another run's, beside it
        for x in (t, own, t2, own2):
            self.addCleanup(shutil.rmtree, x, ignore_errors=True)
        f, f2 = Path(t) / "settings.json", Path(t2) / "settings.json"
        write_json(f, run.srt_settings(self.desk, lane, "claude", p, self.repo, t, own=own))
        write_json(f2, run.srt_settings(self.desk, lane, "claude", p, self.repo, t2, own=own2))
        check = ('printf "\\n" >> .vscode/settings.json && echo made > new.txt && git status --porcelain -uall'
                 ' && GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.quotePath GIT_CONFIG_VALUE_0=false git status --porcelain'
                 ' && echo "tmp=$TMPDIR" && : > "$TMPDIR/w" && echo wrote'
                 ' && echo "devices $(stat -c %d "$TMPDIR") $(stat -c %d "$TMPDIR/..")"'
                 """ && awk -v d="$TMPDIR" '$5 == d { split($6, o, ","); print "mount " o[1] }' /proc/self/mountinfo""")
        r = subprocess.run([srt, "--settings", str(f), "--", "sh", "-c", run.in_sandbox(self.desk, lane, check)],
                           cwd=self.repo, capture_output=True, text=True, timeout=120,
                           env={**os.environ, "PATH": path, "TMPDIR": t, "CLAUDE_CODE_TMPDIR": t})
        if r.returncode and "tmp=" not in r.stdout:
            skip_in_sandbox(self, f"no sandbox can be applied here (inside one already?): srt said "
                                  f"{(r.stderr or r.stdout).strip()[:200]}", *NEED_SRT)
        lines = r.stdout.splitlines()
        self.assertIn(" M .vscode/settings.json", lines)  # tracked: still listed
        self.assertIn("?? new.txt", lines)
        self.assertFalse([x for x in lines if x.startswith("??") and x[3:].split("/")[0] in run.SANDBOX_PLACEHOLDERS], lines)
        self.assertIn(f"tmp={os.path.realpath(own)}", lines)  # the command's own folder, on the desk's disk
        self.assertIn("wrote", lines)
        self.assertTrue((Path(own) / "w").exists())  # on disk, not in memory
        [devices] = [x.split()[1:] for x in lines if x.startswith("devices ")]
        self.assertNotEqual(devices[0], devices[1])  # a mount of its own, whose parent is srt's tmpfs over .hansa,
        self.assertIn("mount rw", lines)  # writable in the mount table: Java's FileStore.isReadOnly says false
        r = subprocess.run([srt, "--settings", str(f2), "--", "sh", "-c",
                            f"ls {shlex.quote(own)} 2>&1; cat {shlex.quote(own)}/w 2>&1; echo done"],
                           cwd=self.repo, capture_output=True, text=True, timeout=120,
                           env={**os.environ, "PATH": path, "TMPDIR": t2, "CLAUDE_CODE_TMPDIR": t2})
        self.assertIn("done", r.stdout.splitlines(), r.stdout + r.stderr)
        self.assertNotIn("w", r.stdout.splitlines())  # another run's sandbox cannot read it
