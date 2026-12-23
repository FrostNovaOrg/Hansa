"""The tests of forbidden words (the word and mailbox scans, lane exceptions and pattern characters), moved out of tests/test_hansa.py's DeskTest."""
import ast
import contextlib
import errno
import inspect
import io
import json
import os
import re
import shlex
import shutil
import signal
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
from hansa.desk import Desk, now, public_settings, validate, write_json, write_problems  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from hansa import account, alert, cli, cost, notify, plugin, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.web import _save_settings as save_from_page  # noqa: E402
from tests.kit import setUpModule, macos_match, sandbox_glob, sh  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class ForbiddenWordsTest(DeskCase):
    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_hansa_git_refuses_grep_pattern_files_and_submodule_options(self):
        patterns = self.tmp / "patterns"
        patterns.write_text("demo\n")
        calls = [
            ("grep", "-f", str(patterns)),
            ("grep", f"-if{patterns}"),
            ("grep", "--recurse-submodules", "demo"),
            ("grep", "--recurse", "demo"),
        ]
        calls += [(cmd, opt) for cmd in ("diff", "show", "log")
                  for opt in ("--submodule", "--submodule=diff", "--submodule=log", "--submodule=short")]
        calls += [(cmd, opt) for cmd in ("diff", "show", "log", "status")
                  for opt in ("--ignore-submodules=none", "--ignore-submodules=untracked")]
        calls.append(("status", "--no-ignore-submodules"))
        for cmd, option, *args in calls:
            with self.subTest(cmd=cmd, option=option):
                code, out, err = self.hansa_git("a", cmd, option, *args)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"{option} is refused", err)
                self.assertIn("Nothing was run", err)
        # Attached values and pathspecs are data, even if they look like a refused option.
        self.assertEqual(self.hansa_git("a", "grep", "-ef"), (1, "", ""))
        (self.repo / "--untracked").write_text("demo\n")
        self.git_out("add", "--", "--untracked")
        self.assertEqual(self.hansa_git("a", "grep", "demo", "--", "--untracked"), (0, "--untracked:demo\n", ""))

    def test_dangling_forbidden_exceptions_refuse_every_settings_save_privately(self):
        kept = {"entry": "private-phrase", "lanes": ["a"]}
        dangling = {"entry": "never-print-this-entry", "lanes": ["a", "b"]}
        settings = {**self.desk.settings(), "release_forbidden": [kept["entry"]],
                    "release_forbidden_except": [kept, dangling]}
        reason = "release_forbidden_except: exception 2 (lanes a, b) names no entry in release_forbidden"
        before = self.desk.settings_path.read_bytes()
        self.assertEqual(save_from_page(self.desk, {"settings": settings}),
                         {"ok": False, "problems": [reason], "problem_details": [{"code": "field_rule", "values": {
                             "field": "release_forbidden_except", "reason": "exception_missing", "entry": 2, "lanes": ["a", "b"]}}]})
        self.assertEqual(self.desk.settings_path.read_bytes(), before)
        # A legacy desk loads unchanged, but every writer refuses its dangling exception.
        write_json(self.desk.settings_path, settings)
        before = self.desk.settings_path.read_bytes()
        self.assertEqual(public_settings(self.desk)["problems"], [reason])
        self.assertEqual(self.desk.save_settings({**settings, "cool_minutes": 9}), [reason])
        for command in (("concurrency", "2"), ("hide", str(self.tmp / "private-keys"))):
            with self.subTest(command=command):
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as refused:
                    main(["--desk", str(self.desk.root), *command])
                said = str(refused.exception.code) + output.getvalue()
                self.assertIn(reason, said)
                for entry in (kept["entry"], dangling["entry"]):
                    self.assertNotIn(entry, said)
                self.assertEqual(self.desk.settings_path.read_bytes(), before)
        self.assertEqual(save_from_page(self.desk, {"settings": {**settings, "release_forbidden": []}}),
                         {"ok": False, "problems": [
                             "release_forbidden_except: exception 1 (lanes a) names no entry in release_forbidden",
                             reason], "problem_details": [{"code": "field_rule", "values": {
                                 "field": "release_forbidden_except", "reason": "exception_missing", "entry": i, "lanes": lanes}}
                                 for i, lanes in ((1, ["a"]), (2, ["a", "b"]))]})

    def test_forbidden_exception_identity_is_the_scans_exact_entry(self):
        from hansa import release
        for entry, line in ((r"re:secret-\d+", "secret-42"), (" private-phrase ", " private-phrase "),
                            (r" re:secret-\d+ ", r" re:secret-\d+ ")):
            with self.subTest(entry=entry):
                settings = {**self.desk.settings(), "release_forbidden": [entry],
                            "release_forbidden_except": [{"entry": entry, "lanes": ["a"]}]}
                self.assertEqual(save_from_page(self.desk, {"settings": settings}), {"ok": True, "problems": []})
                self.assertEqual(release.title_hits(line, release.lane_words(self.desk.settings(), "a")), [])
                self.assertEqual(release.title_hits(line, release.lane_words(self.desk.settings(), "b")), [entry])
                # Patterns are identified by their spelling, not by what they match; spaces stay significant.
                other = entry.strip() if entry != entry.strip() else "secret-42"
                settings["release_forbidden_except"][0]["entry"] = other
                self.assertEqual(save_from_page(self.desk, {"settings": settings})["problems"], [
                    "release_forbidden_except: exception 1 (lanes a) names no entry in release_forbidden"])

    def test_dangling_forbidden_exception_without_lanes_reason(self):
        settings = {**self.desk.settings(), "release_forbidden": [],
                    "release_forbidden_except": [{"entry": "private-orphan", "lanes": []}]}
        reason = "release_forbidden_except: exception 1 (no lanes) names no entry in release_forbidden"
        self.assertEqual(save_from_page(self.desk, {"settings": settings}),
                         {"ok": False, "problems": [reason], "problem_details": [{"code": "field_rule", "values": {
                             "field": "release_forbidden_except", "reason": "exception_missing", "entry": 1, "lanes": []}}]})
        write_json(self.desk.settings_path, settings)
        self.assertEqual(self.desk.save_settings(settings), [reason])
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.forbidden_exception_page("exception-dangling", settings, language)
                self.assertIn(reason if language == "en" else "第 1 条豁免（未选工作线）", shown["warning"])
                self.assertIn(reason, shown["refused"])

    def test_page_offers_current_forbidden_entries_for_exceptions(self):
        entries = ["private-phrase", r"re:secret-\d+", " padded-entry "]
        settings = {**self.desk.settings(), "release_forbidden": entries,
                    "release_forbidden_except": [{"entry": entries[0], "lanes": ["a"]}]}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.forbidden_exception_page("exception-choice", settings, language)
                self.assertEqual(shown["tag"], "select")
                self.assertEqual(shown["options"], ["", *entries])
                self.assertEqual(shown["posted"]["settings"]["release_forbidden_except"],
                                 [{"entry": entries[1], "lanes": ["a"]}])
                self.assertTrue(save_from_page(self.desk, shown["posted"])["ok"])

    def test_page_removing_forbidden_entry_drops_its_exceptions_in_save(self):
        settings = {**self.desk.settings(), "release_forbidden": ["private-phrase", "kept"],
                    "release_forbidden_except": [{"entry": "private-phrase", "lanes": ["a"]},
                                                 {"entry": "private-phrase", "lanes": ["b", "c"]},
                                                 {"entry": "kept", "lanes": ["a"]}]}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.forbidden_exception_page("exception-removal", settings, language)
                self.assertIn("its 2 lane exceptions go with it" if language == "en" else "其 2 项工作线豁免也会移除",
                              shown["notice"])
                self.assertNotIn("its 1 lane exception goes with it" if language == "en" else "其 1 项工作线豁免也会移除",
                                 shown["notice"])
                self.assertEqual(shown["posted"]["settings"]["release_forbidden"], ["kept"])
                self.assertEqual(shown["posted"]["settings"]["release_forbidden_except"],
                                 [{"entry": "kept", "lanes": ["a"]}])
                self.assertEqual(shown["options"], ["", "kept"])
                self.assertTrue(save_from_page(self.desk, shown["posted"])["ok"])

    def test_page_edit_and_revert_forbidden_entry_keeps_exceptions_in_save(self):
        settings = {**self.desk.settings(), "release_forbidden": ["secret", "kept"],
                    "release_forbidden_except": [{"entry": "secret", "lanes": ["a"]},
                                                 {"entry": "secret", "lanes": ["b", "c"]},
                                                 {"entry": "kept", "lanes": ["a"]}]}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.forbidden_exception_page("exception-edit-revert", settings, language)
                self.assertIn("its 2 lane exceptions go with it" if language == "en" else "其 2 项工作线豁免也会移除",
                              shown["duringNotice"])
                self.assertEqual(shown["duringExceptions"], settings["release_forbidden_except"])
                self.assertNotIn("its 2 lane exceptions" if language == "en" else "其 2 项工作线豁免", shown["notice"])
                self.assertEqual(shown["posted"]["settings"]["release_forbidden_except"],
                                 settings["release_forbidden_except"])
                self.assertTrue(save_from_page(self.desk, shown["posted"])["ok"])

    def test_page_forbidden_exception_removal_notice_absent_at_load(self):
        settings = {**self.desk.settings(), "release_forbidden": ["secret"],
                    "release_forbidden_except": [{"entry": "secret", "lanes": ["a"]}]}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.forbidden_exception_page("exception-notice-load", settings, language)
                self.assertNotIn('Removing "secret"' if language == "en" else '移除 "secret" 时', shown["notice"])

    def test_page_forbidden_words_trim_typed_lines_and_keep_stored_padding(self):
        settings = {**self.desk.settings(), "release_forbidden": [" stored ", "secret"],
                    "release_forbidden_except": [{"entry": " stored ", "lanes": ["a"]}]}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.forbidden_exception_page("exception-padding", settings, language)
                self.assertEqual(shown["posted"]["settings"]["release_forbidden"], [" stored ", "secret", "padded"])
                self.assertEqual(shown["posted"]["settings"]["release_forbidden_except"],
                                 settings["release_forbidden_except"])
                self.assertTrue(save_from_page(self.desk, shown["posted"])["ok"])

    def test_page_pending_forbidden_removal_survives_refusal_and_row_edits(self):
        settings = {**self.desk.settings(), "release_forbidden": ["secret", "kept"],
                    "release_forbidden_except": [{"entry": "secret", "lanes": ["a"]},
                                                 {"entry": "secret", "lanes": ["b", "c"]},
                                                 {"entry": "kept", "lanes": ["a"]}]}
        for language in ("en", "zh"):
            for scenario in ("exception-draft-refused", "exception-draft-stale"):
                with self.subTest(language=language, scenario=scenario):
                    shown = self.forbidden_exception_page(scenario, settings, language)
                    self.assertEqual(shown["firstPost"]["settings"]["release_forbidden_except"],
                                     [{"entry": "kept", "lanes": ["a"]}])
                    self.assertEqual(shown["draftExceptions"], settings["release_forbidden_except"] +
                                     [{"entry": "new-entry", "lanes": ["a"]}])
                    self.assertEqual(shown["posted"]["settings"]["release_forbidden_except"],
                                     settings["release_forbidden_except"])
                    self.assertTrue(save_from_page(self.desk, shown["posted"])["ok"])

    def test_forbidden_exception_lapses_when_its_lane_base_changes(self):
        from hansa import release
        word = "lane-private-word"
        recorded = self.excepted_on_web(word)
        self.git_out("branch", "public")
        self.hansa("lane", "set", "web", "base", "public")
        self.assertEqual(release.lane_words(self.desk.settings(), "web"), [word])
        self.assertIn("Nothing was queued", self.refused("add", "Work", "--lane", "web", "--title", word))
        explained = self.hansa("explain", "lane", "web")
        self.assertIn("0 forbidden entry/entries excepted on this lane", explained)
        self.assertIn("no longer counts", explained)
        self.assertIn("base branch changed since the exception was saved: now public", explained)
        self.assertNotIn(word, explained)
        # the page asks the function hansa explain asks
        with unittest.mock.patch.object(release, "lapsed_exceptions", wraps=release.lapsed_exceptions) as asked:
            [lapsed] = public_settings(self.desk)["forbidden_except_lapsed"]
        self.assertTrue(asked.called)
        self.assertEqual((lapsed["entry"], lapsed["lane"]), (word, "web"))
        self.assertIn("now public", lapsed["why"])
        self.assertIn("基础分支", lapsed["why_zh"])
        # a save on the page of something else keeps what the exception recorded: it still does not count
        self.assertEqual(self.page_save(lambda s: s.update(cool_minutes=7)), {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["release_forbidden_except"], [recorded])
        self.assertEqual(release.lane_words(self.desk.settings(), "web"), [word])
        if not shutil.which("node"):
            self.skipTest("needs node to show the page's exception rows")
        for language, said in (("en", "now public"), ("zh", "基础分支")):
            shown = self.lapsed_exception_page(language)
            self.assertIn("web", shown["warning"])
            self.assertIn(said, shown["warning"])
            self.assertFalse(shown["still"])
            self.assertEqual(shown["posted"]["settings"]["release_forbidden_except"], [{**recorded, "as": {"web": None}}])

    def test_forbidden_exception_lapses_when_its_lane_is_added_again_on_another_repository(self):
        from hansa import release
        word = "lane-private-word"
        self.excepted_on_web(word)
        other = self.tmp / "other"
        other.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=other)
        (other / "README.md").write_text("other\n")
        sh("git", "add", ".", cwd=other)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=other)
        self.hansa("lane", "remove", "web")
        self.hansa("lane", "add", "web", "--repo", str(other))
        self.assertEqual(release.lane_words(self.desk.settings(), "web"), [word])
        self.assertIn("Nothing was queued", self.refused("add", "Work", "--lane", "web", "--title", word))
        explained = self.hansa("explain", "lane", "web")
        self.assertIn("0 forbidden entry/entries excepted on this lane", explained)
        self.assertIn(f"repository changed since the exception was saved: now {other.resolve()}", explained)
        [lapsed] = public_settings(self.desk)["forbidden_except_lapsed"]
        self.assertEqual((lapsed["entry"], lapsed["lane"]), (word, "web"))
        self.assertIn("仓库", lapsed["why_zh"])

    def test_forbidden_exception_saved_again_on_the_page_records_the_lane_as_it_is_now(self):
        from hansa import release
        word = "lane-private-word"
        recorded = self.excepted_on_web(word)
        self.assertEqual(self.desk.settings()["release_forbidden_except"], [recorded])
        self.git_out("branch", "public")
        self.hansa("lane", "set", "web", "base", "public")
        # the page's button to save it again sends null for the lane: recorded as the lane is now, it counts again
        def again(s):
            s["release_forbidden_except"][0]["as"]["web"] = None
        self.assertEqual(self.page_save(again), {"ok": True, "problems": []})
        recorded = {**recorded, "as": {"web": {"repo": str(self.repo.resolve()), "base": "public"}}}
        self.assertEqual(self.desk.settings()["release_forbidden_except"], [recorded])
        self.assertEqual(release.lane_words(self.desk.settings(), "web"), [])
        self.assertEqual(public_settings(self.desk)["forbidden_except_lapsed"], [])
        self.assertIn("1 forbidden entry/entries excepted on this lane", self.hansa("explain", "lane", "web"))
        self.assertIn("queued for lane web", self.hansa("add", "Work", "--lane", "web", "--title", word))
        # what else the page sends in as is not taken
        def forged(s):
            s["release_forbidden_except"][0]["as"]["web"] = {"repo": "/elsewhere", "base": "main"}
        self.assertEqual(self.page_save(forged), {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["release_forbidden_except"], [recorded])

    def test_forbidden_exception_saved_before_repository_and_base_were_recorded_lapses_in_every_scan(self):
        from hansa import release
        word = "legacy-private-word"
        self.forbid(word)
        s = self.desk.settings()
        s["lanes"]["a"].update(env={"FAKE_WRITE": word, "FAKE_WRITE_FILE": "notes.txt"})
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("lane", "target", "a", "ship", "true")
        tid = self.desk.new_task("Add a note", lane="a")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        self.commit_in_repo("subject.txt", word + "\n")
        # as written before hansa recorded each lane's repository and base branch
        legacy = {"entry": word, "lanes": ["a"]}
        write_json(self.desk.settings_path, {**self.desk.settings(), "release_forbidden_except": [legacy]})
        self.assertEqual(public_settings(self.desk)["problems"], [])
        self.assertEqual(release.lane_exceptions(self.desk.settings(), "a"), [])
        self.assertEqual(release.lane_words(self.desk.settings(), "a"), [word])
        self.assertIn("Nothing was queued", self.refused("add", "Work", "--lane", "a", "--title", word))
        self.assertIn(word, self.refused("merge", tid))
        self.assertIn(word, self.refused("release", "a", "ship"))
        explained = self.hansa("explain", "lane", "a")
        self.assertIn("0 forbidden entry/entries excepted on this lane", explained)
        self.assertIn("saved before hansa recorded the lane's repository and base branch", explained)
        self.assertIn("save the exception again on the page", explained)
        [lapsed] = public_settings(self.desk)["forbidden_except_lapsed"]
        self.assertEqual((lapsed["entry"], lapsed["lane"]), (word, "a"))
        self.assertIn("仓库和基础分支", lapsed["why_zh"])
        # sent back as loaded by a save of something else, it stays as it was: it does not count
        self.assertEqual(self.page_save(lambda s: s.update(cool_minutes=7)), {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["release_forbidden_except"], [legacy])
        self.assertEqual(release.lane_words(self.desk.settings(), "a"), [word])
        if shutil.which("node"):
            shown = self.lapsed_exception_page("en")
            self.assertIn("saved before hansa recorded", shown["warning"])
            self.assertEqual(shown["posted"]["settings"]["release_forbidden_except"], [{**legacy, "as": {"a": None}}])
        # saved again on the page: recorded, and every scan takes it again
        def again(s):
            s["release_forbidden_except"][0]["as"] = {"a": None}
        self.assertEqual(self.page_save(again), {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["release_forbidden_except"],
                         [{**legacy, "as": {"a": {"repo": str(self.repo.resolve()), "base": "main"}}}])
        self.assertEqual(release.lane_words(self.desk.settings(), "a"), [])
        self.assertIn("queued for lane a", self.hansa("add", "Work", "--lane", "a", "--title", word))
        self.assertIn("merged into main", self.hansa("merge", tid))

    def test_forbidden_patterns_and_lane_exceptions_cases(self):
        from hansa import release, run
        pattern = r"re:\blane [a-k]\b"
        product = "Claude Code"

        def except_e(c):
            c.hansa("lane", "add", "e", "--like", "a")
            c.forbid(product)
            c.assertEqual(c.page_save(lambda s: s.update(
                release_forbidden_except=[{"entry": product, "lanes": ["e"]}])), {"ok": True, "problems": []})

        def finished(c, lane, line, path="notes.txt", **fields):
            s = c.desk.settings()
            s["lanes"][lane].update(env={"FAKE_WRITE": line, "FAKE_WRITE_FILE": path}, **fields)
            c.assertEqual(c.desk.save_settings(s), [])
            tid = c.desk.new_task("Add a note", lane=lane)
            c.assertEqual(c.settle(Dispatcher(c.desk), tid)["state"], "done")
            return tid

        def added_shape(c):
            entry = r"re:第\s*\d+\s*笔"
            c.forbid(entry)
            tid = finished(c, "a", "记录第 123 笔")
            head = c.desk.meta(tid)["head"]
            said = c.refused("merge", tid)
            c.assertIn(f'{head[:10]} notes.txt: 记录第 123 笔  ("{entry}")', said)
            c.assertIn("Nothing was merged", said)

        def message_shape(c):
            c.forbid(pattern)
            tid = finished(c, "a", "clean", commit_message="Lane B: {title}")
            c.assertIn("Lane B", c.refused("merge", tid))
            c.assertIn(pattern, c.refused("merge", tid))
            head = c.desk.meta(tid)["head"]
            c.assertNotEqual(release.scan_key(c.repo, "", head, [r"re:\d"], "true"),
                             release.scan_key(c.repo, "", head, [r"re:\D"], "true"))

        def title_shape(c):
            c.forbid(pattern)
            said = c.refused("add", "Work", "--lane", "a", "--title", "For Lane B")
            c.assertIn("--title holds", said)
            # The title refusal uses JSON quoting, as literal-word refusals do.
            c.assertIn(json.dumps(pattern), said)
            c.assertIn("Nothing was queued", said)
            c.assertEqual(c.desk.tasks(), [])

        def command_shape(c):
            c.forbid(pattern)
            said = c.hansa("lane", "target", "a", "ship", "echo Lane B")
            c.assertIn(f'Warning: lane a\'s release target ship holds "{pattern}"', said)
            c.assertEqual(c.desk.settings()["lanes"]["a"]["targets"]["ship"]["command"], "echo Lane B")
            said = c.refused("release", "a", "ship")
            c.assertIn(pattern, said)
            c.assertIn("release command: echo Lane B", said)

        def invalid_patterns(c):
            c.forbid("existing")
            before = c.desk.settings_path.read_bytes()
            for entry, why in (("re:(", "does not compile"), ("re:x*", "matches the empty string"),
                               ("re:" + "x" * 201, "at most 200 characters")):
                with c.subTest(entry=entry):
                    saved = c.page_save(lambda s: s.update(release_forbidden=[entry], cool_minutes=7))
                    c.assertFalse(saved["ok"])
                    c.assertIn(why, " ".join(saved["problems"]))
                    c.assertEqual(c.desk.settings_path.read_bytes(), before)
            c.forbid("re:" + "x" * 197)  # 200 characters including the prefix

        def literal_metacharacters(c):
            c.forbid("a.b")
            tid = finished(c, "a", "axb")
            c.assertIn("merged into main", c.hansa("merge", tid))
            tid = finished(c, "a", "a.b")
            c.assertIn('notes.txt: a.b  ("a.b")', c.refused("merge", tid))

        def excepted_merges(c):
            except_e(c)
            e = finished(c, "e", product, "e.txt")
            a = finished(c, "a", product, "a.txt")
            c.assertIn("merged into main", c.hansa("merge", e))
            c.assertIn(product, c.refused("merge", a))
            c.assertEqual(c.desk.meta(a)["state"], "done")

        def excepted_titles_commands_releases(c):
            except_e(c)
            c.assertIn("queued for lane e", c.hansa("add", "Work", "--lane", "e", "--title", product))
            c.assertIn("Nothing was queued", c.refused("add", "Work", "--lane", "a", "--title", product))
            command = "echo '" + product + "'"
            c.assertNotIn("Warning", c.hansa("lane", "target", "e", "ship", command))
            c.assertIn("Warning", c.hansa("lane", "target", "a", "ship", command))
            c.commit_in_repo("subject.txt", product + "\n")
            c.hansa("release", "e", "ship")
            c.assertEqual(release.get(c.desk, 1)["state"], "waiting")
            c.assertIn(product, c.refused("release", "a", "ship"))
            c.assertIn("1 forbidden entry/entries excepted on this lane", c.hansa("explain", "lane", "e"))
            c.assertIn("0 forbidden entry/entries excepted on this lane", c.hansa("explain", "lane", "a"))
            c.forbid(product, "unprinted-phrase")
            c.assertEqual(c.page_save(lambda s: s["release_forbidden_except"].append(
                {"entry": "unprinted-phrase", "lanes": ["e"]})), {"ok": True, "problems": []})
            c.assertNotIn("unprinted-phrase", c.hansa("explain", "lane", "e", "--all"))
            c.assertIn("2 forbidden entry/entries excepted on this lane", c.hansa("explain", "lane", "e"))
            c.assertIn("Nothing was queued", c.refused("add", "unprinted-phrase", "--lane", "a"))
            c.assertTrue(c.page_save(lambda s: s.update(release_forbidden=[product, "still-forbidden"],
                                                        release_forbidden_except=[{"entry": product, "lanes": ["e"]}]))["ok"])
            c.assertIn("Nothing was queued", c.refused("add", "still-forbidden", "--lane", "e"))
            # Excepting a word that looks like an address does not allow it through the mailbox rule.
            c.assertTrue(c.page_save(lambda s: s.update(release_forbidden=["jane@realmail.hansa"],
                                                        release_forbidden_except=[]))["ok"])
            c.assertEqual(c.page_save(lambda s: s.update(release_mailboxes=True, release_forbidden_except=[
                {"entry": "jane@realmail.hansa", "lanes": ["e"]}])), {"ok": True, "problems": []})
            tid = finished(c, "e", "jane@realmail.hansa")
            c.assertIn("a mailbox does not use a reserved example domain", c.refused("merge", tid))

        def excepted_merge_lane(c):
            except_e(c)
            c.merge_lane_for_checks("test -f notes.txt")
            tid = finished(c, "e", product, check="true")
            c.hansa("merge", tid)
            m = c.settle_merge(Dispatcher(c.desk), tid)
            c.assertEqual(m["state"], "merged", m)
            c.assertEqual(m["merge_check_result"]["lane"], "m")
            # The merge lane's own exception must not cover a task on lane a.
            c.assertEqual(c.page_save(lambda s: s.update(release_forbidden_except=[
                {"entry": product, "lanes": ["m"]}])), {"ok": True, "problems": []})
            tid = finished(c, "a", product, "a.txt", check="true")
            c.assertIn(product, c.refused("merge", tid))

        def unmatched_exceptions(c):
            c.forbid("private-phrase")
            entries = [{"entry": "private-phrase", "lanes": ["z"]}, {"entry": "absent-entry", "lanes": ["a"]}]
            c.assertEqual(c.page_save(lambda s: s.update(release_forbidden_except=entries[:1])), {"ok": True, "problems": []})
            c.hansa("concurrency", "2")
            # a lane not on the desk is recorded with no repository and base branch
            c.assertEqual(c.desk.settings()["release_forbidden_except"],
                          [{**entries[0], "as": {"z": {"repo": "", "base": ""}}}])
            settings = c.desk.settings()
            settings["release_forbidden_except"] = []
            c.assertIn("release_forbidden_except is the principal's", " ".join(c.desk.save_settings(settings)))
            with contextlib.redirect_stderr(io.StringIO()):
                c.refused("lane", "set", "a", "release_forbidden_except", "a")
            c.assertNotIn("private-phrase", c.hansa("explain", "lane", "a", "--all"))
            c.assertNotIn("absent-entry", c.hansa("explain", "lane", "a", "--all"))
            # A legacy dangling entry stays visible for the principal to remove.
            write_json(c.desk.settings_path, {**c.desk.settings(), "release_forbidden_except": entries})
            if not shutil.which("node"):
                c.skipTest("needs node to verify the page's exception rows")
            harness = c.tmp / "page.js"
            harness.write_text(c.PAGE_HARNESS)
            page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
            for language in ("en", "zh"):
                result = subprocess.run(["node", str(harness), str(page), "exceptions", language],
                                        input=json.dumps({"/api/settings": public_settings(c.desk)}),
                                        capture_output=True, text=True, timeout=60)
                c.assertEqual(result.returncode, 0, result.stderr)
                shown = json.loads(result.stdout)
                c.assertEqual(shown["before"], entries)
                c.assertEqual(shown["rows"], 2)
                for entry in ("z", "exception 2" if language == "en" else "第 2 条豁免（工作线 a）"):
                    c.assertTrue(any(entry in w for w in shown["warnings"]), shown)
                c.assertTrue(all(("matches nothing" if language == "en" else "不匹配任何项") in w
                                 for w in shown["warnings"]))
                c.assertEqual(shown["edited"], {"entry": "private-phrase", "lanes": ["a", "e"]})
                c.assertEqual(shown["afterRemove"], [entries[1]])
                c.assertEqual(shown["afterAdd"], [entries[1], {"entry": "", "lanes": []}])

        def changed_exceptions_rescan(c):
            c.forbid("nowhere")
            c.with_release("true")
            with unittest.mock.patch.object(release, "forbidden_in", wraps=release.forbidden_in) as scan:
                c.hansa("release", "a")
                r = release.get(c.desk, 1)
                c.assertEqual(scan.call_count, 1)
                c.assertEqual(release.answer(c.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
                c.assertEqual(c.page_save(lambda s: s.update(release_forbidden_except=[
                    {"entry": "nowhere", "lanes": ["a"]}])), {"ok": True, "problems": []})
                c.assertEqual(c.settle_release(Dispatcher(c.desk), 1)["state"], "done")
                c.assertEqual(scan.call_count, 2)
                c.assertNotEqual(release.get(c.desk, 1)["scanned"], r["scanned"])
            head = c.git_out("rev-parse", "HEAD")
            # Even an unmatched exception is part of the lane's settings, independent of effective words.
            c.assertNotEqual(release.scan_key(c.repo, "", head, [], "true", exceptions=[]),
                             release.scan_key(c.repo, "", head, [], "true", exceptions=["absent-entry"]))
            c.assertNotEqual(release.scan_key(c.repo, "", head, [], "true", exceptions=["Falcon"]),
                             release.scan_key(c.repo, "", head, [], "true", exceptions=["falcon"]))

        def existing_words(c):
            c.forbid("Falcon Plan")
            c.assertEqual(release.title_hits("FALCON PLAN", ["Falcon Plan"]), ["Falcon Plan"])
            c.assertEqual(release.title_hits("Falcon\nPlan", ["Falcon Plan"]), [])
            before = c.git_out("rev-parse", "HEAD")
            c.commit_in_repo("split.txt", "Falcon\nPlan\n")
            (c.repo / "utf16.txt").write_bytes("Falcon Plan\n".encode("utf-16"))
            sh("git", "add", "utf16.txt", cwd=c.repo)
            sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Encoded", cwd=c.repo)
            c.assertEqual(release.words_in(c.repo, [f"{before}..HEAD", "--"], ["Falcon Plan"])[0], [])
            head = c.commit_in_repo("found.txt", "FALCON PLAN\n" * 30)
            hits, _ = release.words_in(c.repo, [f"{before}..HEAD", "--"], ["Falcon Plan"])
            c.assertTrue(hits)
            c.assertTrue(all(h["commit"] == head and h["where"] == "found.txt" for h in hits))
            c.assertLessEqual(len(hits), release.MOST_HITS)

        def domain_comparisons(c):
            comparisons, folds = 0, 0

            class Entry(str):
                def casefold(self):
                    nonlocal folds
                    folds += 1
                    return Entry(super().casefold())

                def __getitem__(self, key):
                    return Entry(super().__getitem__(key))

                def split(self, *args):
                    return [Entry(part) for part in super().split(*args)]

                def __eq__(self, other):
                    nonlocal comparisons
                    comparisons += 1
                    return super().__eq__(other)

                __hash__ = str.__hash__

            allow = [Entry(f"@domain{i}.realmail.hansa") for i in range(500)]
            c.assertEqual(c.page_save(lambda s: s.update(release_mailboxes=True, release_mailbox_allow=allow)),
                          {"ok": True, "problems": []})
            before = c.git_out("rev-parse", "HEAD")
            c.commit_in_repo("addresses.txt", "".join(f"person{i}@deep.mail.domain499.realmail.hansa\n" for i in range(20000)))
            comparisons = folds = 0
            hits, _ = release.words_in(c.repo, [f"{before}..HEAD", "--"], [], mailboxes=True, mailbox_allow=allow)
            c.assertEqual(hits, [])
            c.assertEqual(folds, 500)
            c.assertGreater(comparisons, 0)
            c.assertLessEqual(comparisons, 20000 * 5 + 500)
            c.assertEqual(release.mailbox_hits("a@a.b.c a@b.c a@c.com", domains={"c", "com"}), [])
            c.assertEqual(release.mailbox_hits("a@notrealmail.hansa a@realmail.hansa.evil.io", domains={"realmail.hansa"}),
                          ["a@notrealmail.hansa", "a@realmail.hansa.evil.io"])

        def hide_migrates_mailboxes(c):
            for enabled in (True, False):
                old = c.desk.settings()
                del old["release_mailboxes"]
                old["release_test_mailboxes"] = enabled
                write_json(c.desk.settings_path, old)
                c.hansa("hide", str(c.tmp / f"hidden-{enabled}"))
                saved = json.loads(c.desk.settings_path.read_text())
                c.assertIs(saved["release_mailboxes"], enabled)
                c.assertNotIn("release_test_mailboxes", saved)

        def invalid_mailboxes(c):
            c.assertEqual(c.page_save(lambda s: s.update(release_mailbox_allow=["@allowed.com"])),
                          {"ok": True, "problems": []})
            before = c.desk.settings_path.read_bytes()
            for entry, why in (("@realmail..hansa", "empty label"), ("@.realmail.hansa", "empty label"),
                               ("@realmail.hansa.", "empty label"), ("a@@b.com", "exactly one @"),
                               ("jane@realmail.hansa@evil.io", "exactly one @")):
                with c.subTest(entry=entry):
                    saved = c.page_save(lambda s: s.update(release_mailbox_allow=[entry]))
                    c.assertFalse(saved["ok"])
                    c.assertIn(why, " ".join(saved["problems"]))
                    c.assertEqual(c.desk.settings_path.read_bytes(), before)
            changelog = (Path(__file__).resolve().parent.parent / "CHANGELOG.md").read_text()
            entry = next(line for line in changelog.splitlines() if "`re:` patterns" in line)
            c.assertTrue(entry.startswith("- **"), entry)
            c.assertNotIn("malformed allowlist entries are refused", changelog)

        def unsafe_patterns(c):
            c.forbid("existing")
            before = c.desk.settings_path.read_bytes()
            for entry, why in ((r"re:(a+)+$", "repeat"), (r"re:x(\w+\s?)*$", "repeat"),
                               (r"re:(\w)\1", "backreferences"), (r"re:(a|aa)*b", "alternation"),
                               (r"re:(?P<word>\w)(?P=word)", "backreferences"),
                               (r"re:(ab){2,3}?c", "group"), (r"re:(ab){2,}c", "group"),
                               (r"re:(ab){1,2}c", "group"), (r"re:(a+)+?b", "repeat"),
                               (r"re:(?:(?=a+)a)*b", "repeat")):
                with c.subTest(entry=entry):
                    saved = c.page_save(lambda s: s.update(release_forbidden=[entry], cool_minutes=7))
                    c.assertFalse(saved["ok"])
                    c.assertIn(why, " ".join(saved["problems"]))
                    c.assertIn("backtrack badly", " ".join(saved["problems"]))
                    c.assertEqual(c.desk.settings_path.read_bytes(), before)

        def safe_patterns(c):
            for entry in (r"re:第\s*\d+\s*笔", r"re:(\d+)", r"re:(ab)?c", r"re:\blane [a-k]\b",
                          r"re:(ab){1}c", r"re:(a+)?b", r"re:[ab]{2,4}?c", r"re:x{2,}c"):
                with c.subTest(entry=entry):
                    c.forbid(entry)
                    c.assertIsInstance(release.word_matchers([entry])[0][1], re.Pattern)

        def legacy_patterns(c):
            clean = finished(c, "a", "ordinary text", "clean.txt")
            literal = finished(c, "a", "re:(", "literal.txt")
            empty = finished(c, "a", "re:", "empty.txt")
            entries = ["re:(", "re:"]
            settings = c.desk.settings()
            settings["release_forbidden"] = entries
            write_json(c.desk.settings_path, settings)
            for entry in entries:
                c.assertEqual(release.title_hits("ordinary text", [entry]), [])
                c.assertEqual(release.title_hits(entry.upper(), [entry]), [entry])
                c.assertEqual(release.word_matchers([entry]), [(entry, entry.casefold())])
            problems = public_settings(c.desk)["problems"]
            c.assertEqual(len(problems), 2, problems)
            c.assertIn("release_forbidden entry 1: the pattern does not compile", problems[0])
            c.assertIn("release_forbidden entry 2: the pattern matches the empty string", problems[1])
            before = c.desk.settings_path.read_bytes()
            c.assertFalse(c.page_save(lambda s: s.update(cool_minutes=7))["ok"])
            c.assertEqual(c.desk.settings_path.read_bytes(), before)
            c.assertIn("merged into main", c.hansa("merge", clean))
            c.assertIn('literal.txt: re:(  ("re:(")', c.refused("merge", literal))
            c.assertIn('empty.txt: re:  ("re:")', c.refused("merge", empty))
            # Release scans use the same literal fallback, even without a page save.
            hits, _ = release.forbidden_in(c.repo, "", c.git_out("rev-parse", "main"), entries)
            c.assertEqual(hits, [])

        def legacy_unsafe_pattern(c):
            entry = r"re:(a+)+$"
            line = "a" * 40 + "!"
            normal = finished(c, "a", line, "normal.txt")
            settings = c.desk.settings()
            write_json(c.desk.settings_path, {**settings, "release_forbidden": [entry]})
            # Fail before searching a hostile line if unsafe patterns ever become executable again.
            c.assertEqual(release.word_matchers([entry]), [(entry, entry.casefold())])
            c.assertIn("backtrack badly", " ".join(public_settings(c.desk)["problems"]))
            c.assertEqual(release.title_hits(line, [entry]), [])
            c.assertEqual(release.title_hits(entry, [entry]), [entry])
            c.assertIn("merged into main", c.hansa("merge", normal))
            write_json(c.desk.settings_path, settings)
            c.merge_lane_for_checks("test -f checked.txt")
            checked = finished(c, "a", line, "checked.txt", check="true")
            literal = finished(c, "a", entry, "literal.txt")
            write_json(c.desk.settings_path, {**c.desk.settings(), "release_forbidden": [entry]})
            c.hansa("merge", checked)
            result = c.settle_merge(Dispatcher(c.desk), checked)
            c.assertEqual(result["state"], "merged", result)
            c.assertEqual(result["merge_check_result"]["lane"], "m")
            c.assertIn('literal.txt: re:(a+)+$  ("re:(a+)+$")', c.refused("merge", literal))

        def malformed_exceptions(c):
            clean = finished(c, "a", "clean", "clean.txt")
            literal = finished(c, "a", "private-phrase", "literal.txt")
            c.forbid("private-phrase")
            settings = c.desk.settings()
            for value in ("bad", [42], [{"entry": "private-phrase", "lanes": ["a"]}, 42], [{}]):
                with c.subTest(exceptions=value):
                    settings["release_forbidden_except"] = value
                    write_json(c.desk.settings_path, settings)
                    public = public_settings(c.desk)
                    c.assertTrue(any("release_forbidden_except" in p for p in public["problems"]), public)
                    c.assertEqual(release.lane_exceptions(c.desk.settings(), "a"), [])
                    c.assertEqual(release.lane_words(c.desk.settings(), "a"), ["private-phrase"])
                    c.assertIn("private-phrase", c.refused("merge", literal))
                    c.assertIn("Nothing was queued", c.refused("add", "private-phrase"))
                    if shutil.which("node"):
                        harness = c.tmp / "page.js"
                        harness.write_text(c.PAGE_HARNESS)
                        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
                        shown = subprocess.run(["node", str(harness), str(page), "settings-problems"],
                                               input=json.dumps({"/api/settings": public}),
                                               capture_output=True, text=True, timeout=60)
                        c.assertEqual(shown.returncode, 0, shown.stderr)
                        c.assertIn("release_forbidden_except", json.loads(shown.stdout))
            c.assertIn("merged into main", c.hansa("merge", clean))

        def long_mailbox_domains(c):
            c.assertEqual(c.page_save(lambda s: s.update(release_mailboxes=True,
                                                        release_mailbox_allow=["@allowed.realmail.hansa"])),
                          {"ok": True, "problems": []})
            operations = 0

            class Address(str):
                def split(self, *args):
                    nonlocal operations
                    operations += len(self)
                    return [Address(part) for part in super().split(*args)]

                def rsplit(self, *args):
                    nonlocal operations
                    operations += len(self)
                    return [Address(part) for part in super().rsplit(*args)]

                def casefold(self):
                    nonlocal operations
                    operations += len(self)
                    return Address(super().casefold())

                def __hash__(self):
                    nonlocal operations
                    operations += len(self)
                    return super().__hash__()

            findall = release.MAILBOX.findall
            work = []
            for labels in (1000, 5000):
                address = "person@" + ".".join(["a"] * labels) + ".realmail.hansa"
                tid = finished(c, "a", address, f"address-{labels}.txt")
                head = c.desk.meta(tid)["head"]
                operations = 0
                with unittest.mock.patch.object(release, "MAILBOX") as mailbox:
                    mailbox.findall.side_effect = lambda line: [Address(x) for x in findall(line)]
                    hits, _ = release.words_in(c.repo, [head, "^main", "--"], [], mailboxes=True,
                                              mailbox_allow=["@allowed.realmail.hansa"])
                c.assertEqual([hit["word"] for hit in hits], [address])
                c.assertGreater(operations, len(address))
                c.assertLessEqual(operations, 10 * len(address))
                work.append(operations)
                c.assertIn("a mailbox does not use a reserved example domain", c.refused("merge", tid))
            c.assertLessEqual(work[1], 5 * work[0])

        def blank_exception_rows(c):
            c.forbid("private-phrase")
            kept = {"entry": "private-phrase", "lanes": ["a"]}
            c.assertEqual(c.page_save(lambda s: s.update(release_forbidden_except=[
                {"entry": "", "lanes": []}, kept, {"entry": " \t ", "lanes": []}])),
                {"ok": True, "problems": []})
            kept = {**kept, "as": {"a": {"repo": str(c.repo.resolve()), "base": "main"}}}
            c.assertEqual(c.desk.settings()["release_forbidden_except"], [kept])
            if not shutil.which("node"):
                c.skipTest("needs node to click Add exception and Save")
            harness = c.tmp / "page.js"
            harness.write_text(c.PAGE_HARNESS)
            page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
            for language in ("en", "zh"):
                result = subprocess.run(["node", str(harness), str(page), "empty-exception", language],
                                        input=json.dumps({"/api/settings": public_settings(c.desk)}),
                                        capture_output=True, text=True, timeout=60)
                c.assertEqual(result.returncode, 0, result.stderr)
                posted = json.loads(result.stdout)
                c.assertEqual(posted["settings"]["release_forbidden_except"], [kept, {"entry": "", "lanes": []}])
                c.assertEqual(save_from_page(c.desk, posted), {"ok": True, "problems": []})
                c.assertEqual(c.desk.settings()["release_forbidden_except"], [kept])

        def alpha_mailbox_hits(line, addresses, domains):
            # The loop before the domain index: keep its answers even for legacy empty labels.
            hits = []
            for mailbox in release.MAILBOX.findall(line):
                domain = mailbox.rsplit("@", 1)[1].casefold()
                if (any(domain == d or domain.endswith("." + d) for d in ("example.com", "example.org", "example.net"))
                        or domain.endswith((".invalid", ".test", ".example"))):
                    continue
                if mailbox.casefold() in addresses:
                    continue
                if any(domain == d or domain.endswith("." + d) for d in domains):
                    continue
                hits.append(mailbox)
            return hits

        def legacy_domain_answers(c):
            entries = ["@realmail.hansa", "@.realmail.hansa", "@a..realmail.hansa", "@realmail.hansa.", "@"]
            line = ("x@realmail.hansa x@sub.realmail.hansa x@a..realmail.hansa x@sub.a..realmail.hansa "
                    "x@.realmail.hansa x@realmail.hansa. x@notrealmail.hansa x@realmail.hansa.evil.io "
                    "X@REALMAIL.HANSA x@example.com x@sub.example.org x@domain.test")
            for mask in range(1 << len(entries)):
                allow = [entry for i, entry in enumerate(entries) if mask & (1 << i)]
                for ordered in (allow, list(reversed(allow))):
                    domains = [entry[1:] for entry in ordered]
                    with c.subTest(allow=ordered):
                        expected = alpha_mailbox_hits(line, set(), domains)
                        c.assertEqual(release.mailbox_hits(line, domains=domains), expected)
                        tree = release.mailbox_domains(domains)
                        c.assertEqual(release.mailbox_hits(line, domains=tree), expected)
                        c.assertEqual(release.mailbox_hits(line, addresses={"x@realmail.hansa"}, domains=tree),
                                      alpha_mailbox_hits(line, {"x@realmail.hansa"}, domains))

        def legacy_domains_merge_process(c):
            allow = ["@realmail.hansa", "@.realmail.hansa"]
            settings = c.desk.settings()
            src = str(Path(__file__).resolve().parent.parent)
            for seed, address in ((seed, address) for seed in range(4)
                                  for address in ("x@realmail.hansa", "x@notrealmail.hansa")):
                with c.subTest(seed=seed, address=address):
                    write_json(c.desk.settings_path, settings)
                    tid = finished(c, "a", address, f"mail-{seed}-{address.split('@')[1]}.txt")
                    write_json(c.desk.settings_path, {**c.desk.settings(), "release_mailboxes": True,
                                                     "release_mailbox_allow": allow})
                    result = subprocess.run([sys.executable, "-m", "hansa", "--desk", str(c.desk.root), "merge", tid],
                                            cwd=c.tmp, env={**os.environ, "PYTHONPATH": src, "PYTHONHASHSEED": str(seed)},
                                            capture_output=True, text=True, timeout=60)
                    c.assertNotIn("Traceback", result.stdout + result.stderr)
                    rejected = alpha_mailbox_hits(address, set(), [entry[1:] for entry in allow])
                    c.assertEqual(result.returncode, 1 if rejected else 0, result.stdout + result.stderr)
                    if rejected:
                        c.assertIn(address, result.stderr)
                        c.assertEqual(c.desk.meta(tid)["state"], "done")
                    else:
                        c.assertIn("merged into main", result.stdout)
                        c.assertEqual(c.desk.meta(tid)["state"], "merged")

        def pattern_python_errors(c):
            from hansa import desk as desk_module
            entry = "re:(?(1)5)4"
            clean = finished(c, "a", "ordinary text", "clean.txt")
            literal = finished(c, "a", entry, "literal.txt")
            write_json(c.desk.settings_path, {**c.desk.settings(), "release_forbidden": [entry]})
            try:
                compiled = re.compile(entry[3:], re.IGNORECASE)
                compiled.search("")
            except Exception:
                compiled = None
            problems = public_settings(c.desk)["problems"]
            c.assertEqual(release.title_hits("ordinary text", [entry]), [])
            if compiled is None:
                c.assertEqual(release.title_hits(entry.upper(), [entry]), [entry])
                c.assertEqual(problems, ["release_forbidden entry 1: " + desk_module.forbidden_pattern(entry)[1]])
                c.assertIn("the pattern does not compile", problems[0])
                c.assertIn(entry, c.refused("merge", literal))
            else:
                c.assertEqual(release.title_hits(entry, [entry]), [entry] if compiled.search(entry) else [])
                c.assertEqual(problems, [])
            c.assertIn("merged into main", c.hansa("merge", clean))
            # Exercise all three error boundaries even on versions that reject this example in the parser.
            try:
                from re import _parser as parser
            except ImportError:
                import sre_parse as parser
            for stage in ("parse", "compile", "empty search"):
                with c.subTest(stage=stage):
                    error = RuntimeError("invalid SRE code")
                    if stage == "parse":
                        patch = unittest.mock.patch.object(parser, "parse", side_effect=error)
                    elif stage == "compile":
                        patch = unittest.mock.patch.object(re, "compile", side_effect=error)
                    else:
                        pattern = unittest.mock.Mock()
                        pattern.search.side_effect = error
                        patch = unittest.mock.patch.object(re, "compile", return_value=pattern)
                    with patch:
                        c.assertEqual(desk_module.forbidden_pattern(r"re:\d+"),
                                      (None, "the pattern does not compile: invalid SRE code"))
                        c.assertEqual(release.title_hits(r"re:\d+", [r"re:\d+"]), [r"re:\d+"])

        def blank_exception_entry(c):
            c.forbid("private-phrase")
            kept = {"entry": "private-phrase", "lanes": ["a"]}
            c.assertEqual(c.page_save(lambda s: s.update(release_forbidden_except=[kept])),
                          {"ok": True, "problems": []})
            before = c.desk.settings_path.read_bytes()
            blank = {"entry": "", "lanes": []}
            rows = [[kept, {"entry": entry, "lanes": ["a"]}] for entry in ("", " \t ")]
            rows += [[blank, {"entry": "", "lanes": ["a"]}],
                     [kept, blank, {"entry": " ", "lanes": ["a"]}],
                     [kept, {"entry": "", "lanes": ["a", "e"]}]]
            for exceptions in rows:
                with c.subTest(exceptions=exceptions):
                    saved = c.page_save(lambda s: s.update(release_forbidden_except=exceptions))
                    c.assertFalse(saved["ok"])
                    lanes = ", ".join(exceptions[-1]["lanes"])
                    c.assertEqual(saved["problems"],
                                  [f"release_forbidden_except: the exception for lanes {lanes} has no entry"])
                    c.assertEqual(c.desk.settings_path.read_bytes(), before)

        @contextlib.contextmanager
        def small_pattern_limits():
            with unittest.mock.patch.object(release, "PATTERN_LINE_LIMIT", 0.2), \
                    unittest.mock.patch.object(release, "PATTERN_SCAN_LIMIT", 1.0):
                yield

        def assert_pattern_limit(c, said, entry, path):
            c.assertIn(entry, said)
            c.assertIn(path, said)
            c.assertIn("over 0.2 s", said)
            c.assertIn("scan stopped", said)
            c.assertIn("this line and the rest were not checked", said)
            c.assertIn("Shorten or split the line", said)
            c.assertIn("ask the principal to change the pattern", said)

        @contextlib.contextmanager
        def recorded_limits():
            """Each PatternLimit the scanner raises: its code, and whether a regex was searching when it was raised."""
            real_matches, real_check, searching, raised = release.matches, release.PatternScan._check, [False], []

            def searched(matcher, line, folded):
                searching[0] = isinstance(matcher, re.Pattern)
                try:
                    return real_matches(matcher, line, folded)
                finally:
                    searching[0] = False

            def record_limit(scan):
                try:
                    return real_check(scan)
                except release.PatternLimit as e:
                    raised.append((e.hit["code"], searching[0]))
                    raise

            with unittest.mock.patch.object(release, "matches", searched), \
                    unittest.mock.patch.object(release.PatternScan, "_check", record_limit):
                yield raised

        def pattern_line_merge(c):
            entry = r"re:\d+\d+\d+x"
            c.forbid(entry)
            tid = finished(c, "a", "7" * 2000)
            tip = c.git_out("rev-parse", "main")
            handler, timer = signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)
            with small_pattern_limits(), recorded_limits() as raised:
                said = c.refused("merge", tid)
            c.assertEqual(raised, [("line", True)])  # the alarm cut the runaway search short
            assert_pattern_limit(c, said, entry, "notes.txt")
            c.assertNotIn("holds words the principal keeps from going out", said)
            c.assertEqual(c.git_out("rev-parse", "main"), tip)
            c.assertEqual(c.desk.meta(tid)["state"], "done")
            c.assertEqual(signal.getsignal(signal.SIGALRM), handler)
            c.assertEqual(signal.getitimer(signal.ITIMER_REAL), timer)
            # The release uses the same limits and records the incomplete check as a hit.
            c.commit_in_repo("release.txt", "7" * 2000)
            c.with_release("true")
            with small_pattern_limits():
                said = c.refused("release", "a")
            assert_pattern_limit(c, said, entry, "release.txt")
            c.assertNotIn("holds words the principal keeps from going out", said)
            # Put the long line in the command, which is read even before outgoing commits.
            with small_pattern_limits():
                warning = c.hansa("lane", "target", "a", "default", "7" * 1000)
                assert_pattern_limit(c, warning, entry, "release target default")
                with recorded_limits() as raised:
                    said = c.refused("release", "a")
            c.assertEqual(raised, [("line", True)])  # the alarm cut the runaway search short
            assert_pattern_limit(c, said, entry, "release command")
            c.assertEqual(release.get(c.desk, 1)["state"], "forbidden")
            # Exercise the scanner directly: add refuses titles over 200 characters before scanning.
            with small_pattern_limits(), c.assertRaises(SystemExit) as refused:
                cli._title_allowed(c.desk, c.desk.settings(), "7" * 2000, "Work", "a")
            said = str(refused.exception)
            assert_pattern_limit(c, said, entry, "title")
            c.assertIn("Nothing was queued", said)

        def pattern_command_warning(c):
            entry, literal = r"re:\d+\d+\d+x", "Falcon"
            c.forbid(entry, literal)
            with small_pattern_limits():
                said = c.hansa("lane", "target", "a", "slow", "7" * 1000)
            warning, closing = said.split(". The setting is kept", 1)
            for words in ("release target slow", "command line could not be checked", entry, "over 0.2 s"):
                c.assertIn(words, warning)
            c.assertNotIn("holds", warning)
            c.assertNotIn("a word the principal", warning)
            c.assertIn("holds such a word or could not be checked", closing)
            said = c.hansa("lane", "target", "a", "word", "echo Falcon")
            c.assertIn('release target word holds "Falcon"', said)
            c.assertIn("a word the principal keeps from going out", said)
            # Long-line limits use the same warning, without aborting the scan.
            hits = release.command_hits({"targets": {"long": {"command": "7" * 10001}}}, [entry])
            said = release.command_hits_text(c.desk, "a", hits)
            warning = said.split(". The setting is kept", 1)[0]
            c.assertIn("command line could not be checked", warning)
            c.assertIn("longer than 10,000", warning)
            c.assertNotIn("holds", warning)

        def pattern_line_merge_lane(c):
            entry = r"re:\d+\d+\d+x"
            c.merge_lane_for_checks("true")
            tid = finished(c, "a", "7" * 2000, check="true")
            tip = c.move_main()
            c.assertIn("is not merged yet", c.hansa("merge", tid))
            c.forbid(entry)  # The setting arrives after the CLI scan, before the lane lands the merge.
            # The lane lands the merge inside the desk lock, so the alarm must cut the runaway search short there.
            with small_pattern_limits(), recorded_limits() as raised:
                m = c.settle_merge(Dispatcher(c.desk), tid)
            c.assertEqual(m["state"], "done", m)
            c.assertEqual(m["merge_check_result"]["lane"], "m")
            c.assertEqual(raised, [("line", True)])  # backtracking while holding the desk lock was cut short
            assert_pattern_limit(c, m["merge_check_result"]["note"], entry, "notes.txt")
            c.assertEqual(c.git_out("rev-parse", "main"), tip)

        def pattern_scan_total(c):
            entry = r"re:slow-\d+x"
            tid = finished(c, "a", "\n".join(f"slow-{i}" for i in range(100)), "many.txt")
            c.forbid(entry)
            real_matches, searched, clock = release.matches, [], [0.0]
            real_check, limits = release.PatternScan._check, []

            def record_limit(scan):
                try:
                    return real_check(scan)
                except release.PatternLimit as e:
                    limits.append(e.hit)
                    raise

            def slow_matches(matcher, line, folded):
                if line.startswith("slow-"):
                    # Model consistent search latency without tying this row to CPU speed or scheduling.
                    searched.append(line)
                    clock[0] += 0.19  # Each line is just under the 0.2 s line limit.
                return real_matches(matcher, line, folded)

            scan_clock = types.SimpleNamespace(monotonic=lambda: clock[0])
            with small_pattern_limits(), unittest.mock.patch.object(release, "matches", slow_matches), \
                    unittest.mock.patch.object(release, "time", scan_clock), \
                    unittest.mock.patch.object(release.PatternScan, "_check", record_limit):
                said = c.refused("merge", tid)
            c.assertIn(entry, said)
            c.assertIn("many.txt: " + searched[-1], said)
            c.assertIn("over 1 s in this scan, so the rest was not checked", said)
            c.assertEqual([h["code"] for h in limits], ["scan"])
            c.assertNotIn("the line was not checked", said)
            c.assertGreater(len(searched), 1)
            c.assertLess(len(searched), 100)
            c.assertEqual(c.desk.meta(tid)["state"], "done")

        def pattern_scan_thread(c):
            entry = r"re:\d+\d+\d+x"
            got, errors = {}, []

            def scan():
                try:
                    got["change"] = release.words_in(c.repo, ["HEAD", "--"], [entry],
                                                     [("message", "7" * 2000)])[0]
                    got["title"] = release.title_hits("7" * 2000, [entry], detailed=True)
                    got["command"] = release.command_hits({"targets": {"": {"command": "7" * 2000}}}, [entry])
                except BaseException as e:
                    errors.append(e)

            with unittest.mock.patch.object(release, "matches", side_effect=AssertionError("pattern was run")):
                worker = threading.Thread(target=scan)
                worker.start()
                worker.join(2)
            c.assertFalse(worker.is_alive())
            c.assertEqual(errors, [])
            for key, where in (("change", "message"), ("title", "title")):
                c.assertEqual(got[key][0]["word"], entry)
                c.assertEqual(got[key][0]["where"], where)
                c.assertEqual(got[key][0]["code"], "thread")
                c.assertIn("off the main thread", got[key][0]["reason"])
                c.assertIn("patterns were not run", got[key][0]["reason"])
                c.assertIn("scan stopped", got[key][0]["reason"])
                c.assertIn("this line and the rest were not checked", got[key][0]["reason"])
                c.assertIn("检查到此停止", release.pattern_limit_text(got[key][0], zh=True))
                c.assertIn("这一行及剩余内容未检查", release.pattern_limit_text(got[key][0], zh=True))
            c.assertIn(entry, got["command"][0])
            c.assertIn("off the main thread", got["command"][0][2])

        def pattern_scan_restores_signal(c):
            entry = r"re:第\s*\d+\s*笔"
            tid = finished(c, "a", "ordinary change")
            c.forbid(entry)
            old_handler, old_timer = signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)

            def previous_alarm(*_):
                c.fail("the previous timer fired during a scan")

            def restored():
                c.assertIs(signal.getsignal(signal.SIGALRM), previous_alarm)
                remaining, interval = signal.getitimer(signal.ITIMER_REAL)
                c.assertAlmostEqual(remaining, 100, delta=5)
                c.assertEqual(interval, 0.7)

            try:
                signal.signal(signal.SIGALRM, previous_alarm)
                signal.setitimer(signal.ITIMER_REAL, 100, 0.7)
                with small_pattern_limits():
                    git_lines = release._git_lines

                    def idle_alarm(*args):
                        # The alarm must do nothing between searches, even while git output is read.
                        signal.raise_signal(signal.SIGALRM)
                        yield from git_lines(*args)

                    with unittest.mock.patch.object(release, "_git_lines", idle_alarm):
                        c.assertIn("merged into main", c.hansa("merge", tid))
                    restored()
                    c.assertEqual(release.title_hits("记录第 123 笔", [entry]), [entry])
                    restored()
                    c.assertEqual(release.command_hits({"targets": {"": {"command": "记录第 123 笔"}}}, [entry]),
                                  [("", entry, "记录第 123 笔")])
                    restored()
                    hits = release.title_hits("7" * 2000, [r"re:\d+\d+\d+x"], detailed=True)
                    c.assertEqual(hits[0]["kind"], "pattern_limit")
                    restored()
                    with unittest.mock.patch.object(release, "matches", side_effect=RuntimeError("scan failed")):
                        with c.assertRaisesRegex(RuntimeError, "scan failed"):
                            release.forbidden_in(c.repo, "", c.git_out("rev-parse", "main"), [entry])
                    restored()
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, old_handler)
                signal.setitimer(signal.ITIMER_REAL, *old_timer)

        def pattern_scan_slow_reading(c):
            entry = r"re:private-\d+x"
            c.commit_in_repo("ordinary.txt", "ordinary change")
            git_lines, real_matches, clock, searched = release._git_lines, release.matches, [0.0], []

            def slow_git_lines(*args):
                for line in git_lines(*args):
                    clock[0] += 2.0  # Reading alone exceeds the whole scan's 1 s matching limit.
                    signal.raise_signal(signal.SIGALRM)
                    yield line

            def cheap_matches(matcher, line, folded):
                searched.append(line)
                clock[0] += 0.001
                return real_matches(matcher, line, folded)

            scan_clock = types.SimpleNamespace(monotonic=lambda: clock[0])
            with small_pattern_limits(), unittest.mock.patch.object(release, "time", scan_clock), \
                    unittest.mock.patch.object(release, "_git_lines", slow_git_lines), \
                    unittest.mock.patch.object(release, "matches", cheap_matches):
                hits, checked = release.forbidden_in(c.repo, "", c.git_out("rev-parse", "main"), [entry])
            c.assertEqual(hits, [])
            c.assertGreater(checked, 0)
            c.assertIn("ordinary change", searched)
            c.assertGreater(clock[0], 1.0)
            c.assertLess(len(searched) * 0.001, 1.0)

        def pattern_long_merge(c):
            entry = r"re:\w+@\w+"
            c.forbid(entry)
            tid = finished(c, "a", "a" * 100000)
            tip = c.git_out("rev-parse", "main")
            real_matches, searched = release.matches, []

            def record(matcher, line, folded):
                if isinstance(matcher, re.Pattern):
                    searched.append(len(line))
                return real_matches(matcher, line, folded)

            with small_pattern_limits(), unittest.mock.patch.object(release, "matches", record):
                said = c.refused("merge", tid)
            c.assertTrue(searched)
            c.assertLessEqual(max(searched), release.PATTERN_LINE_LENGTH)  # no regex ran on the oversized line
            c.assertIn(entry, said)
            c.assertIn("notes.txt", said)
            c.assertIn("longer than 10,000 characters, so patterns could not check it", said)
            c.assertIn("Shorten or split the line", said)
            c.assertEqual(c.git_out("rev-parse", "main"), tip)

        def pattern_length_boundary(c):
            entry, literal = r"re:never-\d+x", "Falcon"
            lines = ["a" * (length - len(literal)) + literal for length in (10000, 10001)]
            c.forbid(entry)
            real_matches, searched = release.matches, []

            def record(matcher, line, folded):
                if isinstance(matcher, re.Pattern):
                    searched.append(line)
                return real_matches(matcher, line, folded)

            with small_pattern_limits(), unittest.mock.patch.object(release, "matches", record):
                tid = finished(c, "a", lines[0], "boundary.txt")
                c.assertIn("merged into main", c.hansa("merge", tid))
                c.assertIn(lines[0], searched)
                tid = finished(c, "a", lines[1], "boundary.txt")
                said = c.refused("merge", tid)
                c.assertIn("longer than 10,000", said)
                c.assertNotIn(lines[1], searched)
                # Literal checks reach the end of both lines, regardless of entry order.
                for words in ([entry, literal], [literal, entry], [literal]):
                    for line in lines:
                        hits, _ = release.words_in(c.repo, ["HEAD", "^HEAD", "--"], words, [("message", line)])
                        c.assertIn(literal, [h["word"] for h in hits if h.get("kind") != "pattern_limit"])
                        limits = [h for h in hits if h.get("kind") == "pattern_limit"]
                        c.assertEqual([h["code"] for h in limits], ["long"] if len(line) > 10000 and entry in words else [])
            # The same cap applies before title and command patterns, including a seen title entry.
            c.assertEqual(release.title_hits("never-1x\n" + lines[1], [entry], detailed=True)[-1]["code"], "long")
            c.assertIn("longer than 10,000", release.command_hits(
                {"targets": {"": {"command": lines[1]}}}, [entry])[0][2])

        def pattern_plain_search(c):
            cases = [(r"re:x.{0,1500}\b", "a" * 2600 + "x a" + "a" * 3000, True),
                     (r"re:a.{0,2000}$|ab", "c" * 2500 + "ab" + "c" * 3000, True),
                     (r"re:a(?!.{0,5}b)", "c" * 3997 + "a" + "cc" + "b" + "c" * 3000, False),
                     (r"re:a(?!\w*b)", "c" * 3990 + "a" + "c" * 20 + "b" + "c" * 3000, False)]
            for entry, line, expected in cases:
                with c.subTest(entry=entry), small_pattern_limits():
                    matcher = release.word_matchers([entry])[0][1]
                    c.assertLess(len(line), 10000)
                    c.assertEqual(bool(matcher.search(line)), expected)
                    c.assertEqual(release.matches(matcher, line, line.casefold()), expected)
                    c.assertEqual(release.title_hits(line, [entry]), [entry] if expected else [])

        def count_summary(c, r, zh=False):
            hits = r["hits"]
            limits = sum(h.get("kind") == "pattern_limit" for h in hits)
            ordinary = len(hits) - limits
            parts = []
            if ordinary:
                parts.append(f"要发出去的内容里有禁词（{ordinary} 处）" if zh else
                             f"what goes out holds words the principal keeps from going out ({ordinary} place(s))")
            if limits:
                parts.append(f"{limits} 行无法用正则检查" if zh else
                             f"{limits} line(s) could not be checked against the patterns")
            text = release.state_text(c.desk, r, zh=zh)
            c.assertEqual(text, ("被拒绝：" if zh else "refused: ") + ("；" if zh else "; ").join(parts))
            for hit in hits:
                for field in ("line", "word", "where"):
                    c.assertNotIn(hit[field], text)

        def pattern_limit_principal(c):
            entry, literal = r"re:\d+\d+\d+x", "Falcon"
            c.forbid(entry, literal)
            c.commit_in_repo("unchecked.txt", "Falcon\n" + "7" * 2000 + "\nFalcon after limit\n")
            c.with_release("true")
            with small_pattern_limits():
                coordinator = c.refused("release", "a")

            def grouped(text, zh=False, code="line", where="unchecked.txt", page=False):
                ordinary = "查到的禁词:" if zh else "Words found that must not go out:"
                limit = "这一行无法检查:" if zh else "The line could not be checked:"
                c.assertEqual(text.count(ordinary), 1)
                c.assertEqual(text.count(limit), 1)
                words, limits = text.split(ordinary, 1)[1].split(limit, 1)
                c.assertIn(literal, words)
                c.assertNotIn(entry, words)
                c.assertIn(entry, limits)
                c.assertIn(where, limits)
                reasons = {"line": ("over 0.2 s", "这一行耗时超过 0.2 秒"),
                           "scan": ("over 1 s in this scan, so the rest was not checked", "总耗时超过 1 秒，因此剩余内容未检查"),
                           "long": ("longer than 10,000 characters, so patterns could not check it", "超过 10,000 字符，因此正则无法检查它"),
                           "thread": ("off the main thread", "不在主线程上，正则未运行")}
                if page and zh and code == "thread":
                    c.assertIn("当前环境无法运行正则检查；该行及后续内容均未检查", limits)
                else:
                    c.assertIn(reasons[code][int(zh)], limits)
                    if code in ("line", "thread"):
                        c.assertIn("检查到此停止" if zh else "scan stopped", limits)
                        c.assertIn("这一行及剩余内容未检查" if zh else "this line and the rest were not checked", limits)
                if zh:
                    c.assertNotIn("so the line was not checked", limits)

            grouped(coordinator)
            said = c.hansa("status")
            c.assertIn("1 place(s)", said)
            c.assertIn("1 line(s) could not be checked against the patterns", said)
            said = c.hansa("release")
            grouped(said)
            assert_pattern_limit(c, said, entry, "unchecked.txt")
            r = release.get(c.desk, 1)
            c.assertEqual(r["hits"][-1]["code"], "line")
            c.assertNotIn("Falcon after limit", [h["line"] for h in r["hits"]])
            grouped(run.words_text(c.desk, "t0001", r["hits"]))
            with small_pattern_limits(), c.assertRaises(SystemExit) as refused:
                cli._title_allowed(c.desk, c.desk.settings(), "Falcon\n" + "7" * 2000, "Work", "a")
            grouped(str(refused.exception), where="title")
            said = c.refused("add", "Work", "--lane", "a", "--title", literal)
            c.assertIn("Words found that must not go out:", said)
            c.assertNotIn("The line could not be checked:", said)
            for zh in (False, True):
                count_summary(c, r, zh)
                for limit_only in (False, True):
                    single = {**r, "hits": [h for h in r["hits"] if (h.get("kind") == "pattern_limit") == limit_only]}
                    count_summary(c, single, zh)
            if not shutil.which("node"):
                c.skipTest("needs node to render the release's hits")
            st = json.loads(c.hansa("status", "--json"))
            # The page shows the state summary once, and renders its own groups and translations.
            harness = c.tmp / "page.js"
            harness.write_text(c.PAGE_HARNESS)
            page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
            for code, reason, seconds in (("line", r["hits"][-1]["reason"], 0.2),
                                          ("scan", "the patterns took over 1 s in this scan, so the rest was not checked", 1),
                                          ("long", "the line is longer than 10,000 characters, so patterns could not check it", None),
                                          ("thread", "patterns were not run: this scan is off the main thread, "
                                           "so the scan stopped there: this line and the rest were not checked", None)):
                hits = [r["hits"][0], {**r["hits"][-1], "code": code, "reason": reason, "seconds": seconds}]
                st["releases"][0]["hits"] = hits
                for language in ("en", "zh"):
                    zh = language == "zh"
                    count_summary(c, {**r, "hits": hits}, zh)
                    for selected in (hits, hits[:1], hits[1:]):
                        st["releases"][0]["hits"] = selected
                        result = subprocess.run(["node", str(harness), str(page), "release-hits", language],
                                                input=json.dumps({"/api/status": st}),
                                                capture_output=True, text=True, timeout=60)
                        c.assertEqual(result.returncode, 0, result.stderr)
                        text = json.loads(result.stdout)
                        if len(selected) == 2:
                            grouped(text, zh, code, page=True)
                        else:
                            c.assertNotIn(("查到的禁词:" if zh else "Words found that must not go out:") if selected == hits[1:] else
                                          ("这一行无法检查:" if zh else "The line could not be checked:"), text)

        def pattern_limit_alert(c):
            from hansa import alert
            entry, literal = r"re:\d+\d+\d+x", "Falcon"
            ordinary_line, limit_line = "private Falcon note", "7" * 2000
            c.forbid(entry, literal)
            c.commit_in_repo("unchecked.txt", ordinary_line + "\n" + limit_line)
            c.with_release("true")
            out = c.alert_fake()
            with small_pattern_limits():
                coordinator = c.refused("release", "a")
            r = release.get(c.desk, 1)
            c.assertEqual([h.get("kind") for h in r["hits"]], [None, "pattern_limit"])
            c.assertTrue(alert.send_due(c.desk, gather=0)["ok"])
            [sent] = c.alerted(out)
            c.assertEqual(sent["kind"], "release_ended")
            c.assertIn("what goes out holds words the principal keeps from going out (1 place(s))", sent["text"])
            c.assertIn("1 line(s) could not be checked against the patterns", sent["text"])
            for private in (ordinary_line, limit_line[:300], literal, entry, "unchecked.txt"):
                c.assertNotIn(private, sent["text"])
            for zh in (False, True):
                count_summary(c, r, zh)
            for text in (coordinator, c.hansa("release")):
                for detail in (ordinary_line, limit_line[:300], literal, entry, "unchecked.txt",
                               "Words found that must not go out:", "The line could not be checked:",
                               "over 0.2 s", "scan stopped", "this line and the rest were not checked",
                               "Shorten or split the line"):
                    c.assertIn(detail, text)

        cases = [(1, added_shape), (2, message_shape), (3, title_shape), (4, command_shape),
                 (5, invalid_patterns), (6, literal_metacharacters), (7, excepted_merges),
                 (8, excepted_titles_commands_releases), (9, excepted_merge_lane), (10, unmatched_exceptions),
                 (11, changed_exceptions_rescan), (12, existing_words), (13, domain_comparisons),
                 (14, hide_migrates_mailboxes), (15, invalid_mailboxes), (16, unsafe_patterns), (17, safe_patterns),
                 (18, legacy_patterns), (19, legacy_unsafe_pattern), (20, malformed_exceptions),
                 (21, long_mailbox_domains), (22, blank_exception_rows), (23, legacy_domain_answers),
                 (24, legacy_domains_merge_process), (25, pattern_python_errors), (26, blank_exception_entry),
                 (27, pattern_line_merge), (38, pattern_command_warning), (28, pattern_line_merge_lane), (29, pattern_scan_total),
                 (30, pattern_scan_thread), (31, pattern_scan_restores_signal), (32, pattern_scan_slow_reading),
                 (33, pattern_long_merge), (34, pattern_length_boundary), (35, pattern_plain_search),
                 (36, pattern_limit_principal), (37, pattern_limit_alert)]
        for row, check in cases:
            with self.subTest(row=row, case=check.__name__):
                # No row inherits settings, repository history or task state from another row.
                c = type(self)(self._testMethodName)
                try:
                    c.setUp()
                    check(c)
                finally:
                    c.doCleanups()

    def test_a_title_holding_a_forbidden_word_is_refused_at_add_and_the_text_is_not_looked_at(self):
        self.forbid("Falcon")
        said = self.refused("add", "Fix the badge", "--title", "Ship the FALCON badge")
        self.assertIn('--title holds "Falcon", which the principal keeps from going out', said)
        self.assertIn("Nothing was queued", said)
        said = self.refused("add", "falcon badge\nmore")  # no --title: the first line is the title
        self.assertIn("the title (the first line of the text, as no --title was given)", said)
        self.assertIn('"falcon badge"', said)
        self.assertEqual(self.desk.tasks(), [])
        self.assertIn("queued", self.hansa("add", "Fix the badge\nfor project falcon", "--lane", "a"))
        self.forbid()
        self.assertIn("queued", self.hansa("add", "x", "--title", "Ship the falcon badge"))

    def test_a_forbidden_word_in_a_tasks_text_is_queued_with_a_warning(self):
        from hansa import release
        advice = ("Workers copy what a task quotes", "If the word is only an example, cancel",
                  "with a neutral one", "if the task is about that word (removing it, say), go on")

        def warned(said, tid, *places):
            queued = said.index(f"{tid} queued")
            self.assertGreater(said.index("warning: words the principal keeps from going out"), queued)
            for x in advice + places:
                self.assertIn(x, said)
            self.assertIn(f"hansa cancel {tid}", said)

        # title holds one: refused, as before
        self.forbid("Falcon")
        self.assertIn('--title holds "Falcon"', self.refused("add", "x", "--title", "the falcon"))
        self.assertEqual(self.desk.tasks(), [])
        # title clean, the text holds one: queued, then the warning naming the place
        said = self.hansa("add", "Fix the badge\nfor project falcon", "--lane", "a")
        tid = said.split()[0]
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        warned(said, tid, "the task's text, line 2, holds \"Falcon\": \"for project falcon\"", "add it again")
        # the list shows no more than the title's refusal: only the entry found, not the others
        self.forbid("Falcon", "Heron")
        said = self.hansa("add", "Fix the badge\nfor project falcon")
        self.assertNotIn("Heron", said)
        # excepted for the task's lane: no warning; with no lane, the title's rule (no lane's exceptions)
        self.hansa("lane", "add", "e", "--like", "a")
        self.assertEqual(self.page_save(lambda s: s.update(
            release_forbidden_except=[{"entry": "Falcon", "lanes": ["e"]}])), {"ok": True, "problems": []})
        self.assertNotIn("warning", self.hansa("add", "Fix the badge\nfor project falcon", "--lane", "e"))
        self.assertIn("warning", self.hansa("add", "Fix the badge\nfor project falcon", "--lane", "a"))
        self.assertIn("warning", self.hansa("add", "Fix the badge\nfor project falcon"))
        self.assertEqual((release.title_hits("falcon", release.lane_words(self.desk.settings(), "e")),
                          release.title_hits("falcon", release.lane_words(self.desk.settings(), None))),
                         ([], ["Falcon"]))
        # re: patterns, applied as the title's check applies them (any case, within a line)
        self.assertTrue(self.page_save(lambda s: s.update(release_forbidden_except=[]))["ok"])
        self.forbid(r"re:\bticket-\d+\b")
        said = self.hansa("add", "Fix the badge\nas in TICKET-42 here")
        warned(said, said.split()[0], r'line 2, holds "re:\bticket-\d+\b"'.replace("\\", "\\\\"))
        self.assertNotIn("warning", self.hansa("add", "Fix the badge\nas in ticket-x"))
        # --file PATH and --file -
        self.forbid("Falcon")
        f = self.tmp / "task.md"
        f.write_text("Fix the badge\n\nsee falcon\n")
        said = self.hansa("add", "--file", str(f))
        warned(said, said.split()[0], "the task's text, line 3")
        with unittest.mock.patch("sys.stdin", io.StringIO("Fix the badge\nfalcon\n")):
            said = self.hansa("add", "--file", "-")
        warned(said, said.split()[0], "the task's text, line 2")
        # --verify-note and --attach files are not looked at
        att = self.tmp / "att.txt"
        att.write_text("falcon\n")
        self.assertNotIn("warning", self.hansa("add", "Fix the badge", "--attach", str(att),
                                               "--verify", "--verify-note", "check falcon"))
        # several places: each named, up to the number the scan shows
        lines = "\n".join(f"falcon {i}" for i in range(1, release.MOST_HITS + 6))
        said = self.hansa("add", "Fix the badge\n" + lines)
        self.assertIn(f"line {release.MOST_HITS + 1}, holds", said)
        self.assertNotIn(f"line {release.MOST_HITS + 2}, holds", said)
        self.assertEqual(said.count(", holds "), release.MOST_HITS)
        # a clean text: nothing said
        self.assertNotIn("warning", self.hansa("add", "Fix the badge"))

    def test_a_task_adding_a_line_with_a_forbidden_word_is_not_merged_and_hansa_says_where(self):
        tid = self.done_with(env={"FAKE_WRITE": "the Falcon plan"})
        tip = self.git_out("rev-parse", "main")
        self.forbid("falcon")
        said = self.refused("merge", tid)
        self.assertIn(f"the change in {tid} holds words the principal keeps from going out", said)
        self.assertIn('notes.txt: the Falcon plan  ("falcon")', said)
        self.assertIn(f"hansa retry {tid} --fresh", said)
        self.assertIn("ask the principal", said)
        self.assertIn("Nothing was merged", said)
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertEqual(self.desk.meta(tid)["state"], "done")
        self.forbid()  # nothing changes when the list is empty
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))

    def test_mailbox_merge_cases(self):
        from hansa import release
        self.assertIs(self.desk.settings()["release_mailboxes"], False)
        self.assertEqual(self.desk.settings()["release_mailbox_allow"], [])
        # The stand-in writes into existing folders, as a worker would.
        self.commit_in_repo("src/app.py", "clean\n")
        self.commit_in_repo("tests/test_x.py", "clean\n")
        example_domains = ("example.com", "sub.example.org", "example.net", "x.invalid", "x.test", "x.example",
                           "example.org", "deep.mail.example.com", "mail.example.net")
        examples = " ".join("a@" + domain for domain in example_domains)
        examples += " " + examples.upper()
        cases = [
            # row, rule, allowlist, paths, added line, refused mailboxes
            (1, True, [], ("README.md", "package.json", "src/app.py"), "jane@realmail.hansa", ["jane@realmail.hansa"]),
            (2, True, [], ("tests/test_x.py",), "jane@realmail.hansa", ["jane@realmail.hansa"]),
            (3, True, [], ("README.md", "package.json", "src/app.py", "tests/test_x.py"), examples, []),
            (4, True, ["jane@realmail.hansa"], ("README.md",), "Jane@RealMail.hansa", []),
            (5, True, ["@RealMail.HANSA"], ("package.json",), "a@realmail.hansa a@mx.realmail.hansa", []),
            (6, True, ["@realmail.hansa"], ("src/app.py",), "a@notrealmail.hansa a@realmail.hansa.evil.io",
             ["a@notrealmail.hansa", "a@realmail.hansa.evil.io"]),
            (7, True, ["jane@realmail.hansa"], ("README.md",), "john@realmail.hansa", ["john@realmail.hansa"]),
            (8, False, ["jane@realmail.hansa"], ("src/app.py",), "jane@realmail.hansa john@realmail.hansa", []),
        ]
        for row, enabled, allow, paths, line, rejected in cases:
            for path in paths:
                with self.subTest(row=row, path=path):
                    self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=enabled,
                                                                      release_mailbox_allow=allow)),
                                     {"ok": True, "problems": []})
                    tid = self.done_with(env={"FAKE_WRITE": line, "FAKE_WRITE_FILE": path})
                    tip, head = self.git_out("rev-parse", "main"), self.desk.meta(tid)["head"]
                    with unittest.mock.patch.object(release, "mailbox_hits", wraps=release.mailbox_hits) as matcher:
                        if rejected:
                            said = self.refused("merge", tid)
                            self.assertIn(f"{head[:10]} {path}: {line}", said)
                            for mailbox in rejected:
                                self.assertIn(f'("{mailbox}")', said)
                            self.assertIn("Nothing was merged", said)
                            self.assertEqual(self.git_out("rev-parse", "main"), tip)
                            self.assertNotIn("test file", said)
                            self.assertNotIn("holds words the principal keeps from going out", said)
                            self.assertIn(f'Replace it with an example address in hansa retry {tid} --fresh "..." ', said)
                            for remedy in ("example.com", "example.org", "example.net", ".invalid", ".test",
                                           ".example", "ask the principal to add it or its domain",
                                           "allowlist on the page (hansa ask)"):
                                self.assertIn(remedy, said)
                        else:
                            self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
                        if enabled:
                            self.assertGreater(matcher.call_count, 0)
                        else:
                            self.assertEqual(release.words_in(self.repo, ["HEAD", "--"], ["no such phrase"],
                                                             mailbox_allow=allow)[0], [])
                            matcher.assert_not_called()

    def test_the_mailbox_allowlist_is_folded_once_per_scan(self):
        from hansa import release
        folds = 0

        class Entry(str):
            def casefold(self):
                nonlocal folds
                folds += 1
                return super().casefold()

            def __getitem__(self, key):
                return Entry(super().__getitem__(key))

        head = self.commit_in_repo("src/app.py", "".join(
            f"ordinary added line {i} a@example.org\n" for i in range(20000)))
        for count in (0, 1, 500):
            with self.subTest(entries=count):
                allow = [Entry(f"Person{i}@RealMail.hansa" if i % 2 else f"@mail{i}.RealMail.hansa")
                         for i in range(count)]
                folds = 0
                hits, checked = release.words_in(self.repo, [head, "--"], [], mailboxes=True, mailbox_allow=allow)
                self.assertEqual((hits, checked), ([], 2))
                self.assertEqual(folds, count)
        folds = 0
        release.words_in(self.repo, [head, "--"], [], mailbox_allow=[Entry("Jane@RealMail.hansa")])
        self.assertEqual(folds, 0)  # the disabled rule does not even fold entries

    def test_the_mailbox_scan_checks_only_added_lines_and_not_other_text(self):
        from hansa import release
        self.commit_in_repo("README.md", "jane@realmail.hansa\nremove john@realmail.hansa\n")
        before = self.git_out("rev-parse", "HEAD")
        self.commit_in_repo("README.md", "jane@realmail.hansa\nclean line\n", message="jane@realmail.hansa")
        self.commit_in_repo("jane@realmail.hansa", "clean\n")
        # Real mailboxes in identities, messages, filenames and uncommitted merge texts are outside this rule.
        sh("git", "-c", "user.name=jane@realmail.hansa", "-c", "user.email=jane@realmail.hansa", "commit", "-q",
           "--allow-empty", "-m", "john@realmail.hansa", cwd=self.repo)
        hits, checked = release.words_in(self.repo, [f"{before}..HEAD", "--"], [],
                                        [("merge message", "jane@realmail.hansa"),
                                         ("merge identity", "Jane <jane@realmail.hansa>")], mailboxes=True)
        self.assertEqual(hits, [])
        self.assertEqual(checked, 3)

    def test_adding_a_mailbox_to_the_allowlist_allows_a_previously_refused_merge(self):
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=True)), {"ok": True, "problems": []})
        tid = self.done_with(env={"FAKE_WRITE": "jane@realmail.hansa", "FAKE_WRITE_FILE": "README.md"})
        tip = self.git_out("rev-parse", "main")
        self.assertIn("jane@realmail.hansa", self.refused("merge", tid))
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=["jane@realmail.hansa"])),
                         {"ok": True, "problems": []})
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))

    def test_mailbox_help_describes_entry_rules_and_the_explain_limit(self):
        said = " ".join(self.hansa("help", "forbidden-words").split())
        for rule in ("domain must contain a dot", "last label must be at least two letters",
                     "at most 254 characters", "Duplicates are refused ignoring case",
                     "page drops blank lines", "first 20 allowlist entries"):
            self.assertIn(rule, said)
        said = " ".join(self.hansa("help", "who-changes-what").split())
        self.assertIn("The principal, on the page", said)
        self.assertIn("the mailbox rule and its address/domain allowlist", said)

    def test_example_domain_lookalikes_and_mailbox_characters_are_checked(self):
        from hansa import release
        mailboxes = ("a@example.com.hansa", "a@notexample.org", "a@example.netx", "a@invalid.hansa",
                     "a.b_c%tag+more-x@real-domain.hansa")
        head = self.commit_in_repo("tests/contacts.txt", " ".join(mailboxes) + "\n")
        hits, checked = release.words_in(self.repo, [head, "--"], [], mailboxes=True)
        self.assertEqual([h["word"] for h in hits], list(mailboxes))
        self.assertTrue(all(h["commit"] == head and h["where"] == "tests/contacts.txt" for h in hits))
        self.assertGreater(checked, 0)

    def test_word_scan_gitlink_row_1_task_merges_but_forbidden_entry_name_is_refused(self):
        from hansa import run
        self.forbid(r"re:\bAI\b")
        # a task cannot add a submodule (a repository inside the worktree): it fails and nothing is committed
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_GITLINK": "vendor/lib"}
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add a dependency"))
        self.assertEqual(m["state"], "failed", m)
        self.assertIn("repository inside it, at vendor/lib;", m["error"])
        self.assertEqual(m["head"], "")
        # one the base holds already (a commit made there directly): a task that leaves it as it is merges
        (self.repo / "vendor/lib").mkdir(parents=True)
        sh("git", "update-index", "--add", "--cacheinfo", f"160000,{self.git_out('rev-parse', 'HEAD')},vendor/lib",
           cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Add dependency", cwd=self.repo)
        tid = self.done_with(env={})
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
        self.assertTrue(self.git_out("ls-tree", "main", "vendor/lib").startswith("160000 commit "))
        # the merge's scan still sees a submodule entry's name, in a commit hansa recorded for a task (one recorded
        # before tasks were refused a submodule, say)
        tid = self.done_with(env={})
        wt = Path(self.desk.meta(tid)["worktree"])
        sh("git", "update-index", "--add", "--cacheinfo", f"160000,{self.git_out('rev-parse', 'HEAD')},vendor/AI",
           cwd=wt)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Add AI", cwd=wt)
        self.desk.update(tid, head=self.git_out("rev-parse", "HEAD", cwd=wt))
        self.assertIn("file name: vendor/AI", self.refused("merge", tid))

    def test_word_scan_gitlink_row_2_release_is_asked_even_without_the_submodule_object(self):
        from hansa import release
        self.with_release("true")
        self.forbid(r"re:\bAI\b")
        # A superproject need not hold the commit the submodule points to.
        (self.repo / "vendor/lib").mkdir(parents=True)
        sh("git", "update-index", "--add", "--cacheinfo", "160000", "1" * 40, "vendor/lib", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Add dependency",
           cwd=self.repo)
        self.hansa("release", "a")
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r.get("hits")), ("waiting", None))
        self.assertIn("vendor/lib", r["files"])
        self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
        self.forbid(r"re:\bAI\b", r"re:\bGPT\b")  # also exercise the scan at release start
        r = self.settle_release(Dispatcher(self.desk), 1)
        self.assertEqual(r["state"], "done", r)

    def test_word_scan_gitlink_row_3_git_process_count_does_not_grow_with_changed_files(self):
        from hansa import release
        commands_by_scan = []
        for files in (1, 40):
            before = self.git_out("rev-parse", "HEAD")
            for revision in range(3):
                for i in range(files):
                    # Exceed a pipe's capacity and the prefix limit; the following query must stay aligned.
                    data = self.word_scan_png() + bytes(100000) if i % 2 else f"safe {revision}\n".encode()
                    (self.repo / f"file-{i}.dat").write_bytes(data + f"{revision}\n".encode())
                sh("git", "add", "--all", cwd=self.repo)
                sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Change files",
                   cwd=self.repo)
            self.commit_in_repo("tail.txt", "an AI plan\n", message="Add text")
            with unittest.mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as launch:
                hits, checked = release.words_in(self.repo, [f"{before}..HEAD", "--"], [r"re:\bAI\b"])
            self.assertEqual(checked, 4)
            self.assertEqual([(h["where"], h["line"]) for h in hits], [("tail.txt", "an AI plan")])
            commands = [c.args[0] for c in launch.call_args_list if c.args[0][0] == "git"]
            commands_by_scan.append(commands)
            # Change tail.txt next time so both ranges contain its forbidden added line.
            self.commit_in_repo("tail.txt", "safe\n", message="Reset text")
        self.assertEqual(len(commands_by_scan[0]), len(commands_by_scan[1]))
        for commands in commands_by_scan:  # with the settings of hansa's own git in the lane's checkout
            self.assertEqual([c for c in commands if "cat-file" in c],
                             [["git", *hansa.run.checkout_git_settings(), "cat-file", "--batch"]])

    def test_word_scan_gitlink_updates_are_scanned_and_do_not_hide_text_files(self):
        from hansa import release
        before = self.git_out("rev-parse", "HEAD")
        for revision, commit in enumerate((before, "1" * 40)):
            sh("git", "update-index", "--add", "--cacheinfo", "160000", commit, "entry", cwd=self.repo)
            if revision:
                # Text after the missing object must still be scanned.
                (self.repo / "z-text.txt").write_text("an AI plan\n")
                sh("git", "add", "z-text.txt", cwd=self.repo)
            sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Update dependency",
               cwd=self.repo)
        hits, _ = release.words_in(self.repo, [f"{before}..HEAD", "--"], ["Subproject", r"re:\bAI\b"])
        self.assertEqual([(h["where"], h["line"]) for h in hits],
                         [("entry", f"Subproject commit {'1' * 40}"), ("z-text.txt", "an AI plan"),
                          ("entry", f"Subproject commit {before}")])
        # Replacing the gitlink by a regular file must scan the new file's content.
        before = self.git_out("rev-parse", "HEAD")
        head = self.commit_in_repo("entry", "an AI dependency\n", message="Replace dependency")
        hits, _ = release.words_in(self.repo, [f"{before}..{head}", "--"], [r"re:\bAI\b"])
        self.assertEqual([(h["where"], h["line"]) for h in hits], [("entry", "an AI dependency")])

    def test_word_scan_gitlink_answer_row_1_resolution_merge_releases_and_task_merges(self):
        from hansa import release
        self.with_release("true")
        self.forbid(r"re:\bAI\b")
        for command in ("release", "merge"):
            with self.subTest(command=command):
                tid = self.done_with() if command == "merge" else None
                repo = Path(self.desk.meta(tid)["worktree"]) if tid else self.repo
                head = self.word_scan_gitlink_resolution(repo)
                if tid:
                    self.desk.update(tid, head=head)
                    self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
                    self.assertEqual(self.desk.meta(tid)["state"], "merged")
                else:
                    self.hansa("release", "a")
                    r = release.get(self.desk, 1)
                    self.assertEqual((r["state"], r.get("hits")), ("waiting", None))
                    self.assertEqual(r["commit"], head)

    def test_word_scan_gitlink_answer_row_2_commit_binary_and_text_keep_the_batch_aligned(self):
        from hansa import release
        before = self.git_out("rev-parse", "HEAD")
        sh("git", "update-index", "--add", "--cacheinfo", "160000", before, "a-entry", cwd=self.repo)
        (self.repo / "b-AI.png").write_bytes(self.word_scan_png() + bytes(100000))
        (self.repo / "c-text.txt").write_text("an AI plan\n")
        sh("git", "add", "b-AI.png", "c-text.txt", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Add files", cwd=self.repo)
        hits, checked = release.words_in(self.repo, [f"{before}..HEAD", "--"], ["Subproject", r"re:\bAI\b"])
        self.assertEqual(checked, 1)
        self.assertEqual([(h["where"], h["line"]) for h in hits],
                         [("file name", "b-AI.png"), ("a-entry", f"Subproject commit {before}"),
                          ("c-text.txt", "an AI plan")])

    def test_word_scan_gitlink_other_non_blob_answers_keep_the_batch_aligned(self):
        from hansa import release
        self.commit_word_scan_bytes("data.bin", self.word_scan_png() + bytes(100000))
        self.commit_in_repo("text.txt", "an AI plan\n")
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "tag", "-a", "v1", "-m", "Version", cwd=self.repo)
        binary, text = (self.git_out("rev-parse", f"HEAD:{path}") for path in ("data.bin", "text.txt"))
        # A tree contains NULs, but only a blob can make a file's added lines binary.
        objects = [self.git_out("rev-parse", ref) for ref in ("HEAD", "HEAD^{tree}", "v1")]
        with release._binary_blobs(self.repo) as binary_blob:
            for obj in [*objects, "1" * 40]:
                with self.subTest(object=obj):
                    self.assertFalse(binary_blob(obj))
                    self.assertTrue(binary_blob(binary))
                    self.assertFalse(binary_blob(text))

    def test_word_scan_binary_row_1_png_task_merges_with_and_without_a_merge_check(self):
        png = self.word_scan_png()
        self.assertRegex(png.decode("utf-8", "replace"), r"\bAI\b")
        self.commit_in_repo(".gitattributes", "*.png diff\n")  # attributes cannot make binary content text
        self.forbid(r"re:\bAI\b")
        for check in ("", "true"):
            with self.subTest(check=check):
                path = "checked.png" if check else "console.png"
                tid = self.done_with(check=check, env={"FAKE_WRITE_HEX": png.hex(), "FAKE_WRITE_FILE": path})
                if check:
                    self.move_main()
                    self.assertIn("is not merged yet", self.hansa("merge", tid))
                    self.assertEqual(self.settle_merge(Dispatcher(self.desk), tid)["state"], "merged")
                else:
                    self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
                self.assertEqual((self.repo / path).read_bytes(), png)

    def test_word_scan_binary_row_2_png_releases_and_target_rescan_are_allowed(self):
        from hansa import release
        self.with_release("true")
        self.hansa("lane", "target", "a", "mirror", "true")
        self.commit_word_scan_bytes("console.png", self.word_scan_png())
        self.forbid(r"re:\bAI\b")
        for rid, target in enumerate(("default", "mirror"), 1):
            self.hansa("release", "a", target)
            r = release.get(self.desk, rid)
            self.assertEqual((r["state"], r.get("hits")), ("waiting", None))
            self.assertEqual(release.answer(self.desk, rid, True, "", r["commit"], r["command"]), {"ok": True})
        self.forbid(r"re:\bAI\b", r"re:\bGPT\b")  # force the approved targets to scan again at start
        d = Dispatcher(self.desk)
        for rid in (1, 2):
            self.assertEqual(self.settle_release(d, rid)["state"], "done")

    def test_word_scan_binary_row_3_text_and_binary_file_names_still_refuse_merge(self):
        self.forbid(r"re:\bAI\b")
        tid = self.done_with(env={"FAKE_WRITE": "an AI plan", "FAKE_WRITE_FILE": "plan.txt"})
        self.assertIn("plan.txt: an AI plan", self.refused("merge", tid))
        tid = self.done_with(env={"FAKE_WRITE_HEX": self.word_scan_png().hex(), "FAKE_WRITE_FILE": "AI.png"})
        self.assertIn("file name: AI.png", self.refused("merge", tid))

    def test_word_scan_binary_row_4_changed_png_and_combined_merge_own_png_are_allowed(self):
        from hansa import release
        self.commit_word_scan_bytes("console.png", self.word_scan_png(b"safe"))
        changed = self.commit_word_scan_bytes("console.png", self.word_scan_png())
        with self.subTest(change="existing PNG"):
            hits, _ = release.words_in(self.repo, [changed, f"^{changed}^", "--"], [r"re:\bAI\b"])
            self.assertEqual(hits, [])
        sh("git", "checkout", "-q", "-b", "side", cwd=self.repo)
        self.commit_in_repo("side.txt", "side\n")
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        self.commit_in_repo("main.txt", "main\n")
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "--no-commit", "side",
           cwd=self.repo)
        merge = self.commit_word_scan_bytes("merge-only.png", self.word_scan_png())
        patch = self.git_out("show", "--cc", "--text", "--format=", merge)
        self.assertIn("diff --cc merge-only.png", patch)
        with self.subTest(change="merge's own PNG"):
            hits, _ = release.words_in(self.repo, [merge, f"^{merge}^1", f"^{merge}^2", "--"], [r"re:\bAI\b"])
            self.assertEqual(hits, [])
        # Some git versions still say "Binary files differ" for --cc --text. Exercise the combined hunk
        # with this merge's real new blob as well, so those versions also check the parser's binary filter.
        blob = self.git_out("rev-parse", f"{merge}:merge-only.png")
        lines = [f"\0{merge}", f"index {'0' * 40},{'0' * 40}..{blob}", "--- /dev/null",
                 "+++ b/merge-only.png", "@@@ -0,0 -0,0 +1 @@@", "++ AI "]
        git_lines = release._git_lines

        def combined_lines(repo, *args):
            yield from lines if "-p" in args else git_lines(repo, *args)

        with self.subTest(change="combined hunk"):
            with unittest.mock.patch.object(release, "_git_lines", combined_lines):
                hits, _ = release.words_in(self.repo, [merge, f"^{merge}^1", f"^{merge}^2", "--"], [r"re:\bAI\b"])
            self.assertEqual(hits, [])

    def test_word_scan_binary_row_5_attributes_do_not_hide_text(self):
        from hansa import release
        for attr in ("binary", "-diff"):
            with self.subTest(attribute=attr):
                self.commit_in_repo(".gitattributes", f"plan.txt {attr}\n")
                self.forbid(r"re:\bAI\b")
                tid = self.done_with(env={"FAKE_WRITE": f"an AI plan ({attr})", "FAKE_WRITE_FILE": "plan.txt"})
                self.assertIn("plan.txt: an AI plan", self.refused("merge", tid))
                hits, _ = release.words_in(self.repo, [self.desk.meta(tid)["head"], "^main", "--"], [r"re:\bAI\b"])
                self.assertEqual([h["where"] for h in hits], ["plan.txt"])

    def test_word_scan_binary_row_6_mailboxes_in_binary_content_do_not_refuse_merge_or_release(self):
        from hansa import release
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=True)), {"ok": True, "problems": []})
        tid = self.done_with(env={"FAKE_WRITE_BINARY": "jane@realmail.hansa"})
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
        self.with_release("true")
        self.hansa("release", "a")
        self.assertEqual((release.get(self.desk, 1)["state"], release.get(self.desk, 1).get("hits")), ("waiting", None))

    def test_word_scan_binary_test_uses_new_content_and_exactly_8000_bytes(self):
        from hansa import release
        # The NUL may be unchanged context, absent from the added lines. A later NUL does not make a file binary.
        for offset in (7999, 8000):
            with self.subTest(nul_offset=offset):
                path = f"data-{offset}.bin"
                before = self.commit_word_scan_bytes(path, b"x\n" * (offset // 2) + b"x" * (offset % 2) + b"\0\n")
                head = self.commit_word_scan_bytes(path, (self.repo / path).read_bytes() + b" AI \n")
                hits, _ = release.words_in(self.repo, [head, f"^{before}", "--"], [r"re:\bAI\b"])
                self.assertEqual([h["where"] for h in hits], [] if offset == 7999 else [path])
        before = self.commit_word_scan_bytes("converted.txt", b"\0old\n")
        head = self.commit_word_scan_bytes("converted.txt", b" AI \n")
        self.assertEqual([h["where"] for h in release.words_in(
            self.repo, [head, f"^{before}", "--"], [r"re:\bAI\b"])[0]], ["converted.txt"])

    def test_mailboxes_in_utf16_and_binary_files_are_skipped_as_the_word_scan_skips_them(self):
        from hansa import release
        before = self.git_out("rev-parse", "HEAD")
        (self.repo / "utf16.txt").write_bytes("jane@realmail.hansa\n".encode("utf-16"))
        (self.repo / "binary.bin").write_bytes(b"\x00\xffjane@realmail.hansa\x00\n")
        sh("git", "add", "utf16.txt", "binary.bin", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Add encoded data", cwd=self.repo)
        head = self.git_out("rev-parse", "HEAD")
        rng = [f"{before}..{head}", "--"]
        word_hits = release.words_in(self.repo, rng, ["jane@realmail.hansa"])[0]
        mailbox_hits = release.words_in(self.repo, rng, [], mailboxes=True)[0]
        self.assertEqual([(h["commit"], h["where"], h["line"]) for h in mailbox_hits],
                         [(h["commit"], h["where"], h["line"]) for h in word_hits])
        self.assertEqual(mailbox_hits, [])

    def test_the_mailbox_scan_returns_at_most_most_hits(self):
        from hansa import release
        for separator in ("\n", " "):
            with self.subTest(separator=separator):
                before = self.git_out("rev-parse", "HEAD")
                addresses = [f"person{i}@realmail.hansa" for i in range(release.MOST_HITS + 10)]
                head = self.commit_in_repo("README.md", separator.join(addresses) + "\n")
                hits, _ = release.words_in(self.repo, [f"{before}..{head}", "--"], [], mailboxes=True)
                self.assertEqual(len(hits), release.MOST_HITS)
                self.assertEqual([h["word"] for h in hits], addresses[:release.MOST_HITS])
                self.assertTrue(all(h["commit"] == head and h["where"] == "README.md" for h in hits))

    def test_a_forbidden_word_in_a_file_name_an_author_or_the_merge_message_stops_a_merge(self):
        tid = self.done_with(env={"FAKE_HELLO": "falcon-notes.txt"})
        self.forbid("Falcon")
        self.assertIn("file name: falcon-notes.txt", self.refused("merge", tid))
        self.forbid("osprey")
        s = self.desk.settings()
        s["lanes"]["a"]["identity"] = "Osprey Bot <bot@example.com>"
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.done_with()
        said = self.refused("merge", tid)
        self.assertIn("author: Osprey Bot <bot@example.com>", said)
        self.assertIn("merge author and committer: Osprey Bot <bot@example.com>", said)
        self.forbid("heron")
        s = self.desk.settings()
        s["lanes"]["a"].pop("identity")
        s["lanes"]["a"]["merge_message"] = "Merge {task} into heron: {title}"
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertIn(f"merge message: Merge {tid} into heron", self.refused("merge", tid))
        self.forbid()
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))

    def test_a_merge_check_does_not_land_a_merge_that_holds_a_forbidden_word(self):
        tid = self.done_with(check="true", env={"FAKE_WRITE": "the falcon plan"})
        tip = self.move_main()  # so it needs a merge check
        self.assertIn("is not merged yet", self.hansa("merge", tid))
        self.forbid("falcon")  # set while the merge check waits
        m = self.settle_merge(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertIn("notes.txt: the falcon plan", m["merge_check_result"]["note"])
        self.assertIn("nothing was merged", m["merge_check_result"]["note"])
        self.assertEqual(self.git_out("rev-parse", "main"), tip)

    def test_merge_batch_row_6_forbidden_member_prevents_every_landing(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        tip = self.git_out("rev-parse", "main")
        self.forbid(f"work of {tasks[1]}")  # saved while the batch runs: checked at landing
        (gates / tasks[0]).touch()
        self.soon(lambda: (d.merge_checks(self.desk.settings(), starting=False) or True)
                  and self.desk.meta(tasks[1])["state"] == "done")
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertIn(f"work of {tasks[1]}", self.hansa("show", tasks[1]))
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged", "done", "merged"])
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], tasks[0], tasks[2]])

    def test_a_merge_that_waited_its_turn_is_refused_for_a_forbidden_word_only_its_lanes_merge_message_holds(self):
        d, t1, t2 = self.waiting_behind_a_merge_check()
        self.hansa("lane", "set", "b", "merge_message", "Merge {task} into heron: {title}")
        self.forbid("heron")  # set while t2 waits; only lane b's merge message holds it
        m1 = self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m1["state"], m2["state"]), ("merged", "done"), m2)
        self.assertIn(f"merge message: Merge {t2} into heron", m2["merge_check_result"]["note"])
        self.assertIn("nothing was merged", m2["merge_check_result"]["note"])
        self.assertEqual([e["task"] for e in self.events("merge_forbidden")], [t2])
        self.assertEqual(self.git_out("rev-parse", "main"), m1["merge_commit"])
        self.assertFalse((self.repo / "b.txt").exists())

    def test_a_direct_merge_names_conflict_markers_before_a_forbidden_word(self):
        tid = self.marker_fixture_task()
        self.forbid("kept")  # the fixture's middle line
        said = self.refused("merge", tid)
        self.assertIn("holds git's conflict markers (fixture.txt lines 1, 3); nothing was merged", said)
        self.assertNotIn("fixture.txt: kept", said)
        self.assertEqual(self.events("merge_forbidden"), [])  # the words were never looked for

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    @unittest.skipIf(sys.platform.startswith("linux"), "Linux reads /proc")
    def test_without_proc_a_word_is_found_in_arguments_but_not_in_the_environment(self):
        from hansa.run import pids_with_arg
        word = f"hansa-test-{os.getpid()}"
        p = self.sleeper(word, env={**os.environ, "HANSA_TEST_WORD": word})
        end = time.time() + 10
        while p.pid not in pids_with_arg(word) and time.time() < end:  # until its arguments are set
            time.sleep(0.1)
        self.assertEqual(pids_with_arg(word), [p.pid])
        self.assertEqual(pids_with_arg(f"HANSA_TEST_WORD={word}"), [])  # the same word, in its environment

    # -- the status line's summary, which hansa serve writes at each round (plugin.summary) --------------------------
    def test_the_status_lines_summary_counts_what_status_shows_in_short_words(self):
        from hansa import disk, memory
        t = self.summary_desk()
        self.desk.pause("for the test")
        s = self.desk.settings()
        s["alert_language"] = "zh"
        self.assertEqual(self.desk.save_settings(s, by="page"), [])
        rows = [{"usd": 12.6}, {"usd": None}, {"usd": 25.5}]
        turns = [{"coordinator": {"turn": {"since": t - 600}}}, {"coordinator": {"turn": {"since": t - 300}}}, {}]
        with unittest.mock.patch.object(disk, "held", return_value=["/"]), \
                unittest.mock.patch.object(memory, "held", return_value=True), \
                unittest.mock.patch.object(notify, "live_records", return_value=turns), \
                unittest.mock.patch.object(cost, "worker_rows", return_value=rows):
            got = plugin.summary(self.desk, t=t)
        self.assertEqual(got, {
            "at": t, "desk": "/".join(self.desk.root.parts[-2:]), "language": "zh", "page": "http://127.0.0.1:8790/",
            "paused": True, "disk_low": True, "memory_low": True, "api_errors_since": t - 600,
            "push_failed": ["bark"], "no_channel": False, "releases": 2, "todos": 1, "running": 2, "queued": 2,
            "review": 1, "failed_24h": 1, "usd_24h": 38, "at_work": []})
        # a quiet desk: nothing wrong, nothing waiting, no channel set up, the last 24 h's worth from hansa cost
        quiet = init_desk(self.tmp / "quiet", str(self.repo))
        got = plugin.summary(quiet)
        self.assertLessEqual(abs(got.pop("at") - time.time()), 60)
        self.assertEqual(got, {"desk": "/".join(quiet.root.parts[-2:]), "language": "en",
                               "page": "http://127.0.0.1:8765/", "paused": False, "disk_low": False,
                               "memory_low": False, "api_errors_since": None, "push_failed": [], "no_channel": True,
                               "releases": 0, "todos": 0, "running": 0, "queued": 0, "review": 0, "failed_24h": 0,
                               "usd_24h": 0, "at_work": []})

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    def test_merge_retry_and_verify_help_use_the_words_the_commands_mean(self):
        merge = " ".join(self.hansa("help", "merge").split())
        self.assertIn("merge now with no merge check, despite a failed check or a 'does not hold' verdict", merge)
        self.assertIn("never past release files or a key", merge)
        self.assertIn("run the merge check (the lane's merge_check when set)", merge)
        retry = " ".join(self.hansa("help", "retry").split())
        self.assertIn("queue a follow-up task (new id) that continues from this task's last commit with your note; "
                      "this task becomes replaced unless it is merged", retry)
        for words in ("a second retry of it is refused", "A merged task stays merged",
                      "cancelled before it started gives the earlier task back",
                      "A blocked task (its provider's safety check stopped it) is not sent back while its to-do is",
                      "starts over from the base in a new conversation"):
            self.assertIn(words, retry)
        self.assertNotIn("attempt", retry)
        self.assertIn("a verification by another model", " ".join(self.hansa("help", "verify").split()))

    def test_a_desk_whose_path_has_a_pattern_character_is_refused_at_init(self):
        out = io.StringIO()
        for part in ("a[1]", "a]1", "a*", "a?", "a\\1", "a［1］"):  # the last: wide brackets, a look-alike
            bad = self.tmp / part / "desk"
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
                main(["init", str(bad)])
            self.assertIn("the desk ", str(e.exception.code), part)
            self.assertIn(os.path.realpath(bad), str(e.exception.code), part)
            self.assertIn("read as a pattern", str(e.exception.code))
            self.assertIn("move it to a path with none of [ ] * ? \\", str(e.exception.code))
            self.assertIn("no desk was made", str(e.exception.code))
            self.assertFalse(bad.exists(), part)
        # through a link, as where it leads
        (self.tmp / "b[1]").mkdir()
        (self.tmp / "plain").symlink_to(self.tmp / "b[1]")
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            main(["init", str(self.tmp / "plain" / "desk")])
        self.assertIn(f"where its links lead: {os.path.realpath(self.tmp / 'b[1]')}", str(e.exception.code))
        # { } and ( ) match as themselves in those rules: such a desk is made
        ok = self.tmp / "c{1}" / "desk"
        with contextlib.redirect_stdout(out):
            main(["init", str(ok)])
        self.assertTrue((ok / "settings.json").is_file())
        # a lane's repository, at init and at lane add
        repo = self.tmp / "r[1]" / "repo"
        shutil.copytree(self.repo, repo)
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            main(["init", str(self.tmp / "d2"), "--repo", str(repo)])
        self.assertIn("lane a's repository", str(e.exception.code))
        self.assertFalse((self.tmp / "d2").exists())
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "add", "b", "--repo", str(repo)])
        self.assertIn("lane b's repository", str(e.exception.code))
        self.assertIn("move it to a path", str(e.exception.code))
        self.assertNotIn("b", self.desk.settings()["lanes"])

    def test_a_desk_moved_under_a_pattern_character_starts_no_run_and_no_coordinator(self):
        from hansa import run, up
        moved = (self.tmp / "a[1]").resolve() / "desk"
        moved.parent.mkdir()
        shutil.move(str(self.desk.root), str(moved))
        self.desk = Desk(moved)
        self.assertEqual(up.list_desk(self.desk), "")
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "failed", m)
        self.assertIn(f"the desk {moved}", m["error"])
        self.assertIn("read as a pattern", m["error"])
        self.assertIn("move it to a path", m["error"])
        self.assertFalse(self.srt_log.exists() and self.srt_log.read_text().strip())  # no setup ran either
        with self.assertRaises(RuntimeError) as e:  # every run's sandbox: setups, checks, merge checks, tries
            run.lane_sandbox(self.desk, self.desk.settings()["lanes"]["a"], "claude",
                             self.desk.settings()["providers"]["claude"], self.repo)
        self.assertIn("hansa starts no run", str(e.exception))
        r = self.echo_coordinator()
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertEqual(r.stdout, "")  # Claude Code never started
        self.assertIn("the coordinator's session was not started", r.stderr)
        self.assertIn(f"the desk {moved}", r.stderr)
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(moved),
                            "serve", "--port", "0"], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("hansa serve did not start", r.stderr)
        self.assertIn(f"the desk {moved}", r.stderr)

    def test_a_worktree_or_lane_repository_under_a_pattern_character_starts_no_run(self):
        from hansa import run
        s = self.desk.settings()
        lane, p = s["lanes"]["a"], s["providers"]["claude"]
        for wt, what in ((self.tmp / "w[1]" / "wt", "the worktree"), (self.repo, "the lane's repository")):
            ln = dict(lane, repo=str(self.tmp / "r*" / "repo")) if wt == self.repo else lane
            with self.assertRaises(RuntimeError) as e:
                run.lane_sandbox(self.desk, ln, "claude", p, wt)
            self.assertIn(what, str(e.exception))
            self.assertIn("hansa starts no run", str(e.exception))

    def test_a_home_folder_with_a_pattern_character_is_refused(self):
        from hansa import run
        home = (self.tmp / "h[1]").resolve()
        home.mkdir()
        out = io.StringIO()
        for patch in (unittest.mock.patch.dict(os.environ, {"HOME": str(home)}),
                      unittest.mock.patch("hansa.desk.account_home", return_value=str(home))):
            with patch:
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
                    main(["init", str(self.tmp / "d3")])
                self.assertIn(f"the home folder {home}", str(e.exception.code))
                self.assertIn("move it to a path", str(e.exception.code))
                self.assertFalse((self.tmp / "d3").exists())
                with self.assertRaises(RuntimeError) as e:
                    run.no_read(self.desk)
                self.assertIn(f"the home folder {home}", str(e.exception))
        with unittest.mock.patch.dict(os.environ, {"HOME": str(home)}):
            r = self.echo_coordinator()
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertEqual(r.stdout, "")
        self.assertIn(f"the home folder {home}", r.stderr)
        self.assertEqual(run.no_read(self.desk), ([], []))  # as it was

    def test_a_name_that_normalizes_to_a_pattern_character_is_in_neither_list(self):
        good = (self.tmp / "opt").resolve()
        good.mkdir()
        why = "has one of ()[]{}*?\\ or a look-alike of one"
        for c in ("\uff3c", "\ufe68", "\uff0a", "\uff08", "\ufe5b", "\uff1f"):
            there = good / f"a{c}b"
            there.mkdir()
            (self.tmp / "lodd").symlink_to(there)
            for path in (str(there), str(good / "new" / f"{c}x"), str(self.tmp.resolve() / "lodd")):
                self.refused_and_left_out(path, why)
            (self.tmp / "lodd").unlink()
        self.assertEqual(write_problems([str(good / "caf\u00e9"), str(good / "\u30ad\u30e3\u30c3\u30b7\u30e5")]), [])

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_the_git_deny_patterns_keep_the_same_names_as_macos_reads_their_classes(self):
        from hansa import run

        def listed(folder, names):  # others_than as it was: each class listing every character it keeps
            out = []

            def walk(start, rest):
                nexts = sorted({s[0] for s in rest if s})
                out.append(f"{folder}/{start}[{''.join(c for c in run.NAME_CHARS if c not in nexts)}"
                           f"{'' if '-' in nexts else '-'}]*")
                if start and "" not in rest:
                    out.append(f"{folder}/{start}")
                for c in nexts:
                    walk(start + c, [s[1:] for s in rest if s and s[0] == c])
            walk("", list(names))
            return out
        for i, name in enumerate(("o0", "a-x", "ab")):  # other worktrees, two whose names start as the lane's does
            sh("git", "worktree", "add", "-q", "-b", f"task/t09{i}", str(self.tmp / name), cwd=self.repo)
        lane = self.desk.settings()["lanes"]["a"]
        wt = run.prepare(self.desk, "a", lane, self.desk.meta(self.desk.new_task("Work")))[0]
        cases = run._git_open(wt)
        common = run.git_folders(wt)[0]
        self.assertIn((common, ("worktrees",)), cases)  # the common folder with worktrees open
        self.assertIn((common / "worktrees", (wt.name,)), cases)  # the worktree's folder among the others
        chars = run.NAME_CHARS + "-" + "^!/ ~@é`{"  # and a few outside them, ~ ` { after the small letters

        def elements(cls):  # as macOS counts them: a character (\. too, a leading - too) or a range
            return len(re.findall(r"\\.|.-.|.", cls))
        for folder, names in cases:
            old, new = listed(folder, names), run.others_than(folder, names)
            self.assertEqual([a for a in old if "[" not in a], [b for b in new if "[" not in b], folder)
            held = {}  # each start: what its classes hold together
            for b in new:
                if "[" not in b:
                    continue
                cls = b[b.rindex("[") + 1:b.rindex("]")]
                held.setdefault(b[:b.rindex("[")], set()).update(x for x in run.NAME_CHARS if re.fullmatch(f"[{cls}]", x))
                self.assertNotRegex(cls, "012|ABC|abc|xyz", b)  # runs, not every character one by one
                self.assertTrue(re.fullmatch(r"-?([0-9A-Za-z](-[0-9A-Za-z])?)*\.?_?", cls), b)  # - first, ranges, . _
                self.assertLessEqual(elements(cls), run.CLASS_MAX, b)  # more, and macOS drops the class
            for start, chars_held in held.items():  # a letter is left out in both cases
                self.assertEqual({x.lower() for x in chars_held if x.isalpha()},
                                 {x for x in chars_held if x.islower()}, start)
            starts = {n[:k] for n in names for k in range(len(n) + 1)}
            for start in starts:
                for c in chars:
                    for name in (start + c, start + c + "x"):
                        p = f"{folder}/{name}"
                        # what macOS keeps by the new is what the old kept of the name in small letters
                        self.assertEqual(any(re.match(sandbox_glob(a), f"{folder}/{name.lower()}") for a in old),
                                         any(macos_match(b, p) for b in new), (folder, name))
        self.assertEqual(run.CLASS_MAX, 15)
        self.assertIn("[-0-9A-SU-Za-su-z._]*", " ".join(run.others_than(common / "refs" / "heads", ("task",))))
        # as measured with macOS's sandbox: for ("a",), what stays open and what is kept
        rules = run.others_than(Path("/W"), ("a",))
        self.assertEqual(rules[:2], ["/W/[-0-9B-Zb-z._]*", "/W/a[-0-9A-Za-z._]*"])
        kept = lambda n: any(macos_match(r, f"/W/{n}") for r in rules)
        for n in ("a/x", "a", "A/x"):
            self.assertFalse(kept(n), n)
        for n in ("b", "-x", ".x", "_x", "0x", "Zx", "Bx", "ab", "a-", "a.", "a_", "aB", "a9"):
            self.assertTrue(kept(n), n)

    def test_a_sandbox_refused_for_its_patterns_names_the_deny_write_patterns(self):
        self.refusing_srt("any('[' in x for x in settings['filesystem']['denyWrite'])")
        tid = self.desk.new_task("Add hello.txt")
        Dispatcher(self.desk).tick()
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["held"]["part"]), ("queued", "the deny-write patterns"), m)

    @unittest.mock.patch.object(account, "LINUX", False)
    def test_a_sandbox_whose_patterns_do_not_keep_a_new_name_holds_the_task_and_names_the_path(self):
        # the stand-in srt reads the deny patterns as macOS does: here one that matches nothing, as a class of more
        # than 15 elements does, stands in for those that keep new names next to the worktree's own folder
        from hansa import run
        real = run.others_than
        unkept = lambda folder, names: [p if Path(folder).name != "worktrees" or "[" not in p
                                        else p[:p.rindex("[")] + "[" + "0123456789abcdefg" + "]*" for p in real(folder, names)]
        with unittest.mock.patch("hansa.run_worktrees.others_than", unkept):
            tid = self.desk.new_task("Add hello.txt")
            Dispatcher(self.desk).tick()
        m = self.desk.meta(tid)
        common = run.git_folders(self.desk.worktrees_dir / "a")[0]
        self.assertEqual(m["state"], "queued", m)  # held, not failed
        self.assertEqual(m["held"]["part"], f"the deny-write patterns do not keep {common / 'worktrees' / 'ax'}")
        self.assertEqual(m.get("attempts", []), [])
        self.assertEqual(self.events("task_started"), [])
        self.assertIn("sandbox starts, but the deny-write patterns do not keep", views.status_text(views.status(self.desk)))
        # with the patterns hansa makes, the same try passes and the task runs
        run.SANDBOX_TRIES.clear()
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        self.assertEqual(run.git_needs_kept(self.repo), [])  # a main checkout: no patterns to try

    def test_on_linux_a_sandbox_whose_patterns_keep_nothing_runs_the_task_and_the_status_says_what_is_left(self):
        # srt on Linux drops every pattern, so the try there checks no new name: the same patterns as in the test
        # before hold no task, and hansa status says what the try leaves to hansa's checks (LINUX_TRY_NOTE)
        from hansa import run
        real = run.others_than
        unkept = lambda folder, names: [p if Path(folder).name != "worktrees" or "[" not in p
                                        else p[:p.rindex("[")] + "[" + "0123456789abcdefg" + "]*" for p in real(folder, names)]
        with unittest.mock.patch("hansa.run_worktrees.others_than", unkept), unittest.mock.patch.object(account, "LINUX", True):
            tid = self.desk.new_task("Add hello.txt")
            m = self.settle(Dispatcher(self.desk), tid)
            self.assertEqual(m["state"], "done", m)
            self.assertFalse(m.get("held"))
            self.assertEqual(run.sandbox_held(self.desk), {})
            self.assertTrue(any(p.endswith("[0123456789abcdefg]*") for call in self.srt_calls(sandbox=True)
                                for p in call["settings"]["filesystem"]["denyWrite"]))
            self.assertIn(run.LINUX_TRY_NOTE, views.status_text(views.status(self.desk)))

    def test_a_linux_try_with_the_patterns_dropped_passes_and_a_macos_one_fails_closed(self):
        from hansa import account, run
        self.stand_in_srt("LINUX_TRY")
        wt, box = self.try_box()
        common, own = run.git_folders(wt)
        with unittest.mock.patch.object(account, "LINUX", True):
            run.SANDBOX_TRIES.clear()
            self.assertEqual(run.try_sandbox(box, wt), {"ok": True})
            self.assertIn(run.LINUX_TRY_NOTE, views.status_text(views.status(self.desk)))
            self.assertEqual(self.hansa("explain", "server").count("left to hansa's checks before it runs git"), 1)
        script = Path(self.srt_calls(sandbox=True)[-1]["argv"][-1]).name
        self.assertEqual(script, run.GIT_OPEN_TRY)
        with unittest.mock.patch.object(account, "LINUX", False):
            run.SANDBOX_TRIES.clear()
            r = run.try_sandbox(box, wt)
            self.assertEqual((r["ok"], r["part"]), (False, f"the deny-write patterns do not keep {common / '.hansa-try-kept'}"))
            self.assertNotIn(run.LINUX_TRY_NOTE, views.status_text(views.status(self.desk)))

    def test_next_steps_for_a_merge_refused_by_forbidden_words(self):
        d, tid = self.merge_check_lane(check="true", merge_check="echo checked")
        self.hansa("merge", tid)
        d.tick()
        d.merge_procs[tid].wait(timeout=20)
        self.forbid("hello from")  # found before landing, after the command passed
        m = self.settle_merge(d, tid)
        self.assertIn("release_forbidden", m["merge_check_result"]["note"])
        for text in self.review_guidance(tid, self.events("merge_check_ended")[-1]):
            self.assertIn("merge could not be made", text)
            self.assertIn("holds words", text)
            nxt = text.split("next: ", 1)[1]
            for part in (f"hansa retry {tid} --fresh", "--title", "merge_message", "identity", "hansa ask",
                         "hansa help forbidden-words"):
                self.assertIn(part, nxt)
            self.assertNotIn("--despite-check", nxt)
            self.assertNotIn("--update", nxt)
        self.assertIn("holds words", self.refused("merge", tid, "--despite-check"))
        # Older/shorter notes need not carry the help link to identify this refusal.
        note = f"the change in {tid} holds words the principal keeps from going out"
        self.desk.update(tid, merge_check_result={**m["merge_check_result"], "note": note})
        for text in self.review_guidance(tid, {"event": "merge_check_ended", "note": note}):
            self.assertIn(f"hansa retry {tid} --fresh", text.split("next: ", 1)[1])
            self.assertNotIn("--despite-check", text)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_page_shows_a_blocked_task_with_hansas_words_only(self):
        m, mark, _ = self.blocked_run(Dispatcher(self.desk), "work", "start", self.SAFETY_SHAPES[5][1])
        tid, n = m["id"], m["blocked"]["todo"]
        self.plant_marks(tid, mark)
        harness = self.tmp / "blocked-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        task = views.task_page(self.desk, tid)
        task["meta"]["id"] = "t0042"  # the harness opens t0042
        for language, words in (("en", ("Blocked, waiting for the principal", f"#{n}")),
                                ("zh", ("已拦下，等负责人决定", f"#{n}"))):
            with self.subTest(language=language):
                r = subprocess.run(["node", str(harness), str(page), "status", language],
                                   input=json.dumps({"/api/status": views.status(self.desk)}),
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                said = json.loads(r.stdout)
                for word in (*words, tid, "Fix the badge"):
                    self.assertIn(word, said)
                self.assertNotIn(mark, said)
                r = subprocess.run(["node", str(harness), str(page), "task-steps", language],
                                   input=json.dumps({"/api/task?id=t0042": task}), capture_output=True, text=True,
                                   timeout=60, env={**os.environ, "TZ": "UTC"})
                self.assertEqual(r.returncode, 0, r.stderr)
                shown = json.loads(r.stdout)
                for word in ("safety check stopped the run", "Fix the badge", f"to-do: #{n}"):
                    self.assertIn(word, shown["text"])
                self.assertNotIn(mark, r.stdout)
                self.assertNotIn("report:", shown["text"])

    def test_add_refuses_words_with_a_file_in_either_order(self):
        source = self.tmp / "task.md"
        source.write_text("File task")
        before = self.desk.events_path.read_bytes()
        for args in (("--file", str(source), "some", "more", "words"),
                     ("a sentence", "--file", str(source)), ("--file", "-", "words")):
            with self.subTest(args=args), unittest.mock.patch("sys.stdin", io.StringIO("File task")):
                said = self.refused("add", *args)
                for part in ("words", "--file", "not both"):
                    self.assertIn(part, said)
                self.assertEqual(self.desk.tasks(), [])
                self.assertEqual(self.desk.events_path.read_bytes(), before)

    def test_file_with_words_is_refused_before_account_handoff(self):
        tid = self.desk.new_task("Earlier work", state="failed")
        before = self.desk.events_path.read_bytes()
        for command in (("add",), ("retry", tid), ("lane", "brief", "a")):
            with self.subTest(command=command), \
                    unittest.mock.patch.object(account, "desk_account", return_value="desk-account"), \
                    unittest.mock.patch.object(account, "run") as handoff:
                said = self.refused(*command, "words", "--file", str(self.tmp / "missing.md"))
                for part in ("words", "--file", "not both"):
                    self.assertIn(part, said)
                handoff.assert_not_called()
                self.assertEqual(len(self.desk.tasks()), 1)
                self.assertEqual(self.desk.events_path.read_bytes(), before)

    def test_add_blank_title_checks_the_first_line_for_forbidden_words(self):
        self.forbid("Falcon")
        said = self.refused("add", "Falcon work\nMore text", "--title", "   ")
        self.assertIn("Falcon", said)
        self.assertIn("first line", said)
        self.assertEqual(self.desk.tasks(), [])

    # -- releases (hansa release; hansa/release.py) --------------------------------------------------------------
    def test_release_word_refusal_points_to_the_principals_lane_exception_or_removal(self):
        self.with_release("true")
        self.forbid("falcon")
        self.commit_in_repo("notes.txt", "the falcon plan\n")
        self.commit_in_repo("notes.txt", "public plan\n")  # a later task cannot remove the old commit
        said = self.refused("release", "a")
        self.assertIn("notes.txt: the falcon plan", said)
        for remedy in ("A task does not help", "commits that hold the words still go out", "principal",
                       "hansa ask", "except the entry for lane a", "remove it on the page"):
            self.assertIn(remedy, said)
        self.assertNotIn("hansa add", said)
        self.assertNotIn("out of the history", said)

    def test_release_mailbox_refusal_points_to_the_principals_allowlist(self):
        self.with_release("true")
        self.assertTrue(self.page_save(lambda s: s.update(release_mailboxes=True))["ok"])
        self.commit_in_repo("contacts.txt", "a@unreserved.hansa\n")
        self.commit_in_repo("contacts.txt", "a@example.com\n")  # replacing it leaves the old commit outgoing
        said = self.refused("release", "a")
        self.assertIn("contacts.txt: a@unreserved.hansa", said)
        for remedy in ("A task does not help", "commits that hold the mailbox still go out", "principal",
                       "add the address or its domain", "allowlist on the page", "hansa ask"):
            self.assertIn(remedy, said)
        self.assertNotIn("Replace it with an example address", said)
        self.assertNotIn("out of the history", said)

    def test_words_the_principal_keeps_from_going_out_refuse_a_release(self):
        from hansa import release
        self.with_release("true")
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["Project Falcon"])),
                         {"ok": True, "problems": []})
        self.commit_in_repo("notes.txt", "public line\nthe PROJECT FALCON plan\n+++ not a header: project falcon\n")
        self.commit_in_repo("c.txt", "clean\n", message="Tidy\n\nfor project falcon only")
        self.commit_in_repo("notes.txt", "public line\n")  # taken out again: still in the history that goes out
        said = self.refused("release", "a")
        self.assertIn("refused: what goes out holds words the principal keeps from going out", said)
        self.assertIn("notes.txt: the PROJECT FALCON plan", said)
        self.assertIn("notes.txt: +++ not a header: project falcon", said)
        self.assertIn("commit message: for project falcon only", said)
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], len(r["hits"])), ("forbidden", 3))
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(release.get(self.desk, 1)["state"], "forbidden")
        # a word the principal adds after the yes stops it before it runs
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=[])), {"ok": True, "problems": []})
        self.hansa("release", "a")
        r = release.get(self.desk, 2)
        self.assertEqual(release.answer(self.desk, 2, True, "", r["commit"], r["command"]), {"ok": True})
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["public LINE"])), {"ok": True, "problems": []})
        d.tick()
        self.assertEqual(release.get(self.desk, 2)["state"], "forbidden")
        self.assertEqual(self.events("release_started"), [])
        heard = [x["line"] for x in notify.items_for(self.desk, self.events("release_forbidden"), {"key": "k", "session": None})]
        self.assertEqual(len(heard), 1)  # the one found at the ask, the coordinator saw itself

    def test_a_release_finds_non_example_mailboxes_in_outgoing_history(self):
        from hansa import release
        self.with_release("true")
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=True)), {"ok": True, "problems": []})
        head = self.commit_in_repo("docs/contacts.md", "a@unreserved.hansa\n")
        self.commit_in_repo("docs/contacts.md", "a@example.com\n")  # still in what goes out
        said = self.refused("release", "a")
        self.assertIn(f'{head[:10]} docs/contacts.md: a@unreserved.hansa  ("a@unreserved.hansa")', said)
        self.assertIn("a mailbox does not use a reserved example domain", said)
        self.assertNotIn("holds words the principal keeps from going out", said)
        self.assertNotIn("Replace it with an example address", said)
        self.assertIn("Ask the principal", said)
        self.assertNotIn("test file", said)
        for remedy in ("add the address or its domain", "allowlist on the page (hansa ask)"):
            self.assertIn(remedy, said)
        self.assertIn("a mailbox does not use a reserved example domain", self.hansa("release"))
        r = release.get(self.desk, 1)
        self.assertEqual(r["state"], "forbidden")
        self.assertEqual(r["hits"], [{"kind": "mailbox", "word": "a@unreserved.hansa", "commit": head,
                                      "where": "docs/contacts.md", "line": "a@unreserved.hansa"}])
        self.assertIsNone(release.start(self.desk, 1))
        self.assertEqual(self.events("release_started"), [])
        self.assertNotIn("测试文件", release.state_text(self.desk, r, self.desk.settings(), zh=True))
        self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=["a@unreserved.hansa"])),
                         {"ok": True, "problems": []})
        self.hansa("release", "a")
        self.assertEqual(release.get(self.desk, 2)["state"], "waiting")
        self.assertIsNone(release.get(self.desk, 2).get("hits"))

    def test_turning_on_the_mailbox_rule_rescans_an_approved_release(self):
        from hansa import release
        self.with_release("true")
        self.commit_in_repo("test_contacts.txt", "a@unreserved.hansa\n")
        self.hansa("release", "a")
        r = release.get(self.desk, 1)
        self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=True)), {"ok": True, "problems": []})
        self.assertIsNone(release.start(self.desk, 1))
        self.assertEqual(release.get(self.desk, 1)["state"], "forbidden")
        self.assertEqual(release.get(self.desk, 1)["hits"][0]["word"], "a@unreserved.hansa")
        self.assertEqual(self.events("release_started"), [])

    def test_removing_a_mailbox_allowlist_entry_rescans_an_approved_release(self):
        from hansa import release
        self.with_release("true")
        self.commit_in_repo("package.json", '{"author": "jane@realmail.hansa"}\n')
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=True,
                                                          release_mailbox_allow=["jane@realmail.hansa"])),
                         {"ok": True, "problems": []})
        with unittest.mock.patch("hansa.release.forbidden_in", wraps=release.forbidden_in) as scan:
            self.hansa("release", "a")
            self.assertEqual(scan.call_count, 1)
            r = release.get(self.desk, 1)
            self.assertEqual(r["state"], "waiting")
            self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
            self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=[])), {"ok": True, "problems": []})
            self.assertIsNone(release.start(self.desk, 1))
            self.assertEqual(scan.call_count, 2)
        refused = release.get(self.desk, 1)
        self.assertEqual(refused["commit"], r["commit"])
        self.assertEqual(refused["state"], "forbidden")
        self.assertEqual(refused["hits"][0]["word"], "jane@realmail.hansa")
        self.assertEqual(self.events("release_started"), [])

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_a_forbidden_word_in_an_authors_email_or_a_committers_name_refuses_a_release(self):
        from hansa import release
        self.with_release("true")
        (self.repo / "x.txt").write_text("clean\n")
        sh("git", "add", "x.txt", cwd=self.repo)
        who = {"GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@falcon.example", "GIT_COMMITTER_NAME": "Osprey Bot",
               "GIT_COMMITTER_EMAIL": "bot@example.org"}
        subprocess.run(["git", "commit", "-q", "-m", "Clean"], cwd=self.repo, check=True, env={**os.environ, **who})
        sha = self.git_out("rev-parse", "HEAD")
        self.commit_in_repo("y.txt", "clean too\n")  # by t <t@t>: nothing to find
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["FALCON", "osprey"])),
                         {"ok": True, "problems": []})
        said = self.refused("release", "a")
        self.assertIn(f"{sha[:10]} author: Ada <ada@falcon.example>", said)
        self.assertIn(f"{sha[:10]} committer: Osprey Bot <bot@example.org>", said)
        self.assertEqual(sorted((h["commit"], h["where"]) for h in release.get(self.desk, 1)["hits"]),
                         [(sha, "author"), (sha, "committer")])

    def test_a_release_command_set_with_a_forbidden_word_is_said_at_once_and_kept(self):
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["maplebox"])), {"ok": True, "problems": []})
        out = self.hansa("lane", "target", "a", "default", "scp target/app.jar /Users/MapleBox/deploy/")
        self.assertIn("Warning: lane a's release target default holds \"maplebox\"", out)
        self.assertIn("scp target/app.jar /Users/MapleBox/deploy/", out)
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["default"]["command"], "scp target/app.jar /Users/MapleBox/deploy/")
        self.assertNotIn("Warning", self.hansa("lane", "target", "a", "default", "none"))
        self.assertNotIn("Warning", self.hansa("lane", "target", "a", "push", "git push origin main"))
        out = self.hansa("lane", "target", "a", "test", "./install.sh /home/maplebox/test")
        self.assertIn("Warning: lane a's release target test holds \"maplebox\"", out)
        self.assertIn("./install.sh /home/maplebox/test", out)
        self.assertNotIn("target push", out)
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["test"]["command"], "./install.sh /home/maplebox/test")
        out = self.hansa("lane", "target", "a", "test", "--minutes", "30")  # changed otherwise: still said
        self.assertIn("release target test holds \"maplebox\"", out)
        out = self.hansa("lane", "add", "b", "--like", "a")
        self.assertNotIn("Warning: lane b's release target", out)
        self.assertNotIn("targets", self.desk.settings()["lanes"]["b"])
        out = self.hansa("lane", "target", "b", "test", "./install.sh /home/maplebox/test")
        self.assertIn("Warning: lane b's release target test holds \"maplebox\"", out)
        self.assertIn("test", self.desk.settings()["lanes"]["b"]["targets"])
        said = self.refused("release", "a", "test")  # and refused at release time, as before
        self.assertIn("release command: ./install.sh /home/maplebox/test", said)

    def test_release_shell_patterns_require_committed_inputs(self):
        from hansa import release
        (self.repo / "ops").mkdir()
        (self.repo / "ops" / "publish.sh").write_text("echo publish\n")
        (self.repo / "publish.sh").write_text("echo publish\n")
        for word in ("./pub*.sh", "./publis?.sh", "./publis[h].sh", "./op?/*.sh", "./ops/publish.*",
                     "'./ops/'pub*.sh", f"{self.repo}/pub*.sh"):
            with self.subTest(word=word):
                self.with_release(f"sh {word}")
                self.assertIn("publish.sh", self.refused("release", "a"))
                self.assertEqual(release.releases(self.desk), [])
        (self.repo / "home[1]").mkdir()
        (self.repo / "home[1]" / "publish.sh").write_text("echo publish\n")
        with unittest.mock.patch.object(Path, "home", return_value=self.repo / "home[1]"):
            for word in ("$HOME/pub*.sh", "${HOME}/pub*.sh", "~/pub*.sh"):
                with self.subTest(word=word):
                    self.with_release(f"sh {word}")
                    self.assertIn("publish.sh", self.refused("release", "a"))

    def test_release_repository_input_words_keep_literal_characters(self):
        from hansa import release
        for name in ("publish=release.sh", "publish$input.sh", "publish`input`.sh", "publish script.sh",
                     "publish\\script.sh", os.fsdecode(b"publish-\xff.sh")):
            with self.subTest(name=name):
                try:
                    (self.repo / name).write_text("echo publish\n")
                except OSError as e:
                    if e.errno != errno.EILSEQ:
                        raise
                    with self.subTest(filename=name):
                        self.skipTest("filesystem requires UTF-8 filenames")
                    continue
                double_quoted = '"' + name.replace("\\", "\\\\").replace("$", "\\$").replace("`", "\\`") + '"'
                for command in (f"sh {shlex.quote(name)}", f"sh {shlex.quote('./' + name)}",
                                f"sh {double_quoted}", f"awk -f{shlex.quote(name)}", f"<{shlex.quote(name)} sh"):
                    with self.subTest(command=command):
                        self.with_release(command)
                        self.assertIn(name, self.refused("release", "a"))
                self.commit_in_repo(name, "echo publish\n")
                self.assertEqual(release.ask(self.desk, "a")["state"], "waiting")
        (self.repo / "input.sh").write_text("echo local\n")
        self.with_release("echo '$(sh ./input.sh)'; echo '`sh ./input.sh`'")
        self.assertEqual(release.ask(self.desk, "a")["state"], "waiting")

    def test_release_quoted_pattern_characters_are_literal(self):
        from hansa import release
        self.commit_in_repo("publish*.sh", "echo approved\n")
        (self.repo / "publish-local.sh").write_text("echo local\n")
        for word in ("'publish*.sh'", '"publish*.sh"', r"publish\*.sh"):
            with self.subTest(word=word):
                self.with_release(f"sh {word}")
                self.assertEqual(release.ask(self.desk, "a")["state"], "waiting")
        self.with_release("sh publish*.sh")
        self.assertIn("publish-local.sh", self.refused("release", "a"))

    def test_a_forbidden_word_in_a_file_name_or_in_the_command_line_refuses_a_release(self):
        from hansa import release
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["falcon"])), {"ok": True, "problems": []})
        self.with_release("true")
        self.commit_in_repo("docs/Falcon-plan.md", "nothing to see\n", message="Add a plan")
        said = self.refused("release", "a")
        self.assertIn("file name: docs/Falcon-plan.md", said)
        self.assertEqual([h["where"] for h in release.get(self.desk, 1)["hits"]], ["file name"])
        # renamed: the new name goes out
        sh("git", "mv", "docs/Falcon-plan.md", "docs/plan.md", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Rename", cwd=self.repo)
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["plan.md"])), {"ok": True, "problems": []})
        said = self.refused("release", "a")
        self.assertIn("file name: docs/plan.md", said)
        # only in the command line
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["staging-7"])), {"ok": True, "problems": []})
        self.with_release("./deploy --to staging-7")
        said = self.refused("release", "a")
        self.assertIn("release command: ./deploy --to staging-7", said)
        self.assertIn("Take them out of the release command, or ask the principal", said)
        self.assertNotIn("A task does not help", said)
        self.assertNotIn("still go out", said)
        self.assertEqual([h["where"] for h in release.releases(self.desk)[-1]["hits"]], ["release command"])
        # one added to the command after the yes stops it before it runs
        self.with_release("./deploy --to prod")
        self.hansa("release", "a")
        r = release.releases(self.desk)[-1]
        self.assertEqual(release.answer(self.desk, r["id"], True, "", r["commit"], r["command"]), {"ok": True})
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["--TO PROD"])), {"ok": True, "problems": []})
        Dispatcher(self.desk).tick()
        r = release.get(self.desk, r["id"])
        self.assertEqual((r["state"], [h["where"] for h in r["hits"]]), ("forbidden", ["release command"]))

    def test_a_request_records_and_shows_where_it_sends_without_a_user_name_or_password(self):
        from hansa import release
        from hansa.desk import without_userinfo
        self.git_out("remote", "add", "origin", "https://someone:tok3n-x9@example.invalid/team/r.git")
        self.git_out("remote", "add", "mirror", "ssh://git@example.invalid:2222/m.git")
        self.git_out("config", "--add", "remote.mirror.pushurl", "pusher:pw-x9@example.invalid:m.git")
        self.git_out("config", "--add", "remote.mirror.pushurl", str(self.tmp / "a@b" / "m.git"))
        self.with_targets(ship="git push origin main")
        self.tick_targets("ship")
        asked = self.hansa("release", "a", "ship")
        r = release.releases(self.desk)[-1]
        where = {"mirror": ["example.invalid:m.git", str(self.tmp / "a@b" / "m.git")],
                 "origin": ["https://example.invalid/team/r.git"]}
        self.assertEqual((r["state"], r["push_to"]), ("approved", where))  # nothing changed: the tick counts
        [entry] = self.desk.settings()["releases_without_asking"]
        self.assertEqual(entry["push_to"], where)
        line = f"push addresses: mirror example.invalid:m.git, {self.tmp / 'a@b' / 'm.git'}; " \
               "origin https://example.invalid/team/r.git"
        listed = self.hansa("release")
        for text in (asked, listed):
            self.assertIn(line, text)
        [row] = views.status(self.desk)["releases"]
        self.assertEqual(row["push_to"], where)
        for text in (asked, listed, json.dumps(row), self.desk.settings_path.read_text(),
                     (self.desk.state_dir / "releases.json").read_text()):
            self.assertNotIn("tok3n-x9", text)
            self.assertNotIn("pw-x9", text)
        self.assertEqual(release.stale(self.desk, self.desk.settings(), r), "")
        self.assertEqual(without_userinfo("ssh://git@example.invalid:2222/m.git"), "ssh://example.invalid:2222/m.git")
        self.assertEqual(without_userinfo("git@example.invalid:o/r.git"), "example.invalid:o/r.git")
        self.assertEqual(without_userinfo("/srv/a@b/r.git"), "/srv/a@b/r.git")
        # after a release, one with another command line to the same remote names it, and its address beside it
        release.change(self.desk, r["id"], lambda x: {"state": "done", "ended": now()})
        self.with_targets(ship="git push -q origin main")
        self.assertIn("going to origin:main (https://example.invalid/team/r.git)", self.hansa("release", "a", "ship"))

    def test_release_watch_forbidden_word_warns_when_saved(self):
        self.assertTrue(self.page_save(lambda s: s.update(release_forbidden=["Falcon"]))["ok"])
        told = self.hansa("lane", "target", "a", "public", "true", "--watch", "echo falcon watch")
        self.assertIn('Warning: lane a\'s release target public holds "Falcon"', told)
        self.assertIn("watch command: echo falcon watch", told)
        self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["public"]["watch"], "echo falcon watch")

    def test_release_watch_pattern_limits_keep_command_label(self):
        from hansa import release
        entry = r"re:\d+\d+\d+x"
        self.forbid(entry)
        for limit, line in (("long", "7" * 10001), ("line", "7" * 1000)):
            with self.subTest(limit=limit), \
                    unittest.mock.patch.object(release, "PATTERN_LINE_LIMIT", 0.2), \
                    unittest.mock.patch.object(release, "PATTERN_SCAN_LIMIT", 5.0):
                if limit == "long":
                    hits = release.command_hits({"targets": {"public": {"command": "true", "watch": line}}}, [entry])
                    told = release.command_hits_text(self.desk, "a", hits)
                else:
                    told = self.hansa("lane", "target", "a", "public", "true", "--watch", line)
                    self.assertEqual(self.desk.settings()["lanes"]["a"]["targets"]["public"]["watch"], line)
                warning = told.split(". The setting is kept", 1)[0]
                for part in ("release target public", "command line could not be checked", entry,
                             "watch command: " + line[:100]):
                    self.assertIn(part, warning)
                self.assertIn("longer than 10,000" if limit == "long" else "over 0.2 s", warning)
                self.assertNotIn("holds", warning)

    def test_release_forbidden_command_remedy_names_where_words_were_found(self):
        self.forbid("zebra")
        for commands in (("release command",), ("watch command",), ("release command", "watch command")):
            with self.subTest(commands=commands):
                self.hansa("lane", "target", "a", "public",
                           "echo zebra" if "release command" in commands else "true", "--watch",
                           "echo zebra" if "watch command" in commands else "true")
                told = self.refused("release", "a", "public")
                for command in commands:
                    self.assertIn(command + ": echo zebra", told)
                places = " and ".join("the " + command for command in commands)
                self.assertIn(f"Take them out of {places}, or ask the principal with hansa ask "
                              "to except the entry for lane a or remove it on the page", told)
                self.assertNotIn("A task does not help", told)
                self.assertNotIn("still go out", told)
        self.hansa("lane", "target", "a", "public", "true", "--watch", "true")
        self.commit_in_repo("history.txt", "zebra\n")
        told = self.refused("release", "a", "public")
        self.assertIn("history.txt: zebra", told)
        remedy = told.split("A task does not help", 1)[1]
        commit_advice = "commits that hold the words still go out. Ask the principal with hansa ask"
        self.assertIn(commit_advice, remedy)
        self.assertIn("except the entry for lane a", remedy)
        self.assertIn("remove it on the page", remedy)
        self.assertNotIn("Take them out of", told)
        for command in ("release command", "watch command"):
            with self.subTest(mixed=command):
                self.hansa("lane", "target", "a", "public",
                           "echo zebra" if command == "release command" else "true", "--watch",
                           "echo zebra" if command == "watch command" else "true")
                told = self.refused("release", "a", "public")
                self.assertIn("history.txt: zebra", told)
                self.assertIn(command + ": echo zebra", told)
                self.assertIn(f"Take them out of the {command}. A task does not help", told)
                self.assertIn(commit_advice, told)
                self.assertIn("except the entry for lane a", told)
                self.assertIn("remove it on the page", told)

    def test_release_watch_forbidden_word_refuses_request_and_rescans_before_start(self):
        from hansa import release
        self.hansa("lane", "target", "a", "public", "true", "--watch", "echo falcon watch")
        self.assertTrue(self.page_save(lambda s: s.update(release_forbidden=["Falcon"]))["ok"])
        told = self.refused("release", "a", "public")
        self.assertIn("watch command: echo falcon watch", told)
        self.assertIn("Take them out of the watch command, or ask the principal", told)
        self.assertNotIn("A task does not help", told)
        self.assertNotIn("still go out", told)
        r = release.releases(self.desk)[-1]
        self.assertEqual(r["state"], "forbidden")
        self.assertEqual([(h["where"], h["commit"]) for h in r["hits"]], [("watch command", "")])
        self.assertTrue(self.page_save(lambda s: s.update(release_forbidden=[]))["ok"])
        self.hansa("release", "a", "public")
        r = release.releases(self.desk)[-1]
        self.assertTrue(release.answer(self.desk, r["id"], True, commit=r["commit"], command=r["command"])["ok"])
        self.assertTrue(self.page_save(lambda s: s.update(release_forbidden=["Falcon"]))["ok"])
        self.assertIsNone(release.start(self.desk, r["id"]))
        self.assertEqual(release.get(self.desk, r["id"])["state"], "forbidden")
        self.assertEqual(release.get(self.desk, r["id"])["hits"][0]["where"], "watch command")

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_the_forbidden_word_scan_does_not_hold_the_desk_lock(self):
        from hansa import release
        real, wrote, writers = release.forbidden_in, [], []

        def slow_scan(*args, **kw):  # while it runs, another writer saves the settings
            other = Desk(self.desk.root)
            t = threading.Thread(target=lambda: wrote.append(other.save_settings(
                {**other.settings(), "concurrency": 2})), daemon=True)
            writers.append(t)
            t.start()
            t.join(5)  # a scan that held the lock would keep it waiting until the scan ended
            wrote.append(not t.is_alive())
            return real(*args, **kw)
        self.addCleanup(lambda: [t.join(30) for t in writers])
        self.with_release("true")
        with unittest.mock.patch("hansa.release.forbidden_in", slow_scan):
            self.hansa("release", "a")
            r = release.get(self.desk, 1)
            self.assertEqual(wrote, [[], True])
            self.assertEqual(release.answer(self.desk, 1, True, "", r["commit"], r["command"]), {"ok": True})
            self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["nowhere"])),
                             {"ok": True, "problems": []})
            self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        self.assertEqual(wrote[2:], [[], True])

    def test_the_start_reuses_the_requests_scan_and_scans_again_when_the_words_changed(self):
        from hansa import release
        self.with_release("true")
        d = Dispatcher(self.desk)
        with unittest.mock.patch("hansa.release.forbidden_in", wraps=release.forbidden_in) as scan:
            self.hansa("release", "a")
            self.assertEqual(scan.call_count, 1)
            r = release.get(self.desk, 1)
            release.answer(self.desk, 1, True, "", r["commit"], r["command"])
            self.assertEqual(self.settle_release(d, 1)["state"], "done")
            self.assertEqual(scan.call_count, 1)  # nothing it depends on changed
            self.commit_in_repo("b.txt", "b\n")
            self.hansa("release", "a")
            r = release.get(self.desk, 2)
            release.answer(self.desk, 2, True, "", r["commit"], r["command"])
            self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["nowhere"])),
                             {"ok": True, "problems": []})
            self.assertEqual(self.settle_release(d, 2)["state"], "done")
            self.assertEqual(scan.call_count, 3)  # the word list changed: scanned again
            self.commit_in_repo("c.txt", "c\n")
            self.hansa("release", "a")
            r = release.get(self.desk, 3)
            release.answer(self.desk, 3, True, "", r["commit"], r["command"])
            self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["c"])),
                             {"ok": True, "problems": []})
            d.tick()
        self.assertEqual((release.get(self.desk, 3)["state"], scan.call_count), ("forbidden", 5))

    def test_a_merge_of_commits_already_on_a_remote_tracking_branch_is_not_refused_for_their_words(self):
        from hansa import release
        self.with_release("true")
        sh("git", "checkout", "-q", "-b", "side", cwd=self.repo)
        self.commit_in_repo("falcon-notes.txt", "the falcon plan\n", message="Notes")
        sh("git", "update-ref", "refs/remotes/origin/side", "side", cwd=self.repo)  # already out
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        self.commit_in_repo("main.txt", "on main\n")
        merge = self.merge_into_main("side")
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["falcon"])), {"ok": True, "problems": []})
        self.hansa("release", "a")
        r = release.get(self.desk, 1)
        self.assertEqual((r["state"], r.get("hits")), ("waiting", None))
        self.assertEqual([c["sha"] for c in r["commits"]][0], merge)
        self.assertNotIn("falcon-notes.txt", r["files"])

    def test_a_forbidden_word_from_a_merges_conflict_resolution_or_its_branch_is_caught_where_it_is(self):
        from hansa import release
        self.with_release("true")
        self.commit_in_repo("plan.txt", "one\nplan\nthree\n")
        sh("git", "checkout", "-q", "-b", "side", cwd=self.repo)
        side = self.commit_in_repo("plan.txt", "one\nside plan\nthree\n")
        osprey = self.commit_in_repo("bird.txt", "an osprey\n")
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        self.commit_in_repo("plan.txt", "one\nmain plan\nthree\n")
        merge = self.merge_into_main("side", {"plan.txt": "one\nthe falcon plan\nthree\n"})
        self.assertNotEqual(merge, side)
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["falcon", "osprey"])),
                         {"ok": True, "problems": []})
        said = self.refused("release", "a")
        self.assertIn(f"{merge[:10]} plan.txt: the falcon plan", said)
        hits = release.get(self.desk, 1)["hits"]
        self.assertEqual(sorted((h["commit"], h["where"], h["line"]) for h in hits if h["where"] != "file name"),
                         sorted([(merge, "plan.txt", "the falcon plan"), (osprey, "bird.txt", "an osprey")]))

    def test_page_forbidden_words_field_names_everything_the_scan_reads(self):
        for language, words in (("en", ("release command", "watch command", "messages", "authors' and committers' names and emails",
                                        "names of the files", "lines they add")),
                                ("zh", ("发布命令", "监测命令", "提交的说明", "作者和提交者的名字与邮箱", "文件名", "新增的行"))):
            with self.subTest(language=language):
                settings = self.message_page(language=language)["settings"]
                for w in words:
                    self.assertIn(w, settings)

    def test_every_page_message_code_has_words_on_the_page(self):
        """Each code page_messages can give has its Chinese words in the page's table (serverMessagesZh); in English the
        page shows hansa's own sentence, which needs no table. "unknown" is the one code without words: its sentence
        is shown as hansa wrote it, in either language."""
        from hansa import page_messages as pm
        module = ast.parse(inspect.getsource(pm))
        tables = {node.targets[0].id: node.value for node in ast.walk(module)
                  if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Dict)}
        codes = {code for code, _ in pm.PATTERNS} | set(pm.PREFIXES.values())
        for node in ast.walk(module):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "message" and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant):
                    codes.add(first.value)
                elif isinstance(first, ast.Subscript) and isinstance(first.value, ast.Name):
                    codes |= {v.value for v in tables[first.value.id].values}
                else:  # the loop's code: PATTERNS's, counted above
                    self.assertEqual(ast.unparse(first), "code")
        self.assertTrue(set(pm.EXACT.values()) <= codes)
        page = (Path(__file__).resolve().parent.parent / "hansa/ui.html").read_text()
        table = re.search(r"\nconst serverMessagesZh = \{\n(.*?)\n\};\n", page, re.S)[1]
        words = set(re.findall(r"(?:^|,)\s*(\w+):(?:v|\(\)) =>", table, re.M))
        self.assertEqual(codes - words, {"unknown"})
        self.assertNotIn("attachment_missing", words | codes)  # no sentence of hansa's has said it

    def test_mailbox_allowlist_trims_line_edges_and_keeps_internal_spaces_for_validation(self):
        self.run_settings_fix_scenario("mailbox-trim")

    def test_the_mailbox_rule_is_a_boolean_setting_only_the_principal_can_change(self):
        self.assertIs(self.desk.settings()["release_mailboxes"], False)
        settings = self.desk.settings()
        settings["release_mailboxes"] = True
        self.assertIn("release_mailboxes is the principal's", " ".join(self.desk.save_settings(settings, by="coordinator")))
        self.assertIs(self.desk.settings()["release_mailboxes"], False)
        for bad in ("true", 1, [], None):
            with self.subTest(bad=bad):
                self.assertFalse(self.page_save(lambda s: s.update(release_mailboxes=bad))["ok"])
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=True)), {"ok": True, "problems": []})
        self.hansa("concurrency", "2")
        self.assertIs(self.desk.settings()["release_mailboxes"], True)
        settings = self.desk.settings()
        settings["release_mailboxes"] = False
        self.assertTrue(self.desk.save_settings(settings, by="coordinator"))
        self.assertIs(self.desk.settings()["release_mailboxes"], True)
        self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=False)), {"ok": True, "problems": []})
        self.assertIs(self.desk.settings()["release_mailboxes"], False)

    def test_the_mailbox_allowlist_refuses_invalid_entries_and_only_the_principal_changes_it(self):
        self.assertEqual(self.desk.settings()["release_mailbox_allow"], [])
        bad_lists = [([""], "empty entry"), (["jane"], "full address or @domain"), (["@"], "@ alone"),
                     (["*@realmail.hansa"], "pattern characters"), (["jane?@realmail.hansa"], "pattern characters"),
                     (["[jane]@realmail.hansa"], "pattern characters"), (["a b@c.com"], "spaces"),
                     (["jane@realmail.hansa"] * 501, "at most 500"), ("jane@realmail.hansa", "list"),
                     ([None], "full address or @domain"),
                     (["@com"], "domain must contain a dot"), (["@realmail"], "domain must contain a dot"),
                     (["jane@realmail"], "domain must contain a dot"),
                     (["@realmail.c"], "last label must be at least two letters"),
                     (["jane@realmail.c1"], "last label must be at least two letters"),
                     (["@realmail.12"], "last label must be at least two letters"),
                     (["a" * 240 + "@realmail.hansa"], "at most 254 characters"),
                     (["@" + "a" * 251 + ".com"], "at most 254 characters"),
                     (["Jane@RealMail.hansa", "jane@realmail.HANSA"], "entry 2 repeats entry 1"),
                     (["@PYTHON.org", "jane@realmail.hansa", "@python.ORG"], "entry 3 repeats entry 1")]
        for entries, reason in bad_lists:
            with self.subTest(reason=reason):
                saved = self.page_save(lambda s: s.update(release_mailbox_allow=entries))
                self.assertFalse(saved["ok"])
                self.assertIn(reason, " ".join(saved["problems"]))
                self.assertEqual(self.desk.settings()["release_mailbox_allow"], [])
        entries = ["Jane@RealMail.hansa", "@python.org"]
        settings = self.desk.settings()
        settings["release_mailbox_allow"] = entries
        said = " ".join(self.desk.save_settings(settings, by="coordinator"))
        self.assertIn("release_mailbox_allow is the principal's", said)
        self.assertIn("hansa ask", said)
        self.assertEqual(self.desk.settings()["release_mailbox_allow"], [])
        self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=entries)), {"ok": True, "problems": []})
        self.hansa("concurrency", "2")
        self.assertEqual(self.desk.settings()["release_mailbox_allow"], entries)
        settings = self.desk.settings()
        settings["release_mailbox_allow"] = []
        self.assertIn("release_mailbox_allow is the principal's", " ".join(self.desk.save_settings(settings)))
        self.assertEqual(self.desk.settings()["release_mailbox_allow"], entries)
        entries = [f"person{i}@realmail.hansa" for i in range(498)]
        entries += ["a" * 239 + "@realmail.hansa", "@" + "a" * 249 + ".com"]  # both 254 characters
        self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=entries)),
                         {"ok": True, "problems": []})
        self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=[])), {"ok": True, "problems": []})

    def test_the_old_mailbox_setting_is_read_then_dropped_at_the_next_save(self):
        old = self.desk.settings()
        del old["release_mailboxes"]
        old["release_test_mailboxes"] = True
        write_json(self.desk.settings_path, old)
        self.assertEqual(validate(old, self.desk.root), [])
        settings = self.desk.settings()
        self.assertIs(settings["release_mailboxes"], True)
        self.assertNotIn("release_test_mailboxes", settings)
        tid = self.done_with(env={"FAKE_WRITE": "jane@realmail.hansa", "FAKE_WRITE_FILE": "README.md"})
        self.assertIn("jane@realmail.hansa", self.refused("merge", tid))
        self.assertIn("The mailbox rule (release_mailboxes) is on", self.hansa("explain"))
        saved = json.loads(self.desk.settings_path.read_text())
        self.assertIs(saved["release_mailboxes"], True)
        self.assertNotIn("release_test_mailboxes", saved)
        # If both spellings were present, the new one wins, even if the old one is invalid.
        saved.update(release_mailboxes=False, release_test_mailboxes="old")
        write_json(self.desk.settings_path, saved)
        self.assertIs(self.desk.settings()["release_mailboxes"], False)
        self.assertEqual(validate(saved, self.desk.root), [])
        self.assertEqual(self.page_save(lambda s: s.update(release_mailbox_allow=["@realmail.hansa"])),
                         {"ok": True, "problems": []})
        self.assertNotIn("release_test_mailboxes", json.loads(self.desk.settings_path.read_text()))
        # A caller such as a page tab loaded before the rename passes only the old spelling itself.
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                legacy = self.desk.settings()
                del legacy["release_mailboxes"]
                legacy["release_test_mailboxes"] = enabled
                self.assertEqual(self.desk.save_settings(legacy, by="page"), [])
                saved = json.loads(self.desk.settings_path.read_text())
                self.assertIs(saved.get("release_mailboxes"), enabled)
                self.assertNotIn("release_test_mailboxes", saved)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_settings_page_can_turn_the_mailbox_rule_on_and_off_and_edit_the_allowlist(self):
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        entries = ["a@realmail.hansa", "@realmail.hansa"]
        for language in ("en", "zh"):
            for enabled in (False, True):
                with self.subTest(language=language, enabled=enabled):
                    self.assertEqual(self.page_save(lambda s: s.update(release_mailboxes=enabled,
                                                                      release_mailbox_allow=entries)),
                                     {"ok": True, "problems": []})
                    result = subprocess.run(["node", str(harness), str(page), "mailboxes", language],
                                            input=json.dumps({"/api/settings": public_settings(self.desk)}),
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    saved = json.loads(result.stdout)
                    self.assertEqual([saved[k] for k in ("before", "after", "restored")],
                                     [enabled, not enabled, enabled])
                    self.assertEqual(saved["allowBefore"], "\n".join(entries))
                    self.assertEqual(saved["allowAfter"], ["Jane@RealMail.hansa", "@python.org"])
                    self.assertEqual(saved["allowBlank"], [])
                    self.assertEqual(saved["allowSpaces"], ["a b@c.com"])
                    self.assertEqual(saved["allowCleared"], [])
                    if language == "en":
                        self.assertNotIn("test data", saved["ruleLabel"])
                        self.assertIn("added lines", saved["ruleLabel"])
                        for label in ("full address allows that address", "@domain allows the domain and its subdomains",
                                      "one entry per line", "ignoring case"):
                            self.assertIn(label, saved["allowLabel"])
                    else:
                        self.assertNotIn("测试数据", saved["ruleLabel"])
                        self.assertIn("新增行", saved["ruleLabel"])
                        for label in ("完整邮箱地址允许该地址", "@域名允许该域名及其子域名", "每行一项", "忽略大小写"):
                            self.assertIn(label, saved["allowLabel"])

    # -- release targets (hansa lane target; hansa release L TARGET) ---------------------------------------------
    def test_release_unknown_target_word(self):
        self.refuse_unknown_release_target("staging")

    def test_release_unknown_target_word_with_note(self):
        self.refuse_unknown_release_target("staging", "ship the fix")

    def test_release_explicit_target_one_word_note(self):
        from hansa import release
        self.with_targets(public="true")
        said = self.hansa("release", "a", "public", "hotfix")
        self.assertIn("waits for the principal's yes", said)
        r = release.get(self.desk, 1)
        self.assertEqual((r["target"], r["note"], r["state"]), ("public", "hotfix", "waiting"))

    def test_release_target_word_uses_target_name_rule(self):
        from hansa import release
        self.with_targets(public="true")
        for word in ("1", "a-b", "a" * 32):
            with self.subTest(word=word):
                # The same word is accepted when naming an actual target.
                self.hansa("lane", "target", "a", word, "true")
                self.hansa("lane", "target", "a", word, "none")
                self.assertIn(f"no release target {word};", self.refused("release", "a", word))
        for note in ("Hotfix", "hotfix!", "a" * 33, "ship the fix"):
            with self.subTest(note=note):
                self.hansa("release", "a", note)
                self.assertEqual(release.releases(self.desk)[-1]["note"], note)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_release_ticks_show_descriptions_commands_and_plain_wording_in_both_languages(self):
        from hansa import web
        about, command = "install on the test server; nothing goes outside <&>", "echo '" + "command <&> " * 30 + "'"
        self.hansa("lane", "target", "a", "test", command, "--about", about)
        self.with_targets(push="true", removed="false")
        self.tick_targets("test", "removed")
        self.hansa("lane", "target", "a", "removed", "none")
        self.hansa("release", "a", "test")
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        given = {"/api/settings": public_settings(self.desk), "/api/status": views.status(self.desk), "/api/events": []}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(web.UI), "release-tick-details", language],
                                        input=json.dumps(given), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                page = json.loads(result.stdout)
                rows = {r["target"]: r for r in page["rows"]}
                never = "Never released" if language == "en" else "还没发布过"
                self.assertEqual(rows["test"]["lines"], ["test · a", about, never, command])
                self.assertEqual(rows["push"]["lines"][2:], [never, "true"])
                for name, cmd in (("test", command), ("push", "true"), ("removed", "false")):
                    self.assertEqual(rows[name]["commands"], [{"text": cmd, "title": cmd, "tag": "div"}])
                self.assertTrue(rows["removed"]["ticked"])
                self.assertIn("no lane has this release target now" if language == "en" else "现在没有哪条工作线有这个发布目标",
                              rows["removed"]["text"])
                for words in (("Asking you before a release", "Targets that go out without asking you",
                               "Ticked: a release can run without asking you", "Unticked: each one waits for your yes",
                               "Each target is ticked on its own. A tick stops counting once the lane's repository "
                               "or base branch, the target's command or an outside file it names, its watch command (--watch), the target it must "
                               "follow or the way it runs (fixed) changes: a release asked for by hand then waits "
                               "for your yes, and one that runs by itself after merges waits until you tick it again.",
                               "Rules the lane's workers and verifiers may use directly") if language == "en" else
                              ("发布前要不要问你", "不用问你就执行的发布目标", "勾上：提出发布后可以不用问你就执行", "不勾：每次等你点头",
                               "每个发布目标单独勾。工作线的仓库或基础分支、发布目标的命令或它用到的仓库外文件、监测命令（--watch）、"
                               "它要跟在哪个发布目标之后或它的运行方式（fixed），只要有一样变了，这个勾就失效："
                               "手动提的发布会等你点头，合并后自动跑的要等你重新勾上。",
                               "这条工作线的工作智能体和核验者可以直接用的规则")):
                    self.assertIn(words, page["settings"])
                self.assertIn("not asked: this target is ticked in Settings" if language == "en" else
                              "没有问你：设置里勾了这个发布目标", page["status"])
        # PAGE_HARNESS has no layout engine: check the CSS applied to the command and its shrinking parent.
        css = web.UI.read_text().split("</style>")[0]
        self.assertIn(".tick > span { min-width:0; }", css)
        self.assertIn(".release-tick-info { flex:1; }", css)
        self.assertIn(".release-tick-command { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }", css)

    def test_saved_plan_upgrade_words_are_quoted_when_read_from_an_earlier_record(self):
        at = time.time()
        plan = 'Upgrade · next: details\n\x1b[0m'
        self.desk.set_provider_state("claude", credit_plan=plan, credit_since=at)
        event = {"event": "provider_credit", "provider": "claude", "since": at, "plan": plan, "text": plan}
        [post] = notify.items_for(self.desk, [event], {})
        expected = r'provider message "Upgrade - next\x3a details\n\x1b[0m"'
        self.assertIn(expected, post["line"])
        self.assertIn(expected, self.hansa("status"))

    # -- the principal's alert command (hansa/alert.py) ------------------------------------------------------------
    def test_malformed_release_code_words_are_never_counted(self):
        from hansa import alert, release
        self.alert_fake()
        self.with_release("true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        for answer in ("yes", "no"):
            for words in ((code[:3], code[3:]), (code[:3] + " " + code[3:],),
                          ("ABCDE",), ("ABCDEFG",), ("ABCDIO",), ("234567",), ("ABC!EF",)):
                with self.subTest(answer=answer, words=words):
                    refused = self.code_answer(answer, "1", *words)[1]
                    self.assertIn("Nothing was checked or counted", refused)
                    self.assertEqual(release.get(self.desk, 1)["code"]["wrong"], 0)
                    self.assertEqual(self.events("release_code_wrong"), [])
            # The shared API also refuses malformed words without consuming a try.
            self.assertFalse(release.answer_by_code(self.desk, 1, answer == "yes", "bad")["ok"])
            self.assertEqual(release.get(self.desk, 1)["code"]["wrong"], 0)
        wrong = "ABCDEF" if code != "ABCDEF" else "ABCDEG"
        self.assertIn("1 of 3 wrong", self.code_answer("yes", "1", wrong)[1])
        self.assertIn("2 of 3 wrong", self.code_answer("no", "1", wrong, "a reason")[1])
        self.assertEqual(self.code_answer("no", "1", code[:3].lower() + "-" + code[3:].lower(), "not today")[1], "")
        self.assertEqual(release.get(self.desk, 1)["state"], "refused")

    # -- the one-time code of a release's alert --
    def test_a_code_given_as_two_words_is_refused_without_counting_a_wrong_code(self):
        from hansa import alert, release
        self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        refused = self.code_answer("yes", "1", code[:3], code[3:])[1]
        self.assertIn("takes the code as one word", refused)
        self.assertIn("Nothing was checked or counted", refused)
        self.assertEqual(self.events("release_code_wrong"), [])
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertEqual(self.code_answer("yes", "1", f"{code[:3]}-{code[3:]}")[1], "")
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["release", "--help"])
        self.assertIn("given as one word (dashes allowed, no spaces", " ".join(out.getvalue().split()))
        card = " ".join((Path(__file__).resolve().parent.parent / "hansa" / "card.md").read_text().split())
        self.assertIn("The code is one word (dashes allowed, no spaces)", card)

    def test_release_yes_or_no_with_a_word_that_is_not_a_number_names_the_answer_form(self):
        from hansa import release
        self.with_release("true")
        for word in ("yes", "no"):
            with self.subTest(word=word):
                said = self.refused("release", word, "x1", "ABCDEF")
                self.assertIn(f"hansa release {word} ID CODE", said)
                self.assertIn("release's number", said)
                self.assertNotIn(f"there is no lane {word}", said)
        self.assertEqual(release.releases(self.desk), [])

    # -- the coordinator alert: what hansa posts cannot reach the coordinator's session (alert.py, notify.Watch) ------
    def test_no_session_hears_counts_only_what_still_waits_in_its_present_wording(self):
        from hansa import alert
        unheard = "no session hears from hansa"
        with self.subTest("a task closed a minute after it ended"):
            self.coordinator_desk("unheard-closed")
            alert.unheard_check(self.desk, time.time())
            tid = self.coordinator_task_ended("Add a")
            a = self.events("task_finished")[0]["ts"]
            alert.unheard_check(self.desk, a + 30)
            self.desk.update(tid, state="cancelled", error="closed without merging")  # hansa close, from a shell
            self.desk.event("task_cancel", task=tid)
            self.assertNotIn(unheard, self.status_at(a + 3 * 3600))  # also before hansa serve looks again
            alert.unheard_check(self.desk, a + 11 * 60)
            alert.unheard_check(self.desk, a + 3 * 3600)
            self.assertEqual(self.coordinator_alerts(), [])
            self.assertNotIn(unheard, self.status_at(a + 3 * 3600))
        with self.subTest("a task cancelled a week before an alert channel is set up"):
            self.coordinator_desk("unheard-week")
            cmd = self.desk.settings()["alert"]["command"]
            self.assertEqual(self.page_save(lambda s: s.update(alert={"command": ""})), {"ok": True, "problems": []})
            alert.unheard_check(self.desk, time.time())
            tid = self.desk.new_task("Add a", lane="a")
            self.desk.update(tid, state="cancelled", error="cancelled on the page", finished=time.time())
            self.desk.event("task_finished", task=tid, state="cancelled")
            a = self.events("task_finished")[0]["ts"]
            alert.unheard_check(self.desk, a + 60)
            self.assertEqual(self.page_save(lambda s: s.update(alert={"command": cmd})), {"ok": True, "problems": []})
            alert.unheard_check(self.desk, a + 7 * 86400)
            self.assertEqual(self.coordinator_alerts(), [])
        with self.subTest("what still waits, as it reads now"):
            self.coordinator_desk("unheard-wording")
            alert.unheard_check(self.desk, time.time())
            tid = self.coordinator_task_ended("Old title")
            a = self.events("task_finished")[0]["ts"]
            alert.unheard_check(self.desk, a + 60)
            self.desk.update(tid, title="New title")
            alert.unheard_check(self.desk, a + 10 * 60)
            [text] = self.coordinator_alerts()
            self.assertIn("1 thing(s) wait for the coordinator, the oldest for 10 min: t0001 done: New title", text)
            self.assertIn("the oldest for 20 min (t0001 done: New title", self.status_at(a + 20 * 60))
        with self.subTest("hansa serve starts 12 hours after it stopped"):
            self.coordinator_desk("unheard-serve")
            t = time.time()
            alert.unheard_check(self.desk, t)
            self.desk.event("server_stopped")
            held = cli.hold_server_lock(self.desk)
            self.addCleanup(held.close)
            self.round_at(0)
            alert.unheard_check(self.desk, t + 12 * 3600)  # its first look, as it starts
            self.assertEqual(self.coordinator_alerts(), [])
            self.assertNotIn(unheard, self.status_at(t + 12 * 3600))

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------
    def test_who_stopped_a_release_is_said_in_words(self):
        from hansa import release
        self.release_listing_history()
        for session, by, en, zh in (([], "terminal", "a command in a terminal", "终端里的命令"),
                                    (["CLAUDECODE"], "coordinator", "the coordinator", "协调员")):
            with self.subTest(by=by), unittest.mock.patch.dict(os.environ), \
                    unittest.mock.patch.object(cli, "session_vars", return_value=session):
                os.environ.pop("HANSA_ROLE", None)
                self.hansa("release", "a", "pub")
                rid = release.releases(self.desk)[-1]["id"]
                self.hansa("release", "--stop", str(rid))
                r = release.get(self.desk, rid)
                self.assertEqual(r["stopped_by"], by)
                self.assertIn(f"stopped by {en} ", release.state_text(self.desk, r))
                self.assertTrue(release.state_text(self.desk, r, zh=True).startswith(f"{zh}在 "))
        old = {**r, "stopped_by": "cli"}  # recorded before: a terminal's or a session's
        for zh in (False, True):
            self.assertNotIn("cli", release.state_text(self.desk, old, zh=zh))

    def test_workers_may_not_read_mavens_master_password_but_may_read_the_build_settings(self):
        from hansa.desk import home_secrets
        self.assertIn(".m2/settings-security.xml", home_secrets())
        for kept in (".m2/settings.xml", ".m2", ".gradle/gradle.properties", ".gradle"):  # mirrors, proxies a build needs
            self.assertNotIn(kept, home_secrets())
