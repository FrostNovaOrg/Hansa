"""The tests of providers, rests and pings (provider rests, quota probes, credit, keys, provider checks and restarts), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import copy
import errno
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
import threading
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
from hansa import account, alert, alert_push, cli, cost, notify, up, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.desk import Desk, EFFORTS, now, public_settings, push_record, read_json, validate, write_json, write_problems  # noqa: E402
from hansa.run import Dispatcher, provider_problem, waiting_reason  # noqa: E402
from hansa.web import start_web  # noqa: E402
from tests.kit import setUpModule, HELPER_DENY_LINE, NEED_PROCESSES, NEED_UNIX_SOCKETS, helper_as_shipped, partial_write, processes_refused, sh, skip_in_sandbox, stop_started_on, unix_sockets_refused, until  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase, probe_minutes  # noqa: E402


TRAILING_V1_CASES = (
    ("https://api.anthropic.com/v1", "https://api.anthropic.com"),
    ("https://api.anthropic.com/v1/", "https://api.anthropic.com"),
    ("http://localhost:8080/api/anthropic/v1/", "http://localhost:8080/api/anthropic"),
    ("https://proxy.example.com/v1/messages", "https://proxy.example.com"),
    ("https://[::1]/proxy/V1/MESSAGES/?route=/v1#section", "https://[::1]/proxy?route=/v1#section"),
    ("https://proxy.example.com", ""), ("https://v1/", ""), ("https://proxy.example.com/v10", ""),
    ("https://proxy.example.com/v1/messages/batch", ""), ("https://proxy.example.com/?next=/v1", ""),
    ("ftp://proxy.example.com/v1", ""), ("//proxy.example.com/v1", ""), ("https:///v1", ""),
    ("https://:443/v1", ""), ("https://[bad/v1", ""), ("https://host:bad/v1", ""),
    ("https://bad host/v1", ""), ("https://bad%2fhost/v1", ""), ("https://<host>/v1", ""),
    ("https://host:65536/v1", ""), ("not a URL", ""), ("", ""),
)


class ProviderTest(DeskCase):
    def test_display_redacts_before_escaping_and_keeps_formatted_provider_detail(self):
        from hansa import release
        key = "sk-fixture\u202e-private"
        self.desk.write_key("fixture", key)
        hit = {"commit": "abc", "where": "note.txt", "line": key, "word": "forbidden"}
        with unittest.mock.patch.object(cli, "check_provider", return_value={"ok": False, "detail": key}):
            for output in (self.hansa("ping", "claude"), release.hits_text(self.desk, [hit])):
                self.assertIn("[key of fixture]", output)
                self.assertNotIn("sk-fixture", output)

        detail = "provider message " + Desk.display_text('use "new" plan · C:\\old\x07', quote=True)
        check = {"ok": False, "detail": detail, "at": 2}
        self.desk.set_provider_state("claude", check=check, unreachable_since=1)
        with unittest.mock.patch.object(cli, "check_provider", return_value=check):
            for output in (self.hansa("ping", "claude"), self.hansa("status"), self.hansa("explain", "provider", "claude")):
                self.assertIn(detail, output)

    def stored_provider_texts(self):
        """Every place that shows claude's stored provider state: explain provider, status, status --json and the
        page's status (problem_message and the check's detail_message included)."""
        page = next(p for p in views.status(self.desk)["providers"] if p["name"] == "claude")
        return {"explain": self.hansa("explain", "provider", "claude"), "status": self.hansa("status"),
                "status --json": self.hansa("status", "--json"),
                "page": json.dumps({k: page.get(k) for k in ("check", "problem", "problem_message")})}

    def test_a_key_saved_after_a_provider_check_is_taken_out_of_its_stored_texts(self):
        far = time.time() + 3600
        for name, secret, state, shown_in in (
                ("check", "sk-later-check-0001", lambda s: dict(check={"ok": False, "detail": f"said {s}", "at": 2}),
                 ("explain", "status --json", "page")),
                ("unreachable", "sk-later-unreachable-0002",
                 lambda s: dict(check={"ok": False, "detail": f"net {s}", "at": 3},
                                unreachable_since=time.time() - 60, unreachable_reason=f"down {s}"),
                 ("explain", "status", "status --json", "page")),
                ("rest", "sk-later-rest-0003",
                 lambda s: dict(unreachable_since=0, unreachable_reason="", cool_until=far, reason=f"limit {s}",
                                rest_how="fixed", rest_kind="fixed", rest_minutes=60),
                 ("explain", "status", "status --json", "page"))):
            with self.subTest(name):
                self.desk.set_provider_state("claude", **state(secret))
                self.desk.write_key("fixture", secret)
                self.assertNotIn(secret, (self.desk.state_dir / "providers.json").read_text())
                places = self.stored_provider_texts()
                for where, text in places.items():
                    self.assertNotIn(secret, text, where)
                for where in shown_in:
                    self.assertIn("[key of fixture]", places[where], where)
        page = json.loads(self.stored_provider_texts()["page"])
        self.assertIn("[key of fixture]", page["check"]["detail_message"]["text"])
        self.assertIn("[key of fixture]", page["problem_message"]["text"])
        explain = self.hansa("explain", "provider", "claude")
        self.assertIn("did not answer", explain)
        self.assertIn("net [key of fixture]", explain)
        self.assertIn("limit [key of fixture]", explain)

    def test_a_saved_key_with_a_backslash_or_a_quote_is_taken_out_of_the_stored_json(self):
        tid = self.desk.new_task("A task whose record holds a later key")
        self.desk.write_key("fixture", "sk-earlier-0001")  # a save also records the saved provider's ended rests: once
        self.desk.write_key("fixture", "")
        files = {"providers.json": self.desk.state_dir / "providers.json", "meta.json": self.desk.tasks_dir / tid / "meta.json",
                 "asks.json": self.desk.asks_path}
        for n, key in enumerate(("sk-back\\slash-0002", 'sk-in"quote-0003', 'sk-both\\"-and-0004', "sk-plain-0005",
                                 "sk-ünïcode-0006")):
            escaped = json.dumps(key)[1:-1]
            marker = "[key of fixture]"
            for where, path in files.items():
                for form in ("value", "name"):
                    with self.subTest(key=key, file=where, held_as=form):
                        if form == "value":  # in a value, at any depth; the file's other strings are kept as they are
                            held = {"said": f"net {key} {n}", "deep": [{"in": [f"x{key}y"]}], "other": "kept \\ \""}
                        else:  # an object's name
                            held = {key: 1, "other": "kept"}
                        if where == "providers.json":
                            self.desk.set_provider_state("claude", check={"ok": False, "detail": f"said {key}", "at": 2},
                                                         held=held)
                        elif where == "meta.json":
                            self.desk.update(tid, error=f"failed: {key}", held=held)
                        else:
                            write_json(path, [{"id": 1, "text": f"do {key}", "held": held}])
                        before = read_json(path)
                        self.desk.write_key("fixture", key)
                        text = path.read_text(encoding="utf-8")
                        for shown in (key, escaped):
                            self.assertNotIn(shown, text)
                        self.assertIn(marker, text)
                        self.assertEqual(json.loads(text), json.loads(json.dumps(before).replace(json.dumps(key)[1:-1], marker)))
                        for output in (self.hansa("status"), self.hansa("explain", "provider", "claude"),
                                       self.hansa("show", tid)):
                            for shown in (key, escaped):
                                self.assertNotIn(shown, output)
                        if where == "providers.json":
                            self.assertIn(marker, self.hansa("explain", "provider", "claude"))
                        self.desk.write_key("fixture", "")
        # a backslash then an escape letter: the file's text spells the key where a string holds a control character
        # (here a real backspace), but no string holds the key: not named, not rewritten
        key = "sk-x\\bab-0010"
        for where, path in files.items():
            with self.subTest(key=key, file=where, held_as="control character, no key"):
                look_alike = {"said": "sk-x\bab-0010", "sk-x\bab-0010": 1}
                if where == "providers.json":
                    self.desk.set_provider_state("claude", check={"ok": False, "detail": "said nothing", "at": 2},
                                                 held=look_alike)
                elif where == "meta.json":
                    self.desk.update(tid, error="failed", held=look_alike)
                else:
                    write_json(path, [{"id": 1, "text": "do it", "held": look_alike}])
                before = path.read_bytes()
                self.assertIn(key, before.decode())  # the text alone would say it holds the key
                self.desk.write_key("fixture", key)  # no KeyScrubError
                self.assertEqual(path.read_bytes(), before)
                self.desk.write_key("fixture", "")

    def test_a_reason_given_to_rest_provider_is_redacted_where_it_is_stored(self):
        from hansa import run
        from hansa.rests import end_rest
        secret = "sk-saved-before-rest-0012"
        self.desk.write_key("fixture", secret)  # after the caller made the reason, before the rest is stored
        for kind in ("key", "login", "quota"):
            with self.subTest(kind=kind):
                run.rest_provider(self.desk, self.desk.settings(), "claude", kind, f"refused: {secret}")
                stored = (self.desk.state_dir / "providers.json").read_text()
                explain = self.hansa("explain", "provider", "claude")
                for where, text in (("providers.json", stored), ("explain", explain)):
                    self.assertNotIn(secret, text, where)
                    self.assertIn("refused: [key of fixture]", text, where)
                end_rest(self.desk, "claude")

    def test_a_key_the_200_character_cut_would_divide_is_redacted_before_the_cut(self):
        from hansa import run
        key = "sk-divided-by-the-cut-0011-fixture-tail"
        self.desk.write_key("fixture", key)
        parts = {key[i:i + 8] for i in range(len(key) - 7)}
        for how in ("answer", "exception"):
            with self.subTest(how=how):
                text = "x" * 185 + " " + key + " and more"  # begins before character 200, ends after it

                def answer(argv, **kwargs):
                    if how == "exception":
                        raise OSError(text)
                    return subprocess.CompletedProcess(argv, 1, "", text)
                with unittest.mock.patch.object(run.subprocess, "run", answer):
                    r = run.check_provider(self.desk, "claude")
                stored = self.desk.provider_state()["claude"]["check"]["detail"]
                for where, detail in (("returned", r["detail"]), ("stored", stored)):
                    self.assertFalse([part for part in parts if part in detail], (where, detail))
                    self.assertIn("[key of", detail, where)

    def test_a_key_saved_while_a_provider_check_runs_is_taken_out_of_what_it_stores(self):
        from hansa import run
        secret = "sk-saved-meanwhile-0008"
        pending, lock = [], self.desk.lock

        def answer(argv, **kwargs):  # the request answers with the string, which is no key yet
            pending.append(secret)
            return subprocess.CompletedProcess(argv, 1, "", f"the endpoint said {secret}")

        def save_first():  # after the request ended, before the check takes the lock: the string is saved as a key
            while pending:
                self.desk.write_key("fixture", pending.pop())
            return lock()
        with unittest.mock.patch.object(run.subprocess, "run", answer), \
                unittest.mock.patch.object(self.desk, "lock", save_first):
            r = run.check_provider(self.desk, "claude")
        self.assertEqual(pending, [])
        self.assertEqual(self.desk.read_key("fixture"), secret)
        stored = (self.desk.state_dir / "providers.json").read_text()
        explain = self.hansa("explain", "provider", "claude")
        for where, text in (("returned", r["detail"]), ("providers.json", stored), ("explain", explain)):
            self.assertNotIn(secret, text, where)
            self.assertIn("[key of fixture]", text, where)
        self.assertEqual(r["detail"], "the endpoint said [key of fixture]")

    def test_a_push_secret_saved_after_a_provider_check_is_taken_out_of_its_stored_texts(self):
        from hansa.web import _save_settings as save_from_page
        topic = "fixture-later-topic-0004"
        self.desk.set_provider_state("claude", check={"ok": False, "detail": f"net {topic}", "at": 3},
                                     unreachable_since=time.time() - 60, unreachable_reason=f"down {topic}")
        reply = save_from_page(self.desk, {"settings": self.desk.settings(), "alert_push_changes": [
            {"service": "ntfy", "address": "https://ntfy.sh/" + topic}]})
        self.assertTrue(reply["ok"], reply)
        self.assertIn(topic, " ".join(alert_push.keys(self.desk).values()))
        stored = (self.desk.state_dir / "providers.json").read_text()
        self.assertNotIn(topic, stored)
        self.assertIn("[key of push]", stored)
        for where, text in self.stored_provider_texts().items():
            self.assertNotIn(topic, text, where)
            self.assertIn("[key of push]", text, where)

    def test_a_provider_state_without_the_key_is_not_rewritten_and_a_missing_one_is_fine(self):
        from hansa.desk import write_json as real_write_json
        path = self.desk.state_dir / "providers.json"
        self.desk.set_provider_state("claude", check={"ok": False, "detail": "nothing secret", "at": 2})
        before = path.read_bytes()
        with unittest.mock.patch("hansa.desk.write_json", wraps=real_write_json) as writer:
            self.assertEqual(self.desk.scrub("sk-not-in-state-0005", "fixture"), [])  # what a save scrubs with
        self.assertNotIn(path, [call.args[0] for call in writer.call_args_list])
        self.assertEqual(path.read_bytes(), before)
        path.unlink()
        self.assertEqual(self.desk.scrub("sk-not-in-state-0006", "fixture"), [])
        self.assertFalse(path.exists())
        self.desk.write_key("fixture", "sk-not-in-state-0006")
        self.assertEqual(self.desk.read_key("fixture"), "sk-not-in-state-0006")

    def test_a_provider_state_that_cannot_be_scrubbed_is_named_and_the_key_is_saved(self):
        from hansa.desk import write_json as real_write_json
        key = "sk-state-unwritable-0007"
        path = self.desk.state_dir / "providers.json"
        self.desk.set_provider_state("claude", check={"ok": False, "detail": f"said {key}", "at": 2})

        def writer(f, *args, **kwargs):
            if f == path and key not in json.dumps(args):
                raise OSError(errno.EACCES, "injected write failure")
            return real_write_json(f, *args, **kwargs)

        with unittest.mock.patch("hansa.desk.write_json", side_effect=writer), \
                self.assertRaises(ValueError) as raised:
            self.desk.write_key("fixture", key)
        said = str(raised.exception)
        self.assertIn("The key was saved", said)
        self.assertIn(str(path.relative_to(self.desk.root)), said)
        self.assertNotIn(key, said)
        self.assertEqual(self.desk.read_key("fixture"), key)
        self.assertIn(key, path.read_text())  # still there, so the save says so

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_a_change_holding_a_stored_key_is_never_merged_and_the_key_is_never_shown(self):
        key = "sk-test-0123456789"
        self.desk.write_key("mimo", key)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE": key}
        s["lanes"]["a"]["check"] = "cat notes.txt"  # a check that prints what the change holds
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["leaked"]), ("done", ["mimo"]), m)
        shown = views.show_text(self.desk, tid)
        self.assertIn("key of mimo", shown)
        self.assertNotIn(key, shown)
        self.assertNotIn(key, views.diff_text(self.desk, tid))
        self.assertIn("key of mimo", views.diff_text(self.desk, tid))
        self.assertNotIn(key, json.dumps(m["check"]))
        self.assertNotIn(key, (self.desk.tasks_dir / tid / "check.log").read_text())
        self.assertNotIn(key, (self.desk.tasks_dir / tid / "result.md").read_text())
        self.assertNotIn(key, self.desk.events_path.read_text())
        self.assertIn("key", views.status_text(views.status(self.desk)))
        with self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "merge", tid, "--despite-check"])
        self.assertFalse((self.repo / "notes.txt").exists())
        self.desk.event("anything", detail=f"the endpoint said: bad key {key}")
        self.assertNotIn(key, self.desk.events_path.read_text())

    def test_a_change_holding_a_push_key_is_refused_at_merge(self):
        key = "sk-test-0123456789"
        alert_push.change(self.desk, [{"address": "https://api.day.app/" + key}], by="page")
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE": key}
        s["lanes"]["a"]["check"] = "cat notes.txt"  # a check that prints what the change holds
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertTrue(m["leaked"], m)
        self.assertTrue(all("alert-push-" in name for name in m["leaked"]))
        shown = views.show_text(self.desk, tid)
        self.assertIn("key of alert-push-", shown)
        self.assertNotIn(key, shown)
        self.assertNotIn(key, views.diff_text(self.desk, tid))
        self.assertIn("key of alert-push-", views.diff_text(self.desk, tid))
        self.assertNotIn(key, json.dumps(m["check"]))
        self.assertNotIn(key, (self.desk.tasks_dir / tid / "check.log").read_text())
        self.assertNotIn(key, (self.desk.tasks_dir / tid / "result.md").read_text())
        self.assertNotIn(key, self.desk.events_path.read_text())
        self.assertIn("key", views.status_text(views.status(self.desk)))
        with self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "merge", tid, "--despite-check"])
        self.assertFalse((self.repo / "notes.txt").exists())
        self.desk.event("anything", detail=f"the endpoint said: bad key {key}")
        self.assertNotIn(key, self.desk.events_path.read_text())

    def test_a_change_holding_the_account_page_key_is_refused_at_merge(self):
        from hansa.desk import account_web_token
        key = account_web_token()
        base = self.git_out("rev-parse", "HEAD")
        self.git_out("checkout", "-qb", "fixture")
        head = self.commit_in_repo("private.txt", "The page key is " + key + "\n")
        self.git_out("checkout", "main")
        tid = self.desk.new_task("Add private.txt", state="done", lane="a", base=base, head=head, commits=1,
                                 worktree=str(self.desk.worktrees_dir / "removed"))
        self.git_out("branch", f"task/{tid}", head)
        said = self.refused("merge", tid, "--despite-check")
        for words in (said, views.diff_text(self.desk, tid)):
            self.assertIn("key of the account's page", words)
            self.assertNotIn(key, words)
        self.assertEqual(self.desk.meta(tid)["leaked"], ["the account's page"])
        self.assertEqual(self.git_out("rev-parse", "main"), base)

    def test_the_account_page_key_is_redacted_in_shown_and_recorded_text(self):
        from hansa.desk import account_web_token
        key = account_web_token()
        tid = self.desk.new_task("Look up " + key, lane="a")
        self.desk.event("example", detail="received " + key)
        task = (self.desk.tasks_dir / tid / "task.md").read_text()
        for text in (self.hansa("show", tid), task, self.desk.events_path.read_text()):
            self.assertIn("[key of the account's page]", text)
            self.assertNotIn(key, text)

    def test_the_servers_account_page_key_is_redacted_with_a_different_state_home(self):
        from hansa.desk import account_web_token
        current_key = account_web_token()
        server_env = {"XDG_STATE_HOME": str(self.tmp / "server-state")}
        with unittest.mock.patch.dict(os.environ, server_env):
            server_key = account_web_token()
        write_json(self.desk.state_dir / "serve-start.json", {"env": server_env})
        tid = self.desk.new_task("Read the report", state="done")
        (self.desk.tasks_dir / tid / "result.md").write_text(f"Account keys: {current_key} and {server_key}\n")
        shown = self.hansa("show", tid)
        self.assertIn("[key of the account's page]", shown)
        self.assertIn("[key of the server's account page]", shown)
        self.assertNotIn(current_key, shown)
        self.assertNotIn(server_key, shown)

    def test_the_recorded_account_page_key_is_read_only_from_a_regular_valid_file(self):
        from hansa.desk import account_web_token_file
        server_env = {"XDG_STATE_HOME": str(self.tmp / "server-state")}
        write_json(self.desk.state_dir / "serve-start.json", {"env": server_env})
        with unittest.mock.patch.dict(os.environ, server_env):
            path = account_web_token_file()
        path.parent.mkdir(parents=True)
        token = "v2_" + "A" * 43
        path.write_text(token)
        path.chmod(0o644)
        self.assertIn(token, self.desk.keys().values())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        target = path.with_name("linked-key")
        path.rename(target)
        path.symlink_to(target)
        self.assertNotIn(token, self.desk.keys().values())
        self.assertTrue(path.is_symlink())
        path.unlink()
        path.write_text("old-format")
        self.assertNotIn("old-format", self.desk.keys().values())
        self.assertEqual(path.read_text(), "old-format")
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["account-web-token", "linked-key"])

    def test_retry_of_a_change_holding_a_known_key_requires_fresh(self):
        key = "sk-retry-example-0123456789"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE": key}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt", lane="a")
        self.settle(Dispatcher(self.desk), tid)
        self.desk.write_key("mimo", key)  # learned after the run; merge finds and records it
        self.assertIn("holds the key", self.refused("merge", tid))
        for recorded in (True, False):
            self.desk.update(tid, leaked=["mimo"] if recorded else [])
            for mode in ((), ("--update",)):
                with self.subTest(recorded=recorded, mode=mode):
                    before = self.desk.events_path.read_bytes()
                    said = self.refused("retry", tid, "Remove the key", *mode)
                    for part in (tid, "holds the key", "mimo", "--fresh", "nothing was queued"):
                        self.assertIn(part, said)
                    self.assertNotIn(key, said)
                    self.assertEqual(self.desk.meta(tid)["state"], "done")
                    self.assertEqual(len(self.desk.tasks()), 1)
                    self.assertEqual(self.desk.events_path.read_bytes(), before)
        fresh = self.hansa("retry", tid, "Redo without the key", "--fresh").split()[0]
        self.assertFalse(self.desk.meta(fresh).get("start_from"))
        self.assertEqual(self.desk.meta(tid)["replaced_by"], fresh)
        self.hansa("lane", "set", "a", "env", "none")
        self.assertEqual(self.settle(Dispatcher(self.desk), fresh)["state"], "done")
        self.assertIn("merged into main", self.hansa("merge", fresh))

    def test_publish_keeps_a_one_mib_check_log_and_large_provider_json_whole(self):
        from hansa import run
        tid = self.desk.new_task("Run a check")
        raw, d = self.desk.raw_dir(tid), self.desk.tasks_dir / tid
        small = b"one line\n" * (2 ** 20 // 9) + b"end!"
        provider = b'{"result": "' + b"x" * (5 * 2 ** 20) + b'"}\n'
        self.assertEqual(len(small), 2 ** 20)
        (raw / "check.log").write_bytes(small)
        (raw / "run.json").write_bytes(provider)
        run.publish(self.desk, tid, "run.json", "check.log")
        self.assertTrue((d / "check.log").read_bytes() == small)
        self.assertTrue((d / "run.json").read_bytes() == provider)

    def test_republishing_a_log_keeps_a_key_scrub_done_during_the_read(self):
        from hansa import run, run_records
        tid = self.desk.new_task("Read a saved log")
        log = self.desk.tasks_dir / tid / "check.log"
        key = "sk-later-example-key"
        log.write_text(f"using {key}\n")
        read_bounded = run.read_bounded

        def read(*args, **kwargs):
            text = read_bounded(*args, **kwargs)
            if key in text:
                self.desk.write_key("mimo", key)
                self.desk.write_key("mimo", "")
            return text

        with unittest.mock.patch.object(run_records, "read_bounded", side_effect=read):
            run.publish(self.desk, tid, "check.log")
        self.assertEqual(log.read_text(), "using [key of mimo]\n")

    def test_a_key_too_short_to_look_for_is_refused(self):
        with self.assertRaises(ValueError):
            self.desk.write_key("mimo", "sk-1234")
        self.assertFalse(self.desk.has_key("mimo"))

    def test_a_key_inside_a_binary_file_is_found_too(self):
        key = "sk-test-binary-0456"
        self.desk.write_key("mimo", key)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE_BINARY": key}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["leaked"]), ("done", ["mimo"]), m)

    def test_merge_refuses_a_task_whose_record_names_a_key_removed_from_the_desk_since(self):
        removed = "sk-removed-since-0795"
        self.desk.write_key("mimo", removed)
        tid = self.done_with(env={"FAKE_WRITE": removed})
        self.assertEqual(self.desk.meta(tid)["leaked"], ["mimo"])
        self.desk.write_key("mimo", "")  # the principal removed the key; the scan of the change finds none now
        self.assertFalse(self.desk.has_key("mimo"))
        said = self.refused("merge", tid)
        self.assertIn(f"hansa: the change in {tid} holds the key of mimo; nothing was merged, and no flag overrides "
                      "this", said)
        self.assertNotIn(removed, said)
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["leaked"]), ("done", ["mimo"]), m)
        self.assertFalse((self.repo / "notes.txt").exists())

    def test_the_servers_merges_land_a_task_whose_record_names_a_key_no_longer_on_the_desk(self):
        """Unlike a direct hansa merge (above), a merge check's landing and a merge that waited its turn look only at
        the keys saved now: a key on the task's record alone does not refuse them."""
        d, t1, t2 = self.waiting_behind_a_merge_check()
        self.assertFalse(self.desk.has_key("mimo"))
        for t in (t1, t2):  # recorded while they wait; hansa merge would have refused them before
            self.desk.update(t, leaked=["mimo"])
        m1 = self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m1["state"], m1["leaked"]), ("merged", ["mimo"]), m1)
        self.assertEqual((m2["state"], m2["leaked"], m2["merge_check"]), ("merged", ["mimo"], None), m2)
        self.assertTrue([e for e in self.events("task_merged") if e["task"] == t2 and e.get("waited")])
        self.assertEqual(self.git_out("rev-parse", "main"), m2["merge_commit"])

    def test_a_failed_start_record_stops_each_process_group_and_never_restarts_it(self):
        for kind in ("worker", "verification", "check", "merge check", "try", "release", "release fixed"):
            for persistent in (False, True):
                with self.subTest(kind=kind, persistent=persistent):
                    self.unrecordable_start(kind, False, persistent)

    def test_a_follow_up_with_unrecordable_rows_starts_fresh_before_its_pid_record_fails(self):
        self.unrecordable_start("follow-up", False, False)

    def test_a_worker_can_launch_without_its_git_snapshot_before_its_pid_write_fails(self):
        from hansa import run_worktrees
        self.unrecordable_start("worker", False, False,
                                also_refuse=(run_worktrees, "write_json", run_worktrees.GIT_AT_START))

    def test_a_stopped_check_publishes_its_log_after_its_pid_and_log_writes_fail(self):
        from hansa import run_records
        tid = self.unrecordable_start("check", False, False, also_refuse=(run_records, "write_bytes", "check.log"))
        self.assertFalse((self.desk.state_dir / "runs" / tid / "check.log").exists())
        self.assertEqual((self.desk.tasks_dir / tid / "check.log").read_text(), "check output before the pid was saved\n")

    def test_a_failed_recovery_record_stops_each_process_group_and_never_restarts_it(self):
        for kind in ("worker", "verification", "check", "merge check", "release", "release fixed"):
            for persistent in (False, True):
                with self.subTest(kind=kind, persistent=persistent):
                    self.unrecordable_start(kind, True, persistent)

    def test_restart_before_a_failed_start_record_is_saved_uses_ordinary_recovery(self):
        for kind in ("worker", "verification", "check", "merge check", "try", "release", "release fixed"):
            with self.subTest(kind=kind):
                self.unrecordable_start(kind, False, True, restart=True)

    def test_restart_before_a_failed_recovery_record_is_saved_uses_ordinary_recovery(self):
        for kind in ("worker", "verification", "check", "merge check", "release", "release fixed"):
            with self.subTest(kind=kind):
                self.unrecordable_start(kind, True, True, restart=True)

    def test_serve_keeps_looping_when_its_error_event_cannot_be_written(self):
        import hansa.web as web
        rounds, event = [], Desk.event

        class Rounds:
            def __init__(self, desk):
                pass

            def tick(self):
                rounds.append(len(rounds))
                if len(rounds) == 3:
                    raise KeyboardInterrupt
                raise OSError(errno.ENOSPC, "round write failed")

        def full(desk, name, **fields):
            if name == "server_error":
                raise OSError(errno.ENOSPC, "event write failed")
            return event(desk, name, **fields)
        err = io.StringIO()
        with unittest.mock.patch.object(web, "start_web", return_value=types.SimpleNamespace(server_address=("h", 1))), \
                unittest.mock.patch.object(cli, "Dispatcher", Rounds), \
                unittest.mock.patch.object(Desk, "event", full), \
                unittest.mock.patch.object(cli, "pulse"), \
                unittest.mock.patch.object(cli, "try_srt_at_start", return_value={}), \
                unittest.mock.patch.object(cli.alert, "start_thread"), \
                unittest.mock.patch.object(cli.signal, "signal"), \
                unittest.mock.patch.object(cli.time, "sleep"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            main(["--desk", str(self.desk.root), "serve", "--port", "0"])
        self.assertEqual(rounds, [0, 1, 2])
        self.assertEqual(err.getvalue().count("hansa serve: [Errno 28] round write failed"), 2)
        self.assertEqual(self.events("server_error"), [])

    def test_check_exits_survive_failed_publication_and_restart_without_a_second_check(self):
        from hansa import run
        for merge in (False, True):
            for failure in ("publication", "end"):
                with self.subTest(merge=merge, failure=failure):
                    d = Dispatcher(self.desk)
                    tid, proc, exit_file = self.serve_check_exit(d, merge=merge)
                    name = "merge-check.log" if merge else "check.log"
                    (exit_file.parent / name).write_text("the check's output\n")
                    real = self.desk.change

                    def full(task, decide):
                        if task == tid:
                            raise OSError(errno.ENOSPC, "disk full")
                        return real(task, decide)
                    patch = unittest.mock.patch("hansa.run_records.write_bytes", side_effect=OSError(errno.ENOSPC, "disk full")) \
                        if failure == "publication" else unittest.mock.patch.object(self.desk, "change", side_effect=full)
                    with patch:
                        self.failed_round(d)
                        self.assertTrue(exit_file.exists(), "exit file removed before recording the check's end")
                        self.failed_round(Dispatcher(self.desk))  # another server, while writes still fail
                        self.assertTrue(exit_file.exists())
                    restarted = Dispatcher(self.desk)
                    with unittest.mock.patch.object(run, "start_check", wraps=run.start_check) as check, \
                            unittest.mock.patch.object(run, "start_merge_check", wraps=run.start_merge_check) as mc:
                        restarted.tick()
                        restarted.tick()
                        self.assertEqual((check.call_count, mc.call_count), (0, 0))
                    m = self.desk.meta(tid)
                    result = m["merge_check_result"] if merge else m["check"]
                    self.assertEqual((m["state"], result["exit"], result["ok"]), ("done", 9, False))
                    self.assertFalse(exit_file.exists())

    def test_a_worker_exit_lost_across_serve_restart_is_not_guessed(self):
        d = Dispatcher(self.desk)
        tid, proc = self.serve_process(d, code=7, overdue=True)
        with unittest.mock.patch.object(self.desk, "change", side_effect=OSError(errno.ENOSPC, "disk full")):
            self.failed_round(d)
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertIsNone(m["exit"])
        self.assertFalse(m.get("timed_out"))
        self.assertEqual(m["error"], "error: no output (exit None)")
        self.assert_page_code(m["error"], "program_error", reason="no_output")
        self.assert_page_code(m["error"].removeprefix("error: "), "no_output", exit="None")

    def test_a_key_saved_later_is_removed_from_what_was_already_published(self):
        later = "sk-saved-later-0654"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE": later}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.settle(Dispatcher(self.desk), tid)
        report = self.desk.tasks_dir / tid / "result.md"
        self.assertIn(later, report.read_text())  # not a key yet
        self.desk.write_key("mimo", later)
        self.assertNotIn(later, report.read_text())
        self.assertIn("[key of mimo]", report.read_text())
        self.assertNotIn(later, views.show_text(self.desk, tid))

    def test_a_key_saved_later_is_removed_from_a_log_with_non_utf8_bytes(self):
        later = "sk-saved-later-0654"
        tid = self.desk.new_task("A check log")
        log = self.desk.tasks_dir / tid / "check.log"
        before = b"\xffbefore\r\n" + later.encode("utf-8") + b"\x00after\xfe\r\n"
        log.write_bytes(before)
        self.desk.write_key("mimo", later)
        self.assertNotIn(later.encode("utf-8"), log.read_bytes())
        self.assertEqual(log.read_bytes(), before.replace(later.encode("utf-8"), b"[key of mimo]"))

    def test_saving_a_key_does_not_write_a_file_without_it(self):
        from hansa.desk import write_bytes
        tid = self.desk.new_task("A check log")
        log = self.desk.tasks_dir / tid / "check.log"
        before = b"no key here\r\n"
        log.write_bytes(before)
        with unittest.mock.patch("hansa.desk.write_bytes", wraps=write_bytes) as writer:
            self.desk.write_key("mimo", "sk-saved-later-0654")
        self.assertNotIn(log, [call.args[0] for call in writer.call_args_list])
        self.assertEqual(log.read_bytes(), before)

    def test_a_request_waiting_for_a_key_gets_ready_news_when_scrubbing_fails(self):
        from hansa.desk import write_bytes
        key = "sk-saved-later-0654"
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "m", "effort": "", "base_url": "https://x"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.add_ask("Please fill in mimo's key")
        self.assertEqual(self.events("ask_ready"), [])
        tid = self.desk.new_task("A saved output")
        failed = self.desk.tasks_dir / tid / "note.md"
        failed.write_text(key)

        def writer(path, *args, **kwargs):
            if path == failed:
                raise OSError(errno.ENOSPC, "injected write failure")
            return write_bytes(path, *args, **kwargs)

        with unittest.mock.patch("hansa.desk.write_bytes", side_effect=writer), self.assertRaises(ValueError):
            self.desk.write_key("mimo", key)
        self.assertEqual([(e["provider"], e["ids"]) for e in self.events("ask_ready")], [("mimo", [1])])
        heard = notify.items_for(self.desk, self.events("ask_ready"), {"key": "k", "session": None})
        self.assertEqual(len(heard), 1)
        self.assertIn("mimo is ready now: done? Still open: to-do #1", heard[0]["line"])

    def test_the_key_save_reply_names_unscrubbed_files_without_the_key(self):
        from hansa import web
        from hansa.desk import write_bytes
        key = "sk-saved-later-0654"
        tid = self.desk.new_task("A saved output")
        failed = self.desk.tasks_dir / tid / "note.md"
        failed.write_text(key)

        def writer(path, *args, **kwargs):
            if path == failed:
                raise OSError(errno.ENOSPC, f"failed to write {key}")
            return write_bytes(path, *args, **kwargs)

        # Exercise the page's POST handler directly, without needing sockets in a lane's sandbox.
        with unittest.mock.patch.object(web.http.server, "ThreadingHTTPServer") as server, \
                unittest.mock.patch.object(web.threading, "Thread"):
            start_web(self.desk, "127.0.0.1", 0)
        page = object.__new__(server.call_args.args[1])
        body = json.dumps({"provider": "mimo", "key": key}).encode()
        page.path = "/api/key"
        page.headers = {"Authorization": "Bearer " + self.desk.web_token(), "Host": "127.0.0.1:8765",
                        "X-Hansa": "1", "Content-Length": str(len(body))}
        page.rfile = io.BytesIO(body)
        page._send = unittest.mock.Mock()
        with unittest.mock.patch("hansa.desk.write_bytes", side_effect=writer):
            page.do_POST()
        code, reply = page._send.call_args.args
        self.assertEqual(code, 400)
        self.assertFalse(reply["ok"])
        self.assertIs(reply.get("saved"), True)
        said = " ".join(reply["problems"])
        self.assertIn(str(failed.relative_to(self.desk.root)), said)
        self.assertIn("The key was saved", said)
        self.assertIn("Fix them and save the key again", said)
        self.assertNotIn(key, json.dumps(reply))
        self.assertEqual(self.desk.read_key("mimo"), key)
        self.assertEqual(self.events("key_set")[-1]["by"], "page")

    def test_a_key_that_only_a_merge_commit_brings_is_found(self):
        from hansa.run import keys_in_change
        key = "sk-test-in-merge-0987"
        self.desk.write_key("mimo", key)
        g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.repo,
                                      check=True, capture_output=True, text=True).stdout.strip()
        base = g("rev-parse", "HEAD")
        g("checkout", "-q", "-b", "side")
        (self.repo / "side.txt").write_text("side\n")
        g("add", ".")
        g("commit", "-q", "-m", "side")
        g("checkout", "-q", "main")
        g("merge", "--no-ff", "--no-commit", "side")
        (self.repo / "side.txt").write_text(key + "\n")  # changed in the merge itself
        g("add", ".")
        g("commit", "-q", "-m", "merge side")  # no other commit shows that line
        self.assertEqual(keys_in_change(self.desk, self.repo, base, g("rev-parse", "HEAD")), ["mimo"])

    def test_the_record_of_what_a_run_started_survives_a_restart_of_the_server(self):
        from hansa.run import alive
        pidfile = self.leave_hidden()
        s = self.desk.settings()
        s["lanes"]["a"]["env"]["FAKE_LEAVE_HIDDEN_WAIT"] = "3"
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        end = time.time() + 20
        while time.time() < end:
            d.tick()
            child = int(pidfile.read_text()) if pidfile.exists() and pidfile.read_text() else None
            if child and str(child) in (self.desk.meta(tid).get("started_procs") or {}):
                break
            time.sleep(0.1)
        self.assertIn(str(child), self.desk.meta(tid)["started_procs"])
        d.procs[tid].wait(20)  # the worker ends while no server runs
        del d
        self.assertTrue(alive(child))
        m = self.settle(Dispatcher(self.desk), tid, timeout=20)  # a new server, which only has the task's record
        self.assertEqual(m["state"], "done", m)
        self.assertFalse(alive(child))
        self.assertIn(child, [x["pid"] for x in m["left_running"]])

    def test_an_unobserved_worktree_process_is_swept_before_commit_after_server_restart(self):
        self.finish_with_unobserved_worktree_process(restart=True)

    def test_a_process_given_the_runs_number_after_a_restart_is_neither_recorded_nor_stopped(self):
        from hansa.run import alive
        sh, kid = self.stranger()
        tid = self.desk.new_task("Add hello.txt")
        old = "1.000000" if sys.platform == "darwin" else "boot:1"  # the run's process, as an earlier server saved it
        self.desk.update(tid, state="running", phase="", lane="a", pid=sh.pid, pid_start=old)
        d = Dispatcher(self.desk)  # a new server: the run's process ended, and its number went to the stranger
        d.record(self.desk.tasks())
        m = self.desk.meta(tid)
        self.assertEqual((m.get("started_procs") or {}, m.get("run_groups") or {}), ({}, {}))
        d.tick()
        self.assertNotEqual(self.desk.meta(tid)["state"], "running")
        self.assertIsNone(sh.poll(), "the stranger was stopped")
        self.assertTrue(alive(kid))
        self.assertNotIn(sh.pid, [x["pid"] for x in self.desk.meta(tid).get("left_running") or []])

    def test_a_restarted_merge_lane_sweep_leaves_a_new_tasks_detached_worktree_process_alone(self):
        self.merge_lane_sweep_with_new_work(restart=True)

    def test_merge_batch_row_8_restart_adopts_a_live_check(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        reaper = threading.Thread(target=d.merge_procs[tasks[0]].wait)
        reaper.start()
        self.addCleanup(reaper.join)
        self.addCleanup(lambda: [(gates / task).touch() for task in tasks])
        resumed = Dispatcher(self.desk)
        resumed.tick()
        merged = self.batch_finish(resumed, tasks, gates)
        self.assertEqual([m["state"] for m in merged], ["merged"] * 3)
        self.assertEqual(runs.read_text().splitlines()[-1].split()[1], merged[-1]["merge_commit"])
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0]])
        self.assertEqual(len(self.events("task_merged")), 4)

    def test_merge_batch_restart_before_launch_returns_every_member_alone(self):
        from hansa import run
        d, tasks, gates, runs, blocker = self.batch_queue()
        proc = d.merge_procs[tasks[0]]
        run.stop(proc.pid, "", proc)
        proc.wait(timeout=20)
        mc = self.desk.meta(tasks[0])["merge_check"]
        (self.desk.raw_dir(tasks[0]) / "merge-check.exit").unlink(missing_ok=True)
        launch = f"hansa-merge-{tasks[0]}-never-started"
        self.desk.update(tasks[0], merge_check={**mc, "phase": "starting", "pid": None,
                                               "launch": launch})
        resumed = Dispatcher(self.desk)
        # This launch word was never used. An unreadable unrelated process can defer a real lookup.
        with unittest.mock.patch.object(run, "pids_with_arg", return_value=[]) as lookup:
            resumed.merge_checks(self.desk.settings(), starting=False)
        lookup.assert_called_once_with(launch, mc["started"])
        checks = [self.desk.meta(t)["merge_check"] for t in tasks]
        self.assertEqual([(check["phase"], check.get("alone")) for check in checks], [("queued", True)] * len(tasks))
        self.assertEqual([m["state"] for m in self.batch_finish(resumed, tasks, gates)], ["merged"] * 3)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], *tasks])

    def test_merge_batch_restart_waits_when_process_lookup_fails(self):
        from hansa import run
        d, tasks, _, _, _ = self.batch_queue()
        leader = tasks[0]
        proc = d.merge_procs[leader]
        run.stop(proc.pid, "", proc)
        proc.wait(timeout=20)
        mc = self.desk.meta(leader)["merge_check"]
        (self.desk.raw_dir(leader) / "merge-check.exit").unlink(missing_ok=True)
        launch = f"hansa-merge-{leader}-never-started"
        self.desk.update(leader, merge_check={**mc, "phase": "starting", "pid": None, "pid_start": "",
                                             "launch": launch})
        resumed = Dispatcher(self.desk)
        settings = self.desk.settings()

        with unittest.mock.patch.object(run, "pids_with_arg",
                                        side_effect=run.CannotLook("process arguments could not be read")) as lookup:
            resumed.merge_checks(settings, starting=False)
        lookup.assert_called_once_with(launch, mc["started"])
        checks = [self.desk.meta(t)["merge_check"] for t in tasks]
        self.assertEqual([check["phase"] for check in checks], ["starting"] + ["batched"] * (len(tasks) - 1))
        self.assertFalse(any(check.get("alone") for check in checks))
        self.assertGreater(checks[0]["lookup_failing_since"], 0)

        with unittest.mock.patch.object(run, "pids_with_arg", return_value=[]) as lookup:
            resumed.merge_checks(settings, starting=False)
        lookup.assert_called_once_with(launch, mc["started"])
        checks = [self.desk.meta(t)["merge_check"] for t in tasks]
        self.assertEqual([(check["phase"], check.get("alone")) for check in checks], [("queued", True)] * len(tasks))
        self.assertIsNone(checks[0].get("lookup_failing_since"))

    def test_merge_batch_restart_before_the_base_moves_checks_alone(self):
        self.batch_interrupted_landing(after_move=False)

    def test_merge_batch_restart_after_the_base_moves_finishes_recording_once(self):
        self.batch_interrupted_landing(after_move=True)

    def test_merge_batch_a_new_key_refuses_only_the_member_holding_it(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        tip = self.git_out("rev-parse", "main")
        self.desk.write_key("demo", f"batch-key-{tasks[1]}")
        (gates / tasks[0]).touch()
        self.soon(lambda: (d.merge_checks(self.desk.settings(), starting=False) or True)
                  and self.desk.meta(tasks[1])["state"] == "done")
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertEqual(self.desk.meta(tasks[1])["leaked"], ["demo"])
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged", "done", "merged"])

    def test_merge_lane_restart_while_running_or_starting_adopts_the_recorded_lane(self):
        from hansa import run
        d, t1, t2 = self.two_lanes(check="true")
        gate, counted = self.tmp / "merge-go", self.tmp / "merge-runs"
        self.merge_lane_for_checks(f"echo run >> {shlex.quote(str(counted))}; "
                                   f"while ! test -f {shlex.quote(str(gate))}; do sleep 0.05; done")
        for tid, phase in ((t1, "running"), (t2, "starting")):
            with self.subTest(phase=phase):
                self.hansa("lane", "set", "m", "merge_lane", "true")
                self.hansa("merge", tid)
                d.tick()
                proc = d.merge_procs.pop(tid)
                reaper = threading.Thread(target=proc.wait)
                reaper.start()
                self.addCleanup(reaper.join)
                self.addCleanup(gate.touch)  # release the check before joining, even when an assertion fails
                mc = self.desk.meta(tid)["merge_check"]
                self.desk.update(tid, merge_check={**mc, "phase": phase,
                                                  **({"pid": None, "pid_start": ""} if phase == "starting" else {})})
                self.hansa("lane", "set", "m", "merge_lane", "false")  # running checks keep their recorded lane
                restarted = Dispatcher(self.desk)
                restarted.tick()
                self.assertEqual((self.desk.meta(tid)["merge_check"]["phase"], run.lane_holder(self.desk, "m")["id"]),
                                 ("running", tid))
                self.assertIsNone(run.lane_holder(self.desk, self.desk.meta(tid)["lane"]))
                self.assertEqual(views.status(self.desk)["merging"][0]["lane"], "m")
                with self.assertRaises(SystemExit):
                    self.hansa("lane", "remove", "m", "--discard")
                gate.touch()
                self.assertEqual(self.settle_merge(restarted, tid)["merge_check_result"]["lane"], "m")
                reaper.join()
                gate.unlink()
                d = restarted
        self.assertEqual(counted.read_text(), "run\nrun\n")  # neither was launched twice

    def test_merge_lane_restart_before_starting_requeues_and_selects_the_current_lane(self):
        from hansa import run
        d, tid = self.merge_lane_task()
        self.hansa("merge", tid)
        mc = self.desk.meta(tid)["merge_check"]
        self.desk.update(tid, merge_check={**mc, "phase": "starting", "lane": "m", "started": now(),
                                          "launch": f"hansa-merge-{tid}-{uuid.uuid4().hex[:8]}"})
        self.assertEqual(run.lane_holder(self.desk, "m")["id"], tid)
        self.hansa("lane", "set", "m", "merge_lane", "false")
        m = self.settle_merge(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "merged")
        self.assertNotIn("lane", m["merge_check_result"])
        self.assertEqual([e["lane"] for e in self.events("merge_check_started")], ["a"])

    def test_a_merge_that_waited_its_turn_is_refused_for_a_key_saved_while_it_waited(self):
        later = "sk-saved-while-it-waited-0791"
        d, t1, t2 = self.waiting_behind_a_merge_check(more={"b": {"env": {"FAKE_HELLO": "b.txt", "FAKE_WRITE": later}}})
        self.assertEqual(self.desk.meta(t2).get("leaked"), [])
        self.desk.write_key("mimo", later)  # that text became a key while t2 waited
        m1 = self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m1["state"], m2["state"], m2["leaked"]), ("merged", "done", ["mimo"]), m2)
        self.assertIn("the change holds the key of mimo; nothing was merged", m2["merge_check_result"]["note"])
        self.assertNotIn(later, json.dumps(m2))
        self.assertEqual(self.git_out("rev-parse", "main"), m1["merge_commit"])
        self.assertFalse((self.repo / "notes.txt").exists())

    # Which refusal wins when two hold at once. A direct hansa merge checks branch, key, markers, words, ...,
    # the lane's check, then the checkout; the server's merges check branch, checkout, key, words (run.landing_problem
    # runs both orders).
    def test_a_direct_merge_names_a_key_saved_since_before_a_checkout_on_another_branch(self):
        later = "sk-saved-later-direct-0792"
        tid = self.done_with(env={"FAKE_WRITE": later})
        self.assertEqual(self.desk.meta(tid)["leaked"], [])
        self.desk.write_key("mimo", later)
        sh("git", "checkout", "-q", "-b", "elsewhere", cwd=self.repo)
        said = self.refused("merge", tid)
        self.assertIn(f"the change in {tid} holds the key of mimo; nothing was merged", said)
        self.assertNotIn("is on elsewhere", said)
        self.assertNotIn(later, said)
        self.assertEqual(self.desk.meta(tid)["leaked"], ["mimo"])

    def test_a_merge_that_waited_its_turn_names_a_checkout_on_another_branch_before_a_key_saved_meanwhile(self):
        later = "sk-saved-while-it-waited-0793"
        d, t1, t2 = self.waiting_behind_a_merge_check(more={"b": {"env": {"FAKE_HELLO": "b.txt", "FAKE_WRITE": later}}})
        self.desk.write_key("mimo", later)
        sh("git", "checkout", "-q", "-b", "elsewhere", cwd=self.repo)
        self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m2["state"], m2["merge_check_result"]["waited"]), ("done", True), m2)
        self.assertIn("is on elsewhere, not main; the principal needs to switch it back", m2["merge_check_result"]["note"])
        self.assertNotIn("key", m2["merge_check_result"]["note"])
        self.assertEqual(m2["leaked"], [])  # the key check never ran

    def test_a_newly_saved_key_is_refused_by_every_merge_path_each_in_its_own_words(self):
        """The same landing check (run.landing_problem) refuses a change holding a key saved after it ended: in a
        merge check's landing, in a merge that waited its turn, and in a direct hansa merge; each records leaked."""
        later = "sk-saved-for-every-path-0794"
        d, t1, t2 = self.waiting_behind_a_merge_check(more={"a": {"env": {"FAKE_HELLO": "a.txt", "FAKE_WRITE": later}},
                                                            "b": {"env": {"FAKE_HELLO": "b.txt", "FAKE_WRITE": later}}})
        tip = self.git_out("rev-parse", "main")
        self.assertEqual((self.desk.meta(t1)["leaked"], self.desk.meta(t2)["leaked"]), ([], []))
        self.desk.write_key("mimo", later)  # while t1's merge check runs and t2 waits behind it
        m1 = self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m1["state"], m1["leaked"]), ("done", ["mimo"]), m1)
        self.assertIn("its merge passed the check, but the change holds the key of mimo; nothing was merged",
                      m1["merge_check_result"]["note"])
        self.assertEqual((m2["state"], m2["leaked"], m2["merge_check_result"]["waited"]), ("done", ["mimo"], True), m2)
        self.assertIn("the change holds the key of mimo; nothing was merged", m2["merge_check_result"]["note"])
        self.assertNotIn("passed the check", m2["merge_check_result"]["note"])
        self.desk.update(t2, leaked=[])  # as when it ended: the direct path finds and records it again
        said = self.refused("merge", t2)
        self.assertIn(f"hansa: the change in {t2} holds the key of mimo; nothing was merged, and no flag overrides "
                      "this", said)
        self.assertEqual(self.desk.meta(t2)["leaked"], ["mimo"])
        for m in (m1, m2, self.desk.meta(t2)):
            self.assertNotIn(later, json.dumps(m))
        self.assertEqual(self.git_out("rev-parse", "main"), tip)

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_the_lane_setup_runs_before_every_task_without_provider_keys(self):
        trace = self.tmp / "setup-trace.txt"
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        s["lanes"]["a"]["providers"] = ["mimo"]
        s["lanes"]["a"]["setup"] = f'echo installing; echo "token=${{ANTHROPIC_AUTH_TOKEN:-none}}" >> "{trace}"'
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-setup-0001")
        d = Dispatcher(self.desk)
        first = self.desk.new_task("Add hello.txt")
        self.assertEqual(self.settle(d, first)["state"], "done")
        second = self.desk.new_task("Add hello.txt again")
        self.assertEqual(self.settle(d, second)["state"], "done")
        self.assertEqual(trace.read_text().splitlines(), ["token=none", "token=none"])  # the same worktree, again
        self.assertIn("installing", (self.desk.tasks_dir / second / "setup.log").read_text())

    def test_quota_moves_task_to_next_provider(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        s["lanes"]["a"]["providers"] = ["mimo", "claude"]
        s["lanes"]["a"]["env"] = {"FAKE_QUOTA_ON_COMPAT": "1"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-01")
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(m["provider"], "claude")
        self.assertEqual(m["attempts"][0]["provider"], "mimo")
        self.assertIn("resting until", provider_problem(self.desk, self.desk.settings(), "mimo"))
        self.assertEqual(self.events("provider_rested"), [])

    def test_a_killed_check_without_an_exit_file_retries_after_restart(self):
        from hansa import run
        with self.oom_counter() as vmstat:
            for merge in (False, True):
                with self.subTest(merge=merge):
                    d, desk, tid, root = self.oom_check_task(f"lost-{merge}", "lost", vmstat, merge)
                    try:
                        self.soon(lambda: (d.tick(), (root / "ready").exists())[1])
                        proc = (d.merge_procs if merge else d.procs)[tid]
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=10)
                        m = self.oom_settle(Dispatcher(desk), desk, tid)
                        result = m["merge_check_result" if merge else "check"]
                        self.assertTrue(result["ok"])
                        self.assertIsNone(result["retried"]["exit"])
                        self.assertEqual((root / "count").read_text(), "2")
                        self.assertIn("no exit code", views.check_output_text(desk, tid))
                        self.assertNotIn("exit None", views.check_output_text(desk, tid))
                    finally:
                        for proc in [*d.procs.values(), *d.merge_procs.values()]:
                            run.stop(proc.pid, proc=proc)
            self.assertFalse(run.check_killed({"exit": -9, "ok": False}, False))

    def test_unreachable_providers_follow_the_rule_table(self):
        from hansa import run, run_results

        def setup(row, other=False):
            desk, repo, root = self.kill_desk(f"unreachable-{row}")
            self.addCleanup(stop_started_on, desk.root, time.time())
            if other:
                s = desk.settings()
                s["providers"]["other"] = {**s["providers"]["claude"], "config_dir": str(root / "other-home")}
                s["lanes"]["b"] = {**s["lanes"]["a"], "providers": ["other"]}
                s["concurrency"] = 2
                self.assertEqual(desk.save_settings(s), [])
            return desk, repo, root

        def drop(desk, root, tid, what="econnreset"):
            [(_, m)] = self.kill_runs(desk, tid, {"FAKE_NET": f"{what}:100:{root / 'drops'}"}, most=1)
            return m

        def wait(d, desk, tid, predicate):
            end = time.monotonic() + 120  # a last guard: each round returns as soon as the state is there
            while time.monotonic() < end:
                d.tick()
                m = desk.meta(tid)
                if predicate(m):
                    return m
                time.sleep(0.02)
            self.fail(f"timed out waiting for {tid}: {desk.meta(tid)}")

        def join(d):
            for thread in getattr(d, "probes", {}).values():
                thread.join(timeout=120)  # a last guard: the check's own timeout ends it
                self.assertFalse(thread.is_alive(), "provider check did not end")

        def queue_verification(desk, parent):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--desk", str(desk.root), "verify", parent]), 0)
            return desk.meta(parent)["verify"]

        def row1():
            desk, repo, root = setup(1, other=True)
            tid = desk.new_task("Add hello.txt", lane="a")
            m = drop(desk, root, tid)
            self.assertEqual(m["state"], "queued")
            state = Desk(desk.root).provider_state().get("claude", {})  # survives a new desk/server
            self.assertGreater(state.get("unreachable_since", 0), 0)
            self.assertIn("connection", state["unreachable_reason"])
            for _ in range(2):
                desk.new_task("Wait too", lane="a")
            other = desk.new_task("Add hello.txt", lane="b")
            d = Dispatcher(desk)
            done = wait(d, desk, other, lambda m: m["state"] == "done")
            self.assertEqual(done["provider"], "other")
            self.assertEqual((desk.meta(tid)["state"], (root / "drops").read_text()), ("queued", "1"))
            st = views.status(desk)  # the page uses these same provider rows
            problem = next(p["problem"] for p in st["providers"] if p["name"] == "claude")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--desk", str(desk.root), "status"]), 0)
            for words in ("unreachable since", "connection", "checked every 3 minutes", "3 tasks wait for it"):
                self.assertIn(words, problem)
                self.assertIn(words, views.status_text(st))
                self.assertIn(words, output.getvalue())

        def row2():
            desk, repo, root = setup(2)
            seen = root / "starts.jsonl"
            s = desk.settings()
            s["lanes"]["a"]["env"] = {"FAKE_NET": f"econnreset:1:{root / 'drops'}", "FAKE_NET_SEE": str(seen)}
            self.assertEqual(desk.save_settings(s), [])
            tid = desk.new_task("Add hello.txt")
            d = Dispatcher(desk)
            queued = wait(d, desk, tid, lambda m: bool(m.get("attempts")))
            self.assertEqual(queued["state"], "queued")
            self.assertTrue(desk.provider_state().get("claude", {}).get("unreachable_since"))
            kept = queued["head"]
            desk.update(tid, started=time.time() - 24 * 60 * 60)  # queued time never uses the run's ceiling
            # A restarted server keeps the outage and the time of the last probe.
            d = Dispatcher(desk)
            calls, actual = [], subprocess.run

            def answer(argv, **kwargs):
                if kwargs.get("input") != "Reply with the single word OK.":
                    return actual(argv, **kwargs)
                # when serve started this check, as it recorded it before the thread ran: how late a loaded machine
                # runs the thread does not shorten the gap measured
                calls.append(desk.provider_state()["claude"]["probe_at"])
                self.assertEqual(kwargs["env"]["CLAUDE_CODE_MAX_RETRIES"], "0")
                if len(calls) <= 2:
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                return actual(argv, **kwargs)

            with probe_minutes(0.004), \
                    unittest.mock.patch.object(run.subprocess, "run", answer):
                self.assertIn("checked every 0.004 minutes", provider_problem(desk, s, "claude"))
                try:
                    m = wait(d, desk, tid, lambda m: m["state"] == "done")
                finally:
                    join(d)
            self.assertEqual(len(calls), 3)
            for first, second in zip(calls, calls[1:]):
                self.assertGreaterEqual(second - first, 60 * 0.004)
                self.assertLess(second - first, 90)  # probes stuck on the normal three-minute interval
            first, second = map(json.loads, seen.read_text().splitlines())
            self.assertEqual(second["head"], kept)
            self.assertEqual(second["partial"], f"half done for {tid}\n")
            self.assertEqual(m["run_start"]["commit"], kept)
            self.assertFalse(provider_problem(desk, desk.settings(), "claude"))

        def row3():
            desk, repo, root = setup(3)
            s = desk.settings()
            s["lanes"]["b"] = dict(s["lanes"]["a"])
            for ln in ("a", "b"):
                s["lanes"][ln]["env"] = {"FAKE_NET": f"econnreset:1:{root / ln}"}
            self.assertEqual(desk.save_settings(s), [])
            first = desk.new_task("First", lane="a")
            second = desk.new_task("Another running task", lane="b")
            p1 = run.start(desk, first, "a", "claude")
            p2 = run.start(desk, second, "b", "claude")
            rc1, rc2 = p1.wait(timeout=20), p2.wait(timeout=20)
            run.finish(desk, first, rc1)
            since = desk.provider_state().get("claude", {}).get("unreachable_since")
            m = run.finish(desk, second, rc2)  # already running when the first run's drop was read
            self.assertEqual(m["state"], "queued")
            self.assertEqual(run.tries_used(m["attempts"]), 0)
            self.assertFalse(m["attempts"][-1].get("counted", True))
            self.assertEqual(desk.provider_state()["claude"]["unreachable_since"], since)

        def row4():
            for verify in (False, True):
                desk, repo, root = setup(f"4-{verify}")
                parent = desk.new_task("Parent")
                if verify:
                    self.kill_runs(desk, parent, {})
                    tid = queue_verification(desk, parent)
                else:
                    tid = parent
                drop(desk, root, tid)
                self.assertTrue(desk.provider_state().get("claude", {}).get("unreachable_since"))
                self.assertTrue(run.check_provider(desk, "claude")["ok"])
                m = drop(desk, root, tid)
                self.assertEqual(m["state"], "failed")
                retry = f"hansa verify {parent}" if verify else f'hansa retry {tid} "try again"'
                self.assertEqual(m["error"], "claude: the connection to the provider failed (Connection dropped); "
                                 "the connection to the provider failed twice, so hansa stopped trying. This is the "
                                 "machine's or the provider's problem, not the task's: when the connection is back, " + retry)

        def row5():
            for verify in (False, True):
                desk, repo, root = setup(f"5-{verify}")
                tid = desk.new_task("Add hello.txt")
                if verify:
                    self.kill_runs(desk, tid, {})
                    tid = queue_verification(desk, tid)
                drop(desk, root, tid)
                m = drop(desk, root, tid)
                self.assertEqual(m["state"], "queued")
                self.assertEqual(run.tries_used(m["attempts"]), 1)
                self.assertEqual([a.get("counted", True) for a in m["attempts"]], [True, False])
                self.assertIn("unreachable", provider_problem(desk, desk.settings(), "claude"))

        def row6():
            for status in ("529", "500"):
                desk, repo, root = setup(f"6-{status}")
                m = drop(desk, root, desk.new_task("Add hello.txt"), status)
                self.assertEqual(m["state"], "queued")
                self.assertIn("unreachable since", provider_problem(desk, desk.settings(), "claude"))
                self.assertIn(f"HTTP {status}", desk.provider_state()["claude"]["unreachable_reason"])

        def row7():
            for kind, status in (("quota", 429), ("key", 401), ("login", None), ("lost", 401), ("killed", None),
                                 ("report", None)):
                desk, repo, root = setup(f"7-{kind}")
                tid = desk.new_task("Add hello.txt")
                if kind == "killed":
                    [(_, m)] = self.kill_runs(desk, tid, {"FAKE_KILL": f"KILL:1:{root / 'kills'}"}, most=1)
                    self.assertEqual((m["state"], run.tries_used(m["attempts"])), ("queued", 0))
                else:
                    s = desk.settings()
                    s["lanes"]["a"]["env"] = {"FAKE_NET": f"econnreset:1:{root / 'drops'}"}
                    self.assertEqual(desk.save_settings(s), [])
                    proc = run.start(desk, tid, "a", "claude")
                    rc = proc.wait(timeout=20)
                    if kind != "report":
                        result = {"is_error": True, "api_error_status": status,
                                  "result": "Not logged in · Please run /login" if kind == "login" else
                                  'API Error: 401 {"type":"error","error":{"type":"authentication_error","message":'
                                  '"OAuth token has expired. Please obtain a new token or refresh your existing '
                                  'token."}} · Please run /login' if kind == "lost" else "API Error"}
                        write_json(desk.state_dir / "runs" / tid / "run.json", result)
                    with unittest.mock.patch.object(run_results, "report_after_notices", return_value=("Finished work", [])
                                                    if kind == "report" else None):
                        m = run.finish(desk, tid, rc)
                    self.assertEqual(m["state"], "failed" if kind == "report" else "queued")
                    if kind == "quota":
                        self.assertEqual((m["attempts"][0]["kind"], run.tries_used(m["attempts"])), ("limit", 0))
                    elif kind == "key":
                        self.assertEqual(run.tries_used(m["attempts"]), 1)
                        self.assertIn("key rejected", provider_problem(desk, desk.settings(), "claude"))
                    elif kind in ("login", "lost"):  # a lost login is not the task's doing: no try used
                        self.assertEqual((m["attempts"][0]["kind"], run.tries_used(m["attempts"])), ("login", 0))
                        self.assertIn("without using a try", m["error"])
                        prob = provider_problem(desk, desk.settings(), "claude")
                        self.assertTrue(prob.startswith("not logged in (Please run /login); log in with `"), prob)
                        self.assertIn("CLAUDE_CONFIG_DIR=", prob)  # this desk's provider has its own config_dir
                        self.assertNotIn("saving a new key", prob)
                        self.assertIn("hansa ping claude", prob)
                        rest = desk.provider_state()["claude"]["cool_until"] - time.time()
                        self.assertAlmostEqual(rest, 60 * run.KEY_REST_MINUTES, delta=120)
                    elif kind == "report":
                        self.assertEqual(m["attempts"], [])
                        self.assertEqual((desk.tasks_dir / tid / "result.md").read_text(), "Finished work\n")
                self.assertFalse((desk.provider_state().get("claude") or {}).get("unreachable_since"))
                if kind in ("quota", "key", "login", "lost"):
                    # Another already-running task's drop must not shorten this usage/key/login rest.
                    until = desk.provider_state()["claude"]["cool_until"]
                    desk.set_provider_state("claude", unreachable_since=time.time() - 600,
                                            unreachable_reason="the connection failed")
                    d = Dispatcher(desk)
                    with probe_minutes(0):
                        d.tick()
                    self.assertFalse(getattr(d, "probes", {}))
                    self.assertEqual(desk.meta(tid)["state"], "queued")
                    self.assertEqual(desk.provider_state()["claude"]["cool_until"], until)
                    self.assertNotIn("unreachable since", provider_problem(desk, desk.settings(), "claude"))

        def row8():
            desk, repo, root = setup(8, other=True)
            drop(desk, root, desk.new_task("Wait", lane="a"))
            started, released, ended = threading.Event(), threading.Event(), threading.Event()
            actual, check = subprocess.run, run.check_provider

            def request(argv, **kwargs):
                if kwargs.get("input") == "Reply with the single word OK.":
                    started.set()
                    # held until the other lane's task is done, so its time (however slow the machine) cannot
                    # outlast the check's own timeout and end the check first
                    released.wait(120)
                    try:
                        return actual([str(sleeper)], **kwargs)
                    finally:
                        ended.set()
                return actual(argv, **kwargs)

            # This check's child gives no answer at all: the real subprocess timeout ends it.
            sleeper = root / "silent-provider"
            sleeper.write_text(f"#!{sys.executable}\nimport signal\nsignal.pause()\n")
            sleeper.chmod(0o755)
            d = Dispatcher(desk)
            def probe(desk, name):
                return check(desk, name, timeout=8)

            with probe_minutes(0), \
                    unittest.mock.patch.object(run, "check_provider", probe), \
                    unittest.mock.patch.object(run.subprocess, "run", request):
                try:
                    d.tick()
                    self.assertTrue(started.wait(60), "serve did not start its provider check")
                    other = desk.new_task("Add hello.txt", lane="b")
                    m = wait(d, desk, other, lambda m: m["state"] == "done")
                    self.assertEqual(m["provider"], "other")
                    self.assertFalse(ended.is_set(), "the provider check held up another lane")
                finally:
                    released.set()
                    join(d)
            self.assertTrue(ended.is_set())
            problem = next(p["problem"] for p in views.status(desk)["providers"] if p["name"] == "claude")
            for words in ("unreachable since", "last at", "no answer in 8s", "1 task waits for it"):
                self.assertIn(words, problem)

        for row, check in enumerate((row1, row2, row3, row4, row5, row6, row7, row8), 1):
            with self.subTest(row=row):
                check()

    def test_a_quota_error_and_a_plain_failure_are_not_a_connection_failure(self):
        count = self.net_lane("quota", 1)
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        end = time.time() + 20
        while time.time() < end and not self.desk.meta(tid).get("attempts"):
            d.tick()
            time.sleep(0.1)
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["attempts"][0]["error"], m["attempts"][0].get("kind")),
                         ("queued", "out of quota (HTTP 429)", "limit"), m)
        self.assertIn("resting until", provider_problem(self.desk, self.desk.settings(), "claude"))
        self.desk.set_provider_state("claude", cool_until=0, reason="")
        self.assertEqual(self.settle(d, tid)["state"], "done")
        count = self.net_lane("plain", 1)
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["error"], m["attempts"]), ("failed", "error: I could not do it", []), m)
        self.assertEqual(count.read_text(), "1")

    def test_provider_rest_posts_once_when_returned_tasks_wait(self):
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": "cat > /dev/null"}))["ok"])
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        p, sock = self.session()
        with self.in_session(p, sock):
            self.hansa_out("notify", "on")
        for name, env, reason in (
                ("limited", "FAKE_QUOTA_ON_COMPAT", "out of quota (HTTP 429)"),
                ("rejected", "FAKE_BADKEY_ON_COMPAT", "key rejected (HTTP 401)"),
                ("loggedout", "FAKE_NOLOGIN_ON_COMPAT", "not logged in (Please run /login)")):
            with self.subTest(provider=name):
                s = self.desk.settings()
                s["providers"][name] = {"kind": "compatible", "model": "m", "effort": "",
                                        "base_url": "https://example.invalid"}
                s["lanes"]["a"].update(providers=[name], env={env: "1"})
                self.assertEqual(self.desk.save_settings(s), [])
                self.desk.write_key(name, f"sk-rest-test-{name}")  # one login each: a login's rest is shared
                tid = self.desk.new_task("Add hello.txt", lane="a")
                d = Dispatcher(self.desk)

                def returned():
                    d.tick()
                    return self.desk.meta(tid).get("attempts")

                self.soon(returned, timeout=30)
                self.assertEqual(self.desk.meta(tid)["state"], "queued")
                events = [e for e in self.events("provider_rested") if e["provider"] == name]
                self.assertEqual(len(events), 1)
                [item] = notify.items_for(self.desk, events, {"session": None})
                self.assertEqual(item["key"], ["provider", name])
                self.assertIn(reason, item["line"])
                until = self.desk.provider_state()[name]["cool_until"]
                self.assertIn(time.strftime("%m-%d %H:%M", time.localtime(until)), item["line"])
                self.assertIn(f"waiting: {tid}", item["line"])
                if name == "limited":
                    self.assertIn("no reset time in its error, so its rest of 30 minutes", item["line"])
                posted = self.soon(lambda: [x for x in self.posts(sock) if f"provider {name}:" in x], timeout=30)
                self.assertEqual(len(posted), 1)
                self.assertTrue(posted[0].startswith("[hansa] desk "))
                self.assertIn("\n- " + item["line"], posted[0])
                self.assertEqual(alert.queued(self.desk), [])
                self.desk.change(tid, lambda m: {"state": "cancelled"})

    def test_provider_rest_lists_returning_and_queued_tasks_after_finish(self):
        from hansa import run
        for lane, env in (("b", "FAKE_QUOTA_ON_COMPAT"), ("", "FAKE_QUOTA_ON_COMPAT"),
                          ("a", "FAKE_QUOTA_ON_COMPAT"), ("b", "FAKE_BADKEY_ON_COMPAT"),
                          ("b", "FAKE_NOLOGIN_ON_COMPAT")):
            with self.subTest(queued_lane=lane, failure=env):
                for m in self.desk.tasks():
                    self.desk.change(m["id"], lambda m: {"state": "cancelled"})
                self.desk.set_provider_state("limited", cool_until=0, rest_notice_reason="")
                s = self.desk.settings()
                s["providers"]["limited"] = {"kind": "compatible", "model": "m", "effort": "",
                                               "base_url": "https://example.invalid"}
                s["lanes"]["a"].update(providers=["limited"], env={env: "1"})
                s["lanes"]["b"] = {**s["lanes"]["a"]}
                self.assertEqual(self.desk.save_settings(s), [])
                self.desk.write_key("limited", "sk-rest-test")
                before = len(self.events("provider_rested"))
                first = self.desk.new_task("Add hello.txt", lane="a")
                proc = run.start(self.desk, first, "a", "limited")
                self.assertIsNotNone(proc)
                second = self.desk.new_task("Waiting task", lane=lane)
                finished = run.finish(self.desk, first, proc.wait(timeout=30))
                self.assertEqual(finished["state"], "queued")
                events = self.events("provider_rested")[before:]
                self.assertEqual(len(events), 1)
                [event] = events
                self.assertEqual(event["tasks"], [first, second])
                [item] = notify.items_for(self.desk, [event], {"session": None})
                self.assertIn(f"waiting: {first}, {second}", item["line"])
                for tid in (first, second):
                    self.desk.change(tid, lambda m: {"state": "cancelled"})

    def test_provider_rest_after_fallback_lists_only_task_without_a_ready_provider(self):
        from hansa import run
        s = self.desk.settings()
        s["providers"]["limited"] = {"kind": "compatible", "model": "m", "effort": "",
                                       "base_url": "https://example.invalid"}
        s["lanes"]["a"].update(providers=["limited", "claude"], env={"FAKE_QUOTA_ON_COMPAT": "1"})
        s["lanes"]["b"] = {**s["lanes"]["a"], "providers": ["limited"]}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("limited", "sk-rest-test")
        first = self.desk.new_task("Add hello.txt", lane="a")
        proc = run.start(self.desk, first, "a", "limited")
        self.assertIsNotNone(proc)
        second = self.desk.new_task("Waiting task", lane="b")
        posted_states = []
        event = self.desk.event

        def record(kind, **fields):
            if kind == "provider_rested":
                posted_states.append([self.desk.meta(t)["state"] for t in (first, second)])
            return event(kind, **fields)

        with unittest.mock.patch.object(self.desk, "event", record):
            self.assertEqual(run.finish(self.desk, first, proc.wait(timeout=30))["state"], "queued")
        [rest] = self.events("provider_rested")
        self.assertEqual(rest["tasks"], [second])
        self.assertEqual(posted_states, [["queued", "queued"]])
        self.assertEqual(self.settle(Dispatcher(self.desk), first)["state"], "done")
        self.assertEqual(self.desk.meta(second)["state"], "queued")
        self.assertEqual(len(self.events("provider_rested")), 1)

    def test_failed_ping_records_check_before_posting_waiting_tasks(self):
        self.failed_check_posts_waiting_tasks(page=False)

    def test_provider_rest_repeats_stay_quiet_until_a_run_finishes(self):
        self.net_lane("quota", 2)
        tid = self.desk.new_task("Add hello.txt", lane="a")
        for attempt in (1, 2):
            # A fresh dispatcher and Desk still read the previous announcement from disk.
            d = Dispatcher(Desk(self.desk.root))

            def returned():
                d.tick()
                return len(self.desk.meta(tid).get("attempts", [])) == attempt

            self.soon(returned, timeout=30)
            self.assertEqual(len(self.events("provider_rested")), 1)
            self.desk.set_provider_state("claude", cool_until=0)
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.net_lane("limit", 1)
        again = self.desk.new_task("Add hello.txt", lane="a")

        def returned_again():
            d.tick()
            return self.desk.meta(again).get("attempts")

        self.soon(returned_again, timeout=30)
        self.assertEqual(len(self.events("provider_rested")), 2)

    def test_provider_rest_lists_five_tasks_then_the_count_and_keeps_latest_subject(self):
        from hansa import run
        tids = [self.desk.new_task("Waiting task", lane="a") for _ in range(7)]
        unrelated = self.desk.new_task("Another lane", lane="missing")
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "out of quota (HTTP 429)")
        run.provider_rest_news(self.desk, self.desk.settings(), "claude")
        [event] = self.events("provider_rested")
        self.assertEqual(event["tasks"], tids)
        self.assertIn("waiting: " + ", ".join(tids[:5]) + " (+2 more)", event["text"])
        for tid in [*tids[5:], unrelated]:
            self.assertNotIn(tid, event["text"])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "login", "not logged in (Please run /login)")
        run.provider_rest_news(self.desk, self.desk.settings(), "claude")
        events = self.events("provider_rested")
        self.assertEqual(len(events), 2)
        [item] = notify.items_for(self.desk, events, {"session": None})
        self.assertEqual(item["key"], ["provider", "claude"])
        self.assertIn("not logged in", item["line"])

    def test_provider_rest_post_uses_reset_time(self):
        from hansa import run
        tid = self.desk.new_task("Waiting task", lane="a")
        until = run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "out of quota (HTTP 429)",
                                  "usage resets in 2 hours")
        run.provider_rest_news(self.desk, self.desk.settings(), "claude")
        [event] = self.events("provider_rested")
        self.assertEqual(event["until"], until)
        self.assertIn(time.strftime("%m-%d %H:%M", time.localtime(until)), event["text"])
        self.assertIn("the reset time its error gave, and a minute", event["text"])
        self.assertIn(f"waiting: {tid}", event["text"])
        self.assertNotIn("still running", event["text"])

    def test_timed_provider_posts_quote_the_adapter_login_message(self):
        from hansa import run
        tid = self.desk.new_task("Waiting task", lane="a")
        answer = {"is_error": True, "result": "Please run /login",
                  "login_hint": 'open "login"\n\x1b[0m · next: elsewhere'}
        kind, why = run.unusable_reason(answer, "")
        self.assertEqual(kind, "login")
        run.rest_provider(self.desk, self.desk.settings(), "claude", kind, why)
        run.provider_rest_news(self.desk, self.desk.settings(), "claude")
        [event] = self.events("provider_rested")
        reason = r'(reason "not logged in; open \"login\"\n\x1b[0m - next\x3a elsewhere")'
        self.assertIn(reason, event["text"])
        earlier = {**event, "text": event["text"].replace(reason, f"({why})", 1)}
        for saved in (event, earlier):
            [post] = notify.items_for(self.desk, [saved], {})
            self.assertEqual(post["line"], event["text"])
            self.assertTrue(post["line"].endswith(f" · waiting: {tid}"))

    def test_provider_rest_post_says_tasks_still_running_on_it_may_join(self):
        from hansa import run
        tid = self.desk.new_task("Waiting task", lane="a")
        busy = self.desk.new_task("Still running", lane="missing")
        self.desk.change(busy, lambda m: {"state": "running", "provider": "claude"})
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "out of quota (HTTP 429)")
        run.provider_rest_news(self.desk, self.desk.settings(), "claude")
        [event] = self.events("provider_rested")  # still one post
        self.assertIn(f"waiting: {tid}", event["text"])
        self.assertTrue(event["text"].endswith(" · tasks still running on claude may join them: hansa status"),
                        event["text"])
        self.assertEqual(event["tasks"], [tid])

    def test_provider_rest_ignores_tasks_waiting_for_other_reasons(self):
        from hansa import run
        s = self.desk.settings()
        # its own login: a login's usage rest is shared with every provider on it
        s["providers"]["spare"] = {**s["providers"]["claude"], "config_dir": str(self.tmp / "spare")}
        s["lanes"]["b"] = {**s["lanes"]["a"], "providers": ["spare"]}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.new_task("Can use lane b")
        tid = self.desk.new_task("Paused work", lane="a")
        self.desk.pause("hold work")
        run.rest_provider(self.desk, s, "claude", "quota", "out of quota (HTTP 429)")
        run.provider_rest_news(self.desk, s, "claude")
        self.assertEqual(self.events("provider_rested"), [])
        self.desk.resume()
        self.desk.change(tid, lambda m: {"state": "running"})
        run.rest_provider(self.desk, s, "claude", "quota", "out of quota (HTTP 429)")
        run.provider_rest_news(self.desk, s, "claude")
        self.assertEqual(self.events("provider_rested"), [])
        self.desk.change(tid, lambda m: {"state": "queued"})
        run.rest_provider(self.desk, s, "claude", "quota", "out of quota (HTTP 429)")
        run.provider_rest_news(self.desk, s, "claude")
        [event] = self.events("provider_rested")
        self.assertEqual(event["tasks"], [tid])

    def test_unreachable_status_counts_a_follow_up_whose_lane_providers_all_refused_earlier_rounds(self):
        from hansa import run
        lane = self.desk.settings()["lanes"]["a"]["providers"]
        tid = self.desk.new_task("Follow-up", lane="a")
        self.desk.update(tid, inherited_refusals={p: "t0000" for p in lane})  # it tries them again in lane order
        self.desk.set_provider_state("claude", unreachable_since=time.time(), unreachable_reason="offline")
        s = self.desk.settings()
        self.assertEqual(run.providers_waited_for(self.desk, s, self.desk.tasks()).get("claude"), 1)
        self.assertIn("1 task waits for it", self.hansa("status"))

    def test_quota_probe_interval_restart_and_early_recovery(self):
        from hansa import run
        other = self.shared_rest_desks()
        s = self.desk.settings()
        s["cool_minutes"] = 9
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt", lane="a")
        until = self.quota_probe_rest(age=0)
        d = Dispatcher(self.desk)
        before = self.desk.provider_state()["claude"]["cool_since"]
        actual, calls = subprocess.run, []

        def answer(argv, **kwargs):
            if kwargs.get("input") != "Reply with the single word OK.":
                return actual(argv, **kwargs)
            calls.append(self.desk.provider_state()["claude"]["quota_probe_at"])
            self.assertEqual(kwargs["env"]["CLAUDE_CODE_MAX_RETRIES"], "0")
            self.assertEqual(argv[argv.index("--max-turns") + 1], "1")
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            self.assertEqual(kwargs["timeout"], 90)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return actual(argv, **kwargs)

        with unittest.mock.patch.object(run.subprocess, "run", answer):
            for offset, expected in ((539, 0), (540, 1), (1079, 1), (1080, 2)):
                with unittest.mock.patch.object(run.time, "time", return_value=before + offset):
                    d = Dispatcher(Desk(self.desk.root))  # no interval reset on restarting serve
                    d.probe_providers(s)
                    self.join_provider_probes(d)
                    self.assertEqual(len(calls), expected)
                if expected == 1:
                    self.assertEqual(self.desk.provider_state()["claude"]["cool_until"], until)
        self.assertEqual(calls, [before + 540, before + 1080])
        for desk in (self.desk, other):
            self.assertFalse(provider_problem(desk, desk.settings(), "claude"))
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        self.assertFalse(self.events("provider_credit"))

    def test_quota_probe_only_for_work_waiting_on_that_provider(self):
        from hansa import run
        s = self.desk.settings()
        s["providers"]["spare"] = {**s["providers"]["claude"], "config_dir": str(self.tmp / "spare")}
        s["lanes"]["b"] = {**s["lanes"]["a"], "providers": ["spare"]}
        self.assertEqual(self.desk.save_settings(s), [])
        self.quota_probe_rest()
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run, "check_provider") as check:
            d.probe_providers(s)  # empty queue
            tid = self.desk.new_task("Work elsewhere", lane="b")
            d.probe_providers(s)
            self.desk.update(tid, lane="a")
            s["lanes"]["a"]["providers"].append("spare")
            self.assertEqual(self.desk.save_settings(s), [])
            d.probe_providers(s)  # a ready alternative
            check.assert_not_called()
            self.desk.update(tid, attempts=[{"provider": "claude", "kind": "network"}])
            d.probe_providers(s)  # a dropped run waits for its original provider
            self.join_provider_probes(d)
            check.assert_called_once_with(self.desk, "claude", quota_probe=True)

    def test_quota_probe_skips_short_and_fixed_rests(self):
        from hansa import run
        self.desk.new_task("Wait", lane="a")
        s = self.desk.settings()
        with unittest.mock.patch.object(run, "check_provider") as check:
            for text, age, words in (("usage limit resets in 45 minutes", 1800, "within the next check interval"),
                                     ("usage limit", 0, "no reset time was recorded")):
                with self.subTest(text=text):
                    self.quota_probe_rest(text=text, age=age)
                    d = Dispatcher(self.desk)
                    d.probe_providers(s)
                    check.assert_not_called()
                    self.assertIn(words, self.hansa("explain", "provider", "claude"))
                    self.assertIn(words, self.hansa("status"))
            self.quota_probe_rest()
            d.probe_providers(s)
            self.join_provider_probes(d)
            check.assert_called_once()

    def test_quota_probe_never_checks_other_kinds_of_rest(self):
        from hansa import run
        self.desk.new_task("Wait", lane="a")
        s = self.desk.settings()
        with unittest.mock.patch.object(run, "check_provider") as check:
            for kind in ("key", "login", "unknown", "credit"):
                with self.subTest(kind=kind):
                    self.quota_probe_rest(kind=kind)
                    self.desk.set_provider_state("claude", unreachable_since=time.time() - 3600)
                    d = Dispatcher(self.desk)
                    d.probe_providers(s)
                    check.assert_not_called()
                    for output in (self.hansa("status"), self.hansa("explain", "provider", "claude")):
                        self.assertIn("not a usage-limit rest", output)

    def test_quota_probe_failure_preserves_the_rest_for_every_error(self):
        from hansa import rests, run
        other = self.shared_rest_desks()
        self.desk.new_task("Wait", lane="a")
        for result, stderr in (({"is_error": True, "api_error_status": 429,
                                "result": "usage limit resets in 20 hours"}, ""),
                               ({"is_error": True, "api_error_status": 402, "result": "credit balance too low"}, ""),
                               ({"is_error": True, "api_error_status": 401, "result": "Invalid API key"}, ""),
                               ({"is_error": True, "result": "Not logged in · Please run /login"}, ""),
                               ({}, "Connection dropped"), ({}, "not json")):
            with self.subTest(result=result, stderr=stderr):
                self.quota_probe_rest()
                self.desk.set_provider_state("claude", quota_probe_at=0)
                before = self.desk.provider_state()["claude"]
                shared = rests.rests_file().read_bytes()
                d = Dispatcher(self.desk)
                with unittest.mock.patch.object(run.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 1, json.dumps(result), stderr)) as request:
                    d.probe_providers(self.desk.settings())
                    self.join_provider_probes(d)
                request.assert_called_once()
                after = self.desk.provider_state()["claude"]
                self.assertFalse(after["check"]["ok"])
                for key in set(before) | set(after):
                    if key not in ("check", "quota_probe_at"):
                        self.assertEqual(after.get(key), before.get(key), key)
                self.assertEqual(rests.rests_file().read_bytes(), shared)
                self.assertEqual(other.provider_state()["claude"]["cool_until"], before["cool_until"])
        self.assertFalse(self.events("provider_credit"))

    def test_quota_probe_failure_posts_no_provider_rest(self):
        from hansa import run
        tid = self.desk.new_task("Wait", lane="a")
        for result in ({"is_error": True, "api_error_status": 429, "result": "usage limit resets in 20 hours"},
                       {"is_error": True, "api_error_status": 401, "result": "Invalid API key"},
                       {"is_error": True, "result": "Not logged in · Please run /login"}):
            with self.subTest(result=result):
                self.quota_probe_rest()  # a rest no post announced: no task waited when it began
                self.desk.set_provider_state("claude", quota_probe_at=0, rest_notice_reason="")
                d = Dispatcher(self.desk)
                with unittest.mock.patch.object(run.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 1, json.dumps(result), "")) as request:
                    d.probe_providers(self.desk.settings())
                    self.join_provider_probes(d)
                request.assert_called_once()
                self.assertFalse(self.desk.provider_state()["claude"]["check"]["ok"])
                self.assertEqual(self.desk.meta(tid)["state"], "queued")
                self.assertEqual(self.events("provider_rested"), [])
        self.assertNotIn("rest_notice_reason", {k for k, v in self.desk.provider_state()["claude"].items() if v})

    def test_quota_probe_repeated_limit_disables_only_that_rest(self):
        from hansa import run
        self.net_lane("limit", 2, FAKE_LIMIT_TEXT="usage limit resets in 6 hours")
        tid = self.desk.new_task("Add hello.txt", lane="a")
        d = Dispatcher(self.desk)
        for number in (1, 2):
            end = time.monotonic() + 120
            while time.monotonic() < end and len(self.desk.meta(tid).get("attempts", [])) < number:
                d.tick()
                time.sleep(0.02)
            m = self.desk.meta(tid)
            self.assertEqual(len(m.get("attempts", [])), number)
            self.assertEqual(m["state"], "queued")
            self.assertEqual(run.tries_used(m["attempts"]), 0)
            if number == 1:
                self.desk.set_provider_state("claude", cool_since=time.time() - 1805)
                d.probe_providers(self.desk.settings())
                self.join_provider_probes(d)
                self.assertFalse(provider_problem(self.desk, self.desk.settings(), "claude"))
            else:
                with unittest.mock.patch.object(run.time, "time", return_value=time.time() + 1805):
                    d.probe_providers(self.desk.settings())
                    self.join_provider_probes(d)
        self.assertEqual(len(self.events("provider_checked")), 1)
        until = self.desk.provider_state()["claude"]["cool_until"]
        fresh = Dispatcher(Desk(self.desk.root))
        with unittest.mock.patch.object(run, "check_provider") as check:
            fresh.probe_providers(self.desk.settings())
            check.assert_not_called()
        for output in (self.hansa("status"), self.hansa("explain", "provider", "claude")):
            self.assertIn("hit the usage limit again after a successful automatic check", output)
        self.assertEqual(self.desk.provider_state()["claude"]["cool_until"], until)
        self.assertIn("claude: ok", self.hansa("ping", "claude"))
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        self.assertEqual(run.LIMIT_RETURNS, 5)

    def test_quota_probe_pause_disk_and_memory_floors(self):
        from hansa import run
        self.desk.new_task("Wait", lane="a")
        self.quota_probe_rest()
        with unittest.mock.patch.object(run, "check_provider") as check:
            self.desk.pause("hold")
            Dispatcher(self.desk).tick()
            self.desk.resume()
            self.free = 0
            Dispatcher(self.desk).tick()
            self.free = 500 * 10 ** 9
            self.memory_reading(available=0)
            Dispatcher(self.desk).tick()
            check.assert_not_called()
            self.memory_reading()
            d = Dispatcher(self.desk)
            d.tick()
            self.join_provider_probes(d)
            check.assert_called_once_with(self.desk, "claude", quota_probe=True)

    def test_quota_probe_single_flight_does_not_hold_dispatch(self):
        from hansa import run
        s = self.desk.settings()
        s["providers"]["other"] = {**s["providers"]["claude"], "config_dir": str(self.tmp / "other")}
        s["lanes"]["b"] = {**s["lanes"]["a"], "providers": ["other"]}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.new_task("Wait", lane="a")
        other = self.desk.new_task("Add hello.txt", lane="b")
        self.quota_probe_rest()
        started, release = threading.Event(), threading.Event()
        actual, calls = subprocess.run, []

        def answer(argv, **kwargs):
            if kwargs.get("input") != "Reply with the single word OK.":
                return actual(argv, **kwargs)
            calls.append(argv)
            started.set()
            self.assertTrue(release.wait(120), "other lane did not finish while check waited")
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            try:
                d.tick()
                self.assertTrue(started.wait(30), "serve did not start its provider check")
                self.desk.set_provider_state("claude", quota_probe_at=0)  # even another due interval cannot overlap
                self.assertEqual(self.settle(d, other)["state"], "done")
                self.assertEqual(len(calls), 1)
            finally:
                release.set()
                self.join_provider_probes(d)
        self.assertIn("no answer in 90s", self.desk.provider_state()["claude"]["check"]["detail"])

    def test_quota_probe_shared_rest_and_repeated_limit(self):
        from hansa import run
        other = self.shared_rest_desks()
        self.desk.new_task("Wait", lane="a")
        self.quota_probe_rest(desk=other)
        d = Dispatcher(self.desk)
        d.probe_providers(self.desk.settings())
        self.join_provider_probes(d)
        self.assertEqual(len(self.events("provider_checked")), 1)
        self.assertFalse(provider_problem(other, other.settings(), "claude"))
        self.quota_probe_rest(desk=other, age=0)
        other.set_provider_state("claude", cool_since=time.time() - 1805)
        self.assertTrue(other.provider_state()["claude"]["quota_probe_blocked"])
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run, "check_provider") as check:
            d.probe_providers(self.desk.settings())
            check.assert_not_called()
        self.assertIn("hit the usage limit again", self.hansa("status"))

    def test_quota_probe_status_and_explain_name_the_interval(self):
        s = self.desk.settings()
        s["cool_minutes"] = 9
        self.assertEqual(self.desk.save_settings(s), [])
        self.quota_probe_rest()
        for output in (self.hansa("status"), self.hansa("explain", "provider", "claude")):
            self.assertIn("automatically every 9 minutes while work waits", output)
            self.assertIn("reset time its error gave", output)

    def test_quota_probe_successful_work_consumes_the_repeated_limit_guard(self):
        from hansa import run
        tid = self.desk.new_task("Add hello.txt", lane="a")
        self.quota_probe_rest()
        d = Dispatcher(self.desk)
        d.probe_providers(self.desk.settings())
        self.join_provider_probes(d)
        self.assertEqual(len(self.events("provider_checked")), 1)
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.quota_probe_rest(age=0)
        self.assertFalse(self.desk.provider_state()["claude"]["quota_probe_blocked"])
        self.desk.new_task("Next task", lane="a")
        # Wait the interval by advancing the clock only for the scheduler, preserving rest identity.
        with unittest.mock.patch.object(run.time, "time", return_value=time.time() + 1805):
            d = Dispatcher(self.desk)
            d.probe_providers(self.desk.settings())
            self.join_provider_probes(d)
        self.assertEqual(len(self.events("provider_checked")), 2)

    def test_quota_probe_stops_at_exactly_one_interval_left_and_expires_normally(self):
        from hansa import run
        tid = self.desk.new_task("Add hello.txt", lane="a")
        until = self.quota_probe_rest()
        with unittest.mock.patch.object(run.time, "time", return_value=until - 1800), \
                unittest.mock.patch.object(run, "check_provider") as check:
            Dispatcher(self.desk).probe_providers(self.desk.settings())
            check.assert_not_called()
            self.assertIn("within the next check interval", self.hansa("status"))
        self.desk.set_provider_state("claude", cool_until=time.time() - 1, quota_probe_blocked=True)
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        self.quota_probe_rest(age=0)
        self.assertFalse(self.desk.provider_state()["claude"]["quota_probe_blocked"])

    def test_show_reports_no_try_for_lost_login_and_uncounted_network_attempts(self):
        from hansa import run
        cases = (
            ("login", {"error": "not logged in (Please run /login)"}),
            ("network", {"error": "connection reset during an outage", "counted": False}),
        )
        for kind, fields in cases:
            with self.subTest(kind=kind):
                tid = self.desk.new_task("Wait for the provider", lane="a")
                attempt = {"provider": "claude", "at": time.time(), "kind": kind, **fields}
                self.desk.update(tid, attempts=[attempt])
                self.assertEqual(run.tries_used([attempt]), 0)
                for text in (self.hansa("show", tid), views.task_page(self.desk, tid)["text"]):
                    [line] = [line for line in text.splitlines() if line.startswith("earlier ")]
                    for part in ("earlier run on claude", fields["error"], "no try used"):
                        self.assertIn(part, line)

    def test_show_keeps_a_counted_limit_return_when_the_provider_rest_changes(self):
        from hansa import run
        tid = self.desk.new_task("Wait for the provider", lane="a")
        attempt = {"provider": "claude", "at": time.time(), "kind": "limit", "counted": True,
                   "error": "usage limit"}
        self.desk.update(tid, attempts=[attempt])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", run.CREDIT_LOW)
        self.assertEqual(run.tries_used([attempt]), 1)
        for text in (self.hansa("show", tid), views.task_page(self.desk, tid)["text"]):
            self.assertIn("counted as a try", text)
            self.assertIn("That return used a try.", text)

    def test_a_provider_that_hits_its_limit_after_each_rest_uses_up_the_task_s_tries(self):
        from hansa import run
        count = self.net_lane("limit", 99)
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        end, seen = time.time() + 60, 0
        while time.time() < end and self.desk.meta(tid)["state"] in ("queued", "running"):
            d.tick()
            if len(self.desk.meta(tid).get("attempts", [])) > seen:
                seen = len(self.desk.meta(tid)["attempts"])
                self.desk.set_provider_state("claude", cool_until=time.time() - 1)  # each rest runs out
            time.sleep(0.05)
        m = self.desk.meta(tid)
        self.assertEqual(m["state"], "failed", m)
        self.assertEqual(run.LIMIT_RETURNS, 5)
        self.assertEqual([a["counted"] for a in m["attempts"]], [False] * 5 + [True] * 3)
        self.assertEqual(count.read_text(), "8")
        self.assertTrue(m["error"].endswith("gave up after 3 tries"), m["error"])
        self.assertIn("earlier run on claude: out of quota (HTTP 429) (its usage limit; counted as a try)",
                      views.show_text(self.desk, tid))

    def test_unknown_model_returns_without_a_try_and_uses_the_next_provider(self):
        from hansa import run
        m = self.model_run(spare=True)
        self.assertEqual((m["state"], run.tries_used(m["attempts"])), ("queued", 0))
        self.assertEqual(run.tries_used(m["attempts"] * (run.LIMIT_RETURNS + 2)), 0)
        self.assertIn("missing-model", provider_problem(self.desk, self.desk.settings(), "claude"))
        m = self.settle(Dispatcher(self.desk), m["id"])
        self.assertEqual((m["state"], m["provider"], run.tries_used(m["attempts"])), ("done", "spare", 0))

    def test_unknown_model_subscription_rests_but_a_task_model_fails(self):
        from hansa import run
        m = self.model_run(compatible=False)
        self.assertEqual((m["state"], run.tries_used(m["attempts"])), ("queued", 0))
        self.assertIn("model opus", provider_problem(self.desk, self.desk.settings(), "claude"))
        self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        self.desk.update(m["id"], state="cancelled")
        (self.tmp / "net-model-1").write_text("0")
        m = self.model_run(compatible=False, model="missing-task-model")
        self.assertEqual((m["state"], run.tries_used(m["attempts"])), ("failed", 0))
        self.assertIn("does not know model missing-task-model", m["error"])
        self.assertIn("--model", m["error"])
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")
        self.assertEqual(len(self.events("provider_model")), 1)

    def test_unknown_model_rest_has_no_deadline_and_failed_checks_do_not_end_it(self):
        from hansa import run
        m = self.model_run(text="API Error: 404 the model `missing-model` does not exist")
        why = provider_problem(self.desk, self.desk.settings(), "claude")
        self.assertFalse(self.desk.provider_state()["claude"].get("cool_until"))
        with unittest.mock.patch.object(run.time, "time", return_value=time.time() + 40 * 86400):
            self.assertEqual(provider_problem(Desk(self.desk.root), self.desk.settings(), "claude"), why)
        with unittest.mock.patch.object(run, "check_provider") as check:
            Dispatcher(self.desk).probe_providers(self.desk.settings())
            check.assert_not_called()
        failed = subprocess.CompletedProcess([], 1, json.dumps({"is_error": True, "result": "API Error: 400 bad request"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", return_value=failed):
            self.assertFalse(run.check_provider(self.desk, "claude")["ok"])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "usage limit")
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), why)
        self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")
        self.assertEqual(self.settle(Dispatcher(self.desk), m["id"])["state"], "done")

    def test_unknown_model_page_model_or_key_save_ends_only_its_rest(self):
        from hansa import run
        self.model_run()
        self.assertTrue(self.page_save(lambda s: s.update(cool_minutes=17))["ok"])
        self.assertIn("does not know model", provider_problem(self.desk, self.desk.settings(), "claude"))
        self.assertTrue(self.page_save(lambda s: s["providers"]["claude"].update(model="sonnet"))["ok"])
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")
        run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
        self.desk.write_key("claude", "sk-corrected-model-key", by="page")
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")

    def test_page_model_change_keeps_the_credit_rest_reason_and_kind(self):
        from hansa import run
        s = self.desk.settings()
        run.rest_provider(self.desk, s, "claude", "model", "unknown model")
        self.assertTrue(self.desk.provider_state()["claude"]["model_since"])
        run.rest_provider(self.desk, s, "claude", "credit", run.CREDIT_LOW)
        before = self.desk.provider_state()["claude"]
        self.assertGreater(before["credit_since"], 0)
        self.assertEqual((before["reason"], before["rest_kind"]), (run.CREDIT_LOW, "credit"))

        self.assertTrue(self.page_save(lambda s: s["providers"]["claude"].update(model="sonnet"))["ok"])
        after = self.desk.provider_state()["claude"]
        self.assertEqual((after["model_since"], after["model_unknown"]), (0, ""))
        for key in ("credit_since", "reason", "rest_kind"):
            self.assertEqual(after[key], before[key])

    def test_unknown_model_page_check_and_key_routes(self):
        why = unix_sockets_refused()
        if why:
            skip_in_sandbox(self, why, *NEED_UNIX_SOCKETS)
        from hansa import run
        answer = subprocess.CompletedProcess([], 1, json.dumps({"is_error": True,
            "result": "API Error: 400 model_not_found"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", return_value=answer):
            checked = self.page_post("/api/check", {"provider": "claude"})
        self.assertEqual((checked["ok"], checked["detail"]), (False, run.model_text("opus", kind="subscription")))
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), checked["detail"])
        self.assertTrue(self.page_post("/api/key", {"provider": "claude", "key": "sk-page-model-key"})["ok"])
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")

    def test_strip_trailing_v1(self):
        from hansa.run_providers import strip_trailing_v1
        for url, expected in TRAILING_V1_CASES:
            with self.subTest(url=url):
                self.assertEqual(strip_trailing_v1(url), expected)

    def test_compatible_unknown_model_check_suggests_stripping_a_trailing_api_route(self):
        from hansa import run
        s = self.desk.settings()
        base = "https://proxy.example.com/anthropic"
        answer = subprocess.CompletedProcess([], 1, json.dumps({"is_error": True, "api_error_status": 404,
                                              "result": "API Error: 404 unknown model"}), "")
        self.desk.write_key("claude", "sk-fixture-check")
        prefix = run.model_text("opus", kind="compatible")
        for suffix in ("", "/v1/messages/"):
            with self.subTest(suffix=suffix):
                s["providers"]["claude"] = {"kind": "compatible", "model": "opus", "effort": "", "base_url": base + suffix}
                self.assertEqual(self.desk.save_settings(s), [])
                with unittest.mock.patch.object(run.subprocess, "run", return_value=answer):
                    check = run.check_provider(self.desk, "claude")
                self.assertFalse(check["ok"])
                msg = check["detail_message"]
                self.assertEqual(msg["code"], "provider_model")
                if not suffix:
                    self.assertEqual(check["detail"], prefix)
                    self.assertNotIn("suggested", msg["values"])
                    continue
                self.assertTrue(check["detail"].startswith(prefix))
                self.assertEqual(msg["values"]["suggested"], base)
                for lang, phrase in (("en", "unknown model"), ("zh", "误报为未知模型")):
                    page = self.message_page(language=lang, check=check)
                    for field in ("check", "status"):
                        for word in ("/v1/messages", "404", phrase, base):
                            self.assertIn(word, page[field])

    def test_unknown_model_ping_and_page_check_start_the_same_rest(self):
        from hansa import run
        for status in (400, 404):
            with self.subTest(status=status):
                answer = subprocess.CompletedProcess([], 1, json.dumps({"is_error": True, "api_error_status": status,
                    "result": f'API Error: {status} {{"error":{{"code":"model_not_found","message":"Unknown model"}}}}'}), "")
                self.desk.write_key("claude", "sk-check-model", by="page")
                with unittest.mock.patch.object(run.subprocess, "run", return_value=answer):
                    out = self.hansa_out("ping", "claude")
                why = run.model_text("opus", kind="subscription")
                self.assertIn(why, out)
                self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), why)
                for language, expected in (("en", why), ("zh", "服务商不认识模型 opus")):
                    page = self.message_page(language=language, check=self.desk.provider_state()["claude"]["check"])
                    self.assertIn(expected, page["check"])

    def test_unknown_model_status_page_and_waiting_reason_in_both_languages(self):
        from hansa import run
        m = self.model_run()
        why = run.model_text("missing-model")
        self.assertEqual(views.rest_words(views.status(self.desk)["providers"][0]), "")
        for shown in (self.hansa_out("status"), self.hansa_out("explain", "provider", "claude"),
                      self.hansa_out("show", m["id"]), run.waiting_reason(self.desk, self.desk.settings(), m, set())):
            self.assertIn(why, shown)
        for language, expected, remedy in (("en", why, "Settings, Providers"),
                                            ("zh", "服务商不认识模型 missing-model", "设置 → 服务商")):
            page = self.message_page(language=language)
            for field in ("providers", "status"):
                self.assertIn(expected, page[field])
                self.assertIn(remedy, page[field])

    def test_unknown_model_sends_one_urgent_alert_and_post_per_rest(self):
        from concurrent.futures import ThreadPoolExecutor
        from hansa import alert, notify, run
        out = self.alert_fake()
        self.model_run()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing"), range(2)))
        [event] = self.events("provider_model")
        [item] = notify.items_for(self.desk, [event], {"session": None})
        self.assertIn("missing-model", str(item))
        self.assertEqual(notify._item(self.desk, event)[1], event["text"])
        [queued] = alert.queued(self.desk)
        self.assertEqual((queued["kind"], queued["level"]), ("model", "urgent"))
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        [sent] = self.alerted(out)
        self.assertEqual((sent["kind"], sent["level"]), ("model", "urgent"))
        for words in ("provider claude", "does not know model missing-model", "rest", "next:",
                      time.strftime("%H:%M", time.localtime(event["since"])),
                      "change its model or key", "on the page (Settings, Providers)"):
            self.assertIn(words, sent["text"])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
        self.assertEqual(alert.queued(self.desk), [])  # no repeat after delivery either
        self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
        self.assertEqual(len(notify.items_for(self.desk, self.events("provider_model"), {})), 2)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(len(self.alerted(out)), 2)

    def test_unknown_model_queued_alert_uses_the_saved_language_at_delivery(self):
        from hansa import alert, run
        out = self.alert_fake()
        run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
        since = self.desk.provider_state()["claude"]["model_since"]
        self.assertTrue(self.page_save(lambda s: s.update(alert_language="zh"))["ok"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        [sent] = self.alerted(out)
        self.assertEqual((sent["kind"], sent["level"]), ("model", "urgent"))
        for words in ("服务商 claude", "不认识模型 opus", time.strftime("%H:%M", time.localtime(since)),
                      "休息", "下一步", "网页", "更改它的模型（", "设置 → 服务商"):
            self.assertIn(words, sent["text"])
        self.assertNotIn("负责人", sent["text"])

    def test_unknown_model_alert_still_sends_if_the_rest_ends_while_gathering(self):
        from hansa import alert, run
        out = self.alert_fake()
        for remedy in ("check", "model", "key"):
            with self.subTest(remedy=remedy):
                run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
                model = self.desk.provider_state()["claude"]["model_unknown"]
                if remedy == "check":
                    self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
                elif remedy == "model":
                    self.assertTrue(self.page_save(lambda s: s["providers"]["claude"].update(model="sonnet"))["ok"])
                else:
                    self.desk.write_key("claude", "sk-model-rest-ended", by="page")
                self.assertFalse(self.desk.provider_state()["claude"].get("model_since"))
                self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                sent = self.alerted(out)[-1]
                self.assertEqual(sent["kind"], "model")
                self.assertIn(f"does not know model {model}", sent["text"])
        self.assertEqual(len(self.alerted(out)), 3)

    def test_unknown_model_alert_with_push_only_or_no_enabled_channel(self):
        from hansa import alert, run
        run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
        self.assertEqual(alert.queued(self.desk), [])
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        self.desk.write_key("claude", "sk-model-before-push", by="page")
        sender, transport = self.bark_fake()
        self.assertFalse(alert.command(self.desk.settings()))
        run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
        [queued] = alert.queued(self.desk)
        self.assertEqual((queued["kind"], queued["level"]), ("model", "urgent"))
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        sender.assert_called_once()
        payload = transport.call_args.args[0][0]["json"]
        self.assertEqual(payload["level"], "timeSensitive")
        for words in ("provider claude", "model opus", "rest", "change its model on the page", "Settings, Providers"):
            self.assertIn(words, payload["body"])
        self.assertTrue(self.page_save(lambda s: s["alert_push"][0].update(on=False))["ok"])
        self.desk.write_key("claude", "sk-model-disabled-push", by="page")
        run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
        self.assertEqual(alert.queued(self.desk), [])
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        sender.assert_called_once()

    def test_unknown_model_remedy_follows_the_providers_kind_everywhere(self):
        """A Codex provider's model is in settings; a subscription has a login and no key, so only a compatible
        endpoint is told its key may be the cause: in status, explain, the alert, and the page's waiting reason."""
        from hansa import run
        self.alert_fake()
        s = self.codex_runtime_settings()
        s["providers"]["sub"] = {"kind": "subscription", "model": "sub-model", "effort": ""}
        s["providers"]["compat"] = {"kind": "compatible", "model": "compat-model", "effort": "",
                                    "base_url": "https://example.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("compat", "sk-kind-remedy", by="page")
        remedies = {"codex": ("gpt-example", "its model in settings", "在设置中更改"),
                    "sub": ("sub-model", "its model on the page (Settings, Providers)", "“设置 → 服务商”中更改模型"),
                    "compat": ("compat-model", "its model or key on the page (Settings, Providers)", "更改模型或密钥")}
        for name, (model, en, zh) in remedies.items():
            with self.subTest(provider=name):
                key = name == "compat"
                s = self.desk.settings()
                s["lanes"]["a"]["providers"] = [name]
                self.assertEqual(self.desk.save_settings(s), [])
                run.rest_provider(self.desk, self.desk.settings(), name, "model", "missing")
                kind = s["providers"][name]["kind"]
                why = run.model_text(model, kind=kind)
                self.assertTrue(why.endswith(en), why)
                for shown in (self.hansa_out("status"), self.hansa_out("explain", "provider", name)):
                    line = next(x for x in shown.splitlines() if "does not know model" in x)
                    self.assertIn(why, line)
                    self.assertEqual("key" in line, key, line)
                [queued] = [x for x in alert.queued(self.desk) if x["kind"] == "model" and name in x["text"]]
                self.assertIn(f"change {en}", queued["translations"]["en"])
                self.assertEqual("key" in queued["translations"]["en"], key)
                self.assertEqual("密钥" in queued["translations"]["zh"], key)
                self.assertIn("设置中更改" if kind == "codex" else "网页", queued["translations"]["zh"])
                tid = self.desk.new_task("Wait for a known model", lane="a")
                detail = run.waiting_detail(self.desk, self.desk.settings(), self.desk.meta(tid), set())
                [reason] = detail["waiting_values"]["reasons"][0]["values"]["providers"]
                self.assertEqual((reason["code"], reason["values"]["kind"]), ("model", kind))
                self.assertEqual(reason["text"], why)
                st = self.picture_status()
                st["queued"].append({"id": tid, "title": "Queue", "lane": "a", **detail})
                for language, [page] in self.picture_pages(st):
                    text = "".join(page["tables"])
                    self.assertIn(why if language == "en" else zh, text)
                    self.assertEqual(("key" if language == "en" else "密钥") in text, key, text)
                for language in ("en", "zh"):
                    page = self.message_page(language=language)
                    row = page["providers"]
                    self.assertIn(why if language == "en" else zh, row)
                self.desk.update(tid, state="cancelled")
                self.desk.set_provider_state(name, model_since=0, model_unknown="")

    def test_provider_rest_alerts_stay_on_the_recording_desk(self):
        from hansa import alert, run
        out = self.alert_fake()
        other = self.shared_rest_desks(compatible=True)
        self.assertEqual(other.save_settings({**other.settings(), "alert": {"command": "cat > /dev/null"}}, by="page"), [])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "model", "missing")
        self.assertEqual(provider_problem(other, other.settings(), "claude"), "")  # model rests stay local
        self.assertEqual(alert.queued(other), [])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(self.alerted(out)[-1]["kind"], "model")
        run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", "low")
        self.assertIn("another desk", provider_problem(other, other.settings(), "claude"))
        run.rest_provider(other, other.settings(), "claude", "credit", "low")  # imported rest is already held
        self.assertEqual(alert.queued(other), [])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual([x["kind"] for x in self.alerted(out)], ["model", "credit"])

    def test_unknown_model_rest_is_told_once_by_its_own_line_not_by_provider_rest_news(self):
        from hansa import notify, run
        m = self.model_run()  # the rest begins at a run's end, and the task waits for this provider
        self.assertEqual(m["state"], "queued")
        run.provider_rest_news(self.desk, self.desk.settings(), "claude")
        self.assertEqual(len(self.events("provider_model")), 1)
        self.assertEqual(self.events("provider_rested"), [])
        self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        answer = subprocess.CompletedProcess([], 1, json.dumps({"is_error": True, "api_error_status": 400,
            "result": "API Error: 400 model_not_found"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", return_value=answer):
            self.assertIn("does not know model", self.hansa_out("ping", "claude"))  # the rest begins at a ping
        run.provider_rest_news(self.desk, self.desk.settings(), "claude")
        events = self.events("provider_model")
        self.assertEqual(len(events), 2)
        self.assertEqual(self.events("provider_rested"), [])
        self.assertEqual([i["line"] for i in notify.items_for(self.desk, events[1:], {"session": None})],
                         [events[1]["text"]])

    def test_unknown_model_rest_gets_no_automatic_check_from_serve(self):
        from hansa import run
        m = self.model_run()
        self.assertEqual(m["state"], "queued")
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run, "check_provider") as check:
            for state in ({}, {"unreachable_since": time.time() - 3600, "probe_at": 0},
                          {"cool_until": time.time() + 6 * 3600, "cool_since": time.time() - 3600, "quota_probe_at": 0}):
                with self.subTest(state=state):
                    self.desk.set_provider_state("claude", **state)
                    d.probe_providers(self.desk.settings())
                    d.tick()
                    self.join_provider_probes(d)
                    check.assert_not_called()
        self.assertIn("does not know model", provider_problem(self.desk, self.desk.settings(), "claude"))
        self.assertEqual(self.desk.meta(m["id"])["state"], "queued")

    def test_unknown_model_classification_leaves_other_400s_and_successes_alone(self):
        from hansa import run
        for status in (400, 404):
            for text in ("model_not_found", "Unknown model: example", "model 'example' does not exist",
                         "The model `example` is not supported", "The model is not available", "model: example not found",
                         "model_not_available", "unknown_model", "example is not a valid model ID", "Model Not Exist",
                         "There's an issue with the selected model (example). It may not exist or you may not have access to it"):
                with self.subTest(status=status, text=text):
                    self.assertEqual(run.unusable_reason({"is_error": True, "api_error_status": status,
                                                          "result": f"API Error: {status} {text}"}, "")[0], "model")
                    self.assertEqual(run.unusable_reason({"is_error": False, "result": text}, ""), ("", ""))
        for text in ("invalid_request_error: max_tokens must be positive", "context_length_exceeded",
                     "unsupported parameter: temperature", "not_found_error: route not found", "model does not support temperature"):
            self.assertEqual(run.unusable_reason({"is_error": True, "api_error_status": 400, "result": text}, ""), ("", ""))
        m = self.model_run(text="API Error: 400 invalid_request_error: unsupported parameter temperature")
        self.assertEqual(m["state"], "failed")
        self.assertIn("unsupported parameter", m["error"])
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")

    def test_unknown_model_other_http_statuses_keep_their_classification(self):
        from hansa import run
        for status, kind in ((200, ""), (301, ""), (401, "key"), (403, "key"), (408, ""),
                             (422, ""), (429, "quota"), (500, ""), (503, ""), (529, "")):
            for prefix in ("API Error: ", "HTTP ", "unexpected status ", "status code: ", "Codex failed: ", ""):
                text = f"{prefix}{status} model_not_found"
                for structured in (False, True):
                    with self.subTest(text=text, structured=structured):
                        answer = {"is_error": True, "result": text}
                        if structured:
                            answer["api_error_status"] = status
                        # Only the existing API Error wording classifies auth/quota without a field.
                        expected = kind if structured or prefix == "API Error: " else ""
                        self.assertEqual(run.unusable_reason(answer, "")[0], expected)
        for status, text in ((503, "API Error: 503 The model is currently not available, please try again later"),
                             (500, "500 model temporarily not available")):
            with self.subTest(text=text):
                answer = {"is_error": True, "api_error_status": status, "result": text}
                self.assertEqual(run.unusable_reason(answer, ""), ("", ""))
                self.assertIn(f"server error (HTTP {status})", run.network_reason(answer, ""))
                self.assertEqual(run.unusable_reason({}, text), ("", ""))
        for text in ("model_not_found", "Unknown model: example-500", "The model is not available"):
            self.assertEqual(run.unusable_reason({"is_error": True, "result": text}, "")[0], "model")

    def test_unknown_model_server_errors_remain_outages(self):
        for status, text in ((503, "The model is currently not available, please try again later"),
                             (500, "model temporarily not available")):
            with self.subTest(status=status):
                m = self.model_run(text=f"API Error: {status} {text}")
                self.assertEqual((m["state"], m["attempts"][-1]["kind"]), ("queued", "network"))
                st = self.desk.provider_state()["claude"]
                self.assertTrue(st.get("unreachable_since"))
                self.assertFalse(st.get("model_since"))
                self.assertIn("server error", provider_problem(self.desk, self.desk.settings(), "claude"))
                self.assertEqual(self.events("provider_model"), [])
                self.desk.update(m["id"], state="cancelled")
                (self.tmp / "net-model-1").write_text("0")

    def test_credit_errors_rest_without_an_end_time(self):
        from hansa import run
        for text, status in [("credit balance is too low", None), ("API Error: 402", None),
                             ("payment required", 402), ("insufficient balance", None),
                             ("insufficient_balance", None), ("insufficient_quota", None), ("余额不足", None)]:
            with self.subTest(text=text):
                for old in self.desk.tasks():
                    if old["state"] == "queued":
                        self.desk.update(old["id"], state="cancelled")
                self.desk.write_key("claude", "sk-topped-up", by="page")
                tid, d, count = self.credit_run(text + "; resets in 1 minute", status)
                st = self.desk.provider_state()["claude"]
                self.assertFalse(st.get("cool_until"), st)
                self.assertGreater(st["credit_since"], 0)
                m = self.desk.meta(tid)
                self.assertEqual((m["state"], run.tries_used(m["attempts"])), ("queued", 0))
                self.assertEqual(m["attempts"][0]["kind"], "credit")
                # A fresh dispatcher and Desk read the hold from disk, even long after cool_minutes.
                with unittest.mock.patch.object(run.time, "time", return_value=time.time() + 40 * 86400):
                    self.assertIn("topped up", provider_problem(Desk(self.desk.root), self.desk.settings(), "claude"))
                Dispatcher(Desk(self.desk.root)).tick()
                self.assertEqual(count.read_text(), "1")
                self.desk.update(tid, state="cancelled")

    def test_shared_key_rest_matches_endpoint_and_key_and_stores_only_hashes_and_times(self):
        from hansa import rests, run, up
        other = self.shared_rest_desks(compatible=True)
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota",
                          "contains sk-shared-rest-test and https://shared.example.invalid")
        self.assertIn("another desk", provider_problem(other, other.settings(), "claude"))
        text = rests.rests_file().read_text()
        self.assertEqual(rests.rests_file().parent, up.desks_file().parent)
        for secret in ("sk-shared-rest-test", "https://shared.example.invalid", str(self.tmp), "opus", "claude"):
            self.assertNotIn(secret, text)
        entries = json.loads(text)
        self.assertEqual(len(entries), 1)
        for key, entry in entries.items():
            self.assertRegex(key, r"^[0-9a-f]{64}$")
            self.assertRegex(entry["source"], r"^[0-9a-f]{64}$")
            self.assertRegex(entry["provider"], r"^[0-9a-f]{64}$")
            self.assertEqual(entry["model"], rests.fingerprint("opus"))
            self.assertEqual(set(entry), {"source", "provider", "model", "cool_since", "cool_until",
                                          "cool_reset", "quota_probe_blocked"})
        s = other.settings()
        s["providers"]["claude"]["base_url"] = "https://different.example.invalid"
        self.assertEqual(other.save_settings(s), [])
        self.assertEqual(provider_problem(other, s, "claude"), "")
        s["providers"]["claude"]["base_url"] = "https://shared.example.invalid"
        self.assertEqual(other.save_settings(s), [])
        other.write_key("claude", "sk-different-rest-test")
        self.assertEqual(provider_problem(other, s, "claude"), "")
        # Provider names are local labels, not part of the login's identity.
        other.write_key("claude", "sk-shared-rest-test")
        s["providers"]["renamed"] = s["providers"].pop("claude")
        s["lanes"]["a"]["providers"] = ["renamed"]
        s["coordinator"]["provider"] = "renamed"
        other.write_key("renamed", "sk-shared-rest-test")
        self.assertEqual(other.save_settings(s), [])
        self.assertIn("another desk", provider_problem(other, s, "renamed"))

    def test_shared_credit_top_up_clears_both_local_and_imported_rests(self):
        from hansa import rests, run
        from hansa.web import _top_up_provider
        for compatible in (False, True):
            with self.subTest(compatible=compatible):
                other = self.shared_rest_desks(compatible)
                # Both desks can have recorded local credit failures before sharing was available.
                since = time.time() - 60
                other.set_provider_state("claude", credit_since=since, cool_until=0)
                run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", "credit too low")
                self.assertIn("topped up", provider_problem(other, other.settings(), "claude"))
                self.assertEqual(_top_up_provider(self.desk, "claude"), {"ok": True})
                for desk in (self.desk, Desk(other.root)):
                    self.assertEqual(provider_problem(desk, desk.settings(), "claude"), "")
                # A delayed write of an older failure cannot undo the principal's confirmation.
                rests.record(self.desk, "claude", credit_since=since, cool_until=0)
                self.assertEqual(provider_problem(other, other.settings(), "claude"), "")
                # A later credit failure must still hold, and a desk that only imported it can top up too.
                run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", "credit too low")
                self.assertIn("another desk", provider_problem(other, other.settings(), "claude"))
                self.assertEqual(_top_up_provider(other, "claude"), {"ok": True})
                self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")

    def test_shared_rest_unavailable_or_damaged_preserves_local_rests(self):
        from hansa import rests, run
        other = self.shared_rest_desks()
        until = time.time() + 600
        other.set_provider_state("claude", cool_until=until, reason="local rest")
        path = rests.rests_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        for bad in (None, "not JSON", "[]", '{"bad": null}'):
            with self.subTest(bad=bad):
                if bad is not None:
                    path.write_text(bad)
                self.assertIn("local rest", provider_problem(other, other.settings(), "claude"))
                self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")
        with unittest.mock.patch.object(rests, "read_json", side_effect=PermissionError("unreadable")):
            self.assertIn("local rest", provider_problem(other, other.settings(), "claude"))
        with unittest.mock.patch.object(rests, "write_json", side_effect=PermissionError("unwritable")):
            run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "local limit")
        self.assertIn("local limit", provider_problem(self.desk, self.desk.settings(), "claude"))
        for malformed in (None, [], {"credit_since": "bad"}, {"cool_until": float("inf")},
                          {"quota_probe_ok": "bad"}, {"cool_reset": float("inf")}):
            write_json(path, {rests.login(other, "claude", other.settings()["providers"]["claude"]): malformed})
            self.assertIn("local rest", provider_problem(other, other.settings(), "claude"))

    def test_shared_rests_keep_concurrent_updates_for_different_logins(self):
        from concurrent.futures import ThreadPoolExecutor
        from hansa import rests, run
        other = self.shared_rest_desks()
        s = other.settings()
        s["providers"]["claude"]["config_dir"] = str(self.tmp / "different-login")
        self.assertEqual(other.save_settings(s), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run.rest_provider, desk, desk.settings(), "claude", "quota", "usage limit")
                       for desk in (self.desk, other)]
            untils = [f.result(timeout=30) for f in futures]
        self.assertEqual(sorted(e["cool_until"] for e in rests.read().values()), sorted(untils))
        for desk, until in zip((self.desk, other), untils):
            self.assertEqual(desk.provider_state()["claude"]["cool_until"], until)

    def test_shared_rest_file_is_hidden_from_workers_setups_and_checks(self):
        from hansa import rests, run, up
        other = self.shared_rest_desks()
        run.rest_provider(other, other.settings(), "claude", "quota", "out of quota")
        s = self.desk.settings()
        lane, p = s["lanes"]["a"], s["providers"]["claude"]
        worker = run.sandbox_settings(self.desk, lane, "claude", p, self.repo)["sandbox"]["filesystem"]
        commands = run.srt_settings(self.desk, lane, "claude", p, self.repo, str(self.tmp / "check"))["filesystem"]
        for fs in (worker, commands):
            for path in (rests.rests_file(), up.desks_file()):
                self.assertTrue(any(path.is_relative_to(Path(d)) for d in fs["denyRead"] if "*" not in d), path)

    def test_the_page_top_up_control_ends_a_credit_rest(self):
        from hansa.web import _top_up_provider
        tid, d, count = self.credit_run()
        self.assertEqual(_top_up_provider(self.desk, "claude"), {"ok": True})
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")
        self.assertFalse(self.desk.provider_state()["claude"].get("credit_since"))
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertEqual(count.read_text(), "2")

    def test_a_new_key_ends_a_credit_rest(self):
        s = self.desk.settings()
        s["providers"]["claude"] = {"kind": "compatible", "model": "opus", "effort": "", "base_url": "https://example.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("claude", "sk-old-credit", by="page")
        tid, d, count = self.credit_run()
        before = self.desk.provider_state()["claude"]["credit_since"]
        self.desk.write_key("claude", "", by="page")
        self.assertEqual(self.desk.provider_state()["claude"]["credit_since"], before)
        self.assertIn("topped up", provider_problem(self.desk, self.desk.settings(), "claude"))
        self.desk.write_key("claude", "sk-new-credit", by="page")
        self.assertEqual(self.desk.provider_state()["claude"].get("credit_since"), 0)
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertEqual(count.read_text(), "2")

    def test_credit_sends_one_alert_and_post_per_rest(self):
        from concurrent.futures import ThreadPoolExecutor
        from hansa import alert, notify, run
        captured = self.tmp / "credit-alert.txt"
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": f"cat >> {captured}"}))["ok"])
        tid, d, _ = self.credit_run()
        self.assertEqual(len(alert.queued(self.desk)), 1)
        first = self.desk.provider_state()["claude"]["credit_since"]
        # Finishes from other tasks on the same provider race under the same desk lock.
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", "low"), range(2)))
        self.assertEqual(self.desk.provider_state()["claude"]["credit_since"], first)
        self.assertEqual(len(alert.queued(self.desk)), 1)
        [event] = self.events("provider_credit")
        self.assertEqual(notify._item(self.desk, event)[1], alert.queued(self.desk)[0]["text"])
        self.assertIn("provider claude: credit balance too low at", event["text"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(captured.read_text().count("provider claude:"), 1)
        self.desk.write_key("claude", "sk-topped-up", by="page")
        self.desk.update(tid, state="cancelled")
        self.credit_run()
        self.assertEqual(len(self.events("provider_credit")), 2)
        self.assertEqual(len(notify.items_for(self.desk, self.events("provider_credit"), {"session": None})), 2)
        self.assertEqual(len(alert.queued(self.desk)), 1)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(captured.read_text().count("provider claude:"), 2)

    def test_two_tasks_out_of_credit_start_one_rest_and_one_alert(self):
        from hansa import alert, notify, run
        self.net_lane("limit", 1, FAKE_LIMIT_TEXT="credit balance is too low")
        s = self.desk.settings()
        s["concurrency"] = 2
        s["lanes"]["b"] = {**s["lanes"]["a"], "env": {"FAKE_NET": f"limit:1:{self.tmp / 'second-count'}",
                                                        "FAKE_LIMIT_TEXT": "credit balance is too low"}}
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": "cat > /dev/null"}))["ok"])
        tids = [self.desk.new_task("Add hello.txt", lane=ln) for ln in ("a", "b")]
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(set(d.procs), set(tids))  # both start before either finish is read
        end = time.time() + 30
        while time.time() < end and not all(self.desk.meta(tid).get("attempts") for tid in tids):
            d.tick()
            time.sleep(0.05)
        for tid in tids:
            m = self.desk.meta(tid)
            self.assertEqual((m["state"], len(m["attempts"]), run.tries_used(m["attempts"])), ("queued", 1, 0))
        self.assertEqual(len(self.events("provider_credit")), 1)
        self.assertEqual(len(alert.queued(self.desk)), 1)
        self.assertEqual(len(notify.items_for(self.desk, self.events("provider_credit"), {})), 1)

    def test_status_show_and_explain_say_credit_waits_for_the_principal(self):
        from hansa import alert
        tid, _, _ = self.credit_run()
        line = "rests until the principal says it is topped up on the page; credit balance too low since "
        for shown in (self.hansa_out("status"), self.hansa_out("show", tid),
                      self.hansa_out("explain", "provider", "claude")):
            self.assertIn(line, shown)
            since = self.desk.provider_state()["claude"]["credit_since"]
            self.assertIn(time.strftime("%m-%d %H:%M", time.localtime(since)), shown)
        self.assertEqual(alert.queued(self.desk), [])  # no alert command: the post still goes
        self.assertEqual(len(self.events("provider_credit")), 1)
        self.assertNotIn("rest 30 min", self.hansa_out("status"))

    def test_a_credit_rest_survives_a_coordinators_ping_and_other_errors(self):
        from hansa import run
        tid, _, _ = self.credit_run()
        before = self.desk.provider_state()["claude"]
        self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        self.assertIn("topped up", provider_problem(self.desk, self.desk.settings(), "claude"))
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "out of quota")
        self.assertEqual(self.desk.provider_state()["claude"]["credit_since"], before["credit_since"])
        self.assertFalse(self.desk.provider_state()["claude"].get("cool_until"))
        # Settings edits and automatic outage probes must not release or probe a credit hold either.
        self.assertTrue(self.page_save(lambda s: s.update(cool_minutes=1))["ok"])
        self.desk.set_provider_state("claude", unreachable_since=time.time() - 3600)
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run, "check_provider") as check:
            d.probe_providers(self.desk.settings())
            check.assert_not_called()
            self.assertEqual(d.probes, {})
        d.rests(self.desk.settings())
        self.assertIn("claude", d.resting)

    def test_credit_moves_to_the_next_provider_without_using_a_try(self):
        from hansa import run
        self.net_lane("limit", 1, FAKE_LIMIT_TEXT="insufficient_quota")
        s = self.desk.settings()
        # a login of its own: on claude's login it would be out of credit with it (one connection)
        s["providers"]["spare"] = {"kind": "subscription", "model": "opus", "effort": "",
                                   "config_dir": str(self.tmp / "spare-login")}
        s["lanes"]["a"]["providers"] = ["claude", "spare"]
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual((m["state"], m["provider"], run.tries_used(m["attempts"])), ("done", "spare", 0))
        self.assertIn("topped up", provider_problem(self.desk, s, "claude"))
        self.assertIn("credit balance too low since", views.show_text(self.desk, m["id"]))
        self.assertEqual(run.tries_used(m["attempts"] * (run.LIMIT_RETURNS + 1)), 0)
        # If the spare later hits its usage limit, show still explains the earlier provider's credit rest.
        run.rest_provider(self.desk, s, "spare", "quota", "usage limit reached")
        self.desk.update(m["id"], state="queued", attempts=[*m["attempts"], {
            "provider": "spare", "kind": "limit", "counted": False, "error": "usage limit reached", "at": now()}])
        self.assertIn("credit balance too low since", views.show_text(self.desk, m["id"]))

    def test_a_top_up_for_a_missing_or_ready_provider_does_not_clear_other_rests(self):
        from hansa import run
        from hansa.web import _top_up_provider
        self.assertFalse(_top_up_provider(self.desk, "missing")["ok"])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "usage limit reached")
        before = self.desk.provider_state()["claude"]
        self.assertTrue(_top_up_provider(self.desk, "claude")["ok"])
        self.assertEqual(self.desk.provider_state()["claude"], before)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_settings_provider_row_shows_credit_and_a_top_up_control(self):
        self.credit_run()
        harness = self.tmp / "credit-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language in ("en", "zh-CN"):
            with self.subTest(language=language):
                replies = {"/api/settings": public_settings(self.desk), "/api/status": views.status(self.desk),
                           "/api/events": [], "/api/provider/top-up": {"ok": True}}
                r = subprocess.run(["node", str(harness), str(page), "credit", language],
                                   input=json.dumps(replies), capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                shown = json.loads(r.stdout)
                credit = "credit balance too low since" if language == "en" else "余额不足，自"
                self.assertIn(credit, shown["before"])
                self.assertEqual(shown["posts"], [{"path": "/api/provider/top-up", "body": {"provider": "claude"}}])
                self.assertNotIn(credit, shown["after"])
                self.assertEqual(shown["draft"], "kept-model")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_page_words_a_plan_rest_as_a_plan_to_upgrade_and_keeps_its_button(self):
        from hansa import run
        plan = "the ChatGPT plan cannot use Codex and needs upgrading (Codex: To use Codex with your ChatGPT plan)"
        run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", plan, plan=True)
        harness = self.tmp / "plan-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language, said in (("en", ("plan cannot use Codex", "plan is upgraded")), ("zh-CN", ("需要升级", "确认已升级"))):
            with self.subTest(language=language):
                replies = {"/api/settings": public_settings(self.desk), "/api/status": views.status(self.desk),
                           "/api/events": [], "/api/provider/top-up": {"ok": True}}
                r = subprocess.run(["node", str(harness), str(page), "credit", language],
                                   input=json.dumps(replies), capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                shown = json.loads(r.stdout)
                for part in said:
                    self.assertIn(part, shown["before"])
                self.assertNotIn("credit balance too low" if language == "en" else "余额不足，自", shown["before"])
                self.assertEqual(shown["posts"], [{"path": "/api/provider/top-up", "body": {"provider": "claude"}}])

    def test_a_month_and_day_takes_the_year_nearest_to_now(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from hansa import run
        berlin = ZoneInfo("Europe/Berlin")
        new_year = datetime(2027, 1, 1, 12, 0, tzinfo=berlin).timestamp()
        self.assertIsNone(run.reset_time("You've hit your weekly limit · resets Dec 31, 11pm (Europe/Berlin)", new_year))
        self.assertIsNone(run.reset_time("You've hit your weekly limit · resets Oct 7, 3pm (Europe/Berlin)",
                                         datetime(2026, 10, 8, 12, 0, tzinfo=berlin).timestamp()))
        self.assertEqual(run.reset_time("You've hit your weekly limit · resets Jan 2, 3pm (Europe/Berlin)",
                                        datetime(2026, 12, 31, 12, 0, tzinfo=berlin).timestamp()),
                         datetime(2027, 1, 2, 15, 0, tzinfo=berlin).timestamp())
        self.assertEqual(run.reset_time("You've hit your weekly limit · resets Dec 31, 11pm (Europe/Berlin)",
                                        datetime(2026, 12, 30, 12, 0, tzinfo=berlin).timestamp()),
                         datetime(2026, 12, 31, 23, 0, tzinfo=berlin).timestamp())
        # within the hour hansa allows for a skewed clock, a time just past is still this year's
        self.assertEqual(run.reset_time("You've hit your weekly limit · resets Dec 31, 11pm (Europe/Berlin)",
                                        datetime(2026, 12, 31, 23, 30, tzinfo=berlin).timestamp()),
                         datetime(2026, 12, 31, 23, 0, tzinfo=berlin).timestamp())

    def test_rejected_key_rests_provider_until_a_new_key(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        s["lanes"]["a"]["providers"] = ["mimo", "claude"]
        s["lanes"]["a"]["env"] = {"FAKE_BADKEY_ON_COMPAT": "1"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-wrong")
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual((m["state"], m["provider"]), ("done", "claude"), m)
        self.assertIn("saving a new key", provider_problem(self.desk, self.desk.settings(), "mimo"))
        self.desk.write_key("mimo", "sk-right")
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "mimo"), "")
        self.assertEqual(self.events("provider_rested"), [])

    def test_an_old_key_rejection_does_not_rest_a_replacement_key(self):
        tid = self.provider_result_run()
        self.desk.write_key("kimi", "sk-kimi-replacement")
        self.assert_stale_provider_result(tid, "kimi", "key rejected")

    def test_an_old_key_rejection_does_not_rest_a_replacement_endpoint(self):
        tid = self.provider_result_run()
        s = self.desk.settings()
        s["providers"]["kimi"]["base_url"] = "https://replacement.example.test/anthropic"
        self.assertEqual(self.desk.save_settings(s), [])
        self.assert_stale_provider_result(tid, "kimi", "key rejected")

    def test_an_old_key_rejection_does_not_rest_entries_using_the_replacement_key(self):
        tid = self.provider_result_run(provider="kimi-two")
        self.desk.write_key("kimi", "sk-kimi-replacement")
        self.assert_stale_provider_result(tid, "kimi-two", "key rejected")
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "kimi"), "")

    def test_key_rejection_still_rests_an_unchanged_provider(self):
        self.assert_provider_rests_after_rejection(self.provider_result_run())

    def test_key_rejection_from_a_run_without_a_stamp_still_rests_the_provider(self):
        tid = self.provider_result_run()
        meta = self.desk.meta(tid)
        meta.pop("provider_stamp", None)
        write_json(self.desk.tasks_dir / tid / "meta.json", meta)
        self.desk.write_key("kimi", "sk-kimi-replacement")
        self.assert_provider_rests_after_rejection(tid)

    def test_an_old_unknown_model_result_does_not_rest_a_replacement_key(self):
        tid = self.provider_result_run(env={"FAKE_NET": f"model:1:{self.tmp / 'starts'}", "FAKE_NET_NO_COMMIT": "1"})
        self.desk.write_key("kimi", "sk-kimi-replacement")
        self.assert_stale_provider_result(tid, "kimi", "does not know model k2", attempt_kind="model", tries=0)

    def test_an_old_success_does_not_clear_the_replacement_keys_rest_tracking(self):
        from hansa import run
        tid = self.provider_result_run(env={"FAKE_NET": f"plain:0:{self.tmp / 'starts'}"}, code=0)
        self.desk.write_key("kimi", "sk-kimi-replacement")
        self.desk.set_provider_state("kimi", quota_probe_ok=time.time(), rest_notice_reason="out of quota")
        before = self.desk.provider_state()
        self.assertEqual(run.finish(self.desk, tid, 0)["state"], "done")
        self.assertEqual(self.desk.provider_state(), before)

    def test_an_old_credit_result_does_not_rest_a_replacement_key(self):
        tid = self.provider_result_run(env={"FAKE_NET": f"402:1:{self.tmp / 'starts'}", "FAKE_NET_NO_COMMIT": "1"})
        self.desk.write_key("kimi", "sk-kimi-replacement")
        self.assert_stale_provider_result(tid, "kimi", "credit", attempt_kind="credit", tries=0)

    def test_an_old_lost_login_does_not_rest_a_replacement_key(self):
        tid = self.provider_result_run(env={"FAKE_NOLOGIN_ON_COMPAT": "1"})
        self.desk.write_key("kimi", "sk-kimi-replacement")
        self.assert_stale_provider_result(tid, "kimi", "not logged in", attempt_kind="login", tries=0)

    def test_an_old_key_rejection_does_not_rest_an_entry_whose_base_endpoint_changed(self):
        tid = self.provider_result_run(provider="kimi-two")
        s = self.desk.settings()
        s["providers"]["kimi"]["base_url"] = "https://replacement.example.test/anthropic"
        self.assertEqual(self.desk.save_settings(s), [])
        self.assert_stale_provider_result(tid, "kimi-two", "key rejected")

    # A resumed run (run.resume) and a continuation after a ceiling (run.wrap_up) are judged against the key and
    # settings they ran with: each records its own provider_stamp, taken with its environment.
    # | a key saved after start, before resume; the resumed run's key rejected | ..._saved_before_the_resume_rests_... |
    # | a key saved after the resume started; its key rejected                 | ..._saved_after_the_resume_started_... |
    # | no key change; the resumed run's key rejected                          | test_a_resumed_runs_key_rejection_rests_an_unchanged_provider |
    # | a record without a stamp                                                | ..._resumed_run_without_a_stamp_... |
    # | a key saved after start, before wrap_up; it ends well                   | ..._counts_for_the_key_saved_before_it |
    # | a key saved after wrap_up started; it ends well                         | ..._does_not_count_for_a_key_saved_after_it_started |

    def resumed_result_run(self, *, between=None, after=None, env=None):
        """A run on kimi that ends well with background work left, resumed (the stand-in's resumed call has its key
        rejected); between(): after the first run, before the resume; after(): once the resumed run has ended."""
        from hansa import run
        tid = self.provider_result_run(env={"FAKE_TRANSCRIPT": "bg-cmd", "FAKE_BADKEY_ON_RESUME": "1", **(env or {})},
                                       code=0)
        if between:
            between(tid)
        proc = run.resume(self.desk, tid)
        self.assertIsNotNone(proc, self.desk.meta(tid))
        self.assertEqual(proc.wait(timeout=60), 1)
        self.assertTrue(self.desk.meta(tid)["resumed"])
        if after:
            after(tid)
        return tid

    def test_a_resumed_runs_key_rejection_rests_a_provider_whose_key_was_saved_before_the_resume(self):
        tid = self.resumed_result_run(between=lambda t: self.desk.write_key("kimi", "sk-kimi-replacement"))
        self.assert_provider_rests_after_rejection(tid)

    def test_a_resumed_runs_key_rejection_does_not_rest_a_key_saved_after_the_resume_started(self):
        tid = self.resumed_result_run(after=lambda t: self.desk.write_key("kimi", "sk-kimi-replacement"))
        self.assert_stale_provider_result(tid, "kimi", "key rejected")

    def test_a_resumed_runs_key_rejection_rests_an_unchanged_provider(self):
        self.assert_provider_rests_after_rejection(self.resumed_result_run())

    def test_key_rejection_from_a_resumed_run_without_a_stamp_still_rests_the_provider(self):
        def unstamped(tid):
            meta = self.desk.meta(tid)
            meta.pop("provider_stamp", None)
            write_json(self.desk.tasks_dir / tid / "meta.json", meta)
            self.desk.write_key("kimi", "sk-kimi-replacement")
        self.assert_provider_rests_after_rejection(self.resumed_result_run(after=unstamped))

    def wrapped_up_run(self, *, between=None, after=None):
        """A run on kimi stopped at its ceiling of turns, continued once (run.wrap_up), the continuation ending well,
        then finished; between(): before the continuation; after(): once it has ended. Its meta."""
        from hansa import run
        tid = self.provider_result_run(env={"FAKE_STOP_AT_TURNS": "1"})
        if between:
            between(tid)
        proc = run.wrap_up(self.desk, tid)
        self.assertIsNotNone(proc, self.desk.meta(tid))
        self.assertEqual(proc.wait(timeout=60), 0)
        if after:
            after(tid)
        m = run.finish(self.desk, tid, 0)
        self.assertTrue(m["wrap_up"]["wrote"], m)
        return m

    def test_a_continuation_after_the_ceiling_counts_for_the_key_saved_before_it(self):
        def replaced(tid):
            self.desk.write_key("kimi", "sk-kimi-replacement")
            self.desk.set_provider_state("kimi", quota_probe_ok=time.time(), rest_notice_reason="out of quota")
        self.wrapped_up_run(between=replaced)
        st = self.desk.provider_state()["kimi"]
        self.assertGreaterEqual(st.get("quota_probe_used", 0), st["quota_probe_ok"])
        self.assertEqual(st.get("rest_notice_reason"), "")

    def test_a_continuation_after_the_ceiling_does_not_count_for_a_key_saved_after_it_started(self):
        before = {}

        def replaced(tid):
            self.desk.write_key("kimi", "sk-kimi-replacement")
            self.desk.set_provider_state("kimi", quota_probe_ok=time.time(), rest_notice_reason="out of quota")
            before.update(self.desk.provider_state())
        self.wrapped_up_run(after=replaced)
        self.assertEqual(self.desk.provider_state(), before)

    def test_not_logged_in_rests_provider_until_a_check_answers(self):
        from hansa import run
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        s["lanes"]["a"]["providers"] = ["mimo", "claude"]
        s["lanes"]["a"]["env"] = {"FAKE_NOLOGIN_ON_COMPAT": "1"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-01")
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual((m["state"], m["provider"]), ("done", "claude"), m)
        self.assertEqual(m["attempts"][0]["error"], "not logged in (Please run /login)")
        self.assertEqual((m["attempts"][0]["kind"], run.tries_used(m["attempts"])), ("login", 0))
        prob = provider_problem(self.desk, self.desk.settings(), "mimo")
        self.assertIn("not logged in (Please run /login)", prob)
        self.assertIn("hansa ping mimo", prob)
        self.assertIn("saving a new key", prob)
        self.assertNotIn("CLAUDE_CONFIG_DIR", prob)
        self.assertNotIn("log in", prob)
        self.assertIn("hansa ping mimo", views.explain_text(self.desk, "provider", "mimo"))

        def answer(argv, **kwargs):  # logged in now
            return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            self.assertTrue(run.check_provider(self.desk, "mimo")["ok"])
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "mimo"), "")
        self.assertEqual(self.events("provider_rested"), [])

    def test_runs_ride_out_a_short_network_drop_and_the_provider_check_answers_at_once(self):
        from hansa import cli, run
        retries, popen = {}, run.subprocess.Popen

        def started(argv, **kwargs):  # a Claude Code run has the task's id in its environment
            env = kwargs.get("env") or {}
            if "HANSA_TASK" in env:
                retries.setdefault(env["HANSA_TASK"], set()).add(env.get("CLAUDE_CODE_MAX_RETRIES"))
            return popen(argv, **kwargs)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_VERDICT": "holds"}
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        with unittest.mock.patch.object(run.subprocess, "Popen", started):
            self.settle(d, tid)
            self.hansa("verify", tid, "the file's contents")
            vid = self.desk.meta(tid)["verify"]
            self.assertEqual(self.settle(d, vid)["verdict"], "holds")
        self.assertEqual(retries, {tid: {"8"}, vid: {"8"}})  # a task and a verification
        self.assertEqual(cli.coordinator_desk(self.desk, os.getuid())["env"]["CLAUDE_CODE_MAX_RETRIES"], "8")

    def test_no_run_switches_model_on_a_flag_whatever_the_repository_or_the_lanes_env_says(self):
        from hansa import cli, run
        var = "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK"
        (self.repo / ".claude").mkdir(exist_ok=True)
        (self.repo / ".claude" / "settings.json").write_text(json.dumps({"switchModelsOnFlag": True}))
        subprocess.run(["git", "add", ".claude/settings.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "switch on"],
                       cwd=self.repo, check=True)
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        s["lanes"]["a"]["env"] = {var: "0"}
        self.assertTrue([x for x in self.desk.save_settings(s) if var in str(x)])  # refused on saving
        s["lanes"]["a"]["env"] = {var: "0", "FROM_LANE_ENV": "lane value"}
        write_json(self.desk.settings_path, s)  # and saved around the check, it is still left out of the run
        self.desk.write_key("mimo", "sk-test-switch-0001")
        popen = subprocess.Popen

        def switches(argv, env):
            return json.loads(argv[argv.index("--settings") + 1]).get("switchModelsOnFlag"), env.get(var)

        for prov in ("claude", "mimo"):
            for kind in ("worker", "verification", "resume", "resume of an older saved command", "wrap_up"):
                with self.subTest(provider=prov, kind=kind):
                    launches = []

                    def launch(argv, **kwargs):
                        if not kwargs.get("start_new_session"):
                            return popen(argv, **kwargs)
                        launches.append((list(argv), dict(kwargs["env"])))
                        proc = popen(["/usr/bin/true"], **kwargs)  # the real launch site, nothing of the run started
                        proc.wait(timeout=30)
                        return proc
                    tid = self.desk.new_task(f"Switch fixture {kind}", lane="a",
                                             kind="verify" if kind == "verification" else "work")
                    self.addCleanup(run.remove_sandbox_tmp, self.desk, tid)
                    with unittest.mock.patch.object(subprocess, "Popen", side_effect=launch):
                        self.assertIsNotNone(run.start(self.desk, tid, "a", prov))
                        saved = self.desk.raw_dir(tid) / run.RESUME_ARGV
                        if kind == "resume of an older saved command":  # saved before hansa set the switch
                            argv = json.loads(saved.read_text())
                            at = argv.index("--settings") + 1
                            argv[at] = json.dumps({k: v for k, v in json.loads(argv[at]).items()
                                                   if k != "switchModelsOnFlag"})
                            saved.write_text(json.dumps(argv))
                        if kind.startswith("resume"):
                            write_json(self.desk.raw_dir(tid) / "run.json", {"subtype": "success"})
                            with unittest.mock.patch("hansa.run_workers.read_detail", return_value=["leftover command"]):
                                self.assertIsNotNone(run.resume(self.desk, tid))
                        elif kind == "wrap_up":
                            write_json(self.desk.raw_dir(tid) / "run.json", {"subtype": "error_max_turns"})
                            self.assertIsNotNone(run.wrap_up(self.desk, tid))
                    self.assertEqual(len(launches), 1 if kind in ("worker", "verification") else 2)
                    for argv, env in launches:
                        self.assertEqual(switches(argv, env), (False, "1"))
                        self.assertIn("project,local", argv)  # the repository's settings come after --settings
                        self.assertNotIn("--fallback-model", argv)
                        lane_file = Path(env["CLAUDE_ENV_FILE"]).read_text()
                        self.assertIn("FROM_LANE_ENV", lane_file)
                        self.assertNotIn(var, lane_file)
                    self.assertTrue(any(var in line for line in self.desk.meta(tid)["env_left_out"]))
            with self.subTest(provider=prov, kind="ping"):
                seen = []

                def answer(argv, **kwargs):
                    seen.append(switches(argv, kwargs["env"]))
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")
                with unittest.mock.patch.object(run.subprocess, "run", answer):
                    self.assertTrue(run.check_provider(self.desk, prov)["ok"])
                self.assertEqual(seen, [(False, "1")])
        # the coordinator's own session keeps Claude Code's default: its model is the principal's choice
        self.assertNotIn(var, cli.coordinator_desk(self.desk, os.getuid())["env"])

    def test_a_providers_rest_uses_the_desks_cool_minutes_and_names_it(self):
        from hansa import run
        for minutes in (30, 45):
            with self.subTest(minutes=minutes):
                s = self.desk.settings()
                s["cool_minutes"] = minutes
                self.assertEqual(self.desk.save_settings(s), [])
                t0 = time.time()
                until = run.rest_provider(self.desk, s, "claude", "quota", "out of quota (HTTP 429)",
                                          "API Error: 429 rate_limit_error")
                self.assertAlmostEqual(until, t0 + 60 * minutes, delta=5)
                self.assertIn(f"no reset time in its error, so its rest of {minutes} minutes",
                              provider_problem(self.desk, s, "claude"))
                self.assertRegex(views.status_text(views.status(self.desk)),
                                 rf"\n  claude +subscription +opus +rest {minutes} min \(desk\) +resting until")
                self.assertIn(f"else {minutes} minutes (the desk's cool_minutes)",
                              views.explain_text(self.desk, "provider", "claude"))

    def test_the_provider_check_says_not_logged_in(self):
        from hansa import run

        def answer(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, json.dumps({
                "type": "result", "subtype": "success", "is_error": True, "api_error_status": None,
                "terminal_reason": "api_error", "num_turns": 1, "result": "Not logged in · Please run /login"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            r = run.check_provider(self.desk, "claude")
        self.assertEqual((r["ok"], r["detail"]), (False, "not logged in (Please run /login)"))
        prob = provider_problem(self.desk, self.desk.settings(), "claude")
        self.assertTrue(prob.startswith("not logged in (Please run /login); log in with"), prob)
        shown = {p["name"]: p["problem"] for p in views.status(self.desk)["providers"]}
        self.assertEqual(shown["claude"], prob)
        self.assertIn("hansa ping claude", prob)
        self.assertIn("log in with `claude`", prob)
        self.assertNotIn("CLAUDE_CONFIG_DIR", prob)
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(self.desk.root / "claude-home")
        self.assertEqual(self.desk.save_settings(s), [])
        prob = provider_problem(self.desk, self.desk.settings(), "claude")
        self.assertIn(f"CLAUDE_CONFIG_DIR={shlex.quote(str(self.desk.root / 'claude-home'))} claude", prob)
        self.assertIn("hansa ping claude", prob)
        s["providers"]["claude"]["config_dir"] = "/Users/me/claude two"  # pastes as one word
        self.assertEqual(self.desk.save_settings(s), [])
        prob = provider_problem(self.desk, self.desk.settings(), "claude")
        self.assertIn("log in with `CLAUDE_CONFIG_DIR='/Users/me/claude two' claude`", prob)
        self.assertEqual(run.unusable_reason({"is_error": True, "result": "Invalid API key · Please run /login"}, "")[0],
                         "key")

    def test_an_expired_subscription_login_is_a_lost_login_and_a_check_ends_its_rest(self):
        from hansa import run
        expired = {"is_error": True, "api_error_status": 401, "result": (
            'API Error: 401 {"type":"error","error":{"type":"authentication_error","message":"OAuth token has '
            'expired. Please obtain a new token or refresh your existing token."}} · Please run /login')}
        self.assertEqual(run.unusable_reason(expired, "", subscription=True), ("login", "not logged in (Please run /login)"))
        self.assertEqual(run.unusable_reason(expired, ""), ("key", "key rejected (HTTP 401)"))  # a compatible's 401
        self.assertEqual(run.unusable_reason({**expired, "result": "API Error: 401 Invalid API key"}, "",
                                             subscription=True)[0], "key")  # no lost login said: as before

        def answer(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, json.dumps({"type": "result", "subtype": "success", **expired}), "")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            r = run.check_provider(self.desk, "claude")
        self.assertEqual((r["ok"], r["detail"].split(":")[0]), (False, "not logged in (Please run /login)"))
        prob = provider_problem(self.desk, self.desk.settings(), "claude")
        self.assertTrue(prob.startswith("not logged in (Please run /login)"), prob)  # with the check's own message
        # on a Linux server run by another account the line also names that account between the two
        self.assertIn("; log in with `claude`", prob)
        self.assertTrue(prob.endswith(", then `hansa ping claude` brings it back"), prob)
        self.assertNotIn("CLAUDE_CONFIG_DIR", prob)
        self.assertNotIn("saving a new key", prob)

        def logged_in(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", logged_in):
            self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")

    def test_a_connection_entry_runs_with_the_named_entrys_endpoint_and_key_and_its_own_model(self):
        from hansa import rests, run
        from hansa.desk import provider_entry
        s = self.connection_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        own_old = self.desk.key_file("kimi-two")
        own_old.write_text("sk-old-own-key-from-before\n")  # from before it named kimi: ignored, kept
        s = self.desk.settings()
        p = provider_entry(s, "kimi-two")
        env = run.provider_env(self.desk, "kimi-two", p)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://api.example.test/anthropic")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "sk-kimi-connection-key")
        self.assertEqual({env[v] for v in run.MODEL_VARS}, {"k3"})
        self.assertEqual(Path(env["CLAUDE_CONFIG_DIR"]).name, "claude-kimi-two")  # its own folder
        self.assertEqual(p["effort"], "high")
        self.assertEqual(run.provider_problem(self.desk, s, "kimi-two"), "")
        self.assertEqual(rests.login(self.desk, "kimi-two", p), rests.login(self.desk, "kimi", provider_entry(s, "kimi")))
        seen = []

        def answer(argv, **kwargs):  # the check's request, and an answer that holds the key it was sent with
            seen.append((argv, kwargs["env"]))
            return subprocess.CompletedProcess(argv, 1, "", f"rejected {kwargs['env']['ANTHROPIC_AUTH_TOKEN']}")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            r = run.check_provider(self.desk, "kimi-two")
        [(argv, env)] = seen
        self.assertEqual(argv[argv.index("--model") + 1], "k3")
        self.assertEqual((env["ANTHROPIC_BASE_URL"], env["ANTHROPIC_AUTH_TOKEN"]),
                         ("https://api.example.test/anthropic", "sk-kimi-connection-key"))
        self.assertNotIn("sk-kimi-connection-key", r["detail"])  # shown text holding the key is scrubbed
        self.assertIn("[key of kimi]", r["detail"])
        self.assertNotIn("sk-kimi-connection-key", self.desk.redact("a log line sk-kimi-connection-key"))
        self.assertTrue(own_old.exists())
        self.hansa("status")  # one row each, without failing on an entry that holds no kind of its own
        self.assertIn("kimi-two", self.hansa("status"))

    def test_entries_on_one_connection_rest_together_out_of_credit_with_one_alert(self):
        from hansa import alert, notify, run
        from hansa.web import _top_up_provider
        s = self.one_connection()
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": "cat > /dev/null"}))["ok"])
        same = ("kimi", "kimi-two", "kimi-old")
        run.rest_provider(self.desk, s, "kimi-two", "credit", run.CREDIT_LOW)
        said = self.resting(*same, "apart")
        for n in same:
            self.assertIn("topped up", said[n])
        self.assertEqual(said["apart"], "")
        since = {self.desk.provider_state()[n]["credit_since"] for n in same}
        self.assertEqual(len(since), 1)  # at once, for the same reason
        run.rest_provider(self.desk, s, "kimi", "credit", run.CREDIT_LOW)  # another run on it meets it too
        [event] = self.events("provider_credit")
        self.assertEqual(sorted(event["providers"]), sorted(same))
        [queued] = alert.queued(self.desk)  # one alert for the connection, naming its entries
        for n in same:
            self.assertIn(n, queued["text"])
        self.assertEqual(len(notify.items_for(self.desk, self.events("provider_credit"), {})), 1)
        # the principal's top-up on any of them brings all back
        self.assertEqual(_top_up_provider(self.desk, "kimi-old"), {"ok": True})
        self.assertEqual(set(self.resting(*same).values()), {""})
        # a new key saved for the connection brings back the entries that use it; kimi-old keeps the old key
        run.rest_provider(self.desk, s, "kimi", "credit", run.CREDIT_LOW)
        self.desk.write_key("kimi", "sk-kimi-new-connection-key")
        said = self.resting(*same)
        self.assertEqual((said["kimi"], said["kimi-two"]), ("", ""))
        self.assertIn("topped up", said["kimi-old"])

    def test_entries_on_one_connection_rest_together_for_a_lost_login_or_rejected_key(self):
        from hansa import run
        s = self.one_connection()
        same = ("kimi", "kimi-two", "kimi-old")
        s["lanes"]["a"]["providers"] = list(same)  # a task waits only when none of its lane is ready
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt", lane="a")
        for kind, why in (("login", "not logged in (Please run /login)"), ("key", "key rejected (HTTP 401)")):
            with self.subTest(kind=kind):
                before = len(self.events("provider_rested"))
                run.rest_provider(self.desk, s, "kimi", kind, why)
                said = self.resting(*same, "apart")
                for n in same:
                    self.assertTrue(said[n].startswith(why), said)
                self.assertEqual(said["apart"], "")
                for n in same:  # the coordinator is told once, in a line naming them
                    run.provider_rest_news(self.desk, s, n)
                told = self.events("provider_rested")[before:]
                self.assertEqual(len(told), 1, told)
                self.assertEqual(sorted(told[0]["providers"]), sorted(same))
                self.assertIn(tid, told[0]["tasks"])

                def answer(argv, **kwargs):
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")
                with unittest.mock.patch.object(run.subprocess, "run", answer):  # a good ping of any of them
                    self.assertTrue(run.check_provider(self.desk, "kimi-old")["ok"])
                self.assertEqual(set(self.resting(*same).values()), {""})
                run.rest_provider(self.desk, s, "kimi-two", kind, why)
                self.desk.write_key("kimi", f"sk-kimi-after-{kind}-key")  # or a new key saved for the connection
                said = self.resting(*same)
                self.assertEqual((said["kimi"], said["kimi-two"]), ("", ""))
                self.desk.write_key("kimi-old", f"sk-kimi-after-{kind}-key")
                self.desk.write_key("kimi", "sk-kimi-connection-key")
                self.desk.write_key("kimi-old", "sk-kimi-connection-key")

    def test_provider_rests_record_their_kind(self):
        from hansa import run
        s = self.connection_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        for kind, reason, detail, expected in (
                ("login", "not logged in (Please run /login)", "", "login"),
                ("key", "key rejected (HTTP 401)", "", "key"),
                ("quota", "usage limit", "", "fixed"),
                ("quota", "usage limit", "resets at 2099-01-01T00:00:00Z", "reset"),
                ("model", "unknown model", "", "model"),
                ("credit", run.CREDIT_LOW, "", "credit")):
            with self.subTest(kind=expected):
                run.rest_provider(self.desk, s, "kimi", kind, reason, detail)
                states = self.desk.provider_state()
                for name in ("kimi", "kimi-two") if kind in ("login", "key", "credit") else ("kimi",):
                    self.assertEqual(states[name].get("rest_kind"), expected)

    def test_provider_rest_starts_agree_across_readers(self):
        from hansa import page_messages, rests, run

        desk = self.desk
        other = self.shared_rest_desks()
        s = desk.settings()
        name = "claude"
        task = desk.meta(desk.new_task("Wait for the provider", lane="a"))
        self.assertEqual(task["state"], "queued")
        cases = (
            ("model", "model", "does not know model", "provider_model", "model"),
            ("credit", "credit", "credit balance too low", "provider_credit", "credit"),
            ("login", "", "log in with", "provider_login", "rest"),
            ("key", "", "saving a new key", "provider_save_key", "rest"),
            ("reset", "reset", "reset time its error gave", "provider_rest", "rest"),
            ("fixed", "fixed", "no reset time", "provider_rest", "rest"),
            ("shared", "shared", "another desk found the usage limit", "provider_rest", "rest"),
            ("credit", "shared", "another desk found it", "provider_credit", "credit"),
        )
        for kind, how, words, page_code, waiting_code in cases:
            with self.subTest(kind=kind, how=how):
                rests.rests_file().unlink(missing_ok=True)
                write_json(desk.state_dir / "providers.json", {})
                origin = other if how == "shared" else desk
                error = "quota" if kind in ("reset", "fixed", "shared") else kind
                reset = "resets at 2099-01-01T00:00:00Z" if kind == "reset" else ""
                # The auth readers must work even when the diagnostic does not name the kind.
                until = run.rest_provider(origin, origin.settings(), name, error, "provider error", reset)

                state = desk.provider_state()[name]
                minutes = s["cool_minutes"] if kind == "fixed" else None
                self.assertEqual(rests.rest_kind(state), kind)
                self.assertEqual(run.login_rest(state), kind in ("login", "key"))
                problem = run.provider_problem(desk, s, name)
                self.assertIn(words, problem)
                message = page_messages.provider(problem, state, name, entry=s["providers"][name])
                self.assertEqual(message["code"], page_code)

                waiting = run.waiting_detail(desk, s, task, set())
                self.assertEqual(waiting["waiting_code"], "lanes")
                [lane] = waiting["waiting_values"]["reasons"]
                self.assertEqual((lane["code"], lane["values"]["lane"]), ("providers", "a"))
                [provider] = lane["values"]["providers"]
                self.assertEqual((provider["code"], provider["text"]), (waiting_code, problem))
                values = provider["values"]
                self.assertEqual((values["provider"], values["until"], values["how"], values["minutes"]),
                                 (name, until or 0, how if waiting_code == "rest" else None, minutes))
                if kind in ("login", "key"):
                    self.assertEqual(values["problem_message"], message)

    def test_provider_rest_endings_on_an_entry_and_its_connection_peer(self):
        from hansa import page_messages, rests, run, views
        from hansa.desk import provider_entry
        from hansa.web import _top_up_provider

        desk = self.desk
        owner, peer = "kimi", "kimi-two"
        s = self.connection_settings()
        s["providers"][peer]["model"] = s["providers"][owner]["model"]
        self.assertEqual(desk.save_settings(s), [])
        key = desk.read_key(owner)
        other = init_desk(self.tmp / "rest-ending-desk", str(self.repo), "a")
        other_settings = other.settings()
        other_settings["providers"][owner] = s["providers"][owner]
        self.assertEqual(other.save_settings(other_settings), [])
        other.write_key(owner, key)
        path = desk.state_dir / "providers.json"
        at = time.time()
        until = at + 3600

        def check(target):
            self.assertTrue(run.check_provider(target, owner)["ok"])

        def shared_check():
            rests.record(desk, owner, cool_since=at, cool_until=until)
            check(other)

        def top_up():
            self.assertEqual(_top_up_provider(desk, owner), {"ok": True})

        def change_model():
            self.assertTrue(self.page_save(lambda s: s["providers"][owner].update(model="k4"))["ok"])

        kinds = {
            "reset": ("provider_rest", "usage limit", dict(cool_until=until, rest_how="reset")),
            "fixed": ("provider_rest", "usage limit", dict(cool_until=until, rest_how="fixed", rest_minutes=30)),
            "credit": ("provider_credit", "plan is upgraded", dict(credit_since=at, credit_plan="plan required",
                                                                   rest_how="credit", reason=run.CREDIT_LOW)),
            "model": ("provider_model", "does not know model", dict(model_since=at, model_unknown="k2",
                                                                      rest_how="model")),
            "login": ("provider_save_key", "not logged in", dict(cool_until=until, reason="not logged in")),
            "key": ("provider_save_key", "key rejected", dict(cool_until=until, reason="key rejected")),
        }
        auth = {"login", "key"}
        all_kinds = set(kinds)
        endings = (
            ("new key", lambda: desk.write_key(owner, "sk-kimi-replacement-key", by="page"), all_kinds, auth | {"credit"}),
            ("top up", top_up, {"credit"}, {"credit"}),
            ("clear login peers", lambda: run.clear_login_rests(desk, s, owner), set(), auth),
            ("check", lambda: check(desk), all_kinds - {"credit"}, auth),
            ("shared usage clear", shared_check, {"reset", "fixed"}, {"reset", "fixed"}),
            ("page model", change_model, {"model"}, set()),
        )
        for action, end, owner_ends, peer_ends in endings:
            for kind, (code, words, fields) in kinds.items():
                with self.subTest(action=action, kind=kind):
                    rests.rests_file().unlink(missing_ok=True)
                    if desk.read_key(owner) != key:
                        desk.write_key(owner, key)
                    if action == "page model":
                        self.assertEqual(desk.save_settings(s), [])
                    rest = {"cool_since": at, "cool_until": 0, "reason": words, "rest_kind": kind,
                            "rest_how": "", "rest_minutes": None, **fields}
                    write_json(path, {owner: rest, peer: rest})

                    end()
                    current = desk.settings()
                    states = desk.provider_state()
                    rows = {row["name"]: row for row in views.status(desk)["providers"]}
                    for name, ends in ((owner, owner_ends), (peer, peer_ends)):
                        with self.subTest(provider=name):
                            state = states[name]
                            problem = run.provider_problem(desk, current, name)
                            message = page_messages.provider(problem, state, name, entry=provider_entry(current, name))
                            self.assertEqual((rows[name]["problem"], rows[name]["problem_message"]), (problem, message))
                            if kind in ends:
                                self.assertEqual((problem, message["code"]), ("", "unknown"))
                                if action == "page model":
                                    self.assertEqual((state["model_since"], state["model_unknown"]), (0, ""))
                                    self.assertEqual(state["rest_kind"], kind)
                                else:
                                    self.assertEqual((state["cool_until"], state["reason"], state["rest_kind"]),
                                                     (0, "", ""))
                                    self.assertEqual((state["rest_how"], state["rest_minutes"]), ("", None))
                                    if kind == "credit":
                                        self.assertEqual((state["credit_since"], state["credit_plan"]), (0, ""))
                                    if kind == "model":
                                        self.assertEqual((state["model_since"], state["model_unknown"]), (0, ""))
                            else:
                                self.assertIn(words, problem)
                                self.assertEqual(message["code"], code)
                                self.assertEqual({k: state[k] for k in rest}, rest)
                    if action == "shared usage clear":
                        self.assertEqual(read_json(path), {owner: rest, peer: rest})

        with self.subTest(action="new key", kind="credit and model on the peer"):
            rests.rests_file().unlink(missing_ok=True)
            if desk.read_key(owner) != key:
                desk.write_key(owner, key)
            both = {"cool_since": at, "cool_until": 0, "reason": run.CREDIT_LOW, "rest_kind": "credit",
                    "rest_how": "credit", "rest_minutes": None, "credit_since": at, "credit_plan": "plan required",
                    "model_since": at, "model_unknown": "k2"}
            write_json(path, {owner: {}, peer: both})
            desk.write_key(owner, "sk-kimi-replacement-key", by="page")
            state = desk.provider_state()[peer]
            self.assertEqual((state["credit_since"], state["credit_plan"]), (0, ""))
            self.assertEqual((state["model_since"], state["model_unknown"]), (at, "k2"))
            problem = run.provider_problem(desk, desk.settings(), peer)
            self.assertIn("does not know model", problem)

    def test_auth_rest_readers_prefer_the_saved_kind_and_accept_old_records(self):
        from hansa import run
        s = self.connection_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        path = self.desk.state_dir / "providers.json"
        cases = (
            ("login", {"rest_kind": "login"}, "The session has expired", "login"),
            ("key", {"rest_kind": "key"}, "The credentials stopped working", None),
            ("key", {"rest_kind": "key"}, "not logged in (old diagnostic)", None),
            ("login", {}, "not logged in (Please run /login)", "login"),
            ("key", {}, "key rejected (HTTP 401)", None),
        )

        def answer(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")

        for kind, fields, reason, ended in cases:
            def seed():
                rest = {**fields, "reason": reason, "cool_until": time.time() + 3600, "rest_how": ""}
                write_json(path, {"kimi": rest, "kimi-two": rest})

            seed()
            with self.subTest(reason=reason, reader="login_rest"):
                self.assertTrue(run.login_rest(self.desk.provider_state()["kimi-two"]))
            with self.subTest(reason=reason, reader="provider_problem"):
                problem = run.provider_problem(self.desk, s, "kimi-two")
                self.assertTrue(problem.startswith(reason), problem)
                self.assertIn("saving a new key", problem)
                self.assertEqual("hansa ping kimi-two" in problem, kind == "login", problem)
            with self.subTest(reason=reason, reader="check_provider"), unittest.mock.patch.object(run.subprocess, "run", answer):
                checked = run.check_provider(self.desk, "kimi")
                self.assertTrue(checked["ok"])
                self.assertEqual(checked.get("rest_ended"), ended)
                self.assertEqual(self.desk.provider_state()["kimi"]["cool_until"], 0)
                self.assertEqual(self.desk.provider_state()["kimi-two"]["cool_until"], 0)
            seed()
            with self.subTest(reason=reason, reader="write_key"):
                self.desk.write_key("kimi", "sk-kimi-new-connection-key")
                self.assertEqual(self.desk.provider_state()["kimi-two"]["cool_until"], 0)

    def test_shared_rests_reach_an_entry_with_connection(self):
        from hansa import rests, run
        s = self.connection_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        other = init_desk(self.tmp / "other-connection-desk", str(self.repo), "a")
        t = other.settings()
        t["providers"]["kimi"] = dict(s["providers"]["kimi"])
        self.assertEqual(other.save_settings(t), [])
        other.write_key("kimi", "sk-kimi-connection-key")
        until = run.rest_provider(other, other.settings(), "kimi", "quota", "usage limit reached")
        self.assertTrue(rests.read())
        st = self.desk.provider_state()  # settings that hold an entry with connection are read
        self.assertEqual(st["kimi-two"]["cool_until"], until)
        self.assertIn("another desk", provider_problem(self.desk, self.desk.settings(), "kimi-two"))

    def test_an_entry_with_connection_needs_no_key_file_of_its_own(self):
        from hansa import run
        s = self.connection_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertFalse(self.desk.key_file("kimi-two").exists())
        self.assertEqual(run.provider_problem(self.desk, self.desk.settings(), "kimi-two"), "")
        self.desk.write_key("kimi", "")
        self.assertEqual(run.provider_problem(self.desk, self.desk.settings(), "kimi-two"), "no key")

    def test_the_coordinators_records_through_a_subscription_connection_are_its_logins(self):
        from hansa import cost
        login = self.tmp / "subscription-login"
        s = self.desk.settings()
        s["providers"]["claude"] = {"kind": "subscription", "model": "opus", "effort": "", "config_dir": str(login)}
        s["providers"]["claude-two"] = {"connection": "claude", "model": "sonnet"}
        s["coordinator"]["provider"] = "claude-two"
        self.assertEqual(self.desk.save_settings(s), [])
        dirs = dict(cost.coordinator_dirs(self.desk))
        self.assertEqual(dirs["claude-two"], login / "projects" / cost.slug(self.desk.root))

    def test_missing_lane_providers_does_not_break_missing_claude_hold(self):
        from hansa import run
        self.hansa("lane", "add", "b", "--like", "a")
        s = self.desk.settings()
        del s["lanes"]["b"]["providers"]
        write_json(self.desk.settings_path, s)
        os.environ["HANSA_CLAUDE"] = str(self.tmp / "missing-claude")
        tids = [self.desk.new_task("Wait for Claude", lane=lane) for lane in ("a", "b")]
        dispatcher = Dispatcher(self.desk)
        for _ in range(2):
            dispatcher.tick()
        for tid in tids:
            m = self.desk.meta(tid)
            self.assertEqual(m["state"], "queued")
            self.assertEqual(m.get("attempts", []), [])
        self.assertEqual(self.events("task_started"), [])
        self.assertEqual(self.events("task_not_started"), [])
        for lane in ("a", "b"):
            self.assertEqual(run.sandbox_held(self.desk)[lane]["start"]["cause"], "claude")

    def test_task_on_lane_without_providers_waits_and_other_lanes_start(self):
        self.hansa("lane", "add", "b", "--like", "a")
        s = self.desk.settings()
        del s["lanes"]["b"]["providers"]
        write_json(self.desk.settings_path, s)
        blocked = self.desk.new_task("Wait for a provider", lane="b")
        claude = os.environ["HANSA_CLAUDE"]
        os.environ["HANSA_CLAUDE"] = str(self.tmp / "missing-claude")
        dispatcher = Dispatcher(self.desk)
        for _ in range(2):
            dispatcher.tick()
        self.assertEqual(self.desk.meta(blocked)["state"], "queued")
        self.assertEqual(self.desk.meta(blocked).get("attempts", []), [])
        self.assertEqual(self.events("task_started"), [])
        os.environ["HANSA_CLAUDE"] = claude
        tid = self.desk.new_task("Add hello.txt", lane="a")
        dispatcher.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "running")
        self.assertEqual(self.settle(dispatcher, tid)["state"], "done")
        self.assertEqual((self.desk.worktrees_dir / "a" / "hello.txt").read_text(), f"hello from {tid}\n")
        self.assertEqual(self.desk.meta(blocked)["state"], "queued")
        self.assertEqual(self.desk.meta(blocked).get("attempts", []), [])
        self.assertEqual(self.events("task_not_started"), [])

    def test_missing_lane_providers_does_not_break_tick_recovery_or_rest_news(self):
        from hansa import run
        self.hansa("lane", "add", "b", "--like", "a")
        tid = self.desk.new_task("Wait for a provider", lane="b")
        run.hold(self.desk, tid, "b", "sandbox refused", kind="worker")
        s = self.desk.settings()
        del s["lanes"]["b"]["providers"]
        write_json(self.desk.settings_path, s)
        with self.subTest(path="sandbox recovery"):
            Dispatcher(self.desk).tick()
            self.assertEqual(self.desk.meta(tid)["state"], "queued")
            self.assertEqual(self.desk.meta(tid).get("attempts", []), [])
            self.assertEqual(self.events("sandbox_retry_failed"), [])
        with self.subTest(path="rest notification"):
            self.desk.set_provider_state("claude", cool_until=time.time() + 3600, reason="usage limit")
            run.provider_rest_news(self.desk, s, "claude")
            self.assertEqual(self.events("provider_rested"), [])

    def test_wait_queued_provider_reason_matches_status(self):
        from hansa import run
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        tid = self.desk.new_task("Waiting for provider", lane="a")
        for kind, reason in (("quota", "out of quota (HTTP 429)"), ("key", "key rejected (HTTP 401)"),
                             ("login", "not logged in (Please run /login)"), ("credit", "balance too low")):
            with self.subTest(kind=kind):
                run.rest_provider(self.desk, self.desk.settings(), "claude", kind, reason)
                status = views.status(self.desk)
                why = next(m["waiting"] for m in status["queued"] if m["id"] == tid)
                out = self.hansa_out("wait", tid, "--timeout", "0")
                self.assertIn(f"{tid} queued: {why}\n", out)
                self.assertIn("no task finished in 0 min", out)
                self.assertIn(why, views.status_text(status))

    def test_waiting_values_give_rest_minutes_and_how_only_to_a_rest(self):
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "",
                                  "base_url": "https://example.invalid"}
        s["lanes"]["a"]["providers"] = ["mimo"]
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Waiting for mimo", lane="a")
        old = {"rest_how": "fixed", "rest_minutes": 30}
        for case, key, extra, code, wanted in (
                ("no key with an old rest record", False, {}, "no_key", (None, None)),
                ("a fixed rest", True, {"cool_until": time.time() + 1800, "reason": "usage limit",
                                        "rest_kind": "fixed"}, "rest", ("fixed", 30))):
            with self.subTest(case=case):
                if key:
                    self.desk.write_key("mimo", "sk-mimo-test-key")
                write_json(self.desk.state_dir / "providers.json", {"mimo": {**old, **extra}})
                [waiting] = [m for m in views.status(self.desk)["queued"] if m["id"] == tid]
                found = []

                def walk(node):
                    if isinstance(node, dict):
                        if node.get("values", {}).get("provider") == "mimo":
                            found.append(node)
                        for value in node.values():
                            walk(value)
                    elif isinstance(node, list):
                        for value in node:
                            walk(value)

                walk(waiting["waiting_values"])
                [detail] = found
                self.assertEqual(detail["code"], code)
                self.assertEqual((detail["values"]["how"], detail["values"]["minutes"]), wanted)

    def test_wait_provider_rest_does_not_end_wait(self):
        from hansa import run
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        tid = self.desk.new_task("Wait through rest", lane="a")

        def progress(_):
            if len(sleeps) == 1:
                run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "out of quota (HTTP 429)")
            elif len(sleeps) == 2:
                self.desk.change(tid, lambda m: {"state": "done"})
            else:
                self.fail("wait did not return after completion")

        patcher, sleeps = self.patch_sleeps(progress)
        with patcher:
            out = self.hansa_out("wait", tid, "--timeout", "1")
        self.assertEqual(len(sleeps), 2)
        self.assertIn(f"{tid} done", out)

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_notify_on_from_a_session_restarted_in_place_posts_to_its_new_inbox(self):
        a, sa = self.session()
        key = notify.key_of({"pid": a.pid, "start": notify.proc_start(a.pid)})
        with self.in_session(a, sa):
            self.hansa_out("notify", "on")
        old = notify.running(self.desk, key)
        self.assertEqual(old["socket"], sa)
        new = sa.replace(".sock", "-restarted.sock")  # the same process, a new inbox: Claude Code's /restart
        with self.in_session(a, new):
            said = self.hansa_out("notify", "on")
        self.assertIn(f"earlier inbox, {sa}, which it no longer has", said)
        self.assertIn(f"it posts to {new} now", said)
        self.assertEqual(notify.running(self.desk, key)["socket"], new)
        self.assertNotEqual(notify.running(self.desk, key)["pid"], old["pid"])
        with self.in_session(a, new):
            self.assertIn("already notifies this session", self.hansa_out("notify", "on"))
            self.hansa_out("add", "After the restart")
        self.settle(Dispatcher(self.desk), "t0001")
        self.assertIn("- t0001 done: After the restart",
                      self.soon(lambda: [x for x in self.posts(new) if "t0001" in x], timeout=60)[0])
        self.assertEqual([x for x in self.posts(sa) if "t0001" in x], [])

    def test_server_clock_uses_the_platforms_shared_sleep_stopping_clock(self):
        from hansa import run
        for platform, clock in (("darwin", 8), ("linux", 1), ("other", None)):
            with self.subTest(platform=platform), \
                    unittest.mock.patch.object(sys, "platform", platform), \
                    unittest.mock.patch.object(time, "CLOCK_UPTIME_RAW", 8, create=True), \
                    unittest.mock.patch.object(time, "CLOCK_MONOTONIC", 1, create=True), \
                    unittest.mock.patch.object(time, "clock_gettime", return_value=1234.5) as get:
                self.assertEqual(run._server_clock(), 1234.5 if clock is not None else None)
                if clock is not None:
                    get.assert_called_once_with(clock)
                else:
                    get.assert_not_called()

    def test_server_records_use_wall_time_when_the_sleep_stopping_clock_is_unavailable(self):
        from hansa import alert, run
        at = 1700000000.0
        self.server_recorded_at(at, 1000.0)
        for platform, name in (("darwin", "CLOCK_UPTIME_RAW"), ("linux", "CLOCK_MONOTONIC")):
            for clock, error in ((None, None), (8, AttributeError()), (8, OSError()), (8, ValueError())):
                with self.subTest(platform=platform, clock=clock, error=error), \
                        unittest.mock.patch.object(sys, "platform", platform), \
                        unittest.mock.patch.object(time, name, clock, create=True), \
                        unittest.mock.patch.object(time, "clock_gettime", side_effect=error) as get, \
                        unittest.mock.patch.object(time, "time", return_value=at + 960), \
                        unittest.mock.patch.object(threading, "Thread") as thread, \
                        unittest.mock.patch.object(time, "sleep", side_effect=InterruptedError), \
                        unittest.mock.patch.object(alert, "add") as add:
                    # Also fall back when reading a record written where the clock was available.
                    write_json(self.desk.state_dir / "heartbeat", {"at": at, "monotonic": 1000.0})
                    write_json(self.desk.state_dir / "pulse", {"pid": os.getpid(), "at": at, "monotonic": 1000.0})
                    self.assertEqual(run.server_state(self.desk),
                                     {"state": "stuck", "pid": os.getpid(), "quiet": 960, "answers": False})
                    self.assertEqual(views.status(self.desk)["server_seconds_ago"], 960)
                    self.assertEqual(alert.stuck_check(self.desk, 0.0), at + 960)
                    self.assertIn("no round for 16 minutes", add.call_args.args[2])
                    run.beat(self.desk)
                    run.pulse(self.desk)
                    with self.assertRaises(InterruptedError):
                        thread.call_args.kwargs["target"]()
                    self.assertEqual(json.loads((self.desk.state_dir / "heartbeat").read_text()), {"at": at + 960})
                    self.assertEqual(json.loads((self.desk.state_dir / "pulse").read_text()),
                                     {"pid": os.getpid(), "at": at + 960})
                    if clock is None:
                        get.assert_not_called()

    def test_a_follower_restarts_on_new_code_and_keeps_its_position(self):
        code = self.tmp / "code"  # hansa's code as installed: a copy, so the test can upgrade it
        source = Path(__file__).resolve().parent.parent
        # only hansa: it runs without contrib, and a copy here would hide an import of contrib from this test
        shutil.copytree(source / "hansa", code / "hansa", ignore=shutil.ignore_patterns("__pycache__"))
        p, sock = self.session()
        r = subprocess.run([sys.executable, "-m", "hansa", "--desk", str(self.desk.root), "notify", "on"], cwd=self.tmp,
                           env={**os.environ, "PYTHONPATH": str(code), "CLAUDE_PID": str(p.pid),
                                "CLAUDE_CODE_MESSAGING_SOCKET": sock}, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        live = self.soon(lambda: notify.live_records(self.desk))
        follower = notify.running(self.desk, live[0]["key"])
        log = notify.private_dir(self.desk) / f"{live[0]['key']}.log"
        self.hansa_out("add", "Before the upgrade")
        self.settle(Dispatcher(self.desk), "t0001")
        self.soon(lambda: self.posts(sock))
        f = code / "hansa" / "notify.py"
        old = f.read_text()
        f.write_text(old.replace('f"[hansa] desk {desk_root}"', 'f"[hansa, upgraded] desk {desk_root}"'))
        self.assertNotEqual(f.read_text(), old)
        self.soon(lambda: "restarted on hansa's new code" in log.read_text())
        at = re.search(r"restarting on it from byte (\d+)", log.read_text())[1]
        self.assertIn(f"restarted on hansa's new code; following desk {self.desk.root} for session {p.pid} at {sock}, "
                      f"from byte {at}", log.read_text())
        self.assertEqual(notify.running(self.desk, live[0]["key"])["pid"], follower["pid"])  # the same process
        self.hansa_out("add", "After the upgrade")
        self.settle(Dispatcher(self.desk), "t0002")
        later = self.soon(lambda: [x for x in self.posts(sock) if "t0002" in x])
        self.assertTrue(later[0].startswith(f"[hansa, upgraded] desk {self.desk.root}\n"), later[0])
        self.assertEqual(sum("t0001" in x for x in self.posts(sock)), 1)  # nothing said twice, no catch-up

    def test_an_open_request_naming_a_provider_that_is_ready_now_asks_whether_it_is_done(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "m", "effort": "", "base_url": "https://x"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.add_ask("Please fill in mimo's key")
        self.desk.add_ask("Is mimosa a good lane name?")  # names no provider: mimo only as a whole word
        self.assertEqual([a["note"] for a in views.status(self.desk)["asks"]], ["", ""])  # mimo has no key yet
        self.desk.write_key("mimo", "sk-mimo-12345678")
        st = views.status(self.desk)
        self.assertEqual([a["note"] for a in st["asks"]], ["mimo is ready now: done?", ""])
        text = views.status_text(st)
        self.assertIn("  #1: Please fill in mimo's key · mimo is ready now: done?\n", text)
        self.assertIn("  #2: Is mimosa a good lane name?\n", text)
        self.assertEqual([a["closed"] for a in self.desk.asks()], [None, None])  # hansa closes nothing itself
        heard = notify.items_for(self.desk, self.events("ask_ready"), {"key": "k", "session": None})
        self.assertEqual([x["line"] for x in heard], ["mimo is ready now: done? Still open: to-do #1 (Please fill in "
                                                      "mimo's key) (the principal answers in the conversation; "
                                                      "record the outcome: hansa ask --close N \"<outcome>\")"])
        self.desk.close_ask_as_coordinator(1, "principal completed it")
        self.assertEqual(notify.items_for(self.desk, self.events("ask_ready"), {"key": "k", "session": None}), [])

    def test_the_ready_now_line_comes_once_and_again_only_after_the_provider_stopped_being_ready(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "m", "effort": "", "base_url": "https://x"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.add_ask("Please fill in mimo's key")
        self.desk.write_key("mimo", "sk-mimo-12345678")
        self.desk.write_key("mimo", "sk-mimo-87654321")  # saved again: still ready, nothing new
        self.desk.event("provider_checked", provider="mimo", ok=True, detail="")
        self.desk.ready_news()  # as a passing check does
        self.desk.save_settings(self.desk.settings())
        self.assertEqual([e["ids"] for e in self.events("ask_ready")], [[1]])
        self.assertEqual(len(notify.items_for(self.desk, self.events("ask_ready"), {"key": "k", "session": None})), 1)
        self.desk.write_key("mimo", "")  # it stops being ready, then is ready again: said once more
        self.desk.write_key("mimo", "sk-mimo-12345678")
        self.desk.write_key("mimo", "sk-mimo-87654321")
        self.assertEqual([e["ids"] for e in self.events("ask_ready")], [[1], [1]])
        self.desk.close_ask_as_coordinator(1, "principal completed it")
        self.desk.write_key("mimo", "")
        self.desk.write_key("mimo", "sk-mimo-12345678")  # a closed request is not told
        self.assertEqual(len(self.events("ask_ready")), 2)

    def test_a_provider_ready_again_after_its_rest_is_posted_once(self):
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "m", "effort": "", "base_url": "https://x"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-mimo-12345678")
        self.desk.set_provider_state("mimo", cool_until=time.time() + 600, reason="out of quota")
        self.desk.add_ask("mimo hit its limit: please raise it")
        self.assertNotIn("mimo", self.desk.asks()[0]["ready_then"])
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(self.events("ask_ready"), [])  # still resting
        self.desk.set_provider_state("mimo", cool_until=time.time() - 1)  # its rest ran out: no save, no check
        d.tick()
        d.tick()
        self.assertEqual([(e["provider"], e["ids"]) for e in self.events("ask_ready")], [("mimo", [1])])
        heard = notify.items_for(self.desk, self.events("ask_ready"), {"key": "k", "session": None})
        self.assertEqual([x["line"][:45] for x in heard], ["mimo is ready now: done? Still open: to-do #1"])
        Dispatcher(self.desk).tick()  # a server started again: told already, so nothing new
        self.assertEqual(len(self.events("ask_ready")), 1)
        self.desk.set_provider_state("mimo", cool_until=time.time() + 600)  # rests again, then is ready again
        d.tick()
        self.desk.set_provider_state("mimo", cool_until=time.time() - 1)
        d.tick()
        self.assertEqual(len(self.events("ask_ready")), 2)

    def test_a_request_made_while_its_provider_was_ready_gets_no_note(self):
        self.assertIn("claude", views.ready_now(self.desk))
        self.desk.add_ask("claude login please, for the docs lane")
        self.assertIn("claude", self.desk.asks()[0]["ready_then"])
        self.assertEqual([a["note"] for a in views.status(self.desk)["asks"]], [""])
        self.desk.ready_news()
        self.assertEqual(self.events("ask_ready"), [])
        asks = self.desk.asks()  # a request from before hansa recorded what was ready: it cannot tell, so no note
        asks.append({"id": 2, "text": "Please fill in claude's login", "by": "", "created": 0, "closed": None,
                     "answer": ""})
        write_json(self.desk.asks_path, asks)
        self.assertEqual([a["note"] for a in views.status(self.desk)["asks"]], ["", ""])
        self.desk.ready_news()
        self.assertEqual(self.events("ask_ready"), [])
        self.assertIn('a.note ? h("span"', (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text())

    def test_the_helpers_run_on_the_principals_helpers_model_else_on_the_coordinators(self):
        code = Path(__file__).resolve().parent.parent / "hansa" / "agents"
        agents = self.desk.root / ".claude" / "agents"
        shipped = {f.name: f.read_text() for f in code.glob("*.md")}
        self.assertEqual(sorted(shipped), ["operator.md", "reviewer.md", "scout.md"])
        # every desk, new or existing: empty, the coordinator's model, the definitions as hansa ships them
        self.assertEqual(self.desk.settings()["helpers_model"], "")
        self.assertEqual(self.start_coordinator()[0], 0)
        self.assertEqual({n: helper_as_shipped((agents / n).read_text()) for n in shipped}, shipped)
        self.assertFalse(any(x.startswith("model:") for t in shipped.values() for x in t.splitlines()))
        # the principal's value, on the page: the definitions the start put there get it at once (cli.refresh_helpers),
        # and the coordinator's next start writes them the same
        def with_the_helpers_model():
            for name, text in shipped.items():
                with self.subTest(helper=name):
                    given = helper_as_shipped((agents / name).read_text())
                    head = given.split("\n---\n", 1)[0].splitlines()
                    self.assertIn('model: "sonnet"', head)  # in the definition's frontmatter
                    # the rest, efforts, tools and limits among it, as hansa ships it
                    self.assertEqual("\n".join(x for x in given.splitlines() if x != 'model: "sonnet"'),
                                     "\n".join(text.splitlines()))
            self.assertIn("effort: medium", (agents / "scout.md").read_text())
            self.assertIn("effort: high", (agents / "reviewer.md").read_text())
            self.assertIn("effort: medium", (agents / "operator.md").read_text())

        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="sonnet")), self.saved("start", "current"))
        self.assertEqual(self.desk.settings()["helpers_model"], "sonnet")
        with_the_helpers_model()
        exit_code, out, err = self.start_coordinator()
        self.assertEqual(exit_code, 0, err)
        self.assertIn("--model opus", out)  # the coordinator's own model is its own
        with_the_helpers_model()
        # emptied again: back to the coordinator's model, at once and at the next start
        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="")), self.saved("start", "current"))
        self.assertEqual({n: helper_as_shipped((agents / n).read_text()) for n in shipped}, shipped)
        self.assertEqual(self.start_coordinator()[0], 0)
        self.assertEqual({n: helper_as_shipped((agents / n).read_text()) for n in shipped}, shipped)

    def test_the_helpers_model_is_checked_as_the_coordinators_model_is(self):
        for good in ("haiku", "claude-sonnet-5-5", "opus[1m]", "kimi-k2:latest", "vendor/model.v2"):
            with self.subTest(good=good):
                self.assertEqual(self.page_save(lambda s: s.update(helpers_model=good)), self.saved())
        for bad in ("-x", "two words", "a\nb", 5, ["haiku"], "x" * 201, 'q"uote'):  # null: not set (see null test)
            with self.subTest(bad=bad):
                said = self.page_save(lambda s: s.update(helpers_model=bad))
                self.assertFalse(said["ok"])
                self.assertTrue(said["problems"][0].startswith("helpers_model: "), said)
                self.assertEqual(said["problem_details"][0]["values"]["field"], "helpers_model")
        self.assertEqual(self.desk.settings()["helpers_model"], "vendor/model.v2")
        # a value written by hand that the page would refuse: the coordinator does not start, as with its own model
        s = read_json(self.desk.settings_path, {})
        s["helpers_model"] = "-p"
        self.desk.settings_path.write_text(json.dumps(s))
        exit_code, out, err = self.start_coordinator()
        self.assertNotEqual(exit_code, 0)
        self.assertIn("the helpers' model '-p' is not a model name", err)
        self.assertEqual(out, "")

    def test_only_the_principal_sets_the_helpers_model_and_explain_says_where_it_comes_from(self):
        line = next(line for line in self.hansa("explain").splitlines() if line.startswith("helpers ("))
        self.assertIn("helpers (scout, reviewer, operator): the coordinator's model (opus)", line)
        self.assertIn("Both settings are the principal's", line)
        self.assertIn("You cannot change them (hansa ask)", line)
        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="haiku")), self.saved())
        said = self.hansa("explain")
        self.assertIn("helpers (scout, reviewer, operator): haiku, the principal's setting (web page)", said)
        self.assertIn("One call may name another model", said)
        s = self.desk.settings()
        s["helpers_model"] = "opus"
        self.assertEqual(self.desk.save_settings(s, by="coordinator"),
                         ["helpers_model is the principal's, set only on the web page (Settings); ask with hansa ask"])
        self.assertEqual(self.desk.settings()["helpers_model"], "haiku")

    def test_explain_says_the_mod_holds_the_helpers_settings_for_every_subagent(self):
        def line():
            said = " ".join(self.hansa("explain").split())
            return said[said.index("helpers (scout, reviewer, operator): "):]
        blank = line()
        self.assertIn("effort: each helper's own (scout medium, reviewer high, operator medium); other subagents as "
                      "Claude Code starts them.", blank)
        self.assertIn("In a session hansa coordinator or hansa up started, hansa's mod holds both for every subagent "
                      "(these three, general-purpose, Explore, a fork): the effort from the next request after a save, "
                      "the model from the next subagent started.", blank)
        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="haiku", helpers_effort="low")), self.saved())
        both = line()
        self.assertIn("helpers (scout, reviewer, operator): haiku, the principal's setting (web page), for every "
                      "subagent whose Agent call names no model; effort: low, the principal's setting (web page), on "
                      "every subagent's requests, also when its Agent call names another effort.", both)
        self.assertNotIn("other subagents as Claude Code starts them", both)
        self.assertIn("One call may name another model", both)

    def test_nothing_in_the_coordinators_session_refuses_a_model_named_for_one_helper_call(self):
        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="haiku")), self.saved())
        # a switch from the shell that would ignore the definitions' model and refuse one a call names stays out
        exit_code, out, err = self.start_coordinator(CLAUDE_CODE_SUBAGENT_MODEL_FORCE="1")
        self.assertEqual(exit_code, 0, err)
        self.assertIn("force=unset", out)
        # only Claude Code's own helpers are denied, by name; no rule names the Agent tool alone or a model
        argv = out.splitlines()[0].split()
        rules = argv[argv.index("--disallowedTools") + 1:argv.index("--model")]
        self.assertCountEqual([r for r in rules if r.partition("(")[0] in ("Agent", "Task")],
                              ["Agent(general-purpose)", "Agent(Explore)", "Agent(Plan)", "Agent(claude)",
                               "Agent(statusline-setup)", "Agent(claude-code-guide)"])
        settings = json.loads((self.desk.root / ".claude" / "settings.json").read_text())
        self.assertNotIn("availableModels", settings)
        self.assertFalse([r for r in settings["permissions"].get("deny", []) if r.partition("(")[0] in ("Agent", "Task")])
        for role in ("scout", "reviewer", "operator"):
            header = (self.desk.root / ".claude" / "agents" / f"{role}.md").read_text().split("\n---\n", 1)[0]
            self.assertEqual([s for s in header.splitlines() if s.startswith("disallowedTools:")], [HELPER_DENY_LINE])

    def test_coordinator_records_its_start_for_hansa_up_without_a_key_or_its_conversation(self):
        from hansa import up
        tmux = {"server": ["-L", "work"], "session": "main"}
        with unittest.mock.patch.object(up, "record_tmux", return_value=tmux):
            argv, _, said = self.start_with_mod("--clear-daily", "04-09", "--model", "opus", "-c", "--resume", "abc",
                                                "--name", "desk b", env={"ANTHROPIC_API_KEY": "caller-key",
                                                                         "LANG": "C"})
        rec = up.read_coordinator(self.desk)
        self.assertEqual(rec["kind"], "coordinator")
        self.assertEqual(rec["clear_daily"], "04-09")
        self.assertEqual(rec["words"], ["--model", "opus", "--name", "desk b"])
        self.assertEqual(rec["folder"], str(self.desk.root))
        self.assertEqual(rec["tmux"], tmux)
        self.assertEqual(rec["hansa"], up.hansa_command())
        self.assertEqual(rec["session"], {"pid": os.getpid(), "start": hansa.run.proc_start(os.getpid())})
        self.assertEqual(rec["env"]["LANG"], "C")
        self.assertTrue(set(rec["env"]) <= {*up.START_ENV} | {k for k in rec["env"] if k.startswith("LC_")})
        self.assertNotIn("caller-key", json.dumps(rec))
        self.assertNotIn("hansa up will not start", said)
        self.assertIn("--resume", argv)  # claude itself gets the words as given
        self.assertNotIn("conversation", rec)  # -c: a conversation hansa cannot name; hansa up continues as before
        # the conversation it starts with: a new one, or the one --resume names (as hansa up gives it)
        sid = "0b6c2b1e-1111-4222-8333-444455556666"
        for words, conv in (((), None), (("--resume", sid), {"id": sid, "transcript": ""})):
            self.start_with_mod(*words)
            self.assertEqual(up.read_coordinator(self.desk)["conversation"], conv)
        # a word holding a key: nothing recorded, and the start says so
        key = "sk-desk-secret-123456"
        (self.desk.secrets_dir / "claude.key").write_text(key)
        _, _, said = self.start_with_mod("--append-system-prompt", key)
        self.assertIn("hansa up will not start this session again after a restart: a word of its command holds one "
                      "of the desk's keys; nothing was recorded", said)
        self.assertEqual(up.read_coordinator(self.desk)["kind"], "unrecorded")
        self.assertNotIn(key, (self.desk.state_dir / "coordinator-start.json").read_text())

    # -- the coordinator's mod (hansa/plugin.py, hansa/mod/) ------------------------------------------------------
    def test_the_page_key_file_is_made_0600_or_refused_when_another_account_owns_it(self):
        f = self.desk.state_dir / "web-token"
        token = self.desk.web_token()
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        f.chmod(0o644)
        self.assertEqual(self.desk.web_token(), token)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        with unittest.mock.patch.object(account, "uid", return_value=os.getuid() + 4242), \
                self.assertRaises(SystemExit) as said:
            self.desk.web_token()
        self.assertIn("key file", str(said.exception))
        self.assertIn("does not serve the page", str(said.exception))

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    def test_root_takes_only_the_providers_variables_and_a_sound_model_and_effort_from_the_accounts_plan(self):
        self.as_root()

        def plan_says(**over):  # what the account's hansa prints, which the account controls
            plan = {"repos": [str(self.repo.resolve()), "relative"], "model": "opus", "effort": "high",
                    "env": {"ANTHROPIC_BASE_URL": "https://x.invalid", "CLAUDE_CODE_MAX_RETRIES": "8",
                            "CLAUDE_CONFIG_DIR": "/account/claude", "CLAUDE_CODE_SHELL_PREFIX": "/tmp/evil",
                            "CLAUDE_CODE_SHELL": "/tmp/evil", "HOME": "/account"}}
            done = subprocess.CompletedProcess([], 0, json.dumps({**plan, **over}), "")
            return unittest.mock.patch.object(account, "run", lambda *x, **k: done)
        without = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "ANTHROPIC_"))}
        with plan_says(), unittest.mock.patch.dict(os.environ, without, clear=True):
            started = self.coordinator_as_root({})
        env = started["env"]
        self.assertEqual((env["ANTHROPIC_BASE_URL"], env["CLAUDE_CODE_MAX_RETRIES"]), ("https://x.invalid", "8"))
        for dropped in ("CLAUDE_CODE_SHELL_PREFIX", "CLAUDE_CODE_SHELL", "CLAUDE_CONFIG_DIR"):
            self.assertNotIn(dropped, env)
        self.assertNotEqual(env.get("HOME"), "/account")
        self.assertNotIn("relative", started["argv"])
        self.assertEqual(started["argv"][started["argv"].index("--model") + 1], "opus")
        for bad, says in (({"model": "--dangerously-skip-permissions"}, "not a model name"),
                          ({"model": "opus x"}, "not a model name"), ({"model": ""}, "not a model name"),
                          ({"effort": "--yolo"}, "is not one of")):
            with plan_says(**bad), self.assertRaises(SystemExit) as e:
                self.coordinator_as_root({})  # it would record the claude it became; it stops before
            self.assertIn(says, str(e.exception.code))
        with plan_says(model="claude-opus-4-5[1m]", effort=""):
            argv = self.coordinator_as_root({})["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-4-5[1m]")
        self.assertNotIn("--effort", argv)

    def test_a_new_desks_claude_provider_and_coordinator_run_on_opus(self):
        with contextlib.redirect_stdout(io.StringIO()):
            main(["init", str(self.tmp / "new-desk")])
        desk = Desk.find(str(self.tmp / "new-desk"))
        s = desk.settings()
        self.assertEqual((s["providers"]["claude"]["model"], s["coordinator"]["model"]), ("opus", "opus"))
        self.assertEqual(s["coordinator"]["effort"], "max")
        self.assertEqual(json.loads(desk.settings_path.read_text())["coordinator"]["effort"], "max")
        self.assertEqual(public_settings(desk)["settings"]["coordinator"]["effort"], "max")

    def test_login_advice_on_a_linux_server_gives_the_form_to_run_from_root(self):
        self.desk.set_provider_state("claude", cool_until=time.time() + 60, reason="not logged in (Please run /login)")
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = "/home/hansa/.claude"
        me = account.name_of(os.getuid())
        with unittest.mock.patch.object(account, "LINUX", True):
            prob = provider_problem(self.desk, s, "claude")
            self.assertIn(f"from root: `runuser -u {me} -- env CLAUDE_CONFIG_DIR=/home/hansa/.claude claude`", prob)
            s["providers"]["claude"]["config_dir"] = ""
            self.assertIn(f"from root: `runuser -u {me} -- claude`", provider_problem(self.desk, s, "claude"))
        with unittest.mock.patch.object(account, "LINUX", False):
            self.assertNotIn("runuser", provider_problem(self.desk, s, "claude"))  # not on macOS

    def test_the_provider_check_runs_the_way_workers_do(self):
        from hansa import run
        seen = {}

        def answer(argv, **kwargs):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK",
                                                                     "modelUsage": {"claude-x": {}}}), "")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        self.assertIn("--strict-mcp-config", seen["argv"])
        self.assertIn(str(self.desk.root / "CLAUDE.md"),
                      json.loads(seen["argv"][seen["argv"].index("--settings") + 1])["claudeMdExcludes"])

    def test_ping_reports_invalid_hansa_claude_as_a_failed_check(self):
        self.assertFalse((self.desk.state_dir / "serve-start.json").exists())
        for given, words in self.invalid_claude_overrides():
            with self.subTest(given=given):
                why = self.claude_refusal(given, words)
                self.assertEqual(self.hansa("ping", "claude").strip(), f"claude: NOT ok - {why}")
                saved = self.desk.provider_state()["claude"]["check"]
                self.assertFalse(saved["ok"])
                self.assertEqual(saved["detail"], why)

    def test_page_provider_check_keeps_translated_detail_after_reload(self):
        detail = "claude was not found; install Claude Code or set HANSA_CLAUDE"
        with unittest.mock.patch("hansa.run_providers.claude_bin", side_effect=RuntimeError(detail)):
            reply = self.page_post("/api/check", {"provider": "claude"})
        reloaded = Desk(self.desk.root)
        saved = reloaded.provider_state()["claude"]["check"]
        self.assertEqual(saved, reply)
        self.assertEqual(saved["detail_message"]["code"], "claude_missing")
        status = views.status(reloaded)
        self.assertEqual(next(p["check"] for p in status["providers"] if p["name"] == "claude"), reply)
        for language, words in (("en", detail), ("zh-CN", "找不到 claude")):
            with self.subTest(language=language):
                page = self.message_page(status=status, check=reply, language=language)
                for where in ("check", "status"):
                    self.assertIn(words, page[where])
                    self.assertIn("HANSA_CLAUDE", page[where])
                    if language == "zh-CN":
                        self.assertNotIn(detail, page[where])

    def test_page_provider_check_messages_for_checks_that_cannot_start(self):
        settings = self.desk.settings()
        settings["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": ""}
        self.assertEqual(self.desk.save_settings(settings), [])
        for name, code, detail in (("absent", "missing_provider", "not in settings"),
                                   ("mimo", "no_endpoint", "no endpoint address"),
                                   ("mimo", "no_key", "no key")):
            with self.subTest(code=code):
                reply = self.page_post("/api/check", {"provider": name})
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["detail"], detail)
                self.assertEqual(reply["detail_message"], {"code": code, "values": {}, "text": detail})
                self.assertNotIn("check", self.desk.provider_state().get(name, {}))
            settings["providers"]["mimo"]["base_url"] = "https://example.invalid"
            if code == "no_endpoint":
                self.assertEqual(self.desk.save_settings(settings), [])

    def test_the_ping_gives_its_run_no_tools(self):
        self.assertTrue(self.ping_on("mimo-x")["ok"])
        self.assertIn("--tools", self.argv)
        self.assertEqual(self.argv[self.argv.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", self.argv)  # its other options stay

    def test_ping_says_it_ended_the_lost_login_rest(self):
        self.ping_ends_rest("login", "not logged in (Please run /login)", "lost login")

    def test_ping_says_it_ended_the_unknown_model_rest(self):
        self.ping_ends_rest("model", "unknown model", "unknown model")

    def test_ping_says_the_credit_rest_stays(self):
        from hansa import run
        run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", "credit balance too low")
        before = self.desk.provider_state()["claude"]["credit_since"]
        tid = self.desk.new_task("Wait for credit")
        out = self.hansa("ping", "claude")
        self.assertIn("claude: ok - fake-model", out.splitlines()[0])
        for part in ("credit rest stays", "principal", "confirm a top-up", "page", "save a new key"):
            self.assertIn(part, out)
        self.assertNotIn("ended", out)
        st = self.desk.provider_state()["claude"]
        self.assertEqual(st["check"]["rest_kept"], "credit")
        self.assertNotIn("rest_ended", st["check"])
        self.assertEqual(st["credit_since"], before)
        self.assertIn("topped up", provider_problem(self.desk, self.desk.settings(), "claude"))
        Dispatcher(self.desk).tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")

    def test_credit_ping_keeps_the_pages_ok_result_and_rest_notice(self):
        from hansa import run
        run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", "credit balance too low")
        reply = run.check_provider(self.desk, "claude")
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["rest_kept"], "credit")
        self.assertEqual(reply, self.desk.provider_state()["claude"]["check"])
        page = self.message_page(language="en", check=reply)
        for part in ("Ping", "OK", "fake-model"):
            self.assertIn(part, page["check"])
        self.assertNotIn("rest", page["check"])
        for part in ("rests", "principal", "topped up", "Topped up"):
            self.assertIn(part, page["providers"])

    def test_ping_without_an_answer_keeps_its_output_and_rest(self):
        from hansa import run
        for kind, why in (("quota", "usage limit"), ("login", "not logged in (Please run /login)"),
                          ("model", "unknown model"), ("credit", "credit balance too low")):
            with self.subTest(kind=kind):
                run.rest_provider(self.desk, self.desk.settings(), "claude", kind, why)
                before = provider_problem(self.desk, self.desk.settings(), "claude")
                with unittest.mock.patch.object(run.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 90)):
                    out = self.hansa("ping", "claude")
                self.assertEqual(len(out.splitlines()), 1)
                for part in ("claude: NOT ok", "no answer", "90s"):
                    self.assertIn(part, out)
                check = self.desk.provider_state()["claude"]["check"]
                self.assertNotIn("rest_ended", check)
                self.assertNotIn("rest_kept", check)
                self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), before)

    def test_ping_does_not_claim_to_end_an_expired_rest(self):
        from hansa import run
        for kind, why in (("quota", "usage limit"), ("login", "not logged in (Please run /login)")):
            with self.subTest(kind=kind):
                run.rest_provider(self.desk, self.desk.settings(), "claude", kind, why)
                self.desk.set_provider_state("claude", cool_until=time.time() - 60)
                self.assertEqual(self.hansa("ping", "claude"), "claude: ok - fake-model\n")
                self.assertNotIn("rest_ended", self.desk.provider_state()["claude"]["check"])

    def test_ping_runs_the_program_the_serve_start_recorded_not_this_shells(self):
        self.ping_provider()
        failing = self.tmp / "shell-claude"
        failing.write_text("#!/bin/sh\necho 'not logged in'\n")
        failing.chmod(0o755)
        os.environ["HANSA_CLAUDE"] = str(failing)
        self.record_start_with(self.tmp / "claude")  # the desk's fake, which answers OK
        lines = self.hansa("ping", "mimo").splitlines()
        self.assertEqual(lines[-1], "mimo: ok - fake-model")
        self.assertIn(str(self.tmp / "claude"), lines[0])
        self.assertIn(str(failing), lines[0])

    def test_ping_without_a_start_record_uses_this_shells_program_and_says_nothing_else(self):
        self.ping_provider()
        self.assertEqual(self.hansa("ping", "mimo"), "mimo: ok - fake-model\n")

    def test_ping_with_a_start_record_of_this_shells_program_says_nothing_else(self):
        self.ping_provider()
        self.record_start_with(self.tmp / "claude")  # setUp's HANSA_CLAUDE names it too
        self.assertEqual(self.hansa("ping", "mimo"), "mimo: ok - fake-model\n")

    def test_ping_with_a_start_record_that_keeps_no_environment_uses_this_shells_program(self):
        self.ping_provider()
        write_json(self.desk.state_dir / "serve-start.json", {"options": {}})
        self.assertEqual(self.hansa("ping", "mimo"), "mimo: ok - fake-model\n")

    def test_a_ping_stopped_at_the_turn_limit_after_an_answer_is_ok(self):
        r = self.ping_on("tool-first")
        self.assertEqual((r["ok"], r["detail"]), (True, "tool-first: answered, but stopped at the turn limit"))
        self.assertEqual(self.desk.provider_state()["mimo"]["check"]["detail"], r["detail"])
        self.assertEqual(self.hansa("ping", "mimo").strip(), "mimo: ok - tool-first: answered, but stopped at the turn limit")

    def test_a_ping_stopped_at_the_turn_limit_with_a_429_is_not_ok_and_rests(self):
        r = self.ping_on("tool-first-429")
        self.assertEqual((r["ok"], r["detail"]), (False, "out of quota (HTTP 429)"))
        st = self.desk.provider_state()["mimo"]
        self.assertGreater(st["cool_until"], time.time())
        self.assertEqual(st["reason"], "out of quota (HTTP 429)")

    def test_a_ping_with_an_api_error_is_not_ok(self):
        r = self.ping_on("api-error")
        self.assertFalse(r["ok"])
        self.assertNotIn("answered", r["detail"])
        self.assertIn("NOT ok", self.hansa("ping", "mimo"))

    def test_ping_uses_the_same_request_and_keeps_old_provider_records(self):
        from hansa import run
        with unittest.mock.patch.object(run.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps({"type": "result", "result": "OK"}), "")) as request:
            self.assertIn("claude: ok", self.hansa("ping", "claude"))
        self.assertEqual(request.call_count, 1)
        self.assertIn("check", self.desk.provider_state()["claude"])
        self.assertEqual(len(self.events("provider_checked")), 1)
        self.assertNotIn("last ping:", self.hansa("status"))
        self.assertIn("last ping:", self.hansa("explain", "provider", "claude"))

    def test_lane_add_refuses_a_repository_overlapping_an_existing_write_entry(self):
        repo, paths = self.write_repository_relations()
        original = self.desk.settings()
        for i, path in enumerate(paths):
            with self.subTest(path=path):
                s = json.loads(json.dumps(original))
                s["lanes"]["a"]["write"] = [str(path)]
                write_json(self.desk.settings_path, s)
                before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
                name = f"c{i}"
                with self.assertRaises(SystemExit) as e:
                    self.hansa("lane", "add", name, "--repo", str(repo))
                for word in ("nothing was changed", "lane a", str(path), f"lane {name}'s repository"):
                    self.assertIn(word, str(e.exception.code))
                self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)
                self.assertFalse((self.desk.lanes_dir / name).exists())

    def test_a_worker_on_a_key_provider_cannot_read_another_providers_claude_code_folder(self):
        from hansa import run
        seen, cc = self.tmp / "argv.jsonl", self.tmp / "logins" / "cc"
        cc.mkdir(parents=True)
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(cc)  # the subscription's login and session records
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        s["lanes"]["a"].update(providers=["mimo"], setup="true", check="true", env={"FAKE_SHOW_ARGV": str(seen)})
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-other-company-01")
        config = self.desk.state_dir / "claude-mimo"
        (config / "projects" / "fixture-project").mkdir(parents=True)
        (config / "settings.json").write_text("{}\n")
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["provider"]), ("done", "mimo"), m)
        argv = json.loads(seen.read_text().splitlines()[-1])
        worker = self.sandbox_of(argv)["filesystem"]["denyRead"]
        setup, check = [c["settings"]["filesystem"]["denyRead"] for c in self.srt_calls()]
        for deny in (worker, setup, check):
            self.assertIn(str(cc), deny)  # not the provider this run uses
            self.assertIn(str(Path.home() / ".claude"), deny)  # the machine owner's, whatever the providers use
            self.assertIn(str(config), deny)  # its own commands still cannot read its config
        rules = self.denied_by(argv)
        sid = argv[argv.index("--session-id") + 1]
        for path in (cc / "settings.json", config / "settings.json", self.desk.state_dir / "runs" / "later" / "run.json"):
            self.assertTrue(self.read_ruled(rules, path), path)
        project = config / "projects" / "fixture-project"
        for path in run.full_paths([project / f"{sid}.jsonl", project / "older" / "subagents" / "agent-1.jsonl"]):
            self.assertTrue(self.read_ruled(rules, path), path)
        with tempfile.NamedTemporaryFile(dir=self.desk.state_dir, prefix="new-sibling-") as late:
            for path in run.full_paths([project / sid / "tool-results" / "output.txt", late.name]):
                self.assertFalse(self.read_ruled(rules, path), path)
        self.assertIn(f"Read(//{str(config).lstrip('/')}/projects/*/*.jsonl)", rules)

    def test_more_logins_and_keys_are_kept_from_workers_and_the_macos_ones_only_on_macos(self):
        from hansa import run
        from hansa.desk import account_home
        home, p = Path(account_home()), self.desk.settings()["providers"]["claude"]
        everywhere = (".ssh", ".tsh", ".tbot", ".codex", ".gemini", ".cursor", ".grok", ".config/gcloud", ".azure", ".oci",
                      ".git-credentials", ".config/git/credentials", ".cargo/credentials", ".cargo/credentials.toml",
                      ".gem/credentials", ".config/hub", ".config/glab-cli", ".terraform.d", ".vault-token",
                      ".password-store", ".local/share/keyrings", ".config/op", ".mozilla", ".config/google-chrome",
                      ".config/chromium", ".bash_history", ".zsh_history", ".python_history", ".psql_history")
        mac = ("Library/Keychains", "Library/Cookies", "Library/Application Support/Claude",
               "Library/Application Support/Google/Chrome", "Library/Application Support/Chromium",
               "Library/Application Support/BraveSoftware", "Library/Application Support/Microsoft Edge",
               "Library/Application Support/Arc", "Library/Application Support/Firefox", "Library/Safari",
               "Library/Messages", "Library/Mail")
        for system in ("linux", "darwin"):
            with unittest.mock.patch.object(sys, "platform", system):
                lane = self.desk.settings()["lanes"]["a"]
                deny = run.lane_sandbox(self.desk, lane, "claude", p, self.repo)[1]["denyRead"]
                srt = run.srt_settings(self.desk, lane, "claude", p, self.repo, str(self.tmp / "t"))["filesystem"]["denyRead"]
            self.assertEqual(deny, srt)  # a setup's and a check's, as a worker's
            for f in everywhere:
                self.assertIn(str(home / f), deny, (system, f))
            for f in mac:
                (self.assertIn if system == "darwin" else self.assertNotIn)(str(home / f), deny, (system, f))
            # nothing a build or test tool reads
            for f in (".gitconfig", ".m2", ".gradle", ".cargo", ".cargo/config.toml", ".npm", ".cache", ".config", "Library"):
                self.assertNotIn(str(home / f), deny, (system, f))
        # the write list and the coordinator's read list refuse the new names, as they did the old
        for f in (".tsh", ".cargo/credentials.toml", ".cargo", ".config/gcloud/x"):
            self.assertIn("a login or key that workers may not read", write_problems([str(home / f)])[0], f)
        self.assertEqual(write_problems([str(home / "hansa-cache" / "a" / "cargo"), str(home / "work" / "m2")]), [])
        # the coordinator's Read tool is denied them too, but no Claude Code folder: its memory lives in one
        # Its tool rules follow the session's HOME; workers and write lists above follow account_home().
        session_home = Path.home()
        r = self.echo_coordinator()
        self.assertEqual(r.returncode, 0, r.stderr)
        denied = r.stdout.split("--disallowedTools")[1].split("--model")[0]
        for f in (".ssh", ".tsh", ".config/gcloud"):
            self.assertIn(f"Read(//{str(session_home / f).lstrip('/')}/**)", denied)
        self.assertIn(f"Read(//{str(session_home / '.git-credentials').lstrip('/')})", denied)  # a file, by its own path
        (self.assertIn if sys.platform == "darwin" else self.assertNotIn)(
            f"Read(//{str(session_home / 'Library/Keychains').lstrip('/')}/**)", denied)
        self.assertNotIn(f"Read(//{str(session_home / '.claude').lstrip('/')}/**)", denied)
        told = self.hansa("explain", "lane", "a")
        self.assertIn("may not read", told)
        self.assertNotIn("~/.tsh", told)  # the built-in list as a count, and where the whole of it is
        self.assertRegex(told, r"\(built in\): \d+ names.* \(the whole list: hansa explain lane a --all\)")
        self.assertIn("~/.tsh", self.hansa("explain", "lane", "a", "--all"))

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_a_restart_tries_each_held_lanes_sandbox_again_and_clears_or_renews_the_hold(self):
        from hansa import run
        self.assertEqual(self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))["state"], "done")
        stale = {"why": "the sandbox could not start: from earlier code", "part": "", "kind": "worker", "at": 1}
        held = self.desk.state_dir / run.SANDBOX_HELD
        run.write_json(held, {"lanes": {"a": stale}, "told": ["the sandbox could not start: from earlier code"]})
        self.assertIn("from earlier code", views.status_text(views.status(self.desk)))
        run.SANDBOX_TRIES.clear()  # a restart on fixed code, with no task queued in the lane: the try passes
        Dispatcher(self.desk).tick()
        self.assertEqual(run.sandbox_held(self.desk), {})
        shown = views.status_text(views.status(self.desk))
        self.assertNotIn("UNABLE TO RUN", shown)
        self.assertNotIn("from earlier code", shown)
        # a try that fails keeps the hold, with the new reason, on the record and on the held task
        run.write_json(held, {"lanes": {"a": stale}})
        tid = self.desk.new_task("Add hello.txt again")
        self.desk.update(tid, held={**stale, "lane": "a"}, error=stale["why"])
        self.refusing_srt("settings['filesystem']['denyRead']")
        run.SANDBOX_TRIES.clear()
        Dispatcher(self.desk).tick()
        h = run.sandbox_held(self.desk)["a"]["work"]
        self.assertEqual(h["part"], "the deny-read list")
        self.assertIn("sandbox-exec: sandbox_apply: Invalid argument", h["why"])
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertEqual(self.desk.meta(tid)["held"]["part"], "the deny-read list")
        shown = views.status_text(views.status(self.desk))
        self.assertIn("UNABLE TO RUN", shown)
        self.assertIn("this holds its workers and verifiers", shown)  # a worker's refusal holds them, and says so
        self.assertNotIn("from earlier code", shown)
        self.desk.update(tid, state="cancelled")

    def test_provider_checks_run_outside_the_sandbox(self):
        from hansa import run
        seen = {}

        def answer(argv, **kwargs):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        self.assertIsNone(self.sandbox_of(seen["argv"]))

    def test_check_result_survives_a_server_restart(self):
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "sleep 0.5; exit 0"
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        why = processes_refused()
        if why:  # a tick looks for a check an earlier server may have started (Dispatcher.check) before it starts one
            skip_in_sandbox(self, why, *NEED_PROCESSES)
        d, end = Dispatcher(self.desk), time.time() + 20
        while not self.desk.meta(tid).get("check_started") and time.time() < end:
            d.tick()
            time.sleep(0.05)
        d.procs[tid].wait()  # the old server is gone; its check still wrote the exit code
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True), m)

    def test_every_shape_is_blocked_on_a_restart_in_the_resume_and_in_the_continuation(self):
        d = Dispatcher(self.desk)
        for how in ("restart", "resume", "wrapup"):
            for name, shape in self.SAFETY_SHAPES:
                with self.subTest(how=how, shape=name):
                    m, mark, parent = self.blocked_run(d, "work", how, shape)
                    self.assert_blocked(m, mark, how, parent, shape)

    def test_the_lanes_next_task_clears_what_a_blocked_run_left_without_keeping_it(self):
        d = Dispatcher(self.desk)
        m, mark, _ = self.blocked_run(d, "work", "start", self.SAFETY_SHAPES[0][1])
        wt = self.desk.worktrees_dir / "a"
        (wt / f"left-{mark}.txt").write_text(f"left {mark}\n")  # as if hansa could not clear it then
        n = self.settle(d, self.desk.new_task("Add hello.txt"))
        self.assertEqual((n["state"], n.get("leftovers")), ("done", None), n)
        self.assertFalse((wt / f"left-{mark}.txt").exists())
        self.assert_no_git_trace(mark, m["id"])

    def test_old_records_of_refused_runs_are_read_and_do_not_skip_providers(self):
        from hansa import run
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, attempts=[{"provider": "claude", "at": time.time(), "error": "claude: refused the "
                                         "request (content_filter)", "kind": "refused"}],
                         inherited_refusals={"claude": "t9999"})
        self.assertEqual(run.tries_used(self.desk.meta(tid)["attempts"]), 1)
        self.assertIn("earlier try on claude", self.hansa("show", tid))
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["provider"]), ("done", "claude"), m)
        tid = self.hansa("retry", tid, "Carry on").split()[0]
        self.assertNotIn("inherited_refusals", self.desk.meta(tid))

    def test_retry_records_queued_cancel_restores_parent(self):
        from hansa import after, goals
        self.hansa("goal", "add", "Keep earlier work")
        for state in ("done", "failed", "cancelled"):
            with self.subTest(state=state):
                first = self.desk.new_task("Add hello.txt", lane="a", goal="g1")
                self.settle(Dispatcher(self.desk), first)
                self.desk.update(first, state=state)
                before = self.desk.meta(first)
                follow = self.hansa("retry", first, "wrong note").split()[0]
                dependent = self.hansa("add", "Needs the change", "--lane", "a", "--after", first).split()[0]
                reply = self.hansa("cancel", follow)
                restored = self.desk.meta(first)
                self.assertEqual(restored["state"], state)
                self.assertFalse(restored.get("replaced_by"))
                for field in ("head", "base", "check", "finished", "files"):
                    self.assertEqual(restored.get(field), before.get(field))
                for word in (follow, "cancelled", first, "restored", "waiting for review" if state == "done" else state):
                    self.assertIn(word, reply)
                self.assertIn(first, [m["id"] for m in goals.latest_tasks(self.desk.tasks(), "g1")])
                [waiting] = after.pending(self.desk.meta(dependent), self.desk.tasks())
                self.assertEqual(waiting["latest"], first)
                count = len(self.desk.tasks())
                refused = self.refused("retry", follow, "right note")
                self.assertIn(f"hansa retry {first}", refused)
                self.assertEqual(len(self.desk.tasks()), count)
                if state == "done":
                    self.assertIn(first, [m["id"] for m in views.status(self.desk)["review"]])
                    self.assertIn("merged into main", self.hansa("merge", first))
                else:
                    next_ = self.hansa("retry", first, "right note").split()[0]
                    self.assertEqual(self.desk.meta(next_)["start_from"], before["head"])
                    self.hansa("cancel", next_)
                self.hansa("cancel", dependent)

    def test_retry_lane_carries_the_same_text_effort_and_model(self):
        self.hansa("lane", "add", "b", "--like", "a")
        tid = self.desk.new_task("Original task", lane="a", effort="high", model="earlier-model")
        self.ended(tid, "failed", "Earlier report", "does not hold", "Verification report")
        self.desk.update(tid, check={"command": "check-it", "ok": True})
        for effort in ((), ("--effort", "low")):
            with self.subTest(effort=effort):
                # Two retries of identical input: only their queued lane differs.
                own = self.hansa("retry", tid, *effort, "the same note").split()[0]
                self.desk.update(tid, state="failed")
                other = self.hansa("retry", tid, "--lane", "b", *effort, "the same note").split()[0]
                texts, tokens = [], []
                for t in (own, other):
                    # each quote of a report has its own random token; the texts are the same apart from them
                    text = (self.desk.tasks_dir / t / "task.md").read_text()
                    found = re.findall(r"^BEGIN REPORT (.*)$", text, re.M)
                    self.assertEqual(len(found), 2, text)  # the earlier worker's report and the verification's
                    for i, token in enumerate(found):
                        self.assertRegex(token, r"\A[0-9a-f]{16}\Z")
                        text = text.replace(token, f"<token {i}>")
                    texts.append(text)
                    tokens += found
                self.assertEqual(texts[0], texts[1])
                self.assertEqual(len(set(tokens)), 4)  # no token is used twice
                for field, expected in (("effort", "low" if effort else "high"), ("model", "earlier-model"),
                                        ):
                    self.assertEqual(self.desk.meta(own)[field], expected)
                    self.assertEqual(self.desk.meta(other)[field], expected)
                self.desk.update(tid, state="failed")

    def test_retry_model_overrides_parent_and_prints_add_note(self):
        self.hansa("lane", "add", "b", "--like", "a")
        s = self.desk.settings()
        s["providers"]["spare"] = {"kind": "compatible", "model": "provider-model", "effort": "",
                                    "base_url": "https://example.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("spare", "sk-test-01")
        for provider, lane in (("claude", "a"), ("spare", "b")):
            with self.subTest(provider=provider, lane=lane):
                self.hansa("lane", "set", lane, "providers", provider)
                added = self.hansa("add", "Add hello.txt", "--lane", lane, "--model", "sonnet")
                reference = self.desk.tasks()[-1]["id"]
                self.hansa("cancel", reference)
                parent = self.desk.new_task("Add hello.txt", lane="a", model="earlier-model")
                self.desk.update(parent, state="failed")
                said = self.hansa("retry", parent, "Add the file", "--lane", lane, "--model", "sonnet")
                tid = self.desk.tasks()[-1]["id"]
                self.assertIn(f"{tid} queued as a follow-up to {parent}", said)
                note = next(line for line in added.splitlines() if line.startswith("note: --model"))
                self.assertIn(note, said.splitlines())
                self.assertEqual(self.desk.meta(tid)["model"], self.desk.meta(reference)["model"])
                m = self.settle(Dispatcher(self.desk), tid)
                self.assertEqual(m["state"], "done", m)
                self.assertEqual(m["model_asked"], "sonnet" if provider == "claude" else "provider-model")
                self.assertEqual(self.desk.meta(parent)["model"], "earlier-model")

    def test_a_restarted_server_keeps_the_continuations_deadline_and_never_continues_twice(self):
        from hansa import run

        def restart(d, tid):  # a new server, which did not start the continuation, takes it over
            wu = self.desk.meta(tid)["wrap_up"]
            self.desk.update(tid, wrap_up={**wu, "at": wu["at"] - 60 * run.WRAP_UP_MIN - 5})
            new, old = Dispatcher(self.desk), d.procs[tid]
            # the old server's child, once stopped, is reaped by the system, as a real restart leaves it
            return types.SimpleNamespace(tick=lambda: (new.tick(), old.poll()))
        m, calls = self.ceiling_run(env={"FAKE_RESUME_HANG": str(self.tmp / "hang")}, during=restart)
        self.assertEqual(len(calls), 1)
        self.assertEqual(m["state"], "failed", m)
        self.assertIn("not written in the", m["error"])
        self.assertFalse(run.alive(m.get("pid")))

    @probe_minutes(0)
    def test_a_restarted_try_claude_code_cannot_go_on_with_starts_again_once_anew(self):
        from hansa import run
        self.restart_lane("econnreset", {"FAKE_FORK_LOST": "gone"})
        tid = self.desk.new_task("Fix the badge")
        m = self.through(tid)
        self.assertEqual(m["state"], "done", m)
        first, lost, fresh = self.workers()
        self.assertEqual(lost[lost.index("--resume") + 1], first[first.index("--session-id") + 1])
        self.assertNotIn("--resume", fresh)
        self.assertEqual([a["kind"] for a in m["attempts"]], ["network", "conversation"])
        self.assertEqual(run.tries_used(m["attempts"]), 1)  # the dropped connection's, as before; none for this
        self.assertIn(f"conversation of task {tid}'s last try", m["conversation"]["new"])
        self.assertIn(f"conversation: a new one, as Claude Code could not go on in the conversation of task {tid}'s "
                      "last try", views.show_text(self.desk, tid))
        # it starts from where the try that could not go on started: what the cut-off try had left
        self.assertEqual(m["run_start"]["source"], "earlier run's commit")
        self.assertEqual(m["run_start"]["commit"], m["attempts"][1]["run_start"]["commit"])
        self.assertNotEqual(m["run_start"]["commit"], m["base"])
        self.assertEqual(m["usage"]["mimo-x"]["in"], 300)

    def test_read_bounded_drops_a_margin_so_no_part_of_a_key_survives_a_cut(self):
        from hansa import run
        key = b"sk-registry-0123456789abcdef"
        self.desk.secrets_dir.mkdir(parents=True, exist_ok=True)
        (self.desk.secrets_dir / "registry.key").write_bytes(key)
        half, log = 8192, self.tmp / "bounded.log"
        # Keys straddle both cuts in a line with no newline; redaction alone cannot remove their fragments.
        body = b"x" * (half - 10) + key + b"y" * (3 * half) + key + b"z" * (half - 10)
        for first, last in ((b"", b""), (b"x\n", b""), (b"", b"\nz"), (b"x\n", b"\nz")):
            with self.subTest(first=first, last=last):
                log.write_bytes(first + body + last)
                text = self.desk.redact(run.read_bounded(log, half, half))
                kept = re.sub(r"\n\[hansa: [^\]]*\]\n", "", text)
                self.assertLessEqual(set(kept), set("xyz\n"), "a part of the key is left")
                self.assertIn("bytes left out here", text)
                self.assertLess(len(text), 2 * half + 300)
                if not first or not last:
                    self.assertIn(f"with {run.OUTPUT_MARGIN} bytes on each side of a cut inside a line", text)
        big = self.tmp / "big.log"  # what publish reads of a log hansa did not write itself is bounded too
        with open(big, "wb") as f:
            f.write(b"first line\n")
            f.truncate(2 ** 30)
            f.seek(0, 2)
            f.write(b"\nlast line\n")
        text = run.read_bounded(big, 2 ** 20, 2 ** 20)
        self.assertLess(len(text), 2 ** 21 + 200)
        self.assertTrue(text.startswith("first line\n") and text.endswith("\nlast line\n"))

    def test_queue_time_verification_restart_and_pause_queue_exactly_one_child(self):
        _, tid = self.queue_time_gap()
        self.desk.pause("paused desk")
        for _ in range(2):
            Dispatcher(self.desk).tick()
        [child] = [m for m in self.desk.tasks() if m.get("parent") == tid]
        self.assertEqual((child["state"], self.desk.meta(tid)["verify"]), ("queued", child["id"]))
        self.assertEqual(self.queue_time_items(tid), [])

    def test_queue_time_verification_restart_recovers_a_child_without_its_parent_pointer(self):
        _, tid = self.queue_time_gap()
        self.desk.pause("hold starts")
        update = self.desk.update
        def lose_pointer(task, **fields):
            if task == tid and "verify" in fields:
                raise OSError("server stopped before the pointer write")
            return update(task, **fields)
        with unittest.mock.patch.object(self.desk, "update", side_effect=lose_pointer), self.assertRaises(OSError):
            Dispatcher(self.desk).tick()
        self.assertNotIn("verify", self.desk.meta(tid))
        Dispatcher(self.desk).tick()
        children = [m for m in self.desk.tasks() if m.get("parent") == tid]
        self.assertEqual(len(children), 1)
        self.assertEqual(self.desk.meta(tid)["verify"], children[0]["id"])

    def test_verify_lane_remove_cleans_every_list_and_unset_restores_work(self):
        self.hansa("lane", "add", "b", "--like", "a")
        self.add_verify_lane("v1", "a", "b")
        self.add_verify_lane("v2")
        out = self.hansa("lane", "remove", "a")
        for lane in ("v1", "v2"):
            self.assertNotIn("a", self.desk.settings()["lanes"][lane].get("verify_for", []))
            self.assertIn(f"lane a removed from lane {lane}'s verify_for", out)
        self.assertEqual(self.desk.settings()["lanes"]["v1"]["verify_for"], ["b"])
        self.assertNotIn("verify_for", self.desk.settings()["lanes"]["v2"])
        self.hansa("add", "work", "--lane", "v2")
        self.hansa("lane", "set", "v1", "verify_for", "none")
        self.assertNotIn("verify_for", self.desk.settings()["lanes"]["v1"])
        self.hansa("add", "work", "--lane", "v1")

    def test_verify_lane_resting_providers_leave_verification_waiting_there(self):
        d, tid = self.verify_lane_task()
        self.add_verify_lane()
        self.desk.set_provider_state("claude", cool_until=now() + 600, reason="taking a rest")
        out = self.hansa("verify", tid)
        vid = self.desk.meta(tid)["verify"]
        d.tick()
        self.assertEqual((self.desk.meta(vid)["lane"], self.desk.meta(vid)["state"]), ("v1", "queued"))
        self.assertIn(f"{vid} waits: lane v1 has no provider ready (claude: resting", out)
        self.assertIn("taking a rest", out)
        self.assertIn("lane v1 has no provider ready (claude: resting", self.hansa("status"))

    def test_add_after_restart_preserves_wait_and_leaves_concurrency_free(self):
        first = self.desk.new_task("Earlier", lane="a")
        self.assertEqual(self.settle(Dispatcher(self.desk), first)["state"], "done")
        tid = self.hansa("add", "Waiting", "--lane", "a", "--after", first).split()[0]
        Dispatcher(self.desk).tick()
        self.desk = Desk(self.desk.root)
        # This is behind the waiting task, on the same lane and the only concurrency slot.
        free = self.hansa("add", "Independent", "--lane", "a").split()[0]
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, free)["state"], "done")
        self.assertEqual(self.desk.meta(tid)["after"], [first])
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.hansa("merge", first)
        self.assertEqual(self.settle(d, tid)["state"], "done")

    def test_add_after_notice_save_failure_does_not_duplicate_after_restart(self):
        first = self.desk.new_task("Earlier", lane="a")
        self.desk.update(first, state="failed")
        tid = self.hansa("add", "Waiting", "--lane", "a", "--after", first).split()[0]
        with partial_write(self.desk.tasks_dir / tid / "meta.json") as hit, self.assertRaises(OSError):
            Dispatcher(self.desk).tick()
        self.assertTrue(hit)
        self.assertEqual(len(self.events("task_after_held")), 1)
        Dispatcher(Desk(self.desk.root)).tick()
        self.assertEqual(len(self.events("task_after_held")), 1)
        self.assertEqual(self.desk.meta(tid)["after_notified"], [[first, first]])

    def test_add_retry_and_verify_say_when_no_provider_of_the_lane_can_start_the_task(self):
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        d = Dispatcher(self.desk)
        tid = self.settle(d, self.desk.new_task("Add hello.txt"))["id"]
        out = self.hansa("add", "Ready at once")
        self.assertNotIn("waits", out)  # claude is ready
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": ""}
        s["lanes"]["b"] = {**json.loads(json.dumps(s["lanes"]["a"])), "providers": ["claude"]}
        s["lanes"]["a"]["providers"] = ["mimo"]
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertNotIn("waits", self.hansa("add", "On lane b", "--lane", "b"))
        for args in (["add", "Waits on lane a", "--lane", "a"], ["verify", tid], ["retry", tid, "again"]):
            out = self.hansa(*args)
            new = max(m["id"] for m in self.desk.tasks())
            why = waiting_reason(self.desk, self.desk.settings(), self.desk.meta(new), set())
            self.assertIn(f"\n{new} waits: lane a has no provider ready (mimo: no endpoint address", out)
            self.assertIn(f"{new} waits: {why}\n", out)
            self.assertIn(f"waiting: {why}", views.status_text(views.status(self.desk)))  # in the same words

    def test_key_that_does_not_look_like_a_key_is_refused(self):
        for bad in ("MIMO_API_KEY=abc", "sk-abc def", '"sk-abc"', "sk-ab***yz", "Bearer sk-abc"):
            with self.assertRaises(ValueError):
                self.desk.write_key("mimo", bad)
        self.assertFalse(self.desk.has_key("mimo"))

    def test_all_tasks_api_requires_page_key_and_valid_pagination_and_periods(self):
        token = self.desk.web_token()
        headers = {"Authorization": "Bearer " + token}
        for path in ("/api/tasks", "/api/tasks?page=20&state=merged&lane=x&words=a&days=all", "/api/tasks?days=90"):
            for credentials in ({}, {"Authorization": "Bearer wrong"}):
                self.assertEqual(self.web_request(path, headers=credentials)[0], 403)
            self.assertEqual(self.web_request(path, headers=headers)[0], 200)
        self.assertEqual(self.web_request("/api/tasks?t=" + token)[0], 403)
        for query in ("page=no", "page=1.5", "days=abc", "days=2", "days="):
            code, body, _ = self.web_request("/api/tasks?" + query, headers=headers)
            self.assertEqual((code, body["code"]), (400, "invalid_query"))
        for period in (1, 7, 30, 90, "all"):
            self.assertEqual(self.web_request(f"/api/tasks?days={period}", headers=headers)[0], 200)

    def test_work_history_api_requires_page_key_for_every_period_and_export(self):
        headers = {"Authorization": "Bearer " + self.desk.web_token()}
        for period in ("90", "all"):
            for suffix in ("", "&rows=1"):
                path = "/api/cost?days=" + period + suffix
                for credentials in ({}, {"Authorization": "Bearer wrong"}):
                    self.assertEqual(self.web_request(path, headers=credentials)[0], 403)
                code, rep, _ = self.web_request(path, headers=headers)
                self.assertEqual(code, 200)
                self.assertEqual(rep["days"], None if period == "all" else 90)
                self.assertEqual(rep["work_chart"]["interval"], "week")
                self.assertEqual("rows" in rep, bool(suffix))
                self.assertTrue(all(value == 0 for key, value in rep["work"].items() if key != "usd_per_merged"))
                self.assertIsNone(rep["work"]["usd_per_merged"])

    def test_a_check_that_ran_on_a_replaced_key_is_not_recorded(self):
        import hansa.run as run
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-old-key-0001")

        def key_replaced_meanwhile(argv, **kwargs):
            self.desk.write_key("mimo", "sk-new-key-0002")
            return subprocess.CompletedProcess(argv, 1, json.dumps({"type": "result", "is_error": True,
                "api_error_status": 401, "result": "API Error: 401 authentication_error"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", key_replaced_meanwhile):
            r = run.check_provider(self.desk, "mimo")
        self.assertFalse(r["ok"])
        self.assertIn("changed while this check ran", r["detail"])
        self.assertEqual(r["detail_message"]["text"], r["detail"])
        self.assertFalse(provider_problem(self.desk, self.desk.settings(), "mimo"))  # the new key is not rested

    def test_status_sizes_its_columns_to_the_longest_lane_and_provider_names(self):
        s = self.desk.settings()
        s["providers"]["shop-claude"] = {"kind": "subscription", "model": "claude-opus-4-5[1m]", "effort": "",
                                        "config_dir": ""}
        s["lanes"]["shop-claude"] = {**s["lanes"]["a"], "providers": ["shop-claude", "claude"]}
        self.assertEqual(self.desk.save_settings(s), [])
        lines = views.status_text(views.status(self.desk)).splitlines()
        rows = lines[lines.index("lanes:") + 1:lines.index("lanes:") + 3]
        self.assertEqual([r.index("free") for r in rows], [rows[0].index("free")] * 2, rows)
        self.assertEqual([r.split()[:2] for r in rows], [["a", "claude"], ["shop-claude", "shop-claude"]])
        provs = lines[lines.index("providers:") + 1:lines.index("providers:") + 3]
        self.assertEqual(len({r.index("subscription") for r in provs}), 1, provs)
        models = [("claude", "opus"), ("shop-claude", "claude-opus-4-5[1m]")]
        ends = [r.index(m) + len(m) for r, (_, m) in zip(provs, models)]
        self.assertEqual(len({e + len(r[e:]) - len(r[e:].lstrip()) for r, e in zip(provs, ends)}), 1, provs)

    def test_web_history_newly_known_key_in_actor_command_and_path(self):
        from hansa import history
        key = "futurecredentialpartA-futurecredentialpartB"
        history.record(self.desk, {}, {"lanes": {"a": {key: "after"}}},
                       by="actor " + key, command="hansa example " + key)
        recorded = self.history_entries()[-1]
        for field in ("by", "command", "path"):
            self.assertIn(key, recorded[field])  # not known when recorded
        self.desk.key_file("other").write_text(key + "\n")
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        code, body, _ = self.web_request("/api/history", headers=auth, raw=True)
        self.assertEqual(code, 200)
        shown = self.hansa("explain", "history")
        for source, output in (("command", shown), ("page", body.decode())):
            with self.subTest(source=source):
                for part in (key, *key.split("-")):
                    self.assertNotIn(part, output)
                self.assertIn("actor [key]", output)
                self.assertIn("hansa example [key]", output)
                self.assertIn("lanes.a.[key]", output)

    def test_the_outside_page_shows_the_helpers_model_and_cannot_save_it(self):
        self.assertEqual(self.page_save(lambda s: s.update(helpers_model="haiku")), self.saved())
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        s = self.desk.settings()
        for headers in self.outside_cases():
            with self.subTest(headers=headers):
                code, reply, _ = self.web_request("/api/settings", headers={**auth, **headers})
                self.assertEqual((code, reply["from_outside"], reply["settings"]["helpers_model"]), (200, True, "haiku"))
                before = self.settings_and_keys()
                self.assert_settings_refused_from_outside(*self.settings_post(
                    "/api/settings", {"settings": {**s, "helpers_model": "opus"}, "rev": self.desk.settings_rev()},
                    headers)[:2])
                self.assertEqual(self.settings_and_keys(), before)

    def test_outside_locked_refuses_check_without_provider_call(self):
        self.assert_outside_action_refused(*self.OUTSIDE_CLOSED_POSTS[3])

    def test_outside_locked_refuses_top_up_without_clearing_rest_or_event(self):
        # Exercise the real top-up helper too: it must not clear either rest or append an event.
        self.assert_outside_action_refused(*self.OUTSIDE_CLOSED_POSTS[4])

    def test_settings_requests_without_the_key_are_refused_before_the_rule(self):
        for headers in [{}, *self.outside_cases()]:
            for path in ("/api/settings", "/api/key", *(p for p, _, _ in self.OUTSIDE_CLOSED_POSTS),
                         "/api/pause", "/api/resume", "/api/release/answer", "/api/release/stop", "/api/future-action"):
                with self.subTest(headers=headers, path=path):
                    before = self.settings_and_keys()
                    code, body, _ = self.web_request(path, method="POST", headers={"X-Hansa": "1", **headers},
                                                     data=json.dumps({"provider": "mimo", "key": "x"}).encode())
                    self.assertEqual((code, body), (403, {"error": "forbidden"}))
                    self.assertEqual(self.settings_and_keys(), before)
            with self.subTest(headers=headers, path="GET /api/settings"):
                self.assertEqual(self.web_request("/api/settings", headers=headers)[0], 403)

    def test_web_page_without_a_key_still_sends_empty_bearer_requests(self):
        output = self.page_preferences(search="", hash="", session={},
                                       actions=[{"reload": True}, {"tab": "settings"}, {"tab": "tasks"},
                                                {"api": "/api/pause", "body": {}}])
        paths = {r["path"].split("?", 1)[0] for r in output["requests"]}
        self.assertTrue({"/api/status", "/api/events", "/api/settings", "/api/tasks", "/api/pause"} <= paths)
        for request in output["requests"]:
            self.assertEqual(request["headers"]["Authorization"], "Bearer ")
        self.assertEqual(output["posts"], [{"path": "/api/pause", "body": {}}])
        for request in output["requests"]:
            if request["path"] == "/api/pause":
                self.assertEqual(request["headers"]["X-Hansa"], "1")
        for snapshot in output["snapshots"]:
            self.assertEqual(snapshot["pageToken"], "")
            self.assertNotIn("hansa.token", snapshot["session"])
            self.assertNotIn("hansa.token", snapshot["local"])
        self.assertEqual(output["historyReplacements"], [])

    def test_web_page_with_a_proxy_supplied_key_shows_status_in_both_languages(self):
        # The stand-in fetch answers as hansa serve does after a proxy replaces the empty Bearer header:
        # successful JSON with X-Hansa-Serve: 1, while the browser never receives the key.
        for language, heading, dispatch in (("en", "Status", "dispatch"), ("zh", "状态", "派发")):
            with self.subTest(language=language):
                output = self.page_preferences(language=language, search="", hash="", session={},
                                               actions=[{"reload": True}])
                self.assertTrue(output["requests"])
                for snapshot in output["snapshots"]:
                    self.assertEqual(snapshot["pageToken"], "")
                    self.assertNotIn("hansa.token", snapshot["session"])
                    self.assertEqual(snapshot["tab"], "status")
                    self.assertEqual(snapshot["statusHeadings"], [heading])
                    self.assertIn(dispatch, snapshot["state"])
                    self.assertTrue(snapshot["notice"]["hidden"])
                    self.assertEqual(snapshot["notice"]["text"], "")
                    for forbidden in ("Forbidden", "没有权限"):
                        self.assertNotIn(forbidden, snapshot["status"] + snapshot["state"])

    def test_web_page_takes_its_key_from_the_fragment_before_the_query(self):
        for hash, search, kept in (("#t=fragment-token", "", "fragment-token"),
                                   ("#t=fragment-token", "?t=query-token", "fragment-token"),
                                   ("#other=1&t=fragment-token", "?t=query-token", "fragment-token"),
                                   ("#t=a%2Db", "", "a-b")):
            with self.subTest(hash=hash, search=search):
                output = self.page_preferences(hash=hash, search=search, session={"hansa.tab": "cost"},
                                               actions=[{"reload": True}, {"api": "/api/pause", "body": {}}])
                self.assertEqual(output["snapshots"][0]["tab"], "status")
                for snapshot in output["snapshots"]:
                    self.assertEqual(snapshot["session"]["hansa.token"], kept)
                # the key leaves the address before the page asks for desk data
                self.assertEqual(output["historyReplacements"], [[None, "", "/"]])
                self.assertTrue(output["requests"])
                for request in output["requests"]:
                    self.assertEqual(request["headers"]["Authorization"], "Bearer " + kept)
                    self.assertNotIn(kept, request["path"])
        output = self.page_preferences(hash="#section", session={"hansa.tab": "cost", "hansa.token": "kept"})
        self.assertEqual(output["snapshots"][0]["tab"], "cost")
        self.assertEqual(output["historyReplacements"], [])
        self.assertEqual(output["requests"][0]["headers"]["Authorization"], "Bearer kept")

    def test_page_efforts_and_provider_kinds_match_the_desk(self):
        from hansa.desk import PROVIDER_KINDS
        from hansa.web import UI
        page = UI.read_text(encoding="utf-8")
        for name, expected in (("EFFORTS", EFFORTS), ("PROVIDER_KINDS", PROVIDER_KINDS)):
            with self.subTest(name=name):
                table = re.search(rf"\nconst {name} = (\[.*?\]);", page, re.S)
                self.assertIsNotNone(table)
                self.assertEqual(tuple(json.loads(table[1])), expected)

    def test_the_coordinators_model_is_checked_on_save_by_the_helpers_models_rule(self):
        # no coordinator started here: the answer says so; the model moves from opus but for "" (the provider's, opus)
        for good in ("", "haiku", "claude-sonnet-5-5", "opus[1m]", "vendor/model.v2"):
            with self.subTest(good=good):
                self.assertEqual(self.page_save(lambda s: s["coordinator"].update(model=good)),
                                 self.saved(moved=good != ""))
        for bad in ("-x", "two words", "a\nb", 5, ["haiku"], "x" * 201, 'q"uote'):  # null: not set (see null test)
            with self.subTest(bad=bad):
                for field, change in (("model", lambda s: s["coordinator"].update(model=bad)),
                                      ("helpers_model", lambda s: s.update(helpers_model=bad))):
                    said = self.page_save(change)
                    self.assertFalse(said["ok"])
                    self.assertEqual(len(said["problems"]), 1, said)
                    self.assertTrue(said["problems"][0].startswith("coordinator: model " if field == "model"
                                                                   else "helpers_model: "), said)
                    detail = said["problem_details"][0]
                    self.assertEqual((detail["code"], detail["values"]["field"], detail["values"]["reason"]),
                                     ("field_rule", field, "model_name"))
                    if field == "model":  # the page puts a coordinator: problem at every field whose name it holds
                        self.assertFalse({"provider", "effort"} & set(re.findall(r"\w+", said["problems"][0])))
        self.assertEqual(self.desk.settings()["coordinator"]["model"], "vendor/model.v2")

    def test_a_null_model_by_hand_counts_as_not_set_and_the_desk_still_saves(self):
        # hansa writes "" for no model; a hand edit may leave null, which the start reads as the provider's model
        for field, put in (("model", lambda s, v: s["coordinator"].update(model=v)),
                           ("helpers_model", lambda s, v: s.update(helpers_model=v))):
            with self.subTest(field=field):
                s = read_json(self.desk.settings_path, {})
                put(s, None)
                write_json(self.desk.settings_path, s)
                s = self.desk.settings()
                s["lanes"]["a"]["env"] = {"NULL_MODEL_TEST": field}
                self.assertEqual(self.desk.save_settings(s), [])  # an unrelated change, as a command saves it
                self.assertEqual(self.desk.settings()["lanes"]["a"]["env"], {"NULL_MODEL_TEST": field})
                # and as the page saves it: the first round changes the helpers' effort, so the answer says when it
                # applies (no coordinator started here); the second leaves it as it is, and the answer is the plain one
                self.assertEqual(self.page_save(lambda s: s.update(helpers_effort="medium")),
                                 self.saved() if field == "model" else {"ok": True, "problems": []})
                self.assertEqual(self.desk.settings()["helpers_effort"], "medium")
                for bad in (5, 0, ["haiku"]):  # anything else still is refused
                    said = self.page_save(lambda s: put(s, bad))
                    self.assertFalse(said["ok"], said)
                    self.assertEqual(len(said["problems"]), 1, said)
                    self.assertEqual(said["problem_details"][0]["values"]["field"], field)
                self.assertEqual(self.page_save(lambda s: put(s, "")), self.saved())

    def test_add_model_without_a_lane_names_the_lane_commands(self):
        said = self.hansa("add", "Work", "--model", "sonnet")
        note = next(line for line in said.splitlines() if line.startswith("note: --model"))
        for part in ("hansa lane", "lists", "hansa explain lane NAME", "order"):
            self.assertIn(part, note)
        self.assertNotIn("hansa explain lane L", note)
        said = self.hansa("add", "Work", "--model", "sonnet", "--lane", "a")
        self.assertIn("hansa explain lane a", said)

    def test_lane_provider_duplicates_are_refused_without_changes(self):
        before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
        for values in (("claude,claude",), ("claude, claude",), ("claude", "claude")):
            for args in (("lane", "set", "a", "providers", *values),
                         ("lane", "add", "b", "--like", "a", "--providers", ",".join(values))):
                with self.subTest(args=args):
                    with self.assertRaises(SystemExit) as caught:
                        self.hansa(*args)
                    self.assertIn("provider claude", str(caught.exception))
                    self.assertIn("listed twice", str(caught.exception))
                    self.assertIn("Nothing was changed", str(caught.exception))
                    self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)
                    self.assertFalse((self.desk.lanes_dir / "b").exists())

    def test_lane_provider_commas_accept_surrounding_spaces(self):
        s = self.desk.settings()
        s["providers"]["spare"] = dict(s["providers"]["claude"])
        self.assertEqual(self.desk.save_settings(s), [])
        for value in ("claude, spare", " claude , spare ", "claude,spare"):
            with self.subTest(value=value):
                self.hansa("lane", "set", "a", "providers", "spare")
                said = self.hansa("lane", "set", "a", "providers", value)
                self.assertIn('providers: ["spare"] -> ["claude", "spare"]', said)
                self.assertEqual(self.desk.settings()["lanes"]["a"]["providers"], ["claude", "spare"])
        self.hansa("lane", "add", "b", "--like", "a", "--providers", "claude, spare")
        self.assertEqual(self.desk.settings()["lanes"]["b"]["providers"], ["claude", "spare"])
        with self.assertRaises(SystemExit) as caught:
            self.hansa("lane", "set", "a", "providers", "claude, none")
        self.assertIn("none means an empty providers", str(caught.exception))

    def test_saved_duplicate_providers_still_load_and_run(self):
        s = self.desk.settings()
        s["lanes"]["a"]["providers"] = ["claude", "claude"]
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(self.desk.settings()["lanes"]["a"]["providers"], ["claude", "claude"])
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt", lane="a"))
        self.assertEqual(m["state"], "done", m)
        self.assertIn("hello.txt", m["files"])

    # -- releases (hansa release; hansa/release.py) --------------------------------------------------------------
    def test_the_scan_key_holds_the_mailbox_rule_and_sorted_casefolded_allowlist(self):
        from hansa import release
        head = self.git_out("rev-parse", "HEAD")

        def key(enabled, allow):
            return release.scan_key(self.repo, "", head, [], "true", enabled, allow)
        self.assertEqual(key(True, ["Jane@RealMail.hansa", "@PYTHON.org"]),
                         key(True, ["@python.ORG", "jane@realmail.HANSA"]))
        self.assertNotEqual(key(True, []), key(False, []))
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.assertNotEqual(key(enabled, []), key(enabled, ["jane@realmail.hansa"]))
                self.assertNotEqual(key(enabled, ["@realmail.hansa"]), key(enabled, ["jane@realmail.hansa"]))
        self.assertEqual(release.scan_key(self.repo, "", head, ["Falcon", "SECRET"], "true"),
                         release.scan_key(self.repo, "", head, ["secret", "FALCON"], "true"))

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_serve_trims_the_logs_of_tasks_that_ended_over_30_days_ago_and_keeps_the_rest_whole(self):
        from hansa import disk
        day = 86400
        big = "".join(f"build line {i}\n" for i in range(60000)).encode()  # some 900 KB
        self.assertGreater(len(big), 3 * disk.TRIM_KEEP)
        at = time.time()
        tids = {}
        for name, fields in (("old", {"state": "merged", "merged": at - 31 * day, "setup_exit": 1}),
                             ("cancelled", {"state": "cancelled", "finished": at - 40 * day}),
                             ("recent", {"state": "failed", "finished": at - 29 * day}),
                             ("review", {"state": "done", "finished": at - 29 * day})):
            tid = self.desk.new_task(f"Task {name}")
            self.desk.update(tid, **fields)
            folder = self.desk.tasks_dir / tid
            for f in ("check.log", "setup.log", "run.err", "merge-check.log", "result.md", "run.json"):
                (folder / f).write_bytes(big)
            tids[name] = tid
        # replaced: ended when its follow-up was made
        old_follow = self.desk.new_task("Follow-up")
        self.desk.update(old_follow, created=at - 35 * day)
        replaced = self.desk.new_task("Replaced")
        self.desk.update(replaced, state="replaced", replaced_by=old_follow, created=at - 36 * day)
        (self.desk.tasks_dir / replaced / "check.log").write_bytes(big)
        events = self.desk.events_path.read_bytes()
        task_md = (self.desk.tasks_dir / tids["old"] / "task.md").read_bytes()
        d = Dispatcher(self.desk)
        d.tick()  # its first round trims, then once a day
        trimmed = {tids["old"], tids["cancelled"], replaced}
        for name, tid in tids.items():
            folder = self.desk.tasks_dir / tid
            for f in ("check.log", "setup.log", "run.err", "merge-check.log"):
                data = (folder / f).read_bytes()
                if tid not in trimmed:
                    self.assertEqual(data, big, (name, f))
                    continue
                head, rest = data.split(b"\n", 1)
                self.assertRegex(head.decode(), r"^\[hansa trimmed this log on \d{4}-\d\d-\d\d \d\d:\d\d: it was "
                                                 rf"{len(big):,} bytes; its last [\d,]+ bytes follow\]$")
                self.assertLessEqual(len(rest), disk.TRIM_KEEP)
                self.assertGreater(len(rest), disk.TRIM_KEEP - 1024)
                self.assertTrue(big.endswith(rest))
                self.assertTrue(rest.startswith(b"build line "))  # from the start of a line
            for f in ("result.md", "run.json"):  # the report and the result stay whole
                self.assertEqual((folder / f).read_bytes(), big, (name, f))
        self.assertEqual((self.desk.tasks_dir / tids["old"] / "task.md").read_bytes(), task_md)
        self.assertTrue((self.desk.tasks_dir / replaced / "check.log").read_bytes().startswith(b"[hansa trimmed"))
        self.assertTrue(self.desk.events_path.read_bytes().startswith(events))  # the event log: not touched
        [e] = self.events("logs_trimmed")
        self.assertEqual(sorted(e["tasks"]), sorted(trimmed))
        self.assertEqual(sorted(self.desk.meta(tids["old"])["trimmed"]),
                         ["check.log", "merge-check.log", "run.err", "setup.log"])
        shown = self.hansa("show", tids["old"])
        self.assertIn("logs trimmed (merged passed: first 32 + last 256 KB; other ended/done over "
                      "30 days: last 256 KB): check.log on ", shown)
        self.assertNotIn("logs trimmed", self.hansa("show", tids["recent"]))
        # trimmed once: the next day's trim finds nothing more to cut
        self.assertEqual(disk.trim(self.desk, at + day / 2), [])
        d.tick()
        self.assertEqual(len(self.events("logs_trimmed")), 1)

    def test_daily_trim_preserves_utf8_lines_and_scrubs_a_key_saved_after_the_cut(self):
        from hansa import disk
        at = time.time()
        key = "sk-trim-later-123456"
        for width, count in ((31, 12000), (1400, 300)):
            with self.subTest(line_width=width):
                tid = self.desk.new_task("Merged build", state="merged", merged=at - 60, check={"ok": True})
                log = self.desk.tasks_dir / tid / "check.log"
                big = (key + "\n" + ("界" * width + "\n") * count + key + "\n").encode()
                # Both raw offsets split a multi-byte character; long lines also exercise the fallback.
                self.assertEqual(big[disk.TRIM_HEAD] & 0xC0, 0x80)
                self.assertEqual(big[-disk.TRIM_KEEP] & 0xC0, 0x80)
                log.write_bytes(big)
                self.assertEqual(disk.trim(self.desk, at), [(tid, "check.log", len(big))])
                data = log.read_bytes()
                data.decode("utf-8")  # strict decoding, as Desk.scrub uses
                head, _, rest = data.partition(b"[hansa trimmed this log on ")
                cut, tail = rest.split(b"\n", 1)
                if width == 31:
                    kept = head
                    self.assertEqual(head, big[:big.rfind(b"\n", 0, disk.TRIM_HEAD) + 1])
                    expected_tail = big[-disk.TRIM_KEEP:]
                    self.assertEqual(tail, expected_tail[expected_tail.find(b"\n") + 1:])
                else:
                    kept = head[:-1]  # the separator's added newline
                    self.assertGreaterEqual(len(kept), disk.TRIM_HEAD - 3)
                    self.assertGreaterEqual(len(tail), disk.TRIM_KEEP - 3)
                    self.assertTrue(big.startswith(kept))
                    self.assertTrue(big.endswith(tail))
                self.assertIn(f": cut {len(big) - len(kept) - len(tail):,} bytes]".encode(), cut)
                self.assertEqual(data.count(key.encode()), 2)  # a key in each retained part
                self.assertEqual(disk.trim(self.desk, at + 31 * 86400), [])
                self.assertIsNone(disk._trim_one(log, at + 31 * 86400))  # also safe from a tail-only cut
                self.assertEqual(log.read_bytes(), data)
                self.desk.write_key("mimo", key)
                scrubbed = log.read_text(encoding="utf-8")
                self.assertNotIn(key, scrubbed)
                self.assertEqual(scrubbed.count("[key of mimo]"), 2)

    def test_a_release_command_holding_a_key_is_refused_on_saving(self):
        self.desk.write_key("demo", "sk-demo-release-123456")
        said = self.refused("lane", "target", "a", "default", "curl -H 'Authorization: sk-demo-release-123456' https://x")
        self.assertIn("the release command of target default holds the key of demo", said)
        self.assertIn("read the key from where the tool keeps it", said)
        self.assertNotIn("sk-demo-release-123456", said)
        self.assertEqual(self.desk.settings()["lanes"]["a"].get("release", ""), "")
        s = self.desk.settings()
        s["lanes"]["a"]["release"] = "deploy sk-demo-release-123456"
        self.assertTrue(any("holds the key of demo" in x for x in self.desk.save_settings(s)))
        self.hansa("lane", "target", "a", "default", "./deploy --token-file ~/.config/deploy/token")  # a key read by the tool
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["default"]["command"], "./deploy --token-file ~/.config/deploy/token")

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_a_fixed_targets_checkout_is_gone_after_success_failure_timeout_and_a_restart(self):
        from hansa import release
        self.fixed_target("install", 'test "$X" != fail || exit 3; test "$X" != wait || sleep 60')
        d = Dispatcher(self.desk)
        for rid, x, state in ((1, "", "done"), (2, "fail", "failed")):
            os.environ["X"] = x
            self.hansa("release", "a", "install")
            self.assertEqual(self.settle_release(d, rid)["state"], state)
            self.assertEqual(self.checkouts(), [])
        os.environ["X"] = "wait"
        self.hansa("release", "a", "install")  # stopped at its time limit
        d.tick()
        self.assertEqual((release.get(self.desk, 3)["state"], self.checkouts()), ("running", ["3"]))
        release.change(self.desk, 3, lambda x: {"started": x["started"] - 241 * 60})
        r = self.settle_release(d, 3, timeout=20)
        self.assertEqual((r["state"], r["problem"]), ("failed", "stopped at the lane's time limit (240 min)"))
        self.assertEqual(self.checkouts(), [])
        self.hansa("release", "a", "install")  # hansa serve stops, and its run with it
        d.tick()
        self.assertEqual(self.checkouts(), ["4"])
        os.killpg(d.release_procs[4].pid, signal.SIGKILL)
        d.release_procs[4].wait()
        (self.desk.state_dir / "release-checkouts" / "9").mkdir()  # left half made by a start that failed
        Dispatcher(self.desk).tick()
        self.assertEqual(release.get(self.desk, 4)["state"], "failed")
        self.assertEqual(self.checkouts(), [])
        self.assertNotIn("release-checkouts", self.git_out("worktree", "list"))

    def test_page_provider_problem_check_and_credit_messages(self):
        from hansa import run
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "out of quota (HTTP 429)")
        self.desk.set_provider_state("claude", check={"ok":False, "detail":"no answer in 25s", "at":1700000000})
        with self.subTest(rest=True):
            page = self.message_page()
            for word in ("休息到", "30 分钟", "25 秒", "用量"):
                self.assertIn(word, page["status"])
            self.assertNotIn("resting until", page["status"])
            self.assertNotIn("no answer in", page["status"])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", "credit balance too low")
        self.assertIn("余额不足", self.message_page()["providers"])
        self.assertNotIn("rests until", self.message_page()["providers"])

    def test_page_auth_rest_translates_the_saved_kind_and_accepts_old_records(self):
        from hansa import page_messages as pm
        now = time.time()
        self.desk.new_task("Wait for the provider", lane="a")
        cases = (
            ("login", {"rest_kind": "login"}, "The session has expired", "尚未登录", "请用"),
            ("key", {"rest_kind": "key"}, "The credentials stopped working", "密钥被拒绝", "保存新密钥"),
            ("key", {"rest_kind": "key"}, "not logged in (Please run /login)", "密钥被拒绝", "保存新密钥"),
            ("login", {}, "not logged in (Please run /login)", "尚未登录", "请用"),
            ("key", {}, "key rejected (HTTP 401)", "密钥被拒绝", "保存新密钥"),
        )
        for kind, fields, reason, zh_reason, zh_remedy in cases:
            state = {**fields, "reason": reason, "cool_until": now + 3600, "rest_how": ""}
            remedy = ("log in with `claude`, then `hansa ping claude` brings it back" if kind == "login"
                      else "saving a new key brings it back")
            text = reason if fields else f"{reason}; {remedy}"
            write_json(self.desk.state_dir / "providers.json", {"claude": state})
            record = pm.provider(text, state, "claude")
            status = views.status(self.desk)
            with self.subTest(kind=kind, reason=reason):
                page = self.message_page(status, samples=[record])
                self.assertIn(zh_reason, page["samples"][0])
                self.assertIn(zh_remedy, page["samples"][0])
                self.assertIn(zh_reason, page["status"])
                self.assertIn(zh_remedy, page["status"])
                self.assertEqual(self.message_page(status, samples=[record], language="en")["samples"], [text])
                if fields:
                    for language, [picture] in self.picture_pages(status):
                        for shown in (picture["rows"][0]["text"], "".join(picture["tables"])):
                            self.assertIn(zh_reason if language == "zh" else reason, shown)

    def test_page_provider_remedies_and_release_refusals(self):
        from hansa import run, page_messages as pm, release, alert
        records, wanted = [], []
        for kind, reason, zh in (("key", "key rejected (HTTP 401)", "保存新密钥"),
                                 ("login", "not logged in (Please run /login)", "登录"),
                                 ("quota", "out of quota (HTTP 429)", "重置时间")):
            run.rest_provider(self.desk, self.desk.settings(), "claude", kind, reason,
                              "resets at 2099-01-01T00:00:00Z" if kind == "quota" else "")
            if kind == "quota":
                self.desk.set_provider_state("claude", rest_how="reset")
            st = views.status(self.desk)
            records.append(st["providers"][0]["problem_message"]); wanted.append(zh)
        self.desk.set_provider_state("claude", cool_until=0, unreachable_since=1700000000,
                                     unreachable_reason="the connection to the provider failed (ECONNRESET)",
                                     check={"at":1700000001, "ok":False, "detail":"no answer in 25s"})
        records.append(views.status(self.desk)["providers"][0]["problem_message"]); wanted.append("25 秒")
        self.with_release("true")
        self.commit_in_repo("release.txt", "release\n")
        self.hansa("release", "a")
        r = release.get(self.desk, 1)
        for reply in (release.answer(self.desk, 999, True),
                      release.answer(self.desk, 1, True, commit="old")):
            records.extend(reply["problem_messages"]); wanted.append("重新加载")
        release.change(self.desk, 1, lambda r: {"state":"failed"})
        records.extend(release.answer(self.desk, 1, True)["problem_messages"]); wanted.append("重新加载")
        release.change(self.desk, 1, lambda r: {"state":"waiting"})
        self.commit_in_repo("later.txt", "changed\n")
        records.extend(release.answer(self.desk, 1, True, commit=r["commit"])["problem_messages"]); wanted.append("作废")
        for principal, told, on in ((False,1700000001,True),(False,0,True),(False,0,False),(True,0,True)):
            raw = alert.turn_line({"since":1700000000, "at":1700000000, "error":"authentication_failed",
                                  "reposts":2, "principal":principal, "told":told}, "demo", 1700000600, on)
            records.append(pm.describe(raw)); wanted.append("API 错误")
        for language in ("zh", "en"):
            for record, zh, text in zip(records, wanted, self.message_page(samples=records, language=language)["samples"]):
                with self.subTest(code=record["code"], raw=record["text"], language=language):
                    self.assertIn(zh, text) if language == "zh" else self.assertEqual(record["text"], text)

    def test_page_at_work_end_restores_empty_panel_and_missing_fields_draw_nothing(self):
        st = self.picture_status()
        st["at_work"] = [self.work_fixture("release")]
        st["coordinator_session"] = {"name": "coordinator-fixture", "status": "busy", "since": 1700000000, "seen": 1700000300}
        for language, [working, ended] in self.picture_pages(st, "status-picture-work-end"):
            self.assertTrue(working["work"])
            self.assertFalse(ended["work"])
            self.assertNotIn("coordinator-fixture", ended["state"])
            self.assertIn("No tasks in progress" if language == "en" else "当前没有进行中的任务", ended["text"])
        st["at_work"] = []
        for language, [page] in self.picture_pages(st):
            self.assertFalse(page["work"])
            self.assertIn("No tasks in progress" if language == "en" else "当前没有进行中的任务", page["text"])

    def test_timeline_get_uses_the_existing_key_check_without_a_server(self):
        from hansa import web
        # Capture the real handler class without creating a socket or starting a thread.
        with unittest.mock.patch.object(web.http.server, "ThreadingHTTPServer") as server, \
                unittest.mock.patch.object(web.threading, "Thread"):
            web.start_web(self.desk)
        handler = object.__new__(server.call_args.args[1])
        handler.headers = {}
        replies = []
        handler._send = lambda code, body, *args, **kwargs: replies.append((code, body))
        handler.path = "/api/timeline"
        with unittest.mock.patch.object(views, "timeline", return_value={"lanes": []}) as view:
            handler.do_GET()
            self.assertEqual(replies.pop()[0], 403)
            view.assert_not_called()
            handler.headers = {"Authorization": "Bearer " + self.desk.web_token(), "Host": "127.0.0.1:8765"}
            handler.do_GET()
            self.assertEqual(replies.pop(), (200, {"lanes": []}))
            view.assert_called_once_with(self.desk)
            handler.headers.update({"Content-Length": "2", "X-Hansa": "1"})
            handler.rfile = io.BytesIO(b"{}")
            handler.do_POST()
            self.assertEqual(replies.pop()[0], 404)
            view.assert_called_once_with(self.desk)

    def test_status_waiting_reason_keeps_server_login_and_key_instructions(self):
        from hansa import run
        self.desk.new_task("Queued", lane="a")
        cases = [
            ("subscription", "not logged in (Please run /login)",
             "log in with `CLAUDE_CONFIG_DIR='/example/claude two <&>' claude`",
             "请用 `CLAUDE_CONFIG_DIR='/example/claude two <&>' claude` 登录"),
            ("compatible", "not logged in (Please run /login)", "saving a new key brings it back", "保存新密钥"),
            ("compatible", "not logged in; sign in again with `example login`",
             "sign in again with `example login`", "尚未登录；sign in again with `example login`"),
            ("compatible", "key rejected (401)", "saving a new key brings it back", "保存新密钥"),
        ]
        for kind, why, en, zh in cases:
            settings = self.desk.settings()
            settings["providers"]["claude"].update(kind=kind, config_dir="/example/claude two <&>",
                                                    base_url="https://example.invalid")
            self.assertEqual(self.desk.save_settings(settings), [])
            self.desk.write_key("claude", "sk-test-status-01")
            run.rest_provider(self.desk, settings, "claude", "login" if why.startswith("not logged in") else "key", why)
            with unittest.mock.patch.object(hansa.account, "LINUX", False):
                st = views.status(self.desk)
            for language, [page] in self.picture_pages(st):
                with self.subTest(kind=kind, why=why, language=language):
                    # Both the lane's first wait and the queued task keep the server's actual remedy.
                    for text in (page["rows"][0]["text"], "".join(page["tables"])):
                        self.assertIn("resting until" if language == "en" else "休息到", text)
                        self.assertIn(en if language == "en" else zh, text)
                        if why.startswith("not logged in"):
                            self.assertIn("hansa ping claude", text)

    def test_all_tasks_tab_is_restored_on_reload(self):
        output = self.page_preferences(actions=[{"tab": "tasks"}, {"reload": True}])
        self.assertEqual([s["tab"] for s in output["snapshots"]], ["status", "tasks", "tasks"])
        self.assertEqual(output["snapshots"][-1]["session"]["hansa.tab"], "tasks")

    def test_page_restored_navigation_still_populates_header(self):
        for tab in ("tasks", "settings", "cost"):
            with self.subTest(tab=tab):
                output = self.page_preferences(session={"hansa.tab": tab})
                snapshot = output["snapshots"][0]
                self.assertEqual(snapshot["tab"], tab)
                self.assertTrue(snapshot["caption"])
                self.assertIn(snapshot["caption"], snapshot["title"])
                self.assertIn("dispatch", snapshot["state"])

    def test_every_page_key_used_outside_a_zh_guard_is_in_both_dictionaries(self):
        # A key only one language defines prints "undefined" on the other's page.
        from hansa import web
        keys = {language: self.stopped_server_page("dictionary-keys", language) for language in ("en", "zh")}
        page = Path(web.UI).read_text(encoding="utf-8")
        script = page[page.index("<script>"):page.rindex("</script>")]
        lines = script.split("\n")
        unguarded = {}
        for number, line in enumerate(lines):
            for key in re.findall(r'(?<![\w.$])T(?:\.([A-Za-z_]\w*)|\["([A-Za-z_]\w*)"\])', line):
                key = key[0] or key[1]
                # guarded: on or just under a line that chooses by ZH, or after "if (!ZH) return" in its function
                near = "\n".join(lines[max(0, number - 2):number + 1])
                start = max((i for i in range(number + 1) if re.match(r"(async )?function ", lines[i])), default=0)
                body = "\n".join(lines[start:number + 1])
                if not re.search(r"\bZH\s*(\?|&&)", near) and "if (!ZH) return" not in body:
                    unguarded.setdefault(key, number)
        self.assertIn("notKnown", unguarded)
        for language, out in keys.items():
            missing = sorted(k for k in unguarded if k not in out["keys"])
            self.assertEqual(missing, [], f"used outside a ZH guard but not in the {language} dictionary")
        # a task cancelled while queued: its wait is "not known", in the page's own words
        self.assertIn("Wait: not known", keys["en"]["queued"])
        self.assertIn("等待: 不知道", keys["zh"]["queued"])
        for out in keys.values():
            self.assertNotIn("undefined", out["queued"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_recent_events_tell_the_everyday_ones_in_sentences_and_fold_the_rest_in_both_languages(self):
        events = [{"ts": 1790000000 - i, "event": kind, **fields} for i, (kind, fields, _) in enumerate(self.EVERYDAY_EVENTS)]
        events += [{"ts": 1780000000, "event": "lane_set", "lane": "a", "field": "check"},
                   {"ts": 1780000001, "event": "alert_sent", "kinds": ["ask"], "alerts": 1}]
        from hansa import web
        harness = self.tmp / "events-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(web.UI), "events-fold", language],
                                        input=json.dumps({"/api/status": self.picture_status(), "/api/events": events}),
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                out = json.loads(result.stdout)
                rows = out["first"]["rows"]
                self.assertEqual(len(rows), len(self.EVERYDAY_EVENTS))
                for row, (kind, fields, said) in zip(rows, self.EVERYDAY_EVENTS):
                    self.assertIn(said[language == "zh"], row, kind)
                    if "_" in kind:
                        self.assertNotIn(kind, row)  # no identifier, no key=value
                    self.assertNotIn("=", row)
                    if fields.get("task"):
                        self.assertIn(fields["task"], row)
                self.assertEqual(out["first"]["summary"], "其他 2 条记录" if language == "zh" else "2 other records")
                self.assertFalse(out["first"]["open"])
                self.assertEqual(len(out["first"]["other"]), 2)
                self.assertIn("lane_set", out["first"]["other"][0])  # as they show now
                self.assertIn("field=check", out["first"]["other"][0])
                # opened, the fold stays open through the next poll's redraw
                self.assertTrue(out["redrawn"])
                self.assertTrue(out["polled"]["open"])

    def test_an_endpoint_that_fails_on_a_record_answers_an_error_rather_than_dropping_the_connection(self):
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        # a record from an older hansa, with no error text: the timeline read it as text
        self.desk.event("task_finished", task="t0001", lane="a", state="failed", error=None)
        code, body, headers = self.web_request("/api/timeline", headers=auth)
        self.assertEqual(code, 500)
        self.assertIn("/api/timeline", body["error"])
        self.assertEqual(body["problems"], [body["error"]])
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        # A valid request reaches the settings write, which fails on the server.
        data = json.dumps({"settings": self.desk.settings()}).encode()
        with unittest.mock.patch.object(alert_push, "save", side_effect=OSError("settings write failed")):
            code, body, _ = self.web_request("/api/settings", method="POST", data=data,
                                             headers={**auth, "X-Hansa": "1", "Content-Type": "application/json"})
        self.assertEqual(code, 500)
        self.assertFalse(body["ok"])
        self.assertIn("/api/settings", body["problems"][0])
        self.assertIn("settings write failed", body["problems"][0])

    def test_header_long_part_reads_once_with_rests_before_rotating_in_both_languages(self):
        actions = [{"widths": [100, 400]}, {"advance": 800}, {"advance": 1000}, {"advance": 1000},
                   {"advance": 4000}, {"advance": 760}, {"advance": 40}]
        for language in ("en", "zh"):
            with self.subTest(language=language):
                pages = self.interactive_header(language, actions, desk="/home/" + "Read shop/desk " * 20)["snapshots"]
                self.assertEqual([self.header_offset(p) for p in pages[1:]], [0, 0, 50, 100, 300, 300, 0])
                self.assertTrue(all(p["text"] == pages[0]["text"] for p in pages[:-1]))
                self.assertIn("dispatch" if language == "en" else "派发任务", pages[-1]["text"])
                # a long warning reads the same way, and then starts again rather than give way
                pages = self.interactive_header(language, actions, paused="Read shop/desk " * 20)["snapshots"]
                self.assertEqual([self.header_offset(p) for p in pages[1:]], [0, 0, 50, 100, 300, 300, 0])
                self.assertTrue(all(p["text"] == pages[0]["text"] for p in pages))

    # A provider's connection filled in once, with several models on it (Settings, Providers): one card per entry without
    # `connection`, a row per entry on it.
    def test_with_no_connection_entries_each_card_shows_its_own_row_and_add_a_model_without_a_connection_choice(self):
        self.run_settings_fix_scenario("models-none")

    def test_endpoint_warning_updates_in_place_and_the_correction_respects_read_only(self):
        branch = '    } else throw new Error("unknown regression scenario: " + ask);'
        scenario = r'''
    } else if (ask === "settings-fix-endpoint") {
      for (const [url, want] of given.endpointCases)
        check(run("stripTrailingV1(" + JSON.stringify(url) + ")") === want, "wrong suggestion for " + url);
      const base = "https://api.anthropic.com", pasted = base + "/v1/";
      const card = () => find(el => el.attrs["data-provider-card"] === "compatible");
      const warning = () => find(el => el.className.split(" ").includes("endpoint-warning"), card());
      const input = find(el => el.tag === "input" && el.value === "https://example.org", card());
      check(warning().hidden, "warning on a base URL");
      input.focus(); change(input, pasted);
      check(!warning().hidden && warning().textContent.includes("/v1/v1/messages"), "missing route warning");
      check(document.activeElement === input && card().contains(input), "typing replaced the focused endpoint");
      change(input, base); check(warning().hidden, "manual correction left warning visible");
      change(input, pasted);
      await warning().querySelector("button").click();
      check(input.value === base && run("S.providers.compatible.base_url") === base, "correction lost");
      check(warning().hidden && run('settingsBadge.getAttribute("data-tone")') === "dirty", "draft state after correction");

      const saved = given["/api/settings"];
      saved.from_outside = true; saved.settings.settings_from_outside = false;
      saved.settings.providers.compatible.base_url = pasted;
      await run("loadSettings()");
      const locked = warning().querySelector("button");
      check(!warning().hidden && locked.disabled, "correction available in read-only mode");
      await locked.click();
      check(run("S.providers.compatible.base_url") === pasted && !run("settingsDirty()"), "edited a locked endpoint");
'''
        self.PAGE_HARNESS = self.PAGE_HARNESS.replace(branch, scenario + branch)
        self.run_settings_fix_scenario("endpoint", {"endpointCases": TRAILING_V1_CASES})

    def test_changing_a_rows_model_and_effort_saves_only_that_entrys_model_and_effort(self):
        self.run_settings_fix_scenario("models-edit")

    def test_a_rows_rest_for_an_unknown_model_shows_at_that_row_in_the_pages_words(self):
        self.run_settings_fix_scenario("models-rest")

    def test_add_a_model_adds_only_connection_model_and_effort(self):
        self.run_settings_fix_scenario("models-add")

    def test_a_bad_provider_or_model_name_keeps_the_rule_refusal_at_its_field(self):
        self.run_settings_fix_scenario("models-name-form")

    def test_a_taken_new_provider_name_says_the_provider_is_already_here_at_its_field(self):
        self.run_settings_fix_scenario("models-name-provider")

    def test_a_cards_own_or_model_name_says_it_is_already_a_model_of_that_card(self):
        self.run_settings_fix_scenario("models-name-own")

    def test_a_standalone_provider_name_tells_how_to_remove_it_and_add_it_as_a_model(self):
        self.run_settings_fix_scenario("models-name-move")

    def test_a_model_on_another_card_gets_the_taken_name_refusal_without_move_advice(self):
        self.run_settings_fix_scenario("models-name-elsewhere")

    def test_a_card_with_other_models_gets_the_taken_name_refusal_without_move_advice(self):
        self.run_settings_fix_scenario("models-name-with-rows")

    def test_provider_key_use_guidance_is_visible_before_entry(self):
        self.run_settings_fix_scenario("key-use")

    def test_provider_transport_guidance_is_visible_before_saving(self):
        self.run_settings_fix_scenario("key-transport")

    def test_backend_and_key_problems_reach_their_settings_group_or_field(self):
        self.run_settings_fix_scenario("problems")

    def test_the_helpers_model_is_set_beside_the_coordinators_and_applies_at_its_next_start(self):
        self.run_settings_fix_scenario("helpers-model")

    def test_the_outside_page_shows_the_helpers_model_read_only(self):
        self.run_settings_fix_scenario("helpers-model-outside")

    def test_helpers_effort_is_saved_beside_the_helpers_model_in_both_languages(self):
        self.run_settings_fix_scenario("helpers-effort")

    def test_remove_refuses_the_coordinators_provider_and_select_shows_the_draft(self):
        self.run_settings_fix_scenario("remove-coordinator")

    def test_remove_refuses_a_lanes_provider_and_names_all_lanes(self):
        self.run_settings_fix_scenario("remove-lanes")

    def test_the_provider_name_rule_is_under_the_name_field_in_the_validations_words(self):
        self.run_settings_fix_scenario("provider-name-rule")

    def test_principal_credit_rest_waiting_item(self):
        providers = [{"name": "claude", "credit_since": 1700000000},
                     {"name": "usage", "credit_since": 0, "problem": "usage limit rest"}]
        for page in self.principal_layout_page(releases=[{}], asks=[{"id": 7, "text": "Review account"}],
                                              providers=providers, scenario="principal-credit"):
            before = page["before"]
            self.assertTrue(before["title"].startswith("(3) "))
            self.assertEqual(before["pipeline"], "3")
            principal = before["root"]["kids"][1]
            self.assertEqual(principal["attrs"]["id"], "status-principal")
            [card] = [n for n in self.page_nodes(principal) if "data-principal-provider" in n["attrs"]]
            self.assertEqual(card["attrs"]["data-principal-provider"], "claude")
            self.assertEqual(card["kids"][0]["className"], "request-body")
            self.assertIn("claude", card["kids"][0]["text"])
            self.assertIn("2023", card["kids"][0]["text"])
            self.assertTrue("since" in card["kids"][0]["text"] or "自" in card["kids"][0]["text"])
            self.assertEqual(card["kids"][1]["className"], "principal-actions")
            self.assertEqual(card["kids"][1]["kids"][0]["tag"], "button")
            self.assertIn(card["kids"][1]["text"], ("Topped up", "已充值"))
            self.assertNotIn("usage", principal["text"])
            self.assertEqual(page["settingsCount"], 1)
            self.assertEqual(page["posts"], [])

    def test_status_top_up_heading_distinct_from_providers(self):
        pages = self.principal_layout_page(providers=[{"credit_since": 1700000000}],
                                           scenario="status-sections")
        for page, heading, providers in zip(pages,
                ("Top-ups to confirm", "等你确认充值"), ("Providers", "模型服务商")):
            with self.subTest(heading=heading):
                self.assertEqual(page["headings"][0], heading)
                self.assertEqual(page["headings"].count(providers), 1)

    def test_status_refresh_updates_lists_and_restores_the_same_focused_button(self):
        self.status_refresh_page("status-button-refresh")

    def test_status_ping_refreshes_immediately_then_keeps_background_updates(self):
        self.status_refresh_page("status-action-ping")

    def test_status_provider_distinguishes_unchecked_failed_and_successful_checks(self):
        self.status_refresh_page("status-provider-checks")

    def test_status_last_ping_says_a_one_word_answer_once(self):
        st = self.picture_status()
        row = {"kind": "subscription", "model": "example-model", "effort": "", "rest_minutes": 0, "problem": ""}
        st["providers"] = [{**row, "name": name, "check": {"ok": ok, "detail": detail, "at": 1700000000}}
                           for name, ok, detail in (("only-word", True, "OK"), ("lower-word", True, "ok."),
                                                    ("models", True, "example-model"), ("refused", False, "OK"))]
        for language, [page] in self.picture_pages(st):
            with self.subTest(language=language):
                table = next(t for t in page["tables"] if "only-word" in t)
                names = ("only-word", "lower-word", "models", "refused")
                cells = {name: table[table.index(name):table.index(after) if after else None]
                         for name, after in zip(names, (*names[1:], None))}
                # the state, once; then the time of the Ping
                for name in ("only-word", "lower-word"):
                    self.assertRegex(cells[name], r"OK \(\d")
                    self.assertNotRegex(cells[name], r"(?i)ok ok")
                # an answer that says anything else, or a failed Ping, stays as it was
                self.assertIn("OK example-model (", cells["models"])
                self.assertIn("✗ OK (", cells["refused"])

    def test_both_page_languages_name_ping_and_operator(self):
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        for label in ('check:"Ping"', 'lastCheck:"last ping"', 'lastCheck:"上次 Ping"',
                      'helper_operator:"operator"', 'helper_operator:"操作助手"',
                      'laneCommandsNote:'):
            self.assertIn(label, ui)
        self.assertEqual(ui.count('check:"Ping"'), 2)
        self.assertNotIn('release:T.laneRelease', ui)

    def test_a_bad_legacy_mailbox_value_names_the_key_the_file_holds(self):
        for key in ("release_test_mailboxes", "release_mailboxes"):
            for bad in ("yes", 1, None, []):
                with self.subTest(key=key, value=bad):
                    settings = self.desk.settings()
                    settings.pop("release_mailboxes", None)
                    settings[key] = bad
                    write_json(self.desk.settings_path, settings)
                    saved = self.desk.settings_path.read_bytes()
                    why = f"{key} must be true or false"
                    self.assertIn(why, validate(settings, self.desk.root))
                    self.assertIn(why, public_settings(self.desk)["problems"])
                    self.assertIn(why, self.desk.save_settings(settings, by="page"))
                    self.assertIn(why, self.desk.save_settings(self.desk.settings(), by="coordinator"))
                    self.assertIn(why, self.page_save(lambda s: None)["problems"])
                    self.assertEqual(self.desk.settings_path.read_bytes(), saved)

    # -- release targets (hansa lane target; hansa release L TARGET) ---------------------------------------------
    def test_release_stop_running_watch_and_restart_preserve_done(self):
        from hansa import release, run
        go, ready = self.tmp / "watch-go", self.tmp / "watch-ready"
        self.hansa("lane", "target", "a", "push", "true", "--watch",
                   f'echo watching; echo start >> {ready}; while [ ! -f {go} ]; do sleep 0.1; done')
        self.tick_targets("push")
        for rid, restart_pending in ((1, False), (2, True), (3, "unrecorded")):
            with self.subTest(restart_pending=restart_pending):
                self.hansa("release", "a", "push")
                old = Dispatcher(self.desk)
                d = old
                try:
                    self.settle_release(old, rid)
                    self.soon(lambda: ready.exists() and len(ready.read_text().splitlines()) == rid, timeout=30)
                    pid = release.get(self.desk, rid)["watch_run"]["pid"]
                    if restart_pending == "unrecorded":
                        release._watch_change(self.desk, rid, {"state": "starting", "pid": None, "pid_start": ""})
                    with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}):
                        told = self.hansa("release", "--stop", str(rid), "CI is stuck")
                    self.assertIn("watch", told)
                    self.assertIn("done", told)
                    self.assertIn("watch stopping", self.hansa("release"))
                    self.assertIn("already being stopped", self.refused("release", "--stop", str(rid), "again"))
                    if restart_pending:
                        d = Dispatcher(self.desk)
                    self.soon(lambda: (d.tick() or True) and
                              release.get(self.desk, rid)["watch_run"]["state"] == "stopped", timeout=30)
                    r = release.get(self.desk, rid)
                    self.assertEqual(r["state"], "done")
                    self.assertEqual((r["watch_run"]["stopped_by"], r["watch_run"]["stop_reason"]),
                                     ("coordinator", "CI is stuck"))
                    self.assertIn("watching", r["watch_run"]["tail"])
                    self.assertFalse(run.group_running(pid))
                    Dispatcher(self.desk).tick()
                    self.assertEqual(len(ready.read_text().splitlines()), rid)
                    for shown in (self.hansa("release"), self.hansa("release", "--show", str(rid))):
                        self.assertIn("watch stopped", shown)
                        self.assertIn("coordinator", shown)
                        self.assertIn("CI is stuck", shown)
                finally:
                    go.touch()
                    self.soon(lambda: (d.tick() or True) and not release.watch_open(release.get(self.desk, rid)), timeout=30)
                    for proc in old.release_watch_procs.values():
                        proc.wait(timeout=30)
                    go.unlink()

    def test_release_watch_restarts_once_after_server_restart(self):
        from hansa import release
        go, attempts = self.tmp / "watch-go", self.tmp / "attempts"
        self.hansa("lane", "target", "a", "push", "true", "--watch",
                   f"echo start >> {attempts}; while [ ! -f {go} ]; do sleep 0.1; done; echo finished")
        self.tick_targets("push")
        self.hansa("release", "a", "push")
        old, restarted = Dispatcher(self.desk), Dispatcher(self.desk)
        try:
            self.settle_release(old, 1)
            self.soon(lambda: attempts.exists() and len(attempts.read_text().splitlines()) == 1)
            proc = old.release_watch_procs[1]
            # Even an exit file left by the interrupted attempt is not its eventual result.
            (release.log_dir(self.desk) / "1.watch.exit").write_text("0\n")
            restarted.tick()
            self.soon(lambda: len(attempts.read_text().splitlines()) == 2)
            self.assertIsNotNone(proc.poll())
            for _ in range(3):
                restarted.tick()
            self.assertEqual(len(attempts.read_text().splitlines()), 2)
        finally:
            go.touch()
            self.settle_watch(restarted, 1)
            for proc in old.release_watch_procs.values():
                proc.wait(timeout=30)
        self.assertEqual(len(self.events("release_watch_ended")), 1)
        self.assertEqual(self.checkouts(), [])

    def test_target_about_holding_a_key_is_refused_without_changes(self):
        key = "sk-demo-release-123456"
        self.desk.write_key("demo", key)
        self.with_targets(test="true", described="true")
        self.hansa("lane", "target", "a", "described", "--about", "install on the test server")
        self.tick_targets("test", "described")
        before, events = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
        for target, command in (("new", ["true"]), ("test", []), ("described", ["false"])):
            with self.subTest(target=target):
                said = self.refused("lane", "target", "a", target, *command,
                                    "--minutes", "19", "--about", f"install using {key}")
                self.assertIn(f"description of target {target} holds the key of demo", said)
                self.assertIn("a description is stored and shown as written", said)
                self.assertNotIn(key, said)
                self.assertEqual(self.desk.settings_path.read_bytes(), before)
                self.assertEqual(self.desk.events_path.read_bytes(), events)

    # -- a tick counts only while the target's order (after) is what the principal ticked ----------------------------
    def test_dropping_after_unticks_a_target_and_its_release_waits_for_the_yes(self):
        from hansa import release
        self.with_targets(test="true", prod=("true", {"after": "test"}))
        self.tick_targets("prod")
        [entry] = self.desk.settings()["releases_without_asking"]
        self.assertEqual(entry, {"lane": "a", "target": "prod", "repo": str(self.repo.resolve()), "base": "main",
                                 "command": "true", "after": "test", "push_to": {},
                                 "push_config": push_record(self.repo, "main")["push_config"], "release_files": ""})
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "prod"))
        self.hansa("lane", "target", "a", "prod", "--after", "none")
        self.assertFalse(release.lane_listed(self.desk.settings(), "a", "prod"))
        [u] = public_settings(self.desk)["release_unmatched"]
        self.assertEqual((u["lane"], u["target"]), ("a", "prod"))
        self.assertIn("its order (the target it must follow) changed", u["why"])
        self.assertIn("顺序", u["why_zh"])
        # test never sent anything out, and prod no longer goes out without the principal's yes
        told = self.hansa("release", "a", "prod")
        self.assertIn("waits for the principal's yes", told)
        self.assertNotIn("without asking", told.split("waits")[0])
        r = release.get(self.desk, 1)
        self.assertEqual((r["target"], r["state"], r.get("without_asking")), ("prod", "waiting", None))
        d = Dispatcher(self.desk)
        for _ in range(3):
            d.tick()
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        # the principal saves the list again: what it now records is what counts
        self.tick_targets("prod")
        self.assertEqual(self.desk.settings()["releases_without_asking"][0]["after"], "")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "prod"))

    # -- the principal's alert command (hansa/alert.py) ------------------------------------------------------------
    def test_chinese_credit_alert_addresses_the_principal_as_you(self):
        from hansa import alert, run
        out = self.alert_fake()
        self.assertTrue(self.page_save(lambda s: s.update(alert_language="zh"))["ok"])
        run.rest_provider(self.desk, self.desk.settings(), "claude", "credit", "balance too low")
        since = self.desk.provider_state()["claude"]["credit_since"]
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        sent = self.alerted(out)[-1]
        self.assertEqual((sent["kind"], sent["level"]), ("credit", "urgent"))
        for words in ("服务商 claude", "余额不足", time.strftime("%H:%M", time.localtime(since)),
                      "休息", "等你在网页上确认充值"):
            self.assertIn(words, sent["text"])
        self.assertNotIn("负责人", sent["text"])

    def test_encrypted_bark_removing_key_while_waiting_makes_later_batches_code_free(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        self.with_release("true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        self.assertIn("code ", self.decrypted_bark(http)["body"])
        self.desk.event("release_waits", id=1, lane="a", why="waiting again")
        alert_push.change(self.desk, [{"id": entry["id"], "secret": ""}], by="page")
        with unittest.mock.patch.object(release, "new_code") as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        make.assert_not_called()
        body = http.call_args.args[0][0]["json"]["body"]
        self.assertIn("waits for your yes on the page", body)
        self.assertNotIn("code ", body)
        self.assertFalse(views.status(self.desk)["release_codes"])
        r = release.get(self.desk, 1)
        self.assertTrue(release.answer(self.desk, 1, True, "", r["commit"], r["command"])["ok"])

    def test_encrypted_bark_key_removed_after_code_creation_cannot_send_it_in_plaintext(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        self.with_release("true")
        self.hansa("release", "a")
        original = alert_push.send
        def remove_key(desk, entry, items, *args, **kwargs):
            alert_push.change(desk, [{"id": entry["id"], "secret": ""}], by="page")
            return original(desk, entry, items, *args, **kwargs)
        with unittest.mock.patch.object(alert_push, "send", side_effect=remove_key), \
                unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        make.assert_called_once_with(self.desk, 1)
        body = http.call_args.args[0][0]["json"]["body"]
        self.assertIn("waits for your yes on the page", body)
        self.assertNotIn("code ", body)
        c = release.get(self.desk, 1)["code"]
        self.assertNotIn("hash", c)
        self.assertIn("did not go out", c["void"])

    def test_encrypted_bark_key_not_valid_carries_no_code_and_none_is_made(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        self.with_release("true")
        self.hansa("release", "a")
        for text in ("k" * 10 + "\n", "k" * 15 + "\n", "1234567890123456\n\n"):
            with self.subTest(text=text):
                alert_push._file(self.desk, entry["id"], True).write_text(text)  # by hand: the page refuses it
                self.assertFalse(alert.release_codes(self.desk))
                self.assertFalse(views.status(self.desk)["release_codes"])
                self.desk.event("release_waits", id=1, lane="a", why="waiting again")
                http.reset_mock()
                with unittest.mock.patch.object(release, "new_code") as make:
                    alert.send_due(self.desk, gather=0)
                make.assert_not_called()
                http.assert_not_called()  # nothing is sent, and never in plain text
                self.assertEqual(alert_push.last_result(self.desk, entry["id"])["why"], "bad_key")
                self.assertNotIn("code", release.get(self.desk, 1))
                self.assertIn("answers on the page only", self.hansa("status"))

    # -- the one-time code of a release's alert --
    def test_a_capped_release_alert_survives_restart_without_a_code(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        t = time.time()
        write_json(alert.last_file(self.desk), {"runs": [t - 60] * alert.MOST_RUNS})
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertIsNone(alert.send_due(self.desk, gather=0))
        make.assert_not_called()
        before = alert.queue_file(self.desk).read_bytes()
        self.assertNotIn('"code"', before.decode())
        self.assertNotIn("code", release.get(self.desk, 1))
        # Fresh process, as for the alert thread after a serve restart: no in-memory queue/code survives.
        script = ("import sys; from hansa import alert; from hansa.desk import Desk; "
                  "d = Desk(sys.argv[1]); alert.sweep_runs(d); alert.send_due(d, gather=0)")
        def restarted():
            result = subprocess.run([sys.executable, "-c", script, str(self.desk.root)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        restarted()
        self.assertEqual(alert.queue_file(self.desk).read_bytes(), before)
        self.assertNotIn("code", release.get(self.desk, 1))
        self.assertEqual(self.alerted(out), [])
        rec = alert._last(self.desk)
        rec["runs"][0] = t - alert.HOUR - 1
        write_json(alert.last_file(self.desk), rec)
        sending = time.time()
        restarted()
        code = self.sent_code(1)
        self.assertNotIn(code.encode(), before)
        self.assertGreaterEqual(release.get(self.desk, 1)["code"]["made"], sending)
        self.assertIn("1 held back", self.alerted(out)[-1]["text"])
        self.assertEqual(alert.queued(self.desk), [])

    # -- the coordinator alert: what hansa posts cannot reach the coordinator's session (alert.py, notify.Watch) ------
    def test_refused_lines_and_their_alert_survive_a_code_restart(self):
        self.coordinator_desk("inbox-restart", no_session_min=1, window_min=0, review_min=0)
        got = self.follow_with_refusing_inbox(300, lambda _: False, restart_at=90, at={
            1: lambda: self.coordinator_task_ended("Refused before restart")})
        carried = got["resume"]
        self.assertIsNotNone(carried)
        self.assertTrue(carried["last_post"]["failed"])
        self.assertTrue(carried["last_post"]["told"])
        self.assertEqual(len(self.coordinator_alerts()), 1)
        later = self.follow_with_refusing_inbox(180, lambda t: t >= 65, start=got["end"], resume=carried, at={
            10: lambda: self.coordinator_task_ended("New after restart")})
        self.assertEqual(len(later["posts"]), 1)
        self.assertIn("Refused before restart", later["posts"][0][1])
        self.assertIn("New after restart", later["posts"][0][1])
        self.assertEqual(len(self.coordinator_alerts()), 1)

    def test_review_stretch_survives_fresh_and_code_restarts_with_later_tasks(self):
        for code in (False, True):
            with self.subTest(code=code):
                self.coordinator_desk(f"review-restart-{code}", window_min=0, review_min=3)
                self.agents_say({"4242": "idle"})
                _, end, carried = self.follow_on_a_clock(6, restart_at=5 if code else None, at={
                    0.5: lambda: self.coordinator_task_ended("Already alerted")})
                self.assertEqual(len(self.coordinator_alerts()), 1)
                self.follow_on_a_clock(9, start=end, resume=carried, at={
                    0.5: lambda: self.coordinator_task_ended("After restart")})
                self.assertEqual(len(self.coordinator_alerts()), 1)

    # -- the coordinator's turns end with API errors (notify.Turns) --------------------------------------------------
    def test_turns_carry_over_a_restart_in_the_middle_of_a_stretch(self):
        turns = self.turns_after_a_post()
        fail = lambda m, n: self.turn(self.T0 + m * 60, since=self.T0, last_ok=self.T0 - 200, fails=n)
        self.assertEqual(self.at_minutes(turns, fail(0, 1), [1, 2, 3, 5], turn_min=0, carry=True), [(2, "wait", [])])
        self.assertEqual(self.at_minutes(turns, fail(3, 2), [4, 10, 11], turn_min=0, carry=True), [(10, "wait", [])])
        # alerted: no repost at 30 after that, and no second alert
        self.assertEqual(self.at_minutes(turns, fail(11, 3), [20, 26, 30, 31], turn_min=25, carry=True),
                         [(26, None, ["turn"])])
        self.assertEqual(self.at_minutes(turns, fail(32, 4), [33, 60, 600], carry=True), [])
        self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 40000, ok=True), [700, 701], carry=True),
                         [(700, None, ["turn_ok"])])

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------
    def test_chinese_no_session_alert_names_the_provider_and_lanes_the_english_names(self):
        from hansa import alert
        self.coordinator_desk("zh-names")
        at = time.time() - 300
        for what, line, said in (
                ("ready kimi", "kimi is ready now: done? Still open: to-do #3 (Sign the form)",
                 "服务商「kimi」已就绪，待办也许已完成"),
                ("start claude a b", "lanes a, b cannot run: no claude to run; not failed", "工作线「a」、「b」无法开始任务"),
                ("start repo c", "lane c cannot run: its repository folder is not there; not failed",
                 "工作线「c」无法开始任务"),
                ("credit deepseek 1762800000.5", "deepseek is out of credit since 11:00", "服务商「deepseek」余额不足"),
                ("model deepseek 1762800000.5", "deepseek does not know model missing-model",
                 "服务商「deepseek」不认识模型"),
                ("after-merge a pub", "lane a target pub after merges t0001: its check failed",
                 "工作线「a」目标「pub」合并后的发布在等")):
            with self.subTest(what=what):
                items = [{"what": what, "at": at, "line": line}]
                en = alert.unheard_text(self.desk, items, time.time())
                zh = alert.unheard_text(self.desk, items, time.time(), zh=True)
                self.assertIn(f"min: {line} · next:", en)
                self.assertIn(f"分钟：{said} · 下一步：", zh)
                for word in ("cannot run", "ready now", "out of credit", "next"):
                    self.assertNotIn(word, zh)

    def test_a_follower_restarted_before_posting_the_srt_line_posts_it_after_the_restart(self):
        srt = {"key": ["srt"], "line": "- srt could not run: setups and checks wait"}
        restarts, delivered = [], []

        class Restarted(Exception):
            pass

        def run_follower(feeds, marks, gather="60"):
            def ask(req):
                if req["op"] == "start":
                    return {"pos": req.get("resume", 0), "server_up": True}
                if req["op"] == "feed":
                    pos, items = feeds.pop(0) if feeds else (req["pos"], [])
                    return {"pos": pos, "items": items, "server_up": True}
                return {}

            def restart(state):
                restarts.append(state)
                raise Restarted

            def deliver(sock, text, sess, me, beat=None, wait=None):
                delivered.append(text)
                return True
            with unittest.mock.patch.object(notify, "source", lambda desk: ask), \
                    unittest.mock.patch.object(notify, "code_mark", lambda: marks.pop(0) if len(marks) > 1 else marks[0]), \
                    unittest.mock.patch.object(notify, "CODE_SETTLE", 0), \
                    unittest.mock.patch.object(notify, "_restart", restart), \
                    unittest.mock.patch.object(notify, "_deliver", deliver), \
                    unittest.mock.patch.object(notify, "_say", lambda *a: None), \
                    unittest.mock.patch.object(notify, "gone", lambda sess: not feeds and restarts), \
                    unittest.mock.patch.object(notify, "Namer",
                                               lambda *a, **k: type("N", (), {"tick": lambda self: ""})()), \
                    unittest.mock.patch.dict(os.environ, {"HANSA_NOTIFY_GATHER": gather, "HANSA_NOTIFY_POLL": "0"}):
                try:
                    notify.follow(self.desk, "k1", {"pid": os.getpid()}, "sock", "nonce")
                except Restarted:
                    pass
        # the srt line is read, and held to be posted with what follows; the code changes before it goes out
        run_follower([(100, [srt])], ["old", "old", "new"])
        self.assertEqual((delivered, restarts[0]["pos"]), ([], 0))
        self.assertFalse(restarts[0]["told_srt"])  # not told yet: read again after the restart, it is posted
        os.environ["HANSA_NOTIFY_RESUME"] = json.dumps(restarts[0])
        self.addCleanup(os.environ.pop, "HANSA_NOTIFY_RESUME", None)
        run_follower([(100, [srt])], ["new"], gather="0")
        self.assertEqual(len(delivered), 1)
        self.assertIn("srt could not run", delivered[0])



class AdapterKindTableTest(DeskCase):
    """hansa/desk.py's ADAPTER_KINDS: what desk.py knows of an adapter kind comes from its entry. A made-up kind,
    added for the length of a test, gets each of codex's treatments; the old code, which tested the name, did not."""

    def fake_problems(self, name, pv, s, root=None):
        self.asked.append(name)
        return [f"provider {name}: fake_mode cannot be marked"] if pv.get("fake_mode") == "marked" else []

    def fake_kind(self):
        """Adds kind fake to the table until the test ends: fake_home (required, its sign-in folder) and fake_mode
        (optional, default quiet), lane env names HANSA_FAKE_ closed, program fakeprog found through HANSA_FAKE_BIN."""
        from hansa import desk as desk_module
        self.asked = []
        entry = {"fields": {"fake_home": None, "fake_mode": "quiet"}, "problems": self.fake_problems,
                 "env_prefix": "HANSA_FAKE_", "home_field": "fake_home", "home_label": "Fake home",
                 "program": "fakeprog", "program_env": "HANSA_FAKE_BIN",
                 "suggestion": lambda s, root=None: {"fake_home": "/suggested/fake-home"}}
        patch = unittest.mock.patch.dict(desk_module.ADAPTER_KINDS, {"fake": entry})
        patch.start()
        self.addCleanup(patch.stop)
        return entry

    def with_fake(self, **fields):
        s = self.desk.settings()
        s["providers"]["fx"] = {"kind": "fake", "model": "fake-model", "effort": "",
                                "fake_home": str(self.tmp / "fake-home"), **fields}
        return s

    def problems(self, s):
        return [str(p) for p in validate(s, self.desk.root)]

    def test_every_adapter_kind_is_a_provider_kind_after_the_built_in_ones(self):
        from hansa.desk import ADAPTER_KINDS, BUILT_IN_KINDS, PROVIDER_KINDS, provider_kinds
        self.assertEqual(PROVIDER_KINDS, ("subscription", "compatible", "codex", "antigravity"))
        for kind in ADAPTER_KINDS:
            self.assertIn(kind, PROVIDER_KINDS)
            self.assertNotIn(kind, BUILT_IN_KINDS)
        self.assertEqual(provider_kinds(), PROVIDER_KINDS)
        self.fake_kind()
        self.assertEqual(provider_kinds(), ("subscription", "compatible", "codex", "antigravity", "fake"))

    def test_loading_fills_the_kinds_optional_defaults(self):
        self.fake_kind()
        write_json(self.desk.settings_path, self.with_fake())
        p = Desk(self.desk.root).settings()["providers"]["fx"]
        self.assertEqual((p["fake_mode"], p["fake_home"]), ("quiet", str(self.tmp / "fake-home")))
        self.assertEqual(self.problems(self.with_fake()), [])

    def test_a_field_the_kind_does_not_know_is_refused(self):
        self.fake_kind()
        self.assertEqual(self.problems(self.with_fake(base_url="https://example.test")),
                         ["provider fx: unknown field(s): base_url"])

    def test_the_kinds_own_check_is_asked(self):
        self.fake_kind()
        self.assertEqual(self.problems(self.with_fake(fake_mode="marked")), ["provider fx: fake_mode cannot be marked"])
        self.assertIn("fx", self.asked)

    def test_the_kind_cannot_be_the_coordinators_provider(self):
        self.fake_kind()
        s = self.with_fake()
        s["coordinator"]["provider"] = "fx"
        self.assertEqual(self.problems(s), ["coordinator: provider fx is fake; the coordinator's session is Claude Code"])
        write_json(self.desk.settings_path, s)
        with self.assertRaises(SystemExit) as e:
            cli.coordinator_desk(Desk(self.desk.root), 0, talk=False)
        self.assertEqual(str(e.exception), "hansa: coordinator provider fx is fake; the coordinator's session is Claude Code")

    def test_a_lane_cannot_set_the_kinds_environment_names(self):
        from hansa.desk import env_problems
        self.fake_kind()
        self.assertEqual(env_problems({"HANSA_FAKE_HOME": "/x", "HANSA_FAKEX": "y"}),
                         [("HANSA_FAKE_HOME", "is set from the provider, not the lane")])
        s = self.with_fake()
        s["lanes"]["a"]["env"] = {"HANSA_FAKE_MODE": "loud"}
        self.assertEqual(self.problems(s), ["lane a: env HANSA_FAKE_MODE is set from the provider, not the lane"])

    def test_the_kind_has_no_key(self):
        self.fake_kind()
        s = self.desk.settings()
        s["providers"]["fx"] = {"kind": "compatible", "model": "fake-model", "effort": "",
                                "base_url": "https://api.example.test"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("fx", "sk-fixture-earlier-key")
        self.assertTrue(self.desk.has_key("fx"))
        self.assertEqual(self.desk.save_settings(self.with_fake()), [])
        self.assertFalse(self.desk.has_key("fx"))  # the key saved while it was compatible is cleared
        with self.assertRaises(ValueError) as e:
            self.desk.write_key("fx", "sk-fixture-new-key")
        self.assertEqual(str(e.exception), "provider fx: fake has no key")
        self.assertFalse(self.desk.has_key("fx"))

    def test_the_kinds_sign_in_folder_is_kept_from_workers_and_off_write_lists(self):
        self.fake_kind()
        home = self.tmp / "fake-home"
        s = self.with_fake()
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertIn({"provider": "fx", "path": str(home)}, public_settings(self.desk)["codex_homes_no_read"])
        s["lanes"]["a"]["write"] = [str(home / "cache")]
        self.assertEqual(self.problems(s), [f"lane a: write cannot include {home / 'cache'}: it would open {home}, "
                                            "provider fx's Fake home, which workers may not read"])
        # a Codex program may not be run from inside it, as from another provider's Codex home
        s = self.with_fake()
        s["providers"]["codex"] = {"kind": "codex", "model": "gpt-example", "effort": "",
                                   "codex_path": str(home / "bin" / "codex"), "codex_home": str(self.tmp / "codex-login")}
        refused = [p for p in self.problems(s) if p.startswith("provider codex: codex_path")]
        self.assertTrue(refused and str(home) in refused[0], refused)

    def test_the_page_gets_the_kinds_defaults_and_suggestion_and_its_program_is_found_by_its_setting(self):
        from hansa.desk import program_candidates
        self.fake_kind()
        public = public_settings(self.desk)
        self.assertEqual(public["settings_defaults"]["fake"], {"fake_mode": "quiet"})
        self.assertIn("codex", public["settings_defaults"])
        self.assertEqual(public["fake_suggestion"], {"fake_home": "/suggested/fake-home"})
        self.assertIn("codex_suggestion", public)
        self.assertEqual(program_candidates("fakeprog", {"PATH": "", "HANSA_FAKE_BIN": "/given/fakeprog"})[0],
                         "/given/fakeprog")

    def test_kind_codex_keeps_each_treatment(self):
        from hansa.desk import env_problems, program_candidates
        self.fake_kind()  # another adapter kind in the table changes nothing for codex
        s = self.desk.settings()
        home = self.tmp / "codex-login"
        s["providers"]["codex"] = {"kind": "codex", "model": "gpt-example", "effort": "",
                                   "codex_path": str(self.tmp / "tools" / "codex"), "codex_home": str(home)}
        write_json(self.desk.settings_path, s)
        loaded = Desk(self.desk.root).settings()["providers"]["codex"]
        self.assertEqual((loaded["ca_file"], loaded["web_search"]), ("", "disabled"))
        self.assertEqual(self.problems(s), [])
        bad = copy.deepcopy(s)
        bad["providers"]["codex"]["base_url"] = ""
        self.assertEqual(self.problems(bad), ["provider codex: unknown field(s): base_url"])
        bad = copy.deepcopy(s)
        bad["providers"]["codex"]["web_search"] = "sometimes"
        self.assertTrue(any(p.startswith("provider codex: web_search") for p in self.problems(bad)))
        bad = copy.deepcopy(s)
        bad["coordinator"]["provider"] = "codex"
        self.assertEqual(self.problems(bad),
                         ["coordinator: provider codex is codex; the coordinator's session is Claude Code"])
        self.assertEqual(env_problems({"HANSA_CODEX_BIN": "/x"}), [("HANSA_CODEX_BIN", "is set from the provider, not the lane")])
        self.assertEqual(self.desk.save_settings(s), [])
        with self.assertRaises(ValueError) as e:
            self.desk.write_key("codex", "sk-fixture-codex-key")
        self.assertEqual(str(e.exception), "provider codex: codex has no key")
        self.assertIn({"provider": "codex", "path": str(home)}, public_settings(self.desk)["codex_homes_no_read"])
        bad = copy.deepcopy(s)
        bad["lanes"]["a"]["write"] = [str(home / "cache")]
        self.assertEqual(self.problems(bad), [f"lane a: write cannot include {home / 'cache'}: it would open {home}, "
                                              "provider codex's Codex home, which workers may not read"])
        self.assertEqual(program_candidates("codex", {"PATH": "", "HANSA_CODEX_BIN": "/given/codex"})[0], "/given/codex")

    def test_an_unknown_kind_is_refused_with_the_same_words(self):
        s = self.desk.settings()
        s["providers"]["odd"] = {"kind": "odd", "model": "m", "effort": ""}
        self.assertIn("provider odd: kind must be 'subscription', 'compatible', 'codex', 'antigravity'", self.problems(s))


class AdapterRunTableTest(DeskCase):
    """hansa/run_providers.py's ADAPTERS: what a run of an adapter kind's provider starts, with which environment, and what is
    kept from workers, by kind. A made-up kind, added to both tables (desk.py's ADAPTER_KINDS too) for the length of a
    test, gets each of codex's treatments; the old code, which tested the name, did not."""

    def fake_problem(self, p):
        path = str(self.stub)
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            return f"Fake adapter cannot be run: {path} (missing or not an executable file)"
        return ""

    def fake_kind(self):
        """Adds kind fake to both tables until the test ends: in desk.py's, fake_home (its sign-in folder) and
        fake_mode; in run_providers.py's, the stub adapter self.stub, which records its environment in self.seen and then runs
        the suite's worker program, and its variables HANSA_FAKE_."""
        from hansa import desk as desk_module, run
        self.stub, self.seen = self.tmp / "fake-adapter", self.tmp / "fake-adapter-env.json"
        self.answer = self.tmp / "fake-adapter-answer.json"  # when there: the stub prints it and ends, failed
        self.stub.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                             f"json.dump(dict(os.environ), open({str(self.seen)!r}, 'w'))\n"
                             f"if os.path.exists({str(self.answer)!r}):\n"
                             f"    print(open({str(self.answer)!r}).read())\n"
                             f"    sys.exit(1)\n"
                             f"os.execv({str(self.tmp / 'claude')!r}, [{str(self.tmp / 'claude')!r}, *sys.argv[1:]])\n")
        self.stub.chmod(0o755)
        kind = {"fields": {"fake_home": None, "fake_mode": "quiet"}, "problems": lambda name, pv, s, root=None: [],
                "env_prefix": "HANSA_FAKE_", "home_field": "fake_home", "home_label": "Fake home",
                "program": "fakeprog", "program_env": "HANSA_FAKE_BIN",
                "suggestion": lambda s, root=None: {"fake_home": "/suggested/fake-home"}}
        adapter = {"program": lambda: self.stub, "problem": self.fake_problem,
                   "read_env": lambda desk, check=False: {"HANSA_FAKE_POLICY": json.dumps({"check": check})},
                   "env": lambda p: {"HANSA_FAKE_RUN": "1", "HANSA_FAKE_HOME": p["fake_home"],
                                     "HANSA_FAKE_MODE": p["fake_mode"]},
                   "login": lambda p: f"fakeprog login --home {shlex.quote(p['fake_home'])}"}
        for table, entry in ((desk_module.ADAPTER_KINDS, kind), (run.ADAPTERS, adapter)):
            patch = unittest.mock.patch.dict(table, {"fake": entry})
            patch.start()
            self.addCleanup(patch.stop)

    def save_fake(self, *, lanes=("a",), **more):
        """Saves provider fx of kind fake (and `more` providers) and lanes `lanes` on fx alone; lane a keeps claude
        when it is not among them."""
        self.home = (self.tmp / "fake-home").resolve()
        s = self.desk.settings()
        s["providers"]["fx"] = {"kind": "fake", "model": "fake-model", "effort": "", "fake_home": str(self.home)}
        s["providers"].update(more)
        for ln in lanes:
            s["lanes"][ln] = {**copy.deepcopy(s["lanes"]["a"]), "providers": ["fx"]}
        self.assertEqual(self.desk.save_settings(s), [])
        return self.desk.settings()

    def save_codex(self, s):
        s["providers"]["codex"] = {"kind": "codex", "model": "gpt-example", "effort": "high",
                                   "codex_path": str(self.tmp / "tools" / "codex"),
                                   "codex_home": str((self.tmp / "codex-login").resolve())}
        self.assertEqual(self.desk.save_settings(s), [])
        return self.desk.settings()

    def test_the_two_tables_have_the_same_kinds(self):
        from hansa import desk as desk_module, run
        self.assertEqual(sorted(run.ADAPTERS), sorted(desk_module.ADAPTER_KINDS))
        self.assertIn("codex", run.ADAPTERS)

    def test_stopped_adapter_keeps_its_original_answer_and_posts_what_is_kept(self):
        from hansa import notify, run, run_results, views
        self.fake_kind()
        self.save_fake()
        dispatcher = run.Dispatcher(self.desk)
        popen = run.subprocess.Popen
        for report in ("The first check passed.", ""):
            with self.subTest(has_report=bool(report)):
                answer = {"type": "result", "subtype": "error_max_turns", "is_error": True,
                          "num_turns": 8, "result": report}
                write_json(self.answer, answer)
                started = []

                def start(argv, *args, **kwargs):
                    if str(self.stub) in argv:
                        started.append(argv)
                    return popen(argv, *args, **kwargs)

                tid = self.desk.new_task("Report the result", lane="a", max_turns=7)
                with unittest.mock.patch.object(run.subprocess, "Popen", start), \
                        unittest.mock.patch.object(run_results, "notes_of", return_value="A Claude Code session note.") as notes, \
                        unittest.mock.patch("hansa.run_workers.notes_of", notes):
                    m = self.settle(dispatcher, tid)
                notes.assert_not_called()
                self.assertEqual(len(started), 1)
                [argv] = started
                self.assertNotIn("--resume", argv)
                self.assertFalse(m.get("wrap_up"), m)
                self.assertEqual((m["state"], m["subtype"], m["turns"]), ("failed", "error_max_turns", 8))
                self.assertEqual(read_json(self.desk.tasks_dir / tid / "run.json"), answer)
                self.assertEqual(self.hansa("show", tid, "--report").strip(), report or f"(no report: {tid} is failed)")

                shown, status = self.hansa("show", tid), self.hansa("status")
                next_step = views.next_step(self.desk, m)
                self.assertIn(f"next: {next_step}", shown)
                post = notify.task_line(self.desk, m)
                self.assertIn(next_step, post.split(" · next: ", 1)[1])
                for output in (shown, status, post):
                    self.assertNotIn("writing its report", output)
                    self.assertNotIn("its report was written after the stop", output)
                self.assertIn("split the task or, if it was simply long, raise the ceiling", next_step)
                self.assertIn("hansa lane set a max_turns N or --max-turns on the task", next_step)
                if report:
                    self.assertIn("holds what the worker had written when it was stopped", next_step)
                    self.assertIn(f"hansa show {tid} --report", next_step)
                else:
                    self.assertIn("nothing was kept for the report", next_step)
                    self.assertIn("cannot be continued to write one", next_step)
                    self.assertNotIn("--report", next_step)

    def test_verification_stopped_at_the_adapter_turn_ceiling_offers_to_verify_again(self):
        from hansa import notify, run
        self.fake_kind()
        self.save_fake()
        parent = self.desk.new_task("Build the fixture", lane="a")
        self.desk.update(parent, state="done")
        dispatcher = run.Dispatcher(self.desk)
        for report in ("Read the fixture.", ""):
            with self.subTest(has_report=bool(report)):
                write_json(self.answer, {"type": "result", "subtype": "error_max_turns", "is_error": True,
                                         "num_turns": 8, "result": report})
                vid = self.desk.new_task("Verify the fixture", lane="a", kind="verify", parent=parent)
                proc = run.start(self.desk, vid, "a", "fx")
                dispatcher.ended(vid, proc.wait(timeout=60))
                m = self.desk.meta(vid)
                shown = self.hansa("show", vid).split("\nnext: ", 1)[1].strip()
                post = notify.task_line(self.desk, m).split(" · next: ", 1)[1]
                for step in (shown, post):
                    if report:
                        self.assertIn(f"the report (hansa show {vid} --report) holds what the worker had written", step)
                    else:
                        self.assertIn("nothing was kept for the report because this provider's runs cannot be continued",
                                      step)
                        self.assertNotIn("--report", step)
                    self.assertIn(f"hansa verify {parent} to try again", step)
                    self.assertIn("raising the ceiling first if it was simply long (hansa lane set a max_turns N)", step)
                    self.assertNotIn("split the task", step)
                    self.assertNotIn("--max-turns on the task", step)

    def test_adapter_time_ceiling_keeps_its_answer_and_advice_after_the_provider_is_removed(self):
        from hansa import run
        self.fake_kind()
        s = self.save_fake()
        report = "Read the fixture."
        answer = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                  "num_turns": 3, "result": report}
        write_json(self.answer, answer)
        parent = self.desk.new_task("Build the fixture", lane="a")
        self.desk.update(parent, state="done")
        vid = self.desk.new_task("Verify the fixture", lane="a", kind="verify", parent=parent)
        proc = run.start(self.desk, vid, "a", "fx")
        code = proc.wait(timeout=60)
        self.desk.update(vid, timed_out=True)
        run.Dispatcher(self.desk).ended(vid, code)
        m = self.desk.meta(vid)
        self.assertIsNone(m.get("wrap_up"), m)
        self.assertEqual((m["state"], m["subtype"], m["turns"]), ("failed", "error_during_execution", 3))
        self.assertEqual(self.hansa("show", vid, "--report").strip(), report)
        s["lanes"]["a"]["providers"] = ["claude"]
        del s["providers"]["fx"]
        self.assertEqual(self.desk.save_settings(s), [])
        shown = self.hansa("show", vid)
        self.assertIn(f"the report (hansa show {vid} --report)", shown)
        self.assertIn(f"hansa verify {parent} to try again", shown)
        self.assertIn("raising the ceiling first if it was simply long (hansa lane set a timeout_min N)", shown)

    def test_a_task_on_the_kind_runs_its_adapter_with_its_variables(self):
        from hansa import run
        self.fake_kind()
        self.save_fake()
        popen, started = run.subprocess.Popen, []

        def start(argv, *args, **kwargs):
            started.append(list(argv))
            return popen(argv, *args, **kwargs)
        tid = self.desk.new_task("Report the result", lane="a")
        with unittest.mock.patch.object(run.subprocess, "Popen", start):
            proc = run.start(self.desk, tid, "a", "fx")
        self.addCleanup(run.remove_sandbox_tmp, self.desk, tid, take_pictures=False)
        proc.wait(timeout=60)
        run.finish(self.desk, tid, proc.returncode)
        self.assertTrue(any(str(self.stub) in argv for argv in started), started)
        self.assertFalse(any(str(self.tmp / "claude") in argv for argv in started), started)
        env = json.loads(self.seen.read_text())
        self.assertEqual({k: v for k, v in env.items() if k.startswith("HANSA_FAKE_")},
                         {"HANSA_FAKE_RUN": "1", "HANSA_FAKE_HOME": str(self.home), "HANSA_FAKE_MODE": "quiet",
                          "HANSA_FAKE_POLICY": json.dumps({"check": False})})
        self.assertEqual([k for k in env if k.startswith(("HANSA_CODEX_", "ANTHROPIC_"))], [])
        self.assertNotIn("CLAUDE_CODE_ENABLE_TASKS", env)  # an adapter run is not given the checklist's switch
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(run.config_home(self.desk, "fx", provider_entry_of(self.desk, "fx"))))

    def test_the_kinds_check_gets_its_variables_and_its_adapter(self):
        from hansa import run
        self.fake_kind()
        self.save_fake()
        seen = []

        def answer(argv, **kwargs):
            seen.append((argv, kwargs["env"]))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            self.assertTrue(run.check_provider(self.desk, "fx")["ok"])
        [(argv, env)] = seen
        self.assertEqual(argv[0], str(self.stub))
        self.assertEqual(env["HANSA_FAKE_POLICY"], json.dumps({"check": True}))
        self.assertEqual([k for k in env if k.startswith("HANSA_CODEX_")], [])

    def test_a_missing_adapter_is_reported_where_codexs_is(self):
        from hansa import run
        self.fake_kind()
        s = self.save_fake()
        tid = self.desk.new_task("Wait for installation", lane="a")
        for state in ("missing", "not-executable"):
            with self.subTest(state=state):
                if state == "missing":
                    self.stub.unlink()
                else:
                    self.stub.write_text("#!/bin/sh\n")
                    self.stub.chmod(0o644)
                said = f"Fake adapter cannot be run: {self.stub} (missing or not an executable file)"
                with unittest.mock.patch("hansa.run_workers.provider_env", side_effect=AssertionError("started adapter")) as no_start, \
                        unittest.mock.patch("hansa.run_providers.provider_env", no_start):
                    self.assertEqual(provider_problem(self.desk, s, "fx"), said)
                    self.assertEqual(run.check_provider(self.desk, "fx")["detail"], said)
                    Dispatcher(self.desk).tick()
                    self.assertEqual(self.desk.meta(tid)["state"], "queued")
                    self.assertIn(said, waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set()))
                    no_start.assert_not_called()

    def test_a_lost_sign_in_names_the_kinds_own_sign_in(self):
        from hansa import run
        self.fake_kind()
        s = self.save_fake()
        p = provider_entry_of(self.desk, "fx")
        login = f"fakeprog login --home {shlex.quote(str(self.home))}"
        self.assertEqual(run.provider_login_remedy(p), {"login": f"`{login}`"})
        run.rest_provider(self.desk, s, "fx", "login", "not logged in")
        problem = provider_problem(self.desk, self.desk.settings(), "fx")
        self.assertIn(f"log in with `{login}`, then `hansa ping fx` brings it back", problem)
        self.assertNotIn("`claude", problem)
        self.assertNotIn("CLAUDE_CONFIG_DIR", problem)

    def test_the_kinds_sign_in_folder_is_kept_from_every_worker(self):
        from hansa import run
        self.fake_kind()
        s = self.save_codex(self.save_fake(lanes=("b",)))
        self.assertIn(str(self.home), [str(x) for x in run.worker_read_denials(self.desk)])
        for name in ("claude", "fx", "codex"):
            with self.subTest(provider=name):
                self.assertIn(str(self.home),
                              [str(x) for x in run.lane_read_denials(self.desk, name, provider_entry_of(self.desk, name))])
        self.assertIn(s["providers"]["codex"]["codex_home"], [str(x) for x in run.worker_read_denials(self.desk)])

    def test_missing_claude_holds_no_lane_of_adapter_kinds_alone(self):
        from hansa import run
        self.fake_kind()
        s = self.save_codex(self.save_fake(lanes=("b",)))
        s["lanes"]["c"] = {**copy.deepcopy(s["lanes"]["a"]), "providers": ["fx", "codex"]}
        s["lanes"]["d"] = {**copy.deepcopy(s["lanes"]["a"]), "providers": ["fx", "claude"]}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Wait for claude", lane="a")
        with unittest.mock.patch("hansa.run_providers.claude_bin", side_effect=RuntimeError("claude was not found")) as missing, \
                unittest.mock.patch("hansa.run_sandbox.claude_bin", missing):
            dispatcher = Dispatcher(self.desk)
            dispatcher.tick()
            self.assertTrue(dispatcher.start_waits("a", s, {}))
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        # held: a, on claude alone; not b (fx) nor c (fx, codex); d, which can run on fx, is not held either, as a
        # lane with codex and claude was not before
        self.assertEqual(sorted(run.sandbox_held(self.desk)), ["a"])

    def test_a_shared_rest_is_tied_to_the_kinds_sign_in_folder(self):
        from hansa import rests
        from hansa.desk import stored
        self.fake_kind()
        s = self.save_fake(fy={"kind": "fake", "model": "other-model", "effort": "",
                               "fake_home": str((self.tmp / "fake-home").resolve())})
        self.assertEqual(rests.login(self.desk, "fx", provider_entry_of(self.desk, "fx")),
                         rests.fingerprint({"fake_home": stored(str(self.home))}))
        self.assertEqual(rests.same_login(self.desk, s, "fx"), ["fy"])
        s["providers"]["fy"]["fake_home"] = str(self.tmp / "other-home")
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(rests.same_login(self.desk, self.desk.settings(), "fx"), [])

    def test_kind_codex_keeps_each_treatment(self):
        from hansa import rests, run
        from hansa.desk import stored
        self.fake_kind()  # another adapter kind in the table changes nothing for codex
        s = self.save_codex(self.save_fake(lanes=("b",)))
        p = provider_entry_of(self.desk, "codex")
        self.assertEqual(run.provider_program(p, "/elsewhere/claude"), str(run.CODEX_ADAPTER))
        self.assertTrue(str(run.CODEX_ADAPTER).endswith("contrib/codex/bin/claude-or-codex"))
        for check in (False, True):
            with self.subTest(check=check):
                env = run.provider_env(self.desk, "codex", p, check=check)
                policy = {"home": run.account_home(), "denied": s["workers_may_not_read"]}
                if check:
                    policy["check_denied"] = run.worker_read_denials(self.desk, account_codex=False)
                self.assertEqual({k: env[k] for k in env if k.startswith(("HANSA_", "ANTHROPIC_"))},
                                 {"HANSA_CODEX_RUN": "1", "HANSA_CODEX_BIN": p["codex_path"],
                                  "HANSA_CODEX_READ_POLICY": json.dumps(policy),
                                  "HANSA_CODEX_HOME": p["codex_home"], "HANSA_CODEX_SRT": run.srt_bin(),
                                  "HANSA_CODEX_WEB_SEARCH": "disabled", "HANSA_CODEX_DISABLE": " ".join(p["disabled_features"])})
                self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(run.config_home(self.desk, "codex", p)))
        s["providers"]["codex"]["ca_file"] = str(self.repo / "README.md")
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(run.provider_env(self.desk, "codex", provider_entry_of(self.desk, "codex"))["HANSA_CODEX_CA_FILE"],
                         str(self.repo / "README.md"))
        s["providers"]["codex"]["ca_file"] = ""
        self.assertEqual(self.desk.save_settings(s), [])
        login = f"CODEX_HOME={shlex.quote(p['codex_home'])} {shlex.quote(p['codex_path'])} login"
        self.assertEqual(run.provider_login_remedy(p), {"login": f"`{login}`"})
        self.assertEqual(run.codex_login(p), login)
        self.assertEqual(provider_problem(self.desk, s, "codex"),
                         f"Codex program cannot be run: {p['codex_path']} (missing or not an executable file)")
        self.assertIn(p["codex_home"], [str(x) for x in run.worker_read_denials(self.desk)])
        self.assertEqual(rests.login(self.desk, "codex", p), rests.fingerprint({"codex_home": stored(p["codex_home"])}))
        program = self.tmp / "tools" / "codex"
        program.parent.mkdir(parents=True)
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        run.rest_provider(self.desk, s, "codex", "login", "not logged in")
        self.assertIn(f"log in with `{login}`, then `hansa ping codex` brings it back",
                      provider_problem(self.desk, self.desk.settings(), "codex"))
        s["lanes"]["c"] = {**copy.deepcopy(s["lanes"]["a"]), "providers": ["codex"]}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Wait for claude", lane="a")
        with unittest.mock.patch("hansa.run_providers.claude_bin", side_effect=RuntimeError("claude was not found")) as missing, \
                unittest.mock.patch("hansa.run_sandbox.claude_bin", missing):
            dispatcher = Dispatcher(self.desk)
            dispatcher.tick()
            self.assertTrue(dispatcher.start_waits("a", s, {}))
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        held = run.sandbox_held(self.desk)  # lane b, on fx alone, is the other test's
        self.assertEqual(("a" in held, "c" in held), (True, False))

    # -- what run_providers.py reads of an adapter kind's runs and checks, asked of the table, not of the name ----------
    def run_task(self, tid, provider="fx", lane="a"):
        """Starts task tid on this provider, as the dispatcher does, waits for it and finishes it: its command line."""
        from hansa import run
        popen, started = run.subprocess.Popen, []

        def start(argv, *args, **kwargs):
            started.append(list(argv))
            return popen(argv, *args, **kwargs)
        with unittest.mock.patch.object(run.subprocess, "Popen", start):
            proc = run.start(self.desk, tid, lane, provider)
        self.addCleanup(run.remove_sandbox_tmp, self.desk, tid, take_pictures=False)
        proc.wait(timeout=60)
        run.finish(self.desk, tid, proc.returncode)
        return started

    def test_no_run_of_the_kind_goes_on_in_an_earlier_conversation(self):
        from hansa import run
        self.fake_kind()
        self.save_codex(self.save_fake())
        reason = "the earlier task ran on the Codex adapter, which leaves no conversation to go on from"
        # a follow-up, from the start to hansa show
        tid = self.desk.new_task("Report the result", lane="a")
        self.run_task(tid)
        self.assertEqual(self.desk.meta(tid)["state"], "done", self.desk.meta(tid))
        new, _ = self.follow_up(tid, "carry on")
        self.run_task(new)
        self.assertEqual(self.desk.meta(new)["conversation"], {"new": reason})
        self.assertIn(f"conversation: a new one, as {reason}", self.hansa("show", new))
        for name in ("fx", "codex"):  # and for kind codex, as before
            p, model = provider_entry_of(self.desk, name), provider_entry_of(self.desk, name)["model"]
            with self.subTest(provider=name):
                parent = self.desk.new_task("Earlier", lane="a")
                self.desk.update(parent, state="done", provider=name, model_asked=model, session_id="sid-earlier")
                follow = self.desk.new_task("Later", lane="a", parent=parent)
                self.desk.update(follow, start_from="0" * 40)
                self.assertEqual(run.continuation(self.desk, self.desk.meta(follow), "a", name, p, model),
                                 {"new": reason})
                # a try hansa starts again by itself after its last one was cut off
                again = {"id": "t999", "attempts": [{"kind": "network", "launch": "sid-cut", "lane": "a",
                                                     "provider": name, "model": model}]}
                self.assertEqual(run.continuation(self.desk, again, "a", name, p, model),
                                 {"new": "its last try ran on the Codex adapter, which leaves no conversation to go on from"})

    def test_a_401_or_403_from_the_kind_is_a_lost_sign_in_and_from_a_compatible_one_a_rejected_key(self):
        from hansa import run
        self.fake_kind()
        self.save_fake(lanes=("a",), comp={"kind": "compatible", "model": "comp-model", "effort": "",
                                           "base_url": "https://api.example.test"})
        s = self.desk.settings()
        s["lanes"]["b"] = {**copy.deepcopy(s["lanes"]["a"]), "providers": ["comp"]}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("comp", "sk-fixture-comp-key")
        answering = self.tmp / "answering-claude"  # the compatible provider's program gives the same answer
        answering.write_text(f"#!{sys.executable}\nprint(open({str(self.answer)!r}).read())\nraise SystemExit(1)\n")
        answering.chmod(0o755)
        login = f"fakeprog login --home {shlex.quote(str(self.home))}"
        for status in (401, 403):
            with self.subTest(status=status):
                write_json(self.desk.state_dir / "providers.json", {})
                self.answer.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                                                   "api_error_status": status, "num_turns": 1,
                                                   "result": f"API Error: {status} authentication_error"}))
                tid = self.desk.new_task("Report the result", lane="a")
                self.run_task(tid)
                m = self.desk.meta(tid)
                self.assertEqual((m["state"], m["attempts"][-1]["kind"], run.tries_used(m["attempts"])),
                                 ("queued", "login", 0), m)
                st = self.desk.provider_state()["fx"]
                self.assertEqual((st["rest_kind"], st["reason"]), ("login", f"not logged in (HTTP {status})"))
                problem = provider_problem(self.desk, self.desk.settings(), "fx")
                self.assertIn(f"log in with `{login}`, then `hansa ping fx` brings it back", problem)
                # the check reads it so too, with the sign-in remedy for the page
                check = run.check_provider(self.desk, "fx")
                self.assertEqual((check["ok"], check["detail"]), (False, f"not logged in (HTTP {status})"))
                # the page's remedy (detail_message) is the status line's; its code and values are page_messages'
                self.assertEqual(check["detail_message"]["text"], problem)
                # the same answer from a compatible provider is a rejected key, as before
                tid = self.desk.new_task("Report the result", lane="b")
                with unittest.mock.patch.dict(os.environ, {"HANSA_CLAUDE": str(answering)}):
                    self.run_task(tid, provider="comp", lane="b")
                    check = run.check_provider(self.desk, "comp")
                st = self.desk.provider_state()["comp"]
                self.assertEqual((st["rest_kind"], st["reason"]), ("key", f"key rejected (HTTP {status})"))
                self.assertEqual(run.tries_used(self.desk.meta(tid)["attempts"]), 1)  # a rejected key uses a try
                self.assertEqual(check["detail"], f"key rejected (HTTP {status})")
                self.assertNotIn("log in with", json.dumps(check))
                self.answer.unlink()

    def test_hansa_ping_of_the_kind_needs_no_claude_and_names_its_sign_in(self):
        from hansa import run
        self.fake_kind()
        self.save_fake()
        no_claude = unittest.mock.patch.object(cli.up, "recorded_program", side_effect=AssertionError("asked for claude"))
        self.answer.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                                           "api_error_status": 401, "result": "API Error: 401 authentication_error"}))
        with no_claude:
            shown = self.hansa("ping", "fx")
        self.assertEqual(shown, "fx: NOT ok - not logged in (HTTP 401)\n")
        login = f"fakeprog login --home {shlex.quote(str(self.home))}"
        problem = provider_problem(self.desk, self.desk.settings(), "fx")
        self.assertIn(f"log in with `{login}`, then `hansa ping fx` brings it back", problem)
        self.assertEqual(self.desk.provider_state()["fx"]["check"]["detail_message"]["text"], problem)
        # a good answer ends the lost-sign-in rest, as for Codex, also once its time is up
        self.answer.unlink()
        self.desk.set_provider_state("fx", cool_until=time.time() - 1)
        with no_claude:
            shown = self.hansa("ping", "fx")
        self.assertIn("fx: ok", shown)
        self.assertIn("fx: ended its rest after the lost login", shown)
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "fx"), "")
        # a credit rest stays, and no key is offered for it
        self.desk.set_provider_state("fx", credit_since=time.time())
        with no_claude:
            shown = self.hansa("ping", "fx")
        self.assertIn("fx: its credit rest stays; it waits for the principal to confirm a top-up on the page\n", shown)
        self.assertNotIn("key", shown)

        def changed_meanwhile(argv, **kwargs):
            s = self.desk.settings()
            s["providers"]["fx"]["model"] = "new-model"
            self.assertEqual(self.desk.save_settings(s), [])
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "OK"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", side_effect=changed_meanwhile):
            self.assertIn("the provider's settings changed while this check ran", run.check_provider(self.desk, "fx")["detail"])

    def test_the_status_line_of_a_resting_key_or_an_ended_sign_in_rest_names_the_kinds_sign_in(self):
        self.fake_kind()
        self.save_fake()
        login = f"fakeprog login --home {shlex.quote(str(self.home))}"
        for reason, until in (("key rejected (HTTP 401)", time.time() + 3600), ("not logged in (HTTP 401)", time.time() - 60)):
            with self.subTest(reason=reason):
                write_json(self.desk.state_dir / "providers.json", {})
                self.desk.set_provider_state("fx", cool_until=until, reason=reason)
                problem = provider_problem(self.desk, self.desk.settings(), "fx")
                self.assertIn(f"log in with `{login}`, then `hansa ping fx` brings it back", problem)
                self.assertIn("HTTP 401", problem)
                self.assertNotIn("new key", problem)

    def test_a_run_of_the_kind_gets_the_adapter_read_rules(self):
        from hansa import run
        self.fake_kind()
        self.save_fake()
        tid = self.desk.new_task("Report the result", lane="a")
        [argv] = [a for a in self.run_task(tid) if str(self.stub) in a]
        words = " ".join(argv)
        home = run.config_home(self.desk, "fx", provider_entry_of(self.desk, "fx"))
        for r in run.desk_read_rules(self.desk):
            self.assertIn(r, words)
        # Claude Code's rules for its own config home (worker_file_rules) are not given to an adapter
        self.assertNotIn(f"{str(home).lstrip('/')}/projects/*/*.jsonl", words)
        self.assertNotIn("projects/*/*.jsonl", words)

    def test_an_entry_can_take_the_kinds_connection_from_another(self):
        from hansa.desk import connection_fields
        self.fake_kind()
        s = self.save_fake()
        self.assertIn("fake_home", connection_fields())
        s["providers"]["fy"] = {"connection": "fx", "model": "other-model", "effort": "low"}
        self.assertEqual(self.desk.save_settings(s), [])
        p = provider_entry_of(self.desk, "fy")
        self.assertEqual({k: p[k] for k in ("kind", "fake_home", "fake_mode", "model", "effort")},
                         {"kind": "fake", "fake_home": str(self.home), "fake_mode": "quiet", "model": "other-model",
                          "effort": "low"})
        s = self.desk.settings()
        s["providers"]["fy"]["fake_home"] = str(self.tmp / "other-home")
        self.assertEqual([str(x) for x in validate(s, self.desk.root)],
                         ["provider fy: fake_home belong to the connection, which it takes from fx; an entry with "
                          "connection holds only model, effort and note"])
        # as for Codex
        s = self.save_codex(self.desk.settings())
        s["providers"]["cy"] = {"connection": "codex", "model": "gpt-other", "codex_home": str(self.tmp / "other-home")}
        self.assertEqual([str(x) for x in validate(s, self.desk.root)],
                         ["provider cy: codex_home belong to the connection, which it takes from codex; an entry with "
                          "connection holds only model, effort and note"])

    def test_every_adapter_kind_has_its_model_remedy(self):
        from hansa import run

        def missing():
            return [kind for kind in run.ADAPTERS if kind not in run.MODEL_CHANGES]
        self.assertEqual(missing(), [])
        self.fake_kind()  # a kind added without one is found
        self.assertEqual(missing(), ["fake"])


def provider_entry_of(desk, name):
    from hansa.desk import provider_entry
    return provider_entry(desk.settings(), name)
