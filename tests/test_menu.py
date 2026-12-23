"""The principal's menu: temporary desks, no page ports or real tmux servers."""
import contextlib
import copy
import fcntl
import io
import json
import os
from pathlib import Path
import pty
import select
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import unittest
from unittest.mock import Mock, patch

import hansa
from hansa import cli, menu, up, views
from hansa.desk import Desk, desks_file, program_candidates, write_json


def skip_in_sandbox(test, why):
    # Import after test_hansa has loaded this class into the lane's test entry point.
    from tests.kit import skip_in_sandbox as skip
    skip(test, why)


class MenuTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        env = patch.dict(os.environ, {"HOME": str(self.tmp), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                                     "XDG_STATE_HOME": str(self.tmp / "state"), "TERM": "xterm", "LANG": "C"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        session = patch.dict(hansa.SESSION, {}, clear=True)
        session.start()
        self.addCleanup(session.stop)
        self.calls = self.tmp / "calls"
        self.tmux_calls = self.tmp / "tmux-calls"
        self.tmux = self.executable("fake tmux", f"""
            import json, sys
            with open({str(self.tmux_calls)!r}, 'a') as out:
                out.write(json.dumps(sys.argv[1:]) + '\\n')
        """)
        os.environ["HANSA_TMUX"] = str(self.tmux)
        self.hansa = self.executable("old hansa", f"""
            import json, os, signal, sys
            if sys.argv[1:] == ['up', '--help']:
                sys.exit(0)
            with open({str(self.calls)!r}, 'a') as out:
                out.write(json.dumps(sys.argv[1:]) + '\\n')
            if os.environ.get('MENU_TEST_WAIT'):
                try:
                    print('command is waiting', flush=True)
                    while True: signal.pause()
                except KeyboardInterrupt:
                    print('command interrupted', flush=True)
            else:
                print('own installation output', flush=True)
        """)
        self.first, self.second = self.desk("one/desk"), self.desk("二/工作台")
        self.list_desks(self.first, self.second)

    def executable(self, name, source):
        path = self.tmp / name
        path.write_text("#!" + sys.executable + "\n" + textwrap.dedent(source), encoding="utf-8")
        path.chmod(0o755)
        return path

    def desk(self, name):
        desk = Desk(self.tmp / name)
        desk.tasks_dir.mkdir(parents=True)
        desk.state_dir.mkdir()
        write_json(desk.settings_path, {})
        return desk

    def list_desks(self, *desks):
        desks_file().parent.mkdir(parents=True, exist_ok=True)
        write_json(desks_file(), [{"desk": str(d.root), "hansa": str(self.hansa)} for d in desks])

    def task(self, **meta):
        folder = self.first.tasks_dir / str(len(list(self.first.tasks_dir.iterdir())))
        folder.mkdir()
        write_json(folder / "meta.json", meta)

    def snapshot(self, desk):
        return {str(p.relative_to(desk.root)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in desk.root.rglob("*") if p.is_file()}

    def state(self):
        return menu.rows()

    def test_rows_are_counts_only_read_only_and_never_run_tmux(self):
        self.task(state="running", kind="task", text="private task")
        self.task(state="running", kind="verify")
        self.task(state="done", kind="task")
        self.task(state="done", kind="verify")
        write_json(self.first.asks_path, [{"text": "private todo"}, {"closed": "then"}])
        write_json(self.first.state_dir / "releases.json", [{"state": "waiting", "code": "private code"}])
        self.first.paused_path.write_text("private reason")
        before = [self.snapshot(d) for d in (self.first, self.second)]
        with patch.object(menu.notify, "names", side_effect=[["session"], []]), \
                patch.object(up, "still_runs", return_value=12), \
                patch.object(Desk, "web_token", side_effect=AssertionError("no page key")), \
                patch.object(menu.subprocess, "run", side_effect=AssertionError("no process on draw")):
            state = self.state()
            text = menu.screen(state, 0, set(), "en", 200, 24)
        first = state["desks"][0]
        self.assertEqual([first[k] for k in ("running", "review", "releases", "todos")], [2, 1, 1, 1])
        self.assertTrue(first["paused"])
        self.assertTrue(all(r["coordinator"] for r in state["desks"]))
        for private in ("private task", "private todo", "private code", "private reason"):
            self.assertNotIn(private, text)
        self.assertNotIn("[x]", text)
        self.assertEqual(before, [self.snapshot(d) for d in (self.first, self.second)])
        self.assertFalse(self.tmux_calls.exists())

    def test_empty_broken_and_missing_desks_keep_the_shared_problem(self):
        self.list_desks()
        for lang, words in (("en", "makes and lists"), ("zh", "创建工作台并将其列入列表")):
            empty = menu.screen(self.state(), 0, set(), lang, 200, 24)
            self.assertIn("hansa init", empty)
            self.assertIn(words, empty)
        desks_file().write_text("not json")
        self.assertEqual(self.state()["problem"], views.desks()["problem"])
        gone = Desk(self.tmp / "missing")
        self.list_desks(gone, self.first)
        state = self.state()
        self.assertEqual(state["desks"][0]["problem"], "folder is gone")
        terminal = Mock()
        terminal.outside = contextlib.nullcontext
        with contextlib.redirect_stdout(io.StringIO()) as out:
            menu.perform("s", state["desks"][0], state["desks"], terminal, "en")
        self.assertIn("nothing to do", out.getvalue())
        self.assertEqual(json.loads(self.calls.read_text()), ["--desk", str(self.first.root), "up"])
        self.assertFalse(gone.root.exists())

    def test_start_reports_the_same_missing_old_and_other_account_output_as_up(self):
        row = self.state()["desks"][0]
        for saved in (self.tmp / "missing installation", self.executable("too old", "raise SystemExit(2)")):
            row["saved"]["hansa"] = str(saved)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertFalse(up.listed_desk_up(self.first.root, row["saved"], stream=True))
            self.assertIn("missing or too old", out.getvalue())
            self.assertIn("Last server command:", out.getvalue())
        foreign = self.executable("foreign desk hansa", "import sys\nif '--help' in sys.argv: sys.exit(0)\n"
                                  "print('This desk belongs to desk-user; run as desk-user'); raise SystemExit(1)")
        with patch.object(up.subprocess, "run", wraps=subprocess.run) as run:
            self.assertFalse(up.listed_desk_up(self.first.root, {"hansa": str(foreign)}, stream=True))
        self.assertFalse(run.call_args.kwargs["capture_output"])
        self.assertFalse(self.calls.exists())

    def test_a_coordinator_in_the_desktop_app_is_not_offered_a_start_or_an_attach(self):
        for entrypoint, desktop in (("claude-desktop", True), ("cli", False), (None, False)):
            write_json(self.first.state_dir / "coordinator-start.json",
                       {"kind": "notify", "argv": ["claude"], "folder": str(self.tmp), "session": {"pid": 0},
                        **({"entrypoint": entrypoint} if entrypoint else {})})
            with patch.object(menu.notify, "names", return_value=[]):
                row = self.state()["desks"][0]
            row["server"] = "up"
            self.assertEqual(row["desktop"], desktop)
            for lang, app, start in (("en", "Claude desktop app", "Press s to open its coordinator."),
                                     ("zh", "Claude 桌面应用", "按 s 打开协调员。")):
                with self.subTest(entrypoint=entrypoint, lang=lang):
                    gone = menu.guide(row, lang)
                    self.assertEqual(app in gone[0], desktop)
                    self.assertEqual(start in gone, not desktop)
                    self.assertEqual(app in menu.command(row, "\r", lang)[2], desktop)
                    runs = {**row, "coordinator": True}
                    self.assertEqual(app in menu.guide(runs, lang)[0], desktop)
                    self.assertEqual(app in menu.command(runs, "\r", lang)[2], desktop)

    def test_pause_resume_and_web_use_the_full_saved_command_and_ssh_port(self):
        row = self.state()["desks"][0]
        argv, _, _ = menu.command(row, "p", "en")
        self.assertEqual(argv, [str(self.hansa), "--desk", str(self.first.root), "pause", "hansa menu"])
        row["paused"] = True
        self.assertEqual(menu.command(row, "p", "en")[0][-1], "resume")
        self.assertIn("Press s", menu.command(row, "w", "en")[2])
        self.assertEqual(menu.command(row, "w", "en")[0], [])
        row["server"] = "up"
        (self.first.state_dir / "web-port").write_text("9876")
        with patch.dict(os.environ, {"SSH_CONNECTION": "host client server port"}):
            argv, _, note = menu.command(row, "w", "en")
        self.assertEqual(argv, [str(self.hansa), "--desk", str(self.first.root), "web"])
        self.assertIn("ssh -L 9876:127.0.0.1:9876 HOST", note)
        self.assertEqual(menu.command(row, "w", "en")[2], "")

    def test_enter_uses_notify_records_and_switches_only_within_the_same_server(self):
        row = self.state()["desks"][0]
        self.assertIn("Press s", menu.command(row, "\r", "en")[2])
        row["coordinator"] = True
        self.assertEqual(menu.command(row, "\r", "en")[0], [])
        rec = {"kind": "notify", "session": {"pid": os.getpid()},
               "tmux": {"server": ["-L", "remembered"], "session": "principal"},
               "env": {"TMUX_TMPDIR": str(self.tmp)}}
        write_json(self.first.state_dir / up.COORDINATOR_START, rec)
        row = self.state()["desks"][0]
        self.assertTrue(row["coordinator"])
        argv, env, note = menu.command(row, "\r", "en")
        self.assertEqual(argv, ["env", "TMUX_TMPDIR=" + str(self.tmp), str(self.tmux), "-L", "remembered", "attach", "-t", "=principal"])
        self.assertIn("Ctrl+B", note)
        subprocess.run(argv, env=env, check=True)
        socket = self.tmp / f"tmux-{os.getuid()}" / "remembered"
        with patch.dict(os.environ, {"TMUX": str(socket) + ",12,0"}):
            self.assertEqual(menu.command(row, "\r", "en")[0], [str(self.tmux), "-L", "remembered", "switch-client", "-t", "=principal"])
        with patch.dict(os.environ, {"TMUX": str(self.tmp / "other") + ",12,0"}):
            argv, _, note = menu.command(row, "\r", "en")
            self.assertFalse(argv)
            self.assertIn("Leave tmux", note)
            self.assertIn("attach -t '=principal'", note)
        self.assertEqual(len(self.tmux_calls.read_text().splitlines()), 1)
        rec["tmux"]["server"] = ["-S", str(socket)]
        write_json(self.first.state_dir / up.COORDINATOR_START, rec)
        with patch.dict(os.environ, {"TMUX": str(socket) + ",12,0"}):
            self.assertIn("switch-client", menu.command(row, "\r", "en")[0])
        with patch.object(up, "program", return_value=""):
            self.assertIn("tmux is missing", menu.command(row, "\r", "en")[2])

    def record_in_tmux(self, entrypoint, launch):
        saved = {"server": ["-L", "remembered"], "session": "principal"}
        with patch.dict(os.environ, launch), patch.object(up, "record_tmux", return_value=saved):
            self.assertEqual(up.record_session(self.first, {"pid": 4242}, ["claude"], str(self.tmp),
                                               entrypoint=entrypoint), "")

    def test_enter_uses_saved_tmux_only_for_a_terminal_session(self):
        (self.tmp / "tmux").symlink_to(self.tmux)
        terminal = Mock(outside=contextlib.nullcontext)

        def candidates(name, env=None):
            # No tmux in the shell running the menu, even on machines with a system installation.
            return [] if name == "tmux" and env is None else program_candidates(name, env)

        with patch.dict(os.environ, PATH="/empty", HANSA_TMUX=""), patch.object(up, "still_runs", return_value=4242), \
                patch("hansa.desk.program_candidates", side_effect=candidates):
            for launch in ({"PATH": str(self.tmp)}, {"HANSA_TMUX": str(self.tmux)}):
                for entrypoint in ("claude-desktop", "cli"):
                    with self.subTest(launch=launch, entrypoint=entrypoint):
                        self.tmux_calls.unlink(missing_ok=True)
                        self.record_in_tmux(entrypoint, launch)
                        row = self.state()["desks"][0]
                        with contextlib.redirect_stdout(io.StringIO()) as out:
                            menu.perform("\r", row, [row], terminal, "en")
                        if entrypoint == "claude-desktop":
                            self.assertFalse(self.tmux_calls.exists())
                            self.assertIn("tmux is missing", out.getvalue())
                            with self.assertRaises(SystemExit) as stopped:
                                cli.main(["--desk", str(self.first.root), "coordinator"])
                            self.assertIn("Reach it with: tmux -L remembered attach -t '=principal'", str(stopped.exception))
                        else:
                            self.assertEqual(json.loads(self.tmux_calls.read_text()),
                                             ["-L", "remembered", "attach", "-t", "=principal"])

    def test_desktop_attach_instructions_use_the_callers_tmux_and_socket_directory(self):
        self.record_in_tmux("claude-desktop", {"HANSA_TMUX": "/saved/tmux", "TMUX_TMPDIR": "/saved"})
        with patch.dict(os.environ, TMUX_TMPDIR="/caller"), patch.object(up, "still_runs", return_value=4242):
            expected = ["env", "TMUX_TMPDIR=/caller", str(self.tmux), "-L", "remembered", "attach", "-t", "=principal"]
            argv, env, _ = menu.command(self.state()["desks"][0], "\r", "en")
            self.assertEqual(argv, expected)
            self.assertEqual(env["TMUX_TMPDIR"], "/caller")
            with self.assertRaises(SystemExit) as stopped:
                cli.main(["--desk", str(self.first.root), "coordinator"])
            self.assertIn(shlex.join(expected[:-1]) + " '=principal'", str(stopped.exception))

    def reach(self, tmux, launch=None):
        """What both places make of a terminal session's record with this tmux entry: Enter's (argv, environment,
        message) and the menu's guide, then what hansa coordinator says."""
        rec = {"kind": "notify", "session": {"pid": 4242}, "env": launch or {}}
        if tmux is not None:
            rec["tmux"] = tmux
        write_json(self.first.state_dir / up.COORDINATOR_START, rec)
        with patch.object(up, "still_runs", return_value=4242):
            row = self.state()["desks"][0]
            row["server"] = "up"
            entered, guide = menu.command(row, "\r", "en"), menu.guide(row, "en")
            with self.assertRaises(SystemExit) as stopped:
                cli.main(["--desk", str(self.first.root), "coordinator"])
        return entered, guide, str(stopped.exception)

    def test_a_recorded_tmux_server_and_session_are_attached_to_in_both_places(self):
        for server in (["-L", "remembered"], ["-S", "/some socket"]):
            with self.subTest(server=server):
                (argv, _, _), guide, said = self.reach({"server": server, "session": "principal"})
                expected = [str(self.tmux), *server, "attach", "-t", "=principal"]
                self.assertEqual(argv, expected)
                self.assertIn(shlex.join(expected[:-1]) + " '=principal'", guide[0])
                self.assertIn("Reach it with: " + shlex.join(expected[:-1]) + " '=principal'", said)

    def test_enter_targets_only_the_recorded_session(self):
        socket = str(self.tmp / "socket")
        for name in ("ma", "desk's #[old]", "$1", "@2"):
            for inside, command in (("", "attach"), (socket + ",12,0", "switch-client")):
                with self.subTest(name=name, inside=inside), patch.dict(os.environ, {"TMUX": inside}):
                    (argv, _, _), _, _ = self.reach({"server": ["-S", socket], "session": name})
                    self.assertEqual(argv, [str(self.tmux), "-S", socket, command, "-t", "=" + name])

    def test_enter_keeps_a_final_semicolon_in_the_session(self):
        socket = str(self.tmp / "socket")
        location = {"server": ["-S", socket], "session": "main;"}
        for inside, command in (("", "attach"), (socket + ",12,0", "switch-client")):
            with self.subTest(inside=inside), patch.dict(os.environ, {"TMUX": inside}):
                (argv, _, _), _, _ = self.reach(location)
                self.assertEqual(argv, [str(self.tmux), "-S", socket, command, "-t", r"=main\;"])

    def test_any_other_recorded_tmux_entry_is_as_none_in_both_places(self):
        none = self.reach(None)
        self.assertEqual(none[0][0], [])
        self.assertIn("not in tmux", none[0][2])
        self.assertIn("It does not run in tmux", none[2])
        good = ["-L", "remembered"]
        for tmux in (*({"server": server, "session": "principal"} for server in (
                         ["-f", "/path/x.conf"], ["remembered", "-L"], ["-L", ""], ["-S", ""], ["", "remembered"],
                         [], ["-L"], [*good, "-f", "/path/x.conf"], ["-Lremembered"],
                         ["-L", 7], [7, "remembered"], ["-S", None], [["-L"], "remembered"],
                         "-L", {"-L": 1, "x": 2}, 7, None)),
                     {"server": good}, *({"server": good, "session": x} for x in ("", None, 7, ["principal"])),
                     {"session": "principal"}, {}, [], "words", 7):
            for inside in ("", "/tmp/other,12,0"):  # Enter in a terminal, and from within tmux
                with self.subTest(tmux=tmux, inside=inside), patch.dict(os.environ, {"TMUX": inside}):
                    self.assertEqual(self.reach(tmux)[1:], none[1:])
                    argv, _, note = self.reach(tmux)[0]
                    self.assertEqual((argv, note), (none[0][0], none[0][2]))
        self.assertFalse(self.tmux_calls.exists())

    def test_a_recorded_socket_directory_that_is_no_string_is_as_none_in_both_places(self):
        tmux = {"server": ["-L", "remembered"], "session": "principal"}
        with patch.dict(os.environ, TMUX_TMPDIR="/caller"):
            none = self.reach(tmux)
            self.assertNotIn("TMUX_TMPDIR", none[0][1])
            self.assertIn("Reach it with: " + shlex.quote(str(self.tmux)) + " -L remembered attach -t '=principal'",
                          none[2])
            for value in (7, True, ["/x"], {"a": "b"}, None):
                with self.subTest(value=value):
                    self.assertEqual(self.reach(tmux, {"TMUX_TMPDIR": value}), none)

    def test_stop_refuses_each_running_kind_and_counts_starting_work(self):
        for kind in ("task", "verify"):
            self.task(state="running", kind=kind)
        self.task(state="merging", merge_check={"phase": "starting"})
        self.task(state="merging", merge_check={"phase": "queued"})
        write_json(self.first.state_dir / "releases.json", [{"state": "starting"}, {"state": "running"}, {"state": "waiting"}])
        (self.first.state_dir / "tries").mkdir()
        write_json(self.first.state_dir / "tries/a.json", {"phase": "running"})
        write_json(self.first.state_dir / "tries/b.json", {"phase": "queued"})
        self.assertEqual(menu.busy_counts(self.first), {"task": 1, "verify": 1, "merge": 1, "release": 2, "try": 1})
        with patch.object(menu.os, "kill") as kill:
            note = menu.stop_server(self.first, "en")
        kill.assert_not_called()
        for part in ("1 tasks", "1 verifications", "1 merge checks", "2 releases", "1 lane tries", "p pauses"):
            self.assertIn(part, note)

    def test_stop_waits_for_term_and_reports_stuck_pid_without_kill(self):
        stopped = {"state": "gone", "pid": None}
        stuck = {"state": "stuck", "pid": 12345}
        with patch.object(menu, "server_state", side_effect=[stuck, stopped]), patch.object(menu.os, "kill") as kill:
            self.assertEqual(menu.stop_server(self.first, "en"), "Server stopped.")
        kill.assert_called_once_with(12345, signal.SIGTERM)
        with patch.object(menu, "server_state", return_value=stuck), patch.object(menu.os, "kill") as kill, \
                patch.object(menu.time, "monotonic", side_effect=[0, 31]):
            self.assertIn("12345", menu.stop_server(self.first, "en"))
        kill.assert_called_once_with(12345, signal.SIGTERM)
        with patch.object(menu, "server_state", return_value=stopped), patch.object(menu.os, "kill") as kill:
            menu.stop_server(self.first, "en")
        kill.assert_not_called()
        with patch.object(menu, "server_state", return_value=stuck), \
                patch.object(menu.os, "kill", side_effect=ProcessLookupError):
            self.assertIn("stopped", menu.stop_server(self.first, "en"))
        with patch.object(menu.account, "desk_account", return_value="another-user"), patch.object(menu.os, "kill") as kill:
            self.assertIn("another-user", menu.stop_server(self.first, "en"))
        kill.assert_not_called()

    def test_stop_terminates_a_real_locked_server_without_a_port(self):
        server = self.executable("server", f"""
            import fcntl, os, signal
            lock = open({str(self.first.state_dir / 'serve.lock')!r}, 'w')
            fcntl.flock(lock, fcntl.LOCK_EX)
            lock.write(str(os.getpid()))
            lock.flush()
            print('ready', flush=True)
            while True: signal.pause()
        """)
        proc = subprocess.Popen([str(server)], stdout=subprocess.PIPE)
        try:
            self.assertTrue(select.select([proc.stdout], [], [], 15)[0], "server did not hold its lock")
            self.assertEqual(proc.stdout.readline(), b"ready\n")
            self.assertNotEqual(menu.server_state(self.first)["state"], "gone")
            self.assertIn("stopped", menu.stop_server(self.first, "en"))
            self.assertEqual(proc.wait(timeout=15), -signal.SIGTERM)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=15)
            proc.stdout.close()

    def test_x_requires_y_and_rechecks_work_after_confirmation(self):
        terminal = Mock()
        terminal.outside = contextlib.nullcontext
        terminal.key.side_effect = ["n", ".", "y", "."]
        row = self.state()["desks"][0]
        with patch.object(menu, "stop_server", return_value="stopped") as stop, contextlib.redirect_stdout(io.StringIO()) as out:
            menu.perform("x", row, [row], terminal, "en")
            stop.assert_not_called()
            menu.perform("x", row, [row], terminal, "en")
        stop.assert_called_once()
        self.assertIn("session stays open", out.getvalue())

    def test_language_precedence_chinese_cells_and_no_wrapping(self):
        for env, expected in (({"LANG": "zh_CN.UTF-8"}, "zh"),
                              ({"LC_MESSAGES": "en_US", "LANG": "zh_CN"}, "en"),
                              ({"LC_ALL": "zh_TW", "LC_MESSAGES": "en_US"}, "zh")):
            with patch.dict(os.environ, env):
                self.assertEqual(menu.language(), expected)
                self.assertEqual(menu.language("en"), "en")
        self.assertEqual(menu.cells("a中e\u0301"), 4)
        self.assertEqual(menu.cut("中ab", 3), "中a")
        state = self.state()
        for lang in ("en", "zh"):
            full = menu.screen(state, 0, set(), lang, 200, 24).splitlines()
            self.assertEqual(menu.cells(full[2].split("one/desk")[0]), menu.cells(full[3].split("二/工作台")[0]))
            for width in (12, 40, 80):
                text = menu.screen(state, 0, set(), lang, width, 24).replace("\x1b[H\x1b[2J", "")
                self.assertTrue(all(menu.cells(line) <= width for line in text.splitlines()))
        self.assertIn("做完待审", menu.screen(state, 0, set(), "zh", 200, 24))
        self.assertNotIn("\x1b", menu.cut("folder\x1b[2J\n", 100))

    def test_keys_fit_eighty_columns_and_a_short_screen_drops_rows_not_keys(self):
        for lang, labels in (("en", ("↑↓ choose", "Space tick", "a all", "s start", "Enter enter", "w page",
                                     "x stop", "p pause/resume", "r refresh", "q quit")),
                             ("zh", ("↑↓ 选择", "空格 勾选", "a 全选", "s 启动", "回车 进入", "w 网页",
                                     "x 停止", "p 暂停/恢复派发任务", "r 刷新", "q 退出"))):
            text = menu.screen(self.state(), 1, set(), lang, 80, 6)
            first, second = text.splitlines()[-2:]
            self.assertTrue(all(x in first for x in labels[:6]) and all(x in second for x in labels[6:]))
            self.assertTrue(menu.cells(first) <= 80 and menu.cells(second) <= 80)
            self.assertIn("二/工作台", text)  # a short screen drops rows, not keys
            self.assertNotIn("one/desk", text)

    def test_record_problem_row_is_short_and_enter_prints_the_full_command_in_both_languages(self):
        odd = self.desk("one/desk's")
        write_json(odd.asks_path, {})
        self.list_desks(odd, self.second)
        state = self.state()
        row, good = state["desks"]
        command = f"hansa --desk {shlex.quote(str(odd.root))} status"
        for lang, warning, hint, details in (
                ("en", "this hansa cannot read its records", "Enter shows what to do",
                 ("another hansa version may keep it", "a file may be damaged", "from its own installation")),
                ("zh", "此版本的 hansa 无法读取工作台的记录", "按回车查看处理办法",
                 ("可能由另一版本的 hansa 管理", "或有文件损坏", "从该工作台自己的安装"))):
            for width in (240, 80):
                with self.subTest(lang=lang, width=width):
                    lines = menu.screen(state, 0, set(), lang, width, 24).splitlines()
                    problem_line = lines[2]
                    self.assertIn("one/desk's", problem_line)
                    self.assertIn(warning, problem_line)
                    self.assertTrue(problem_line.endswith(hint), problem_line)
                    self.assertNotIn("hansa --desk", problem_line)
                    self.assertLessEqual(menu.cells(problem_line), width)
                    self.assertIn(good["desk_name"], lines[3])

            with self.subTest(lang=lang, key="Enter"):
                terminal = Mock(outside=contextlib.nullcontext)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    menu.perform("\r", row, [row], terminal, lang)
                message = out.getvalue().splitlines()[0]
                for part in (warning, *details):
                    self.assertIn(part, message)
                self.assertTrue(message.endswith(command), message)

    def test_chosen_desk_guide_covers_each_state_in_both_languages_at_eighty_columns(self):
        cases = [
            ("gone", False, {}, None, (("s", "start", "Space", "several"), ("s", "启动", "空格", "多个"))),
            ("up", True, {"server": ["-L", "default"], "session": "shop-coordinator"}, None,
             (("Enter", "coordinator", "on this machine", "tmux attach -t '=shop-coord"),  # Clipped at 80 columns.
              ("回车", "协调员", "本机", "tmux attach -t '=shop-coordinator'"))),
            ("up", False, {}, None, (("s", "open", "coordinator"), ("s", "打开", "协调员"))),
            ("up", True, {}, None, (("not in tmux", "Enter cannot"), ("不在 tmux", "回车无法"))),
            ("gone", False, {}, "folder is gone", ((), ())),
            ("gone", False, {}, "folder cannot be read as a desk", ((), ())),
        ]
        state = self.state()
        state["desks"][1].update(server="up", coordinator=True)
        for server, coordinator, tmux, problem, labels in cases:
            for index, lang in enumerate(("en", "zh")):
                with self.subTest(server=server, coordinator=coordinator, problem=problem, lang=lang):
                    row = state["desks"][0]
                    row.update(server=server, coordinator=coordinator, problem=problem)
                    with patch.object(up, "program", return_value="tmux"), \
                            patch.object(up, "read_coordinator", return_value={"tmux": tmux}):
                        lines = menu.screen(state, 0, set(), lang, 80, 24).replace("\x1b[H\x1b[2J", "").splitlines()
                    guide = lines[4:-2]
                    expected_lines = 0 if problem else 2 if tmux else 1
                    self.assertEqual(len(guide), expected_lines)
                    if guide:
                        self.assertTrue(all(label in guide[0] for label in labels[index]), guide)
                    if tmux:
                        self.assertTrue(all(label in guide[1] for label in
                                            (("Inside", "Ctrl+B", "then D", "keeps running") if lang == "en"
                                             else ("进入后", "Ctrl+B", "再按 D", "继续运行"))))
                    if problem:
                        self.assertIn("nothing to do" if lang == "en" else "没有可做", lines[2])
                    self.assertTrue(all(menu.cells(line) <= 80 for line in lines))

    def test_guide_and_enter_share_recorded_attach_command_without_running_tmux(self):
        state = self.state()
        row = state["desks"][0]
        row.update(server="up", coordinator=True)
        for server, launch, expected in (
                (["-L", "remembered"], {"TMUX_TMPDIR": "/saved tmp"},
                 "env 'TMUX_TMPDIR=/saved tmp' /tools/tmux -L remembered attach -t '=shop-coordinator'"),
                (["-S", "/saved socket"], {}, "/tools/tmux -S '/saved socket' attach -t '=shop-coordinator'"),
                (["-L", "default"], {}, "/tools/tmux attach -t '=shop-coordinator'")):
            rec = {"tmux": {"server": server, "session": "shop-coordinator"}, "env": launch}
            with self.subTest(server=server), patch.dict(os.environ, {"TMUX_TMPDIR": "/wrong"}), \
                    patch.object(up, "read_coordinator", return_value=rec), \
                    patch.object(up, "program", return_value="/tools/tmux"), \
                    patch.object(menu.subprocess, "Popen", side_effect=AssertionError("no process on draw")):
                argv, env, _ = menu.command(row, "\r", "en")
                self.assertEqual(argv, shlex.split(expected))
                self.assertEqual(env.get("TMUX_TMPDIR"), launch.get("TMUX_TMPDIR"))
                for lang in ("en", "zh"):
                    wide = menu.screen(state, 0, set(), lang, 240, 24).splitlines()
                    narrow = menu.screen(state, 0, set(), lang, 80, 24).splitlines()
                    self.assertIn(expected, wide[-4])
                    self.assertEqual(narrow[-4], menu.cut(wide[-4], 80))
                    self.assertEqual(len(narrow), len(wide))  # cut, never wrap
        self.assertFalse(self.tmux_calls.exists())

    def test_short_screen_preserves_both_guide_lines_and_keys_before_rows(self):
        state = self.state()
        state["desks"][1].update(server="up", coordinator=True)
        rec = {"tmux": {"server": ["-L", "default"], "session": "shop-coordinator"}}
        with patch.object(up, "read_coordinator", return_value=rec), patch.object(up, "program", return_value="tmux"):
            for lang in ("en", "zh"):
                full = menu.screen(state, 1, set(), lang, 80, 24).splitlines()
                for height in (4, 5, 6, 7):
                    with self.subTest(lang=lang, height=height):
                        lines = menu.screen(state, 1, set(), lang, 80, height).replace("\x1b[H\x1b[2J", "").splitlines()
                        self.assertEqual(lines[-4:], full[-4:])
                        self.assertEqual(len(lines), height)
                        self.assertNotIn("one/desk", "\n".join(lines))
                        self.assertEqual("二/工作台" in "\n".join(lines), height == 7)

    def test_start_summary_rereads_desks_and_reports_success_and_failure_in_both_languages(self):
        terminal = Mock(outside=contextlib.nullcontext)
        state = self.state()
        rec = {"session": {"pid": os.getpid()}, "env": {"TMUX_TMPDIR": "/saved"},
               "tmux": {"server": ["-L", "remembered"], "session": "shop-coordinator"}}
        for lang in ("en", "zh"):
            def start(root, saved, stream):
                print("own startup output")
                if root == self.first.root:
                    write_json(self.first.state_dir / up.COORDINATOR_START, rec)
                return False  # the summary must use the fresh desk state

            def server(desk):
                return {"state": "up" if desk.root == self.first.root else "gone", "pid": os.getpid()}

            with self.subTest(lang=lang), patch.object(up, "listed_desk_up", side_effect=start) as launch, \
                    patch.object(views, "server_state", side_effect=server), \
                    patch.object(up, "program", return_value="tmux"), contextlib.redirect_stdout(io.StringIO()) as out:
                menu.perform("s", state["desks"][0], state["desks"], terminal, lang)
            self.assertEqual(launch.call_count, 2)
            lines = out.getvalue().splitlines()
            self.assertEqual(lines[:2], ["own startup output"] * 2)
            self.assertIn(str(self.first.root), lines[2])
            self.assertIn("started;" if lang == "en" else "已启动", lines[2])
            self.assertIn("env TMUX_TMPDIR=/saved tmux -L remembered attach -t '=shop-coordinator'", lines[2])
            self.assertIn(str(self.second.root), lines[3])
            self.assertIn("not started" if lang == "en" else "未启动", lines[3])
            self.assertIn("above" if lang == "en" else "上面的输出", lines[3])
            self.assertIn("Ctrl+B", lines[4])
            self.assertIn("keeps running" if lang == "en" else "继续运行", lines[4])
            self.assertIn("any key" if lang == "en" else "任意键", lines[5])
        self.assertEqual(terminal.key.call_count, 2)

    def test_failed_start_summary_has_no_detach_line_without_an_open_coordinator(self):
        terminal = Mock(outside=contextlib.nullcontext)
        row = self.state()["desks"][0]
        for lang in ("en", "zh"):
            with self.subTest(lang=lang), patch.object(up, "listed_desk_up", return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                menu.perform("s", row, [row], terminal, lang)
            self.assertIn("not started" if lang == "en" else "未启动", out.getvalue())
            self.assertNotIn("Ctrl+B", out.getvalue())

    def test_pause_and_web_print_what_start_prints_for_an_unusable_installation(self):
        row = self.state()["desks"][0]
        row["server"] = "up"
        not_ours = self.tmp / "another account's hansa"
        not_ours.write_text("#!/bin/sh\n")
        not_ours.chmod(0o600)
        terminal = Mock(outside=contextlib.nullcontext)
        for saved in (self.tmp / "missing installation", self.executable("too old", "raise SystemExit(2)"), not_ours):
            row["saved"]["hansa"] = str(saved)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertFalse(up.listed_desk_up(Path(row["desk"]), row["saved"], stream=True))
            for key in ("p", "w"):
                with patch.object(menu, "run_command") as call, contextlib.redirect_stdout(io.StringIO()):
                    argv, _, note = menu.command(row, key, "en")
                    self.assertEqual((argv, note), ([], out.getvalue().rstrip("\n")))
                    menu.perform(key, row, [row], terminal, "en")
                call.assert_not_called()

    def test_enter_and_web_wait_for_a_key_only_after_a_failed_command(self):
        row, terminal = self.state()["desks"][0], Mock(outside=contextlib.nullcontext)
        for key in ("\r", "w"):
            with contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(menu, "command", return_value=(["then"], {}, "")):
                for outcome, waits in ((1, True), (0, False), (KeyboardInterrupt, False)):
                    terminal.key.reset_mock()
                    with patch.object(menu, "run_command", side_effect=[outcome]) as call:
                        menu.perform(key, row, [row], terminal, "en")
                    call.assert_called_once()
                    self.assertEqual(terminal.key.called, waits)

    def test_zero_sized_terminal_draws_as_eighty_by_twenty_four(self):
        text = menu.screen(self.state(), 0, set(), "en", 0, 0).replace("\x1b[H\x1b[2J", "")
        self.assertIn("hansa · choose a desk", text)
        self.assertIn("q quit", text)
        self.assertTrue(all(menu.cells(line) <= 80 for line in text.splitlines()))

    def test_no_desks_does_not_ask_to_tick_or_start(self):
        self.list_desks()
        text = menu.screen(self.state(), 0, set(), "en", 200, 24)
        self.assertIn("No desks listed", text)
        self.assertNotIn("Tick the desks", text)

    def test_cli_routes_only_principals_with_both_terminals_to_menu(self):
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(menu, "run") as run, patch.object(Desk, "find", return_value=None), \
                patch.object(up, "all_desks_up", return_value=True) as all_up:
            cli.main([])
            cli.main(["up"])
            self.assertEqual(run.call_count, 2)
            cli.main(["up", "--all"])
            all_up.assert_called_once()
            for name in ("HANSA_ROLE", "HANSA_TASK", "CLAUDE_PID"):
                out = io.StringIO()
                out.isatty = lambda: True
                with patch.dict(os.environ, {name: "agent"}), contextlib.redirect_stdout(out):
                    cli.main([])
                    self.assertIn("usage:", out.getvalue())
                    with self.assertRaisesRegex(SystemExit, "no desk here"):
                        cli.main(["up"])  # the menu cannot open for an agent: it starts nothing
                    with self.assertRaisesRegex(SystemExit, "principal"):
                        cli.main(["menu"])
            self.assertEqual(run.call_count, 2)
        for stdin, stdout in ((True, False), (False, True), (False, False)):
            out = io.StringIO()
            out.isatty = lambda: stdout
            with patch.object(sys.stdin, "isatty", return_value=stdin), contextlib.redirect_stdout(out), \
                    patch.object(Desk, "find", return_value=None), patch.object(up, "all_desks_up", return_value=True) as all_up:
                cli.main([])
                self.assertIn("usage:", out.getvalue())
                with self.assertRaisesRegex(SystemExit, "no desk here"):
                    cli.main(["up"])  # no menu without both terminals: nothing started
                cli.main(["up", "--all"])
                all_up.assert_called_once()
                with self.assertRaisesRegex(SystemExit, "hansa desks or hansa up"):
                    cli.main(["menu"])

    def test_menu_ignores_desk_context_but_up_all_refuses_it(self):
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(menu, "run") as run, patch.object(Desk, "find", return_value=self.first):
            for argv in (["menu", "--lang", "zh"], ["--desk", str(self.first.root), "menu", "--lang", "zh"]):
                with patch.dict(os.environ, {"HANSA_DESK": str(self.first.root)}):
                    cli.main(argv)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args, ("zh",))
            with self.assertRaisesRegex(SystemExit, "outside a desk"):
                cli.main(["up", "--all"])
        for explicit in (False, True):
            with patch.dict(os.environ, {"HANSA_DESK": str(self.first.root)}):
                with self.assertRaisesRegex(SystemExit, "outside a desk"):
                    cli.main((["--desk", str(self.first.root)] if explicit else []) + ["up", "--all"])

    def test_loop_ticks_start_targets_clear_all_and_refresh_without_a_terminal(self):
        terminal = Mock()
        terminal.opened = lambda: contextlib.nullcontext(terminal)
        terminal.outside = contextlib.nullcontext
        terminal.key.side_effect = ["\x1b[B", " ", "\x1b[A", "s", ".", "a", "a", "s", ".", None, "r", "q"]
        with patch.object(menu, "Terminal", return_value=terminal), \
                patch.object(menu.shutil, "get_terminal_size", return_value=os.terminal_size((200, 24))), \
                patch.object(sys.stdin, "isatty", return_value=True), contextlib.redirect_stdout(io.StringIO()) as out:
            out.isatty = lambda: True
            self.assertEqual(cli.main(["menu", "--lang", "en"]), 0)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(calls, [["--desk", str(d.root), "up"] for d in (self.second, self.first)])
        screens = [call.args[0] for call in terminal.write.call_args_list]
        self.assertNotIn("[x]", screens[0])
        self.assertIn(">[x]", screens[2])
        self.assertNotIn("[x]", screens[4])
        self.assertEqual(screens[5].count("[x]"), 2)
        self.assertNotIn("[x]", screens[6])
        self.assertEqual(len(screens), 10)
        self.assertEqual(sum(call.args == (5,) for call in terminal.key.call_args_list), 10)
        self.assertFalse(self.tmux_calls.exists())

    def test_loop_empty_broken_lists_and_eof_exit_without_actions(self):
        for broken in (False, True):
            self.list_desks()
            if broken:
                desks_file().write_text("broken list")
            terminal = Mock()
            terminal.opened = lambda: contextlib.nullcontext(terminal)
            terminal.key.side_effect = ["s", "a", "r", "q"]
            with patch.object(menu, "Terminal", return_value=terminal), patch.object(menu, "perform") as perform:
                menu.run("en")
            perform.assert_not_called()
            self.assertEqual(terminal.write.call_count, 4)
        terminal.key.side_effect = EOFError
        with patch.object(menu, "Terminal", return_value=terminal):
            menu.run()
        self.assertFalse(self.calls.exists())

    def test_stream_actions_return_after_interrupt_and_web_passes_output_directly(self):
        row = self.state()["desks"][0]
        row["server"] = "up"
        terminal = Mock()
        terminal.outside = contextlib.nullcontext
        for key in ("p", "w", "s"):
            with self.subTest(key=key), patch.object(menu, "run_command", side_effect=KeyboardInterrupt), \
                    patch.object(up, "listed_desk_up", side_effect=KeyboardInterrupt), \
                    contextlib.redirect_stdout(io.StringIO()):
                menu.perform(key, row, [row], terminal, "en")
            terminal.key.assert_not_called()
        with patch.object(menu, "run_command", return_value=0) as call:
            menu.perform("w", row, [row], terminal, "en")
        self.assertEqual(call.call_args.args[0], [str(self.hansa), "--desk", str(self.first.root), "web"])
        self.assertEqual(set(call.call_args.kwargs), {"env"})
        terminal.key.assert_not_called()
        terminal.key.side_effect = KeyboardInterrupt
        with patch.object(menu, "run_command", return_value=0), contextlib.redirect_stdout(io.StringIO()):
            menu.perform("p", row, [row], terminal, "en")
        terminal.key.assert_called_once()

    @contextlib.contextmanager
    def interrupted_command(self, source, *, interrupt_timeout=None, custom_handler=False):
        command = self.executable("interrupted command", source)
        timeout = "" if interrupt_timeout is None else f", interrupt_timeout={interrupt_timeout!r}"
        driver = self.executable("command driver", f"""
            import os, signal, subprocess, sys
            sys.path.insert(0, {str(Path(hansa.__file__).resolve().parent.parent)!r})
            from hansa import menu

            children = []
            class ReadyCommand(subprocess.Popen):
                announced = False

                def announce(self):
                    if not self.announced:
                        self.announced = True
                        children.append(self)
                        print('waiting', flush=True)

                def poll(self):
                    self.announce()
                    return super().poll()

                def _wait(self, *args, **kwargs):
                    self.announce()
                    return super()._wait(*args, **kwargs)

            menu.subprocess.Popen = ReadyCommand
            if {custom_handler!r}:
                def previous_handler(signum, frame):
                    raise AssertionError('previous SIGINT handler ran during command')
                signal.signal(signal.SIGINT, previous_handler)
            previous = signal.getsignal(signal.SIGINT)
            try:
                menu.run_command([{str(command)!r}], env=dict(os.environ){timeout})
            except KeyboardInterrupt:
                print('interrupted', flush=True)
            else:
                raise SystemExit('command returned without KeyboardInterrupt')
            assert signal.getsignal(signal.SIGINT) is previous, 'SIGINT handler not restored'
            child, = children
            assert child.returncode is not None, 'child not waited for'
            try:
                os.waitpid(child.pid, os.WNOHANG)
            except ChildProcessError:
                pass
            else:
                raise SystemExit('child not reaped')
            print('result:', child.returncode, flush=True)
        """)
        proc = subprocess.Popen([str(driver)], start_new_session=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        try:
            # Both the child's SIGINT handler and the driver's wait must be ready.
            ready = set()
            for _ in range(2):
                self.assertTrue(select.select([proc.stdout], [], [], 15)[0], "processes did not become ready")
                ready.add(proc.stdout.readline())
            self.assertEqual(ready, {b"ready\n", b"waiting\n"})
            yield proc
        finally:
            # Also cover a driver failure that leaves its child in the process group.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=15)
            proc.stdout.close()
            proc.stderr.close()

    def assert_command_interrupted(self, proc, returncode):
        stdout, stderr = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, stderr.decode(errors="replace"))
        self.assertIn(b"interrupted", stdout)
        self.assertIn(f"result: {returncode}".encode(), stdout)

    def test_command_interrupt_allows_slow_child_cleanup_without_a_pty(self):
        cleaned = self.tmp / "cleaned"
        with self.interrupted_command(f"""
            from pathlib import Path
            import signal, time
            try:
                print('ready', flush=True)
                while True: signal.pause()
            except KeyboardInterrupt:
                time.sleep(1)
                Path({str(cleaned)!r}).write_text('cleaned')
        """) as proc:
            os.killpg(proc.pid, signal.SIGINT)
            proc.wait(timeout=15)
            self.assertTrue(cleaned.exists(), "child was killed before writing its cleanup file")
            self.assertEqual(cleaned.read_text(), "cleaned")
            self.assert_command_interrupted(proc, 0)

    def test_command_interrupt_kills_and_reaps_child_after_shortened_limit_without_a_pty(self):
        with self.interrupted_command("""
            import signal
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            print('ready', flush=True)
            while True: signal.pause()
        """, interrupt_timeout=0.5) as proc:
            started = time.monotonic()
            os.killpg(proc.pid, signal.SIGINT)
            self.assert_command_interrupted(proc, -signal.SIGKILL)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.5)
            self.assertLess(elapsed, 2)

    def test_command_fast_second_interrupt_kills_child_without_a_pty(self):
        with self.interrupted_command("""
            import signal
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            print('ready', flush=True)
            while True: signal.pause()
        """) as proc:
            started = time.monotonic()
            os.killpg(proc.pid, signal.SIGINT)
            # Space two key presses; a signal burst with no gap is not keyboard input.
            time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGINT)
            self.assert_command_interrupted(proc, -signal.SIGKILL)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2, "second Ctrl-C waited for the default grace period")

    def test_command_default_interrupt_limit_is_five_seconds_without_a_pty(self):
        with self.interrupted_command("""
            import signal
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            print('ready', flush=True)
            while True: signal.pause()
        """) as proc:
            started = time.monotonic()
            os.killpg(proc.pid, signal.SIGINT)
            self.assert_command_interrupted(proc, -signal.SIGKILL)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 5)
            self.assertLess(elapsed, 8, "command exceeded the five-second grace period")

    def test_command_preserves_return_code_and_restores_handler_without_a_pty(self):
        command = self.executable("normal command", "raise SystemExit(7)")

        def previous(signum, frame):
            raise AssertionError("unexpected SIGINT")

        original = signal.signal(signal.SIGINT, previous)
        try:
            self.assertEqual(menu.run_command([str(command)], env=dict(os.environ)), 7)
            self.assertIs(signal.getsignal(signal.SIGINT), previous)
        finally:
            signal.signal(signal.SIGINT, original)

    def test_command_temporarily_replaces_previous_sigint_handler_without_a_pty(self):
        with self.interrupted_command("""
            import signal
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            print('ready', flush=True)
            while True: signal.pause()
        """, interrupt_timeout=0.1, custom_handler=True) as proc:
            os.killpg(proc.pid, signal.SIGINT)
            self.assert_command_interrupted(proc, -signal.SIGKILL)

    def test_command_restores_handler_on_start_error(self):
        previous = signal.getsignal(signal.SIGINT)
        with patch.object(menu.subprocess, "Popen", side_effect=OSError("start failed")):
            with self.assertRaisesRegex(OSError, "start failed"):
                menu.run_command(["command"], env={})
        self.assertIs(signal.getsignal(signal.SIGINT), previous)

    def test_command_reaps_child_and_restores_handler_on_wait_error(self):
        previous = signal.getsignal(signal.SIGINT)
        child = Mock(returncode=None)

        def wait(**kwargs):
            if not child.kill.called:
                raise OSError("wait failed")
            child.returncode = -signal.SIGKILL
            return child.returncode

        child.wait.side_effect = wait
        with patch.object(menu.subprocess, "Popen", return_value=child):
            with self.assertRaisesRegex(OSError, "wait failed"):
                menu.run_command(["command"], env={})
        child.kill.assert_called_once_with()
        self.assertEqual(child.wait.call_args.kwargs, {})
        self.assertEqual(child.wait.call_count, 2)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)

    def test_loop_uses_actual_terminal_width_instead_of_stale_columns(self):
        terminal = Mock()
        terminal.opened = lambda: contextlib.nullcontext(terminal)
        terminal.key.return_value = "q"
        with patch.object(menu, "Terminal", return_value=terminal), patch.dict(os.environ, {"COLUMNS": "999"}), \
                patch.object(menu.os, "get_terminal_size", return_value=os.terminal_size((40, 24))):
            menu.run("zh")
        text = terminal.write.call_args.args[0].replace("\x1b[H\x1b[2J", "")
        self.assertTrue(all(menu.cells(line) <= 40 for line in text.splitlines()))

    def test_utf8_output_and_terminal_restoration_on_an_error_without_a_pty(self):
        buffer = io.BytesIO()
        output = io.TextIOWrapper(buffer, encoding="ascii")
        try:
            with patch.object(sys, "stdout", output):
                menu.Terminal().write("工作台")
            self.assertEqual(buffer.getvalue().decode("utf-8"), "工作台")
            attrs = [0, 0, 0, termios.ECHO | termios.ICANON | termios.ISIG, 0, 0, [0] * 32]
            terminal = menu.Terminal()
            with patch.object(menu.termios, "tcgetattr", side_effect=lambda fd: copy.deepcopy(attrs)), \
                    patch.object(menu.termios, "tcsetattr") as set_attrs, patch.object(terminal, "write") as write:
                with self.assertRaisesRegex(RuntimeError, "draw"), terminal.opened():
                    raise RuntimeError("draw")
            self.assertEqual(set_attrs.call_count, 2)
            self.assertEqual(set_attrs.call_args.args, (0, termios.TCSANOW, attrs))
            self.assertEqual(write.call_args.args, ("\x1b[?25h\x1b[?1049l",))
            terminal = Mock()
            terminal.opened = lambda: contextlib.nullcontext(terminal)
            terminal.key.return_value = "q"
            with patch.object(sys, "stdout", output), patch.object(menu, "Terminal", return_value=terminal):
                menu.run("zh")
            self.assertEqual(output.encoding, "utf-8")
        finally:
            output.close()

    def pty_process(self, source=None):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 200, 0, 0))
        before = termios.tcgetattr(master)

        def controlling_terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        command = ([sys.executable, "-c", source] if source else
                   [str(Path(cli.__file__).resolve().parent.parent / "bin/hansa")])
        try:
            proc = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, cwd=self.tmp,
                                    env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).resolve().parent.parent)},
                                    preexec_fn=controlling_terminal)
        except BaseException:
            os.close(master)
            os.close(slave)
            raise
        return proc, master, slave, before

    def pty_problem(self):
        try:
            master, slave = os.openpty()
        except PermissionError as e:
            return f"sandbox refuses a pseudo-terminal: {e}"
        os.close(master)
        os.close(slave)
        return ""

    def receive(self, master, needle, output=b""):
        end = time.monotonic() + 20
        while needle not in output:
            self.assertLess(time.monotonic(), end, repr(output))
            if select.select([master], [], [], max(0, end - time.monotonic()))[0]:
                chunk = os.read(master, 65536)
                if not chunk:
                    break
                output += chunk
        self.assertIn(needle, output)
        return output

    def wait_pty(self, proc, master):
        output, end = b"", time.monotonic() + 15
        readers = [master]
        while proc.poll() is None:
            remaining = end - time.monotonic()
            self.assertGreater(remaining, 0, repr(output))
            if select.select(readers, [], [], min(0.1, remaining))[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    chunk = b""
                if chunk:
                    output += chunk
                else:
                    readers = []
        return proc.returncode, output

    def close_pty(self, proc, master, slave):
        try:
            if proc.poll() is None:
                proc.terminate()
                os.close(master)
                master = None
            proc.wait(timeout=15)
        finally:
            if master is not None:
                os.close(master)
            os.close(slave)

    def test_pty_arrows_tick_start_only_one_unticked_desk_unchanged_and_restore(self):
        why = self.pty_problem()
        if why:
            skip_in_sandbox(self, why)
        before_files = self.snapshot(self.first)
        proc, master, slave, before = self.pty_process()
        try:
            opening = self.receive(master, b"q quit")
            self.assertNotIn(b"[x]", opening)
            self.assertFalse(self.calls.exists())
            self.assertFalse(self.tmux_calls.exists())
            os.write(master, b"\x1b[B")
            self.receive(master, b"q quit")
            os.write(master, b" ")
            self.assertIn(b">[x]", self.receive(master, b"q quit"))
            os.write(master, b"\x1b[A")
            self.receive(master, b"q quit")
            os.write(master, b"s")
            self.receive(master, b"Press any key")
            self.assertEqual(json.loads(self.calls.read_text()), ["--desk", str(self.second.root), "up"])
            self.assertEqual(before_files, self.snapshot(self.first))
            self.assertFalse(self.tmux_calls.exists())
            os.write(master, b".")
            self.assertNotIn(b"[x]", self.receive(master, b"q quit"))
            os.write(master, b"q")
            code, output = self.wait_pty(proc, master)
            self.assertEqual(code, 0)
            self.assertEqual(termios.tcgetattr(master), before)
            self.receive(master, b"\x1b[?25h\x1b[?1049l", output)
        finally:
            self.close_pty(proc, master, slave)

    def test_pty_ctrl_c_during_command_returns_then_ctrl_c_exits_restored(self):
        why = self.pty_problem()
        if why:
            skip_in_sandbox(self, why)
        with patch.dict(os.environ, {"MENU_TEST_WAIT": "1"}):
            proc, master, slave, before = self.pty_process()
        try:
            self.receive(master, b"q quit")
            os.write(master, b"p")
            self.receive(master, b"command is waiting")
            os.write(master, b"\x03")
            returned = self.receive(master, b"q quit")
            self.assertIn(b"command interrupted", returned)
            self.assertIsNone(proc.poll())
            os.write(master, b"\x03")
            code, output = self.wait_pty(proc, master)
            self.assertEqual(code, 0)
            self.assertEqual(termios.tcgetattr(master), before)
            self.receive(master, b"\x1b[?25h\x1b[?1049l", output)
        finally:
            self.close_pty(proc, master, slave)

    def test_pty_drawing_error_restores_and_connection_drop_exits(self):
        why = self.pty_problem()
        if why:
            skip_in_sandbox(self, why)
        proc, master, slave, before = self.pty_process(
            "from hansa import menu\n"
            "def broken(): raise RuntimeError('drawing failed')\n"
            "menu.rows = broken\nmenu.run()")
        try:
            code, output = self.wait_pty(proc, master)
            self.assertNotEqual(code, 0)
            self.assertEqual(termios.tcgetattr(master), before)
            self.receive(master, b"\x1b[?25h\x1b[?1049l", output)
        finally:
            self.close_pty(proc, master, slave)
        proc, master, slave, _ = self.pty_process()
        try:
            self.receive(master, b"q quit")
            os.close(master)
            master = None
            proc.wait(timeout=15)
        finally:
            if master is None:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=15)
                os.close(slave)
            else:
                self.close_pty(proc, master, slave)
