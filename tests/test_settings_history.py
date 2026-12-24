"""The tests of settings history and hansa explain, moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import textwrap
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import account, alert, up, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.desk import Desk, public_settings, write_json  # noqa: E402
from hansa.web import _save_settings as save_from_page  # noqa: E402
from tests.kit import as_home, setUpModule, sh  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class SettingsHistoryTest(DeskCase):
    def test_account_prices_history_precedes_desk_changes(self):
        from hansa import prices
        old = {"in": 1, "out": 5}
        write_json(prices.prices_file(self.desk), {"version": 1, "prices": {"m": old, "gone": old}})
        before = len(self.history_entries())
        changes = [{"model": "m", "was": old, "now": {**old, "in": 2}},
                   {"model": "gone", "was": old, "now": None}, {"model": "env", "was": None, "now": old}]
        reply = save_from_page(self.desk, {"settings": {**self.desk.settings(), "cool_minutes": 42},
                                           "account_price_changes": changes})
        self.assertTrue(reply["ok"])
        entries = self.history_entries()[before:]
        self.assertEqual(entries[-1]["path"], "cool_minutes")
        self.assertEqual({e["by"] for e in entries}, {"principal"})
        self.assertCountEqual([{k: v for k, v in e.items() if k not in ("ts", "by")} for e in entries[:-1]], [
            {"path": "account_prices.m.in", "old": 1, "new": 2},
            {"path": "account_prices.env.in", "old_missing": True, "new": 1},
            {"path": "account_prices.env.out", "old_missing": True, "new": 5},
            {"path": "account_prices.gone.in", "old": 1, "new_missing": True},
            {"path": "account_prices.gone.out", "old": 5, "new_missing": True}])

    def test_settings_history_lane_env_cleared(self):
        self.hansa("lane", "add", "g", "--like", "a")
        self.hansa("lane", "set", "g", "env", "EXAMPLE=one")
        before = len(self.history_entries())
        self.hansa("lane", "set", "g", "env", "none")
        entries = self.history_entries()[before:]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["path"], "lanes.g.env")
        self.assertEqual(entry["old"], {"EXAMPLE": "one"})
        self.assertEqual(entry["new"], {})
        self.assertEqual(entry["by"], "coordinator")
        self.assertEqual(entry["command"], "hansa lane set")
        self.assertIsInstance(entry["ts"], (int, float))

    def test_settings_history_page_provider_model(self):
        s = self.desk.settings()
        old = s["providers"]["claude"]["model"]
        s["providers"]["claude"]["model"] = "sonnet"
        before = len(self.history_entries())
        self.assertTrue(save_from_page(self.desk, {"settings": s, "rev": self.desk.settings_rev()})["ok"])
        [e] = self.history_entries()[before:]
        self.assertEqual((e["path"], e["old"], e["new"], e["by"]),
                         ("providers.claude.model", old, "sonnet", "principal"))
        self.assertNotIn("command", e)

    def test_settings_history_page_key_changes_never_store_values(self):
        before = len(self.history_entries())
        first, second = "sk-history-example-first", "sk-history-example-second"
        for key in (first, first, second, "", ""):
            self.desk.write_key("claude", key, by="page")
        entries = self.history_entries()[before:]
        self.assertEqual(len(entries), 3)  # add, rotate, remove; identical saves add nothing
        for e in entries:
            self.assertEqual((e["path"], e["by"], e["redacted"]), ("providers.claude.key", "principal", True))
            self.assertNotIn("old", e)
            self.assertNotIn("new", e)
        for output in ((self.desk.state_dir / "settings-history.jsonl").read_text(),
                       self.hansa("explain", "history", "provider", "claude")):
            self.assertNotIn(first, output)
            self.assertNotIn(second, output)
        self.assertIn("set (values withheld)", output)
        self.assertIn("cleared (values withheld)", output)
        self.assertEqual([e.get("secret_action") for e in entries], ["set", "set", "cleared"])

    def test_settings_history_records_alert_changes_as_status(self):
        before = len(self.history_entries())
        commands = ("printf example-first", "printf 示例-second", "")
        for command in commands:
            self.assertTrue(self.page_save(lambda s: s.update(alert={"command": command}))["ok"])
            self.assertEqual(public_settings(self.desk)["settings"]["alert"]["command"], command)
        entries = self.history_entries()[before:]
        changes = [e for e in entries if e["path"] == "alert.command"]
        self.assertEqual(len(changes), 3)
        for entry in changes:
            self.assertTrue(entry.get("redacted"))
            self.assertEqual(entry["by"], "principal")
            self.assertNotIn("old", entry)
            self.assertNotIn("new", entry)
        self.assertTrue(any(e["path"] == "alert.at" and "new" in e for e in entries))
        raw = (self.desk.state_dir / "settings-history.jsonl").read_text()
        for command in commands[:2]:
            self.assertNotIn(command, raw)

    def test_settings_history_records_alert_groups_as_status(self):
        from hansa import history
        before = len(self.history_entries())
        setting = {"alert": {"command": "printf example-group", "at": 1900000000}}
        for old, new in (({"alert": None}, setting), (setting, {"alert": None})):
            history.record(self.desk, old, new, "page")
        for entry in self.history_entries()[before:]:
            self.assertEqual(entry["path"], "alert")
            self.assertTrue(entry.get("redacted"))
            self.assertNotIn("old", entry)
            self.assertNotIn("new", entry)

    def test_explain_history_reports_earlier_alert_status(self):
        from hansa.desk import append_event
        path = self.desk.state_dir / "settings-history.jsonl"
        for field, old, new in (("alert.command", "printf earlier-first", "printf earlier-second"),
                                ("alert", {"command": "printf earlier-first"}, None)):
            with self.subTest(field=field):
                append_event(path, json.dumps({"ts": 1900000000, "by": "principal", "path": field,
                                               "old": old, "new": new}))
                before = path.read_bytes()
                shown = self.hansa("explain", "history", "--last", "1")
                self.assertIn(field, shown)
                self.assertIn("changed", shown)
                self.assertIn("values withheld", shown)
                for part in ("earlier-first", "earlier-second"):
                    self.assertNotIn(part, shown)
                self.assertEqual(path.read_bytes(), before)

    def test_settings_history_check_and_release_commands(self):
        self.hansa("lane", "set", "a", "check", "python3 old_tests.py")
        self.hansa("lane", "target", "a", "preview", "sh old_release.sh")
        before = len(self.history_entries())
        self.hansa("lane", "set", "a", "check", "python3 new_tests.py")
        self.hansa("lane", "target", "a", "preview", "sh new_release.sh")
        check, target = self.history_entries()[before:]
        self.assertEqual((check["path"], check["old"], check["new"], check["command"]),
                         ("lanes.a.check", "python3 old_tests.py", "python3 new_tests.py", "hansa lane set"))
        self.assertEqual((target["path"], target["old"], target["new"], target["command"]),
                         ("lanes.a.targets.preview.command", "sh old_release.sh", "sh new_release.sh", "hansa lane target"))
        self.hansa("lane", "target", "a", "preview", "none")
        e = next(e for e in self.history_entries()[before + 2:] if e["path"].endswith(".command"))
        self.assertEqual(e["old"], "sh new_release.sh")
        self.assertTrue(e["new_missing"])

    def test_settings_history_hide_records_the_list(self):
        before = len(self.history_entries())
        old = self.desk.settings()["workers_may_not_read"]
        path = str(self.tmp / "private")
        self.hansa("hide", path)
        [e] = self.history_entries()[before:]
        self.assertEqual((e["path"], e["old"], e["new"], e["command"]),
                         ("workers_may_not_read", old, old + [path], "hansa hide"))
        self.hansa("hide", path)
        self.assertEqual(len(self.history_entries()), before + 1)

    def test_settings_history_noop_refused_and_dry_saves_record_nothing(self):
        path = self.desk.state_dir / "settings-history.jsonl"
        before, events = path.read_bytes(), self.desk.events_path.read_bytes()
        s = self.desk.settings()
        self.assertTrue(save_from_page(self.desk, {"settings": s})["ok"])
        self.assertEqual(self.desk.events_path.read_bytes(), events)
        s["concurrency"] += 1
        self.assertEqual(self.desk.save_settings(s, dry=True), [])
        self.assertTrue(self.desk.save_settings(s, rev="stale"))
        s["concurrency"] = -1
        self.assertTrue(self.desk.save_settings(s))
        self.assertEqual(path.read_bytes(), before)

    def test_settings_history_known_keys_hide_both_values_before_truncation(self):
        from hansa.history import VALUE_LIMIT
        key = "sk-history-hidden-example"
        self.desk.write_key("claude", key, by="page")
        before = len(self.history_entries())
        self.hansa("lane", "set", "a", "env", "EXAMPLE=prefix-" + key + "-suffix")
        self.hansa("lane", "set", "a", "env", "none")
        self.hansa("lane", "brief", "a", "x" * (VALUE_LIMIT + 30) + key)
        token = self.desk.web_token()
        self.hansa("lane", "set", "a", "env", "EXAMPLE=" + token)
        for e in self.history_entries()[before:]:
            self.assertTrue(e["redacted"])
            self.assertNotIn("old", e)
            self.assertNotIn("new", e)
        raw = (self.desk.state_dir / "settings-history.jsonl").read_text()
        shown = self.hansa("explain", "history")
        for secret in (key, token):
            self.assertNotIn(secret, raw)
            self.assertNotIn(secret, shown)

    def test_settings_history_withholds_the_account_page_key(self):
        from hansa.desk import account_web_token
        key = account_web_token()
        self.hansa("lane", "set", "a", "env", "EXAMPLE=" + key)
        entry = self.history_entries()[-1]
        self.assertEqual(entry["path"], "lanes.a.env")
        self.assertTrue(entry["redacted"])
        self.assertNotIn("new", entry)
        raw = (self.desk.state_dir / "settings-history.jsonl").read_text()
        shown = self.hansa("explain", "history", "lane", "a", "--last", "1")
        self.assertIn("changed (values withheld)", shown)
        self.assertNotIn(key, raw)
        self.assertNotIn(key, shown)

    def test_settings_history_also_withholds_the_account_page_key_from_older_records(self):
        from hansa.desk import account_web_token_file
        key = "v2_" + "A" * 43
        self.hansa("lane", "set", "a", "env", "EXAMPLE=" + key)
        path = account_web_token_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(key)
        path.chmod(0o600)
        shown = self.hansa("explain", "history", "lane", "a", "--last", "1")
        self.assertIn("changed (values withheld)", shown)
        self.assertNotIn(key, shown)

    def test_settings_history_provider_tokens_and_nested_credentials_are_private(self):
        from hansa import history
        before = len(self.history_entries())
        # Legacy credential fields are refused in new settings, but must remain private in a diff too.
        with self.desk.lock():
            history.record(self.desk, {"providers": {"legacy": {"token": "old-token-example"}}},
                           {"providers": {"legacy": {"token": "new-token-example"}},
                            "other": ["contains new-token-example"]}, "page")
            history.record(self.desk, {"list": []}, {"list": [{"api_key": "nested-example"}]}, "page")
        for e in self.history_entries()[before:]:
            self.assertTrue(e["redacted"])
            self.assertNotIn("old", e)
            self.assertNotIn("new", e)

    def test_settings_history_long_values_are_bounded_and_marked(self):
        from hansa.history import VALUE_LIMIT
        before = len(self.history_entries())
        self.hansa("lane", "brief", "a", "x" * (VALUE_LIMIT + 300))
        self.hansa("lane", "brief", "a", "short instructions")
        first, second = self.history_entries()[before:]
        self.assertEqual(len(first["new"]), VALUE_LIMIT)
        self.assertTrue(first["new_truncated"])
        self.assertEqual(second["old"], first["new"])
        self.assertTrue(second["old_truncated"])
        self.assertEqual(second["new"], "short instructions")
        self.assertIn("truncated", self.hansa("explain", "history", "--last", "2"))
        self.assertEqual(first["command"], "hansa lane brief")

    def test_settings_history_simultaneous_process_changes_both_land(self):
        before = len(self.history_entries())
        script = textwrap.dedent("""
            import sys, time
            from pathlib import Path
            from hansa.cli import main
            import hansa.history
            hansa.history.now = lambda: 1900000000
            desk, field, gate = sys.argv[1:]
            Path(gate + '.' + field).touch()
            deadline = time.monotonic() + 30
            while not Path(gate).exists():
                if time.monotonic() > deadline:
                    raise RuntimeError('start gate did not open')
                time.sleep(.01)
            main(['--desk', desk, 'lane', 'set', 'a', field, 'echo ' + field])
        """)
        gate = self.tmp / "go"
        with contextlib.ExitStack() as stack:
            processes = [stack.enter_context(subprocess.Popen(
                [sys.executable, "-c", script, str(self.desk.root), field, str(gate)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)) for field in ("check", "setup")]
            deadline = time.monotonic() + 30
            while not all(Path(str(gate) + "." + f).exists() for f in ("check", "setup")):
                self.assertLess(time.monotonic(), deadline, "both writers must reach the gate")
                time.sleep(.01)
            gate.touch()
            for process in processes:
                out, err = process.communicate(timeout=40)
                self.assertEqual(process.returncode, 0, out + err)
        entries = self.history_entries()[before:]
        self.assertEqual({e["path"] for e in entries}, {"lanes.a.check", "lanes.a.setup"})
        self.assertEqual(len(entries), 2)
        self.assertEqual({e["ts"] for e in entries}, {1900000000})
        self.assertEqual(self.desk.settings()["lanes"]["a"]["check"], "echo check")
        self.assertEqual(self.desk.settings()["lanes"]["a"]["setup"], "echo setup")

    def test_settings_history_filters_and_limits_newest_first(self):
        self.hansa("lane", "add", "g", "--like", "a")
        self.hansa("lane", "add", "gg", "--like", "a")
        self.hansa("lane", "set", "g", "check", "echo old")
        self.hansa("lane", "set", "a", "check", "echo elsewhere")
        self.hansa("lane", "set", "g", "check", "echo new")
        self.hansa("lane", "set", "gg", "check", "echo wrong-prefix")
        shown = self.hansa("explain", "history", "lane", "g", "--last", "2")
        self.assertEqual(shown.count("lanes.g.check:"), 2)
        self.assertLess(shown.index('"echo old" → "echo new"'), shown.index('(unset) → "echo old"'))
        self.assertNotIn("lanes.a.", shown)
        self.assertNotIn("lanes.gg.", shown)
        s = self.desk.settings()
        s["providers"]["claude"]["model"] = "sonnet"
        self.assertTrue(save_from_page(self.desk, {"settings": s})["ok"])
        shown = self.hansa("explain", "history", "provider", "claude", "--last", "1")
        self.assertIn("principal", shown)
        self.assertIn("providers.claude.model", shown)
        self.assertNotIn("lanes.", shown)

    def test_settings_history_survives_reopening_and_ignores_event_log(self):
        from hansa import history
        self.hansa("concurrency", "2")
        path = self.desk.state_dir / "settings-history.jsonl"
        before = path.read_bytes()
        shown = self.hansa("explain", "history")
        original_open = Path.open
        def guard(path, *args, **kwargs):
            self.assertNotEqual(path, self.desk.events_path, "history must not read the general event log")
            return original_open(path, *args, **kwargs)
        with unittest.mock.patch.object(Path, "open", guard):
            self.assertEqual(history.text(Desk(self.desk.root)), shown.rstrip("\n"))
        self.hansa("memory-floor", "3")
        self.assertTrue(path.read_bytes().startswith(before))
        self.assertIn("hansa concurrency", self.hansa("explain", "history"))

    def test_settings_history_old_desk_records_a_persistent_start(self):
        from hansa import history
        root = self.tmp / "old-desk"
        root.mkdir()
        desk = Desk(root)
        write_json(desk.settings_path, self.desk.settings())
        with unittest.mock.patch("hansa.history.now", return_value=1900000000):
            shown = history.text(desk)
        self.assertIn("since " + time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000000)), shown)
        self.assertIn("No settings changes", shown)
        with unittest.mock.patch("hansa.history.now", return_value=1900000100):
            self.assertEqual(history.text(Desk(root)), shown)
        s = desk.settings()
        s["concurrency"] = 2
        self.assertEqual(desk.save_settings(s, by="coordinator", command="hansa concurrency"), [])
        self.assertIn("since " + time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000000)), history.text(desk))
        self.assertIn("concurrency: 1 → 2", history.text(desk))

    def test_settings_history_other_commands_and_lane_lifecycle(self):
        before = len(self.history_entries())
        self.hansa("concurrency", "2")
        self.hansa("disk-floor", "12")
        self.hansa("memory-floor", "3")
        for e, field, old, new, command in zip(self.history_entries()[before:],
                ("concurrency", "disk_floor", "memory_floor"), (1, 10, 2), (2, 12, 3),
                ("hansa concurrency", "hansa disk-floor", "hansa memory-floor")):
            self.assertEqual((e["path"], e["old"], e["new"], e["command"]), (field, old, new, command))
        self.assertEqual(len(self.history_entries()), before + 3)
        self.hansa("lane", "brief", "a", "Run checks first")
        before = len(self.history_entries())
        self.hansa("lane", "add", "g", "--like", "a")
        added = self.history_entries()[before:]
        self.assertTrue(all(e["command"] == "hansa lane add" for e in added))
        self.assertIn("lanes.g.repo", [e["path"] for e in added])
        self.assertIn("lanes.g.brief", [e["path"] for e in added])
        before = len(self.history_entries())
        self.hansa("lane", "remove", "g")
        removed = self.history_entries()[before:]
        self.assertTrue(removed)
        self.assertTrue(all(e["command"] == "hansa lane remove" and e["new_missing"] for e in removed))
        self.assertIn("lanes.g.repo", [e["path"] for e in removed])
        self.assertIn("lanes.g.repo", self.hansa("explain", "history", "lane", "g"))

    def test_settings_history_help_and_invalid_arguments(self):
        with self.assertRaises(SystemExit) as done, contextlib.redirect_stdout(io.StringIO()) as out:
            main(["explain", "--help"])
        self.assertEqual(done.exception.code, 0)
        for word in ("history", "--last", "newest", "principal", "coordinator", "withheld", "truncated", "since"):
            self.assertIn(word, out.getvalue())
        for args in (("lane",), ("provider",), ("server",), ("--last", "0"), ("--last", "-1"), ("--all",)):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.hansa("explain", "history", *args)
        with self.assertRaises(SystemExit):
            self.hansa("explain", "lane", "a", "--last", "2")

    def test_settings_history_init_and_example_name_the_command(self):
        self.assertTrue(self.history_entries())
        self.assertTrue(all(e["command"] == "hansa init" for e in self.history_entries()))
        from hansa.example import _make_desk
        desk = _make_desk(self.tmp / "example-desk", self.repo)
        entries = [e for e in map(json.loads, (desk.state_dir / "settings-history.jsonl").read_text().splitlines())
                   if "path" in e]
        self.assertTrue(all(e["command"] == "hansa example" for e in entries))
        self.assertEqual(entries[-1]["path"], "lanes.a.check")

    def test_settings_history_newly_known_keys_are_hidden_when_listing(self):
        key = "sk-history-future-example"
        self.hansa("lane", "brief", "a", "text " + key)
        path = self.desk.state_dir / "settings-history.jsonl"
        before = path.read_bytes()
        self.desk.write_key("claude", key, by="page")
        self.assertTrue(path.read_bytes().startswith(before))  # existing entries are never rewritten
        shown = self.hansa("explain", "history", "lane", "a", "--last", "1")
        self.assertIn("changed (values withheld)", shown)
        self.assertNotIn(key, shown)

    def test_settings_history_interrupted_append_keeps_later_entries_readable(self):
        path = self.desk.state_dir / "settings-history.jsonl"
        with path.open("ab") as out:
            out.write(b'{"path": "broken\xff')
        damaged = path.read_bytes()
        self.hansa("concurrency", "2")
        self.assertTrue(path.read_bytes().startswith(damaged))
        shown = self.hansa("explain", "history", "--last", "1")
        self.assertIn("concurrency: 1 → 2", shown)
        self.assertNotIn("broken", shown)

    def test_settings_history_interrupted_first_append_keeps_later_entries_readable(self):
        from hansa import history
        path = self.desk.state_dir / "settings-history.jsonl"
        damaged = path.read_bytes().splitlines()[0][:-3]
        path.write_bytes(damaged)  # first write stopped before even its terminating newline
        with unittest.mock.patch("hansa.history.now", return_value=1900000000):
            self.hansa("concurrency", "2")
        with unittest.mock.patch("hansa.history.now", return_value=1900000100):
            self.hansa("memory-floor", "3")
        self.assertTrue(path.read_bytes().startswith(damaged + b"\n"))
        shown = self.hansa("explain", "history")
        self.assertIn("since " + time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000000)), shown)
        self.assertIn("coordinator (hansa concurrency)\n  concurrency: 1 → 2", shown)
        self.assertIn("coordinator (hansa memory-floor)\n  memory_floor: 2 → 3", shown)
        self.assertLess(shown.index("memory_floor:"), shown.index("concurrency:"))
        self.assertEqual(history.text(Desk(self.desk.root)), shown.rstrip("\n"))
        limited = self.hansa("explain", "history", "--last", "1")
        self.assertIn("since " + time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000000)), limited)
        self.assertNotIn("concurrency:", limited)

    def test_settings_history_recording_since_after_entries(self):
        from hansa.desk import append_event
        path = self.desk.state_dir / "settings-history.jsonl"
        path.write_bytes(b'{"recording_since":')
        with unittest.mock.patch("hansa.history.now", return_value=1900000100):
            self.hansa("concurrency", "2")
        append_event(path, json.dumps({"recording_since": 1900000000}))
        shown = self.hansa("explain", "history")
        self.assertIn("since " + time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000000)), shown)
        self.assertIn(time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000100)) + "  coordinator (hansa concurrency)",
                      shown)
        self.assertIn("concurrency: 1 → 2", shown)

    def test_settings_history_only_interrupted_first_append(self):
        path = self.desk.state_dir / "settings-history.jsonl"
        path.write_bytes(b'{"recording_since":')
        with unittest.mock.patch("hansa.history.now", return_value=1900000000):
            shown = self.hansa("explain", "history")
        self.assertIn("since " + time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000000)), shown)
        self.assertIn("No settings changes", shown)

    def test_settings_history_preserves_filesystem_bytes_and_unicode(self):
        command = "sh " + shlex.quote(os.fsdecode(b"publish-\xff.sh"))
        self.with_release(command)
        [entry] = [e for e in self.history_entries() if e["path"] == "lanes.a.targets.default.command"]
        self.assertEqual(entry["new"], command)
        self.assertIn("publish-\\udcff.sh", self.hansa("explain", "history", "--last", "1"))
        self.hansa("lane", "brief", "a", "检查完成")
        self.assertIn("检查完成", self.hansa("explain", "history", "--last", "1"))

    def test_explain_lane_names_the_command_of_each_change(self):
        self.hansa("lane", "target", "a", "preview", "sh release.sh")
        first = views.explain_text(self.desk, "lane", "a").splitlines()[0]
        self.assertIn("made with hansa init", first)
        self.assertIn("last changed with hansa lane target a preview", first)
        self.assertNotIn("lane set", first)  # there is no hansa lane set a targets
        self.hansa("lane", "brief", "a", "Run the checks first")
        self.assertIn("last changed with hansa lane brief a", views.explain_text(self.desk, "lane", "a"))
        self.hansa("lane", "set", "a", "timeout_min", "50")
        self.assertIn("last changed with hansa lane set a timeout_min", views.explain_text(self.desk, "lane", "a"))

    def test_explain_provider_says_how_it_was_set_from_the_record(self):
        first = views.explain_text(self.desk, "provider", "claude").splitlines()[0]
        self.assertIn("set by hansa init", first)
        self.assertNotIn("principal", first)
        s = self.desk.settings()
        s["providers"]["claude"]["model"] = "sonnet"
        s["providers"]["page"] = {**s["providers"]["claude"]}
        self.assertTrue(save_from_page(self.desk, {"settings": s})["ok"])
        first = views.explain_text(self.desk, "provider", "claude").splitlines()[0]
        self.assertIn("set by hansa init", first)
        self.assertIn("last changed by the principal on the web page", first)
        first = views.explain_text(self.desk, "provider", "page").splitlines()[0]
        self.assertIn("set by the principal on the web page", first)
        self.assertNotIn("hansa init", first)

    def test_explain_of_no_such_lane_or_provider_fails(self):
        for args, words in ((("lane", "zz"), ("no lane zz", "lanes: a")),
                            (("provider", "zz"), ("no provider zz", "claude"))):
            with self.subTest(args=args), self.assertRaises(SystemExit) as done:
                self.hansa("explain", *args)
            self.assertNotIn(done.exception.code, (0, None))
            for word in words:
                self.assertIn(word, str(done.exception.code))
        self.assertIn("lane a", self.hansa("explain", "lane", "a"))

    def test_explain_history_of_no_such_lane_fails(self):
        with self.assertRaises(SystemExit) as done:
            self.hansa("explain", "history", "lane", "zz")
        self.assertNotIn(done.exception.code, (0, None))
        self.assertIn("no lane zz", str(done.exception.code))
        self.assertIn("lanes: a", str(done.exception.code))
        with self.assertRaises(SystemExit) as done:
            self.hansa("explain", "history", "provider", "zz")
        self.assertIn("no provider zz", str(done.exception.code))
        self.assertIn("lanes.a.repo", self.hansa("explain", "history", "lane", "a"))

    def test_explain_history_shows_local_time_as_status_does(self):
        from hansa import history
        with unittest.mock.patch("hansa.history.now", return_value=1900000100):
            self.hansa("concurrency", "2")
        shown = self.hansa("explain", "history", "--last", "1")
        local = time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000100))
        self.assertIn(local + "  coordinator (hansa concurrency)", shown)
        self.assertNotRegex(shown, r"\d\d:\d\d:\d\dZ")
        self.assertEqual(history.read(self.desk, last=1)["entries"][0]["ts"], 1900000100)  # the JSON keeps it

    def test_explain_history_last_counts_commands(self):
        self.hansa("concurrency", "2")
        self.hansa("lane", "add", "g", "--like", "a")
        added = [e["path"] for e in self.history_entries() if e.get("command") == "hansa lane add"]
        self.assertGreater(len(added), 2)
        shown = self.hansa("explain", "history", "--last", "2")
        for path in added:
            self.assertIn(path + ":", shown)
        self.assertIn("(hansa concurrency)", shown)
        self.assertIn("concurrency: 1 → 2", shown)
        self.assertNotIn("(hansa init)", shown)
        one = self.hansa("explain", "history", "--last", "1")
        self.assertIn("lanes.g.repo:", one)
        self.assertNotIn("concurrency", one)

    def test_explain_history_of_a_new_desk_is_one_change(self):
        lines = self.hansa("explain", "history").splitlines()[1:]
        heads = [line for line in lines if not line.startswith("  ")]
        self.assertEqual(len(heads), 1, heads)
        self.assertIn("hansa init", heads[0])
        fields = [line for line in lines if line.startswith("  ")]
        self.assertEqual(len(fields), len(self.history_entries()))
        self.assertTrue(any(line.startswith("  lanes.a.repo:") for line in fields))

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_explain_server_asks_once_whether_hansa_serve_runs(self):
        from hansa import run
        asked = []
        with unittest.mock.patch("hansa.views.server_state", lambda d: asked.append(1) or run.server_state(d)):
            said = views.explain_text(self.desk, "server")
        self.assertEqual(len(asked), 1)
        self.assertIn("now: server NOT running", said)
        self.assertIn("web page: not served now, since hansa serve is not running", said)

    def test_explain_says_whether_the_principals_mailbox_rule_is_on(self):
        for enabled in (False, True, False):
            self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=enabled,
                                                              release_mailbox_allow=["Jane@RealMail.hansa", "@python.org"])),
                             {"ok": True, "problems": []})
            said = self.hansa("explain")
            self.assertIn(f"The mailbox rule (release_mailboxes) is {'on' if enabled else 'off'}", said)
            self.assertIn("reserved example domains at merges and releases", said)
            self.assertIn("The rule and allowlist are also the principal's, on the same page", said)
            self.assertIn("every added line", said)
            self.assertIn("release_mailbox_allow: Jane@RealMail.hansa, @python.org", said)
            self.assertIn("word(s) the principal keeps from going out", said)
            self.assertNotIn("more, all on the page", said)
        for count in (0, 20, 21, 500):
            with self.subTest(entries=count):
                entries = [f"person{i}@realmail.hansa" for i in range(count)]
                self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=entries)),
                                 {"ok": True, "problems": []})
                said = self.hansa("explain")
                shown = ", ".join(entries[:20]) if entries else "(empty)"
                self.assertIn("release_mailbox_allow: " + shown, said)
                if count > 20:
                    self.assertIn(f"and {count - 20} more, all on the page", said)
                    for hidden in entries[20:]:
                        self.assertNotIn(hidden, said)
                else:
                    self.assertNotIn("more, all on the page", said)

    def test_explain_lane_says_what_java_and_macos_mktemp_do_in_a_lane(self):
        out = views.explain_text(self.desk, "lane", "a")
        self.assertNotIn("Picked up JAVA_TOOL_OPTIONS", out)
        self.hansa("lane", "set", "a", "env", f"JAVA_HOME={self.tmp}")
        with unittest.mock.patch.object(views.sys, "platform", "linux"):
            out = views.explain_text(self.desk, "lane", "a")
        self.assertIn("every JVM prints `Picked up JAVA_TOOL_OPTIONS: ...` on stderr before anything else", out)
        self.assertIn('look for the line holding `version "`, not the first line', out)
        self.assertIn("MAVEN_ARGS=(-B ${MAVEN_ARGS:-})", out)
        self.assertNotIn("mkdtemp failed", out)
        with unittest.mock.patch.object(views.sys, "platform", "darwin"):
            out = views.explain_text(self.desk, "lane", "a")
        self.assertIn('mktemp -d "${TMPDIR:-/tmp}/name.XXXXXX" or mktemp -d -p "$TMPDIR"', out)

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_explain_provider_says_whose_connection_an_entry_uses_and_who_uses_one(self):
        self.assertEqual(self.desk.save_settings(self.connection_settings()), [])
        two = self.hansa("explain", "provider", "kimi-two")
        self.assertIn("connection: kimi", two)
        self.assertIn("https://api.example.test/anthropic", two)
        self.assertIn("model: k3", two)
        self.assertIn("present", two)  # kimi's key
        base = self.hansa("explain", "provider", "kimi")
        self.assertIn("also used by: kimi-two", base)
        self.assertNotIn("also used by", self.hansa("explain", "provider", "claude"))

    def test_explain_lane_names_codex_homes_and_shell_startup_files_kept_from_workers(self):
        s = self.codex_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        for extra in ((), ("--all",)):
            with self.subTest(extra=extra):
                lines = self.hansa("explain", "lane", "a", *extra).splitlines()
                codex = next(line for line in lines if "Codex homes" in line)
                self.assertIn(s["providers"]["codex"]["codex_home"], codex)
                self.assertIn("every run", codex)
                built_in = lines[lines.index(codex) + 1]
                for part in ("shell startup files", "home folder", "(built in)"):
                    self.assertIn(part, built_in)

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_explain_notify_lists_only_what_is_posted(self):
        text = views.explain_text(self.desk, "notify")
        self.assertNotIn("answered or closed", text)
        self.assertIn("hansa notify on, run from it, moves posting there", text)
        self.assertIn("a provider's timed rest leaving queued tasks without a ready provider", text)

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    def test_explain_provider_gives_the_last_ping_in_words_and_local_time(self):
        at = time.time() - 3600
        self.desk.set_provider_state("claude", check={"ok": True, "detail": "fake-model", "at": at, "seconds": 2.5})
        line = next(ln for ln in self.hansa("explain", "provider", "claude").splitlines() if "last ping:" in ln)
        self.assertIn("answered", line)
        self.assertIn(time.strftime("%Y-%m-%d %H:%M", time.localtime(at)), line)
        self.assertIn("fake-model", line)
        self.assertIn("2.5s", line)
        self.assertNotIn("{", line)
        self.desk.set_provider_state("claude", check={"ok": False, "detail": "no answer in 60s", "at": at, "seconds": 60})
        line = next(ln for ln in self.hansa("explain", "provider", "claude").splitlines() if "last ping:" in ln)
        self.assertIn("did not answer", line)
        self.assertIn("no answer in 60s", line)

    def test_explain_task_points_to_show_and_forwards_its_output(self):
        tid = self.desk.new_task("A task to look at")
        said = self.hansa("explain", "task", tid)
        pointer, output = said.split("\n", 1)
        self.assertIn(f"hansa explain task {tid} is now hansa show {tid}", pointer)
        self.assertEqual(output, self.hansa("show", tid))
        self.assertNotIn("task ID", self.hansa("help", "explain"))
        self.assertNotIn("task <id>", self.hansa("explain"))

    def test_explain_lane_names_who_gets_the_allow_list_and_the_web_tools_sites(self):
        explained = views.explain_text(self.desk, "lane", "a")
        self.assertIn("web tools (Claude Code's own, outside the sandbox's network list): none", explained)
        s = self.desk.settings()
        s["lanes"]["a"]["network"] = ["registry.npmjs.org"]
        s["lanes"]["a"]["allow"] = ["WebFetch(domain:docs.python.org)", "WebFetch(domain:*.python.org)", "WebSearch"]
        self.assertEqual(self.desk.save_settings(s), [])
        explained = views.explain_text(self.desk, "lane", "a")
        self.assertIn("given to the lane's workers and verifiers", explained)
        self.assertIn("network during a task: registry.npmjs.org", explained)
        self.assertIn("WebFetch reaches only: docs.python.org, *.python.org", explained)
        self.assertIn("WebSearch: sends search queries out of the machine", explained)
        s["lanes"]["a"]["allow"] = ["WebFetch"]  # saved before it was refused: shown as ignored
        self.desk.settings_path.write_text(json.dumps(s))
        explained = views.explain_text(self.desk, "lane", "a")
        self.assertIn("WebFetch (ignored: it lets a worker fetch any site", explained)
        self.assertIn("web tools (Claude Code's own, outside the sandbox's network list): none", explained)

    def test_explain_lane_marks_a_write_entry_a_run_would_leave_out(self):
        home = (self.tmp / "home").resolve()
        home.mkdir()
        own, pip = str(home / "hansa-cache" / "a" / "pip"), str(home / ".cache" / "pip")
        with as_home(home):
            s = self.desk.settings()
            s["lanes"]["a"]["write"] = [own]
            write_json(self.desk.settings_path, s)
            text = views.explain_text(self.desk, "lane", "a")
            self.assertIn(f"  folders a worker may also write (a build or test tool's cache): {own}\n", text)
            self.assertNotIn("a run leaves out", text)
            s["lanes"]["a"]["write"] = [pip, own, str(home / "go" / "pkg" / "mod")]  # saved before the fences
            write_json(self.desk.settings_path, s)
            lines = views.explain_text(self.desk, "lane", "a").splitlines()
            at = lines.index(f"  folders a worker may also write (a build or test tool's cache): {own}")
            self.assertTrue(lines[at + 1].startswith(f"    a run leaves out {pip}: it is inside {home}, the home folder, "
                                                     "where a write list may hold only plain folders"), lines[at + 1])
            self.assertTrue(lines[at + 2].startswith(f"    a run leaves out {home / 'go' / 'pkg' / 'mod'}: it would open "
                                                     f"{home / 'go'}, Go's default GOPATH"), lines[at + 2])
            self.assertTrue(lines[at + 1].endswith("(the write list is changed with hansa lane set)"))
            s["lanes"]["a"]["write"] = [pip]
            write_json(self.desk.settings_path, s)
            self.assertIn("  folders a worker may also write (a build or test tool's cache): none\n    a run leaves out ",
                          views.explain_text(self.desk, "lane", "a"))

    def test_explain_lists_shell_startup_files_kept_from_workers(self):
        from hansa.desk import HOME_STARTS, home_secrets
        for system in ("linux", "darwin"):
            with self.subTest(system=system), as_home(self.tmp), unittest.mock.patch.object(sys, "platform", system):
                explained = self.hansa("explain", "lane", "a", "--all")
                for name in HOME_STARTS[0][1]:
                    self.assertIn("~/" + name, explained)
                short = self.hansa("explain", "lane", "a")
                self.assertIn(f"{len(home_secrets())} names", short)
                denial = next(line for line in short.splitlines() if "may not read (" in line)
                for part in ("missing built-in names", "refused too", "except shell startup paths", "left out"):
                    self.assertIn(part, denial)

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_explain_lane_names_the_command_that_made_or_last_changed_it(self):
        first = views.explain_text(self.desk, "lane", "a").splitlines()[0]
        self.assertEqual(first, "lane a (made with hansa init; not by the principal on the web page)")
        other = self.tmp / "other"
        other.mkdir()
        sh("git", "init", "-q", "-b", "dev", cwd=other)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init", cwd=other)
        self.hansa("lane", "add", "b", "--repo", str(other))
        self.assertEqual(views.explain_text(self.desk, "lane", "b").splitlines()[0],
                         "lane b (made with hansa lane add; not by the principal on the web page)")
        self.hansa("lane", "set", "b", "max_turns", "50")
        self.hansa("lane", "set", "a", "timeout_min", "50")
        self.assertEqual(views.explain_text(self.desk, "lane", "b").splitlines()[0],
                         "lane b (made with hansa lane add; last changed with hansa lane set b max_turns; "
                         "not by the principal on the web page)")
        self.desk.events_path.write_text("")  # the settings history alone names the commands
        self.assertEqual(views.explain_text(self.desk, "lane", "b").splitlines()[0],
                         "lane b (made with hansa lane add; last changed with hansa lane set b max_turns; "
                         "not by the principal on the web page)")
        (self.desk.state_dir / "settings-history.jsonl").write_text("")  # a desk from before hansa recorded them
        self.assertIn("set by the coordinator with hansa lane add or hansa lane set",
                      views.explain_text(self.desk, "lane", "b").splitlines()[0])

    def test_explain_lane_names_the_locale_its_commands_get_and_where_from(self):
        import hansa.run as run

        def line():
            return next(x for x in views.explain_text(self.desk, "lane", "a").splitlines() if "  locale of" in x)
        gone = {"state": "gone", "pid": None, "quiet": None, "answers": False}
        with unittest.mock.patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}), \
                unittest.mock.patch.object(run, "server_state", lambda desk: gone):
            os.environ.pop("LC_ALL", None)
            self.assertIn("LANG=zh_CN.UTF-8, from this shell's environment", line())
            self.assertIn("hansa serve does not run, and nothing runs without it", line())
            self.assertNotIn("lane try", line())  # a try refuses without serve: it runs nothing here
            self.assertIn("hansa lane set a env ... LC_ALL=C.UTF-8", line())
            self.hansa("lane", "set", "a", "env", "LC_ALL=")  # empty: as if not set
            self.assertIn("LANG=zh_CN.UTF-8, from this shell's environment", line())
            self.assertIn("hansa lane set a env ... LC_ALL=C.UTF-8", line())
            self.hansa("lane", "set", "a", "env", "LC_ALL=C.UTF-8")
            self.assertIn("LC_ALL=C.UTF-8, from the lane's env", line())
            self.assertNotIn("hansa lane set a env", line())
        up = {"state": "up", "pid": os.getpid(), "quiet": 0, "answers": True}
        self.hansa("lane", "set", "a", "env")
        with unittest.mock.patch.dict(os.environ, {"LANG": "en_US.UTF-8"}):
            os.environ.pop("LC_ALL", None)
            run.record_serve_locale(self.desk)  # as hansa serve starts
        with unittest.mock.patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}), \
                unittest.mock.patch.object(run, "server_state", lambda desk: up):
            self.assertIn("LANG=en_US.UTF-8, from hansa serve's environment", line())  # not this shell's

    # -- releases (hansa release; hansa/release.py) --------------------------------------------------------------
    def test_explain_release_target_separates_last_sent_and_request(self):
        from hansa import release
        self.with_targets(pub="true", empty="true")
        self.hansa("release", "a", "pub")
        self.assertEqual(self.settle_release_after_yes(1)["state"], "done")
        sent = release.get(self.desk, 1)
        self.hansa("release", "a", "pub")
        self.hansa("release", "--stop", "2")
        text = self.hansa("explain", "lane", "a")
        self.assertIn("last release of pub: #1", text)
        self.assertIn(sent["commit"][:10], text)
        self.assertIn(release.when(sent["ended"]), text)
        self.assertIn("last request of pub: #2", text)
        self.assertIn("last release of empty: none", text)
        target_line = next(x for x in text.splitlines() if "release target pub:" in x)
        self.assertEqual(target_line.strip(), "release target pub: true")

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_explain_lane_reports_check_times_repetition_and_release_file_matches(self):
        rows = [
            (1, [60] * 5 + [100] * 3, "check"),
            (2, [60] * 5 + [70] * 3, "check"),
            (3, [60], "check"),
            (4, [60, 120], "check"),
            (5, [60] * 5 + [100] * 3, "merge_check_result"),
            (6, [], "check"),
            (7, [], "check"),
            (8, [], "check"),
            (9, [], "check"),
            (10, [], "check"),
            (11, [], "check"),
            (12, [60, 120], "merge_check_result"),
            (13, [], "check"),
            (14, [], "check"),
        ]
        fixed_now = time.time()
        for row, seconds, field in rows:
            with self.subTest(row=row):
                desk = init_desk(self.tmp / f"explain-{row}", str(self.repo), "a")
                s = desk.settings()
                ln = s["lanes"]["a"]
                ln.update(check="make lint", merge_check="make test-all")
                if row in (5, 9, 10, 12):
                    s["lanes"]["m"] = {**ln, "merge_lane": True}
                if row == 9:
                    ln["merge_check"] = "make lint && make all"
                    s["lanes"]["m"]["merge_check"] = "make test"
                if row == 10:
                    ln.pop("merge_check")
                    s["lanes"]["m"]["merge_check"] = " make   lint && make all "
                if row == 12:
                    s["lanes"]["b"] = dict(ln)
                    s["lanes"]["m"].pop("check")
                if row == 13:
                    ln.pop("check")
                if row == 6:
                    ln["merge_check"] = " make   lint  && make test-all "
                if row == 8:
                    ln["release_files"] = ["pom.xml", "tools/**"]  # count order, not settings order
                if row in (11, 14):
                    ln["release_files"] = ["tools/**"]
                self.assertEqual(desk.save_settings(s), [])

                def record(duration, index, **changes):
                    ended = fixed_now - 10000 + index * 200
                    result = {"command": "make lint" if field == "check" else "make test-all",
                              "ok": index % 2 == 0, "exit": 0 if index % 2 == 0 else 1,
                              "note": "", "seconds": duration}
                    if field == "merge_check_result":
                        result.update(at=ended, lane="m" if index % 2 else "a")
                    result.update(changes)
                    if row == 12:
                        result["lane"] = "m"
                    tid = desk.new_task(f"Run {index}", lane="b" if row == 12 and index else "a")
                    desk.update(tid, state="done", check_started=ended - duration, **{field: result})
                    if row == 4:
                        desk.update(tid, merge_check_result={**result, "at": ended})

                # Record out of chronological order so task ids cannot determine newest first.
                for i in reversed(range(len(seconds))):
                    record(seconds[i], i)
                if row == 4:
                    for i, change in enumerate((
                        {"ok": False, "exit": 143, "note": "stopped on request"},
                        {"ok": False, "exit": 143, "note": "stopped at the lane's time ceiling"},
                        {"ok": False, "exit": None, "note": "cancelled"},
                        {"ok": None, "exit": None, "could_not_run": True, "note": "could not run: no srt"},
                        {"ok": False, "exit": None, "note": "the check was interrupted"},
                        {"ok": False, "exit": 1, "note": "the lane's setup failed (exit 1), so the check did not run"},
                    ), 10):
                        record(999, i, **change)
                if row in (1, 4, 5):
                    # Other lanes and verifications do not supply this lane's task checks.
                    other = desk.new_task("Other lane", lane="b")
                    verify = desk.new_task("Verification", lane="a", kind="verify")
                    for tid in (other, verify):
                        desk.update(tid, check_started=fixed_now, **{field: {
                            "ok": True, "exit": 0, "seconds": 999, "at": fixed_now}})
                if row == 8:
                    for i, (days, files, state, lane) in enumerate([
                        (1, ["tools/a.sh", "tools/b.sh"], "merged", "a"),
                        (2, ["tools/nested/c.sh"], "merged", "a"),
                        (3, ["tools/d.sh"], "merged", "a"),
                        (4, ["tools/e.sh"], "merged", "a"),
                        (5, ["pom.xml"], "merged", "a"),
                        (15, ["tools/old.sh"], "merged", "a"),
                        (1, ["tools/unmerged.sh"], "done", "a"),
                        (1, ["tools/other.sh"], "merged", "b"),
                    ]):
                        tid = desk.new_task(f"Release file change {i}", lane=lane)
                        desk.update(tid, state=state, merged=fixed_now - days * 86400, files=files)
                if row == 11:
                    # Rename detection records only the destination; merge's --no-renames sees both paths.
                    (self.repo / "tools").mkdir()
                    (self.repo / "tools" / "x.sh").write_text("echo release\n")
                    sh("git", "add", "tools/x.sh", cwd=self.repo)
                    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Release tool",
                       cwd=self.repo)
                    base = self.git_out("rev-parse", "HEAD")
                    sh("git", "mv", "tools/x.sh", "x.sh", cwd=self.repo)
                    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Move tool",
                       cwd=self.repo)
                    head = self.git_out("rev-parse", "HEAD")
                    files = self.git_out("diff", "--name-only", "--find-renames", base, head).splitlines()
                    self.assertEqual(files, ["x.sh"])
                    tid = desk.new_task("Move release tool", lane="a")
                    desk.update(tid, state="merged", merged=fixed_now - 86400, base=base, head=head, files=files)
                    from hansa.cli import _release_files_touched
                    self.assertEqual(_release_files_touched(self.repo, desk.meta(tid), desk.settings()),
                                     (["tools/x.sh"], ["a"]))
                if row == 12:
                    # A check on another execution lane and a verification do not supply m's timings.
                    for lane, kind, ran_on in (("a", "task", "a"), ("b", "verify", "m")):
                        tid = desk.new_task("Not m's task merge check", lane=lane, kind=kind)
                        desk.update(tid, merge_check_result={"ok": True, "exit": 0, "seconds": 999,
                                                             "at": fixed_now, "lane": ran_on})
                if row == 14:
                    tid = desk.new_task("Release tool change", lane="a")
                    desk.update(tid, state="merged", merged=fixed_now - 86400,
                                base=self.git_out("rev-parse", "HEAD"), head=self.git_out("rev-parse", "HEAD"),
                                files=["tools/x.sh"])
                    self.repo.rename(self.tmp / "moved-repo")

                def explain():
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), unittest.mock.patch("hansa.views.time.time", return_value=fixed_now):
                        main(["--desk", str(desk.root), "explain", "lane", "m" if row == 12 else "a"])
                    return out.getvalue()

                # Explaining derives the facts without changing the desk or adding any record.
                before = {p: p.read_bytes() for p in desk.root.rglob("*") if p.is_file()}
                shown = explain()
                self.assertEqual({p: p.read_bytes() for p in desk.root.rglob("*") if p.is_file()}, before)
                label = "merge check" if row == 5 else "task check"
                times = f"  {label} times (minutes, newest first): "
                if row in (1, 5):
                    self.assertIn(times + "1.67, 1.67, 1.67, 1.00, 1.00; median 1.67", shown)
                    self.assertIn(f"{label} is slower: last 3 average 1.67 minutes, the 5 before"
                                  " 1.00 minutes (1.7 times)", shown)
                    self.assertIn("Add a task to split the project's tests or run them in parallel", shown)
                    self.assertIn("use the merge check for what is slow (hansa help merge-check)", shown)
                elif row == 2:
                    self.assertIn(times + "1.17, 1.17, 1.17, 1.00, 1.00; median 1.17", shown)
                    self.assertNotIn("is slower", shown)
                elif row == 3:
                    self.assertIn("task check times: not enough runs yet", shown)
                    self.assertNotIn(times, shown)
                elif row == 4:
                    self.assertIn(times + "2.00, 1.00; median 1.50", shown)
                    self.assertIn("merge check times (minutes, newest first): 2.00, 1.00; median 1.50", shown)
                    self.assertNotIn("16.65", shown)
                elif row == 6:
                    self.assertIn("the merge check repeats the lane's check: every merge runs the lane's check again", shown)
                    self.assertIn("Use the lane's check for the quick tests and the merge check for the whole suite", shown)
                    # Equality also counts, with whitespace collapsed.
                    s["lanes"]["a"]["merge_check"] = "  make   lint "
                    self.assertEqual(desk.save_settings(s), [])
                    self.assertIn("the merge check repeats the lane's check", explain())
                elif row == 7:
                    self.assertNotIn("repeats the lane's check", shown)
                    # Positive control: the detector must exist, then remain silent again for unrelated commands.
                    s["lanes"]["a"]["merge_check"] = "make lint && make test-all"
                    self.assertEqual(desk.save_settings(s), [])
                    self.assertIn("repeats the lane's check", explain())
                    ln["merge_check"] = "make test-all"
                    self.assertEqual(desk.save_settings(s), [])
                    self.assertNotIn("repeats the lane's check", explain())
                elif row == 8:
                    self.assertIn("release_files matches (tasks merged in the last 14 days, requiring verification): "
                                  "tools/**: 4, pom.xml: 1", shown)
                    self.assertIn("release_files lists only what a release runs outside the sandbox", shown)
                    self.assertIn("an entry that 3 or more tasks touch may be wider than that (hansa help release-files)", shown)
                elif row == 9:
                    self.assertIn("merge check before merging: make test; in lane m's", shown)
                    self.assertNotIn("repeats the lane's check", shown)
                elif row == 10:
                    self.assertIn("in lane m's", shown)
                    self.assertIn("the merge check repeats the lane's check: every merge runs the lane's check again", shown)
                    self.assertIn("Use the lane's check for the quick tests and the merge check for the whole suite", shown)
                elif row == 11:
                    self.assertIn("release_files matches (tasks merged in the last 14 days, requiring verification): "
                                  "tools/**: 1", shown)
                    self.assertNotIn("an entry that 3 or more tasks touch", shown)
                elif row == 12:
                    self.assertIn("merge check times (minutes, newest first): 2.00, 1.00; median 1.50", shown)
                    self.assertNotIn("task check", shown)
                    self.assertNotIn("16.65", shown)
                elif row == 13:
                    self.assertIn("check after each task: none", shown)
                    self.assertIn("task check times: no check", shown)
                    self.assertNotIn("task check times: not enough runs yet", shown)
                elif row == 14:
                    self.assertIn("check after each task: make lint", shown)
                    self.assertIn("task check times: not enough runs yet", shown)
                    self.assertIn("merge check times: not enough runs yet", shown)
                    self.assertEqual([line for line in shown.splitlines() if "counts could not be read" in line],
                                     ["  release_files counts could not be read: No such file or directory."])
                    self.assertNotIn("release_files matches", shown)
                    self.assertIn("  standing instructions:", shown)

    def test_explain_gives_the_reason_a_tick_lapsed(self):
        script = self.tmp / "release.sh"
        script.write_text("true\n")
        self.with_targets(pub=f"sh {script}")
        self.tick_targets("pub")
        script.write_text("true\n# changed\n")
        said = self.hansa("explain")
        self.assertIn(f"outside file {script.resolve()} changed since the list was saved", said)
        self.assertNotIn("repository, base branch or release command", said)

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_settings_history_shows_set_and_cleared_in_both_languages_and_keeps_old_records(self):
        self.run_settings_fix_scenario("history-key-actions")

    # -- the principal's alert command (hansa/alert.py) ------------------------------------------------------------
    def test_explain_reports_saved_alert_status(self):
        cmd = "example-alert --destination example-route --key example-value"
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": cmd}))["ok"])
        saved = self.desk.settings()
        for shown in (alert.explain_line(saved), alert.explain_line(saved, self.desk), self.hansa("explain")):
            for part in ("example-alert", "example-route", "example-value"):
                self.assertNotIn(part, shown)
            self.assertIn("alert command is set", shown)
            self.assertIn("saved on the page", shown)
            self.assertIn(time.strftime("%Y-%m-%d %H:%M", time.localtime(saved["alert"]["at"])), shown)
        self.assertEqual(public_settings(self.desk)["settings"]["alert"]["command"], cmd)

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------
    def test_explain_the_page_and_the_card_list_the_turn_and_credit_alerts(self):
        self.alert_fake()
        said = self.hansa("explain")
        self.assertIn("a provider runs out of credit", said)
        self.assertIn("a provider does not know its configured model", said)
        self.assertIn("your turns keep ending with an API error", said)
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        en = next(x for x in ui.splitlines() if 'alertCmd:"Alert command' in x)
        zh = next(x for x in ui.splitlines() if 'alertCmd:"提醒命令' in x)
        self.assertIn("a provider runs out of credit", en)
        self.assertIn("a provider does not know its configured model", en)
        self.assertIn("the coordinator's turns keep ending with an API error", en)
        self.assertIn("服务商余额不足", zh)
        self.assertIn("服务商不认识所设模型", zh)
        self.assertIn("协调员的轮次接连因 API 错误结束", zh)
        card = " ".join((Path(__file__).resolve().parent.parent / "hansa" / "card.md").read_text().split())
        line = card[card.index("`coordinator` alerts say"):][:400]
        self.assertIn("keeps ending its turns with an API error", line)
        self.assertIn("ran out of credit", line)

    def test_explain_lane_on_linux_says_the_mount_table_can_call_a_writable_folder_read_only(self):
        for linux in (False, True):
            with unittest.mock.patch.object(account, "LINUX", linux):
                text = views.explain_text(self.desk, "lane", "a")
            for said in ("FileStore.isReadOnly", "findmnt", "trust the error of the write itself",
                         "is a folder of its own on the desk's disk, in .hansa/tmp, which no other run can read",
                         "does not list the empty files the sandbox puts at the top of the worktree"):
                (self.assertIn if linux else self.assertNotIn)(said, text)
