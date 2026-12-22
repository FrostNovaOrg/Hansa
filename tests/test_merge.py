"""The tests of merges (hansa merge, merge checks, merge lanes and batches, conflicts), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import errno
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import unittest
import unittest.mock
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import account, cli, cost, notify, views  # noqa: E402
from hansa.cli import main  # noqa: E402
from hansa.desk import Desk, now, validate, write_json  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from tests.kit import setUpModule, FAKE, sh, may_write, sh_out  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class MergeTest(DeskCase):
    def finished_for_hold(self, tid=None):
        tid = tid or self.desk.new_task("Prepare a sample", lane="a")
        base = self.git_out("rev-parse", "main")
        branch, name = f"task/{tid}", f"{tid}.txt"
        self.git_out("checkout", "-qb", branch, base)
        head = self.commit_in_repo(name, "sample\n")
        self.git_out("checkout", "-q", "main")
        self.desk.update(tid, state="done", commits=1, files=[name], stat=self.git_out("diff", "--shortstat", base, head),
                         base=base, branch=branch, head=head)
        return tid

    def record_hold(self, tid, text="Show the sample\nSecond line"):
        # Exercise the merge independently of whether the ask command knows how to create a link.
        n = self.desk.add_ask(text, holds=True)
        asks = self.desk.asks()
        asks[-1]["holds_task"] = tid
        write_json(self.desk.asks_path, asks)
        return n

    def assert_hold_refusal(self, message, n=1, first="Show the sample"):
        for part in (f"#{n}", first, "no flag overrides", "principal's answer", f'hansa ask --close {n} "<outcome>"'):
            self.assertIn(part, message)
        self.assertNotIn("Second line", message)

    def assert_hold_note(self, tid, n=1, *, passed=False):
        note = self.desk.meta(tid)["merge_check_result"]["note"]
        prefix = "its merge passed the check, but " if passed else ""
        self.assertEqual(note, f"{prefix}{tid}'s merge was held by #{n} \"Show the sample\"; nothing was merged then")

    def test_unreadable_merge_candidate_names_its_own_record(self):
        tid = self.finished_for_hold()
        self.record_hold(tid)
        for content in (b"{", b"\xff", b"{}"):
            with self.subTest(content=content):
                (self.desk.tasks_dir / tid / "meta.json").write_bytes(content)
                reason = self.refused("merge", tid)
                self.assertIn(str(self.desk.tasks_dir / tid / "meta.json"), reason)
                self.assertIn("could not be read", reason)
                self.assertNotIn("to-dos", reason)
                self.assertFalse((self.repo / f"{tid}.txt").exists())

    def test_held_merge_refuses_all_flags(self):
        held = self.finished_for_hold()
        self.record_hold(held)
        before = self.git_out("rev-parse", "main")
        for flags in ((), ("--despite-check",), ("--recheck",)):
            with self.subTest(flags=flags):
                self.assert_hold_refusal(self.refused("merge", held, *flags))
                self.assertEqual(self.git_out("rev-parse", "main"), before)

    def test_merge_parser_accepts_one_id(self):
        tid = self.finished_for_hold()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.refused("merge", tid, "--despite-check", tid), "2")
        self.assertIn("unrecognized arguments", err.getvalue())
        help_text = " ".join(self.hansa("help", "merge").split())
        self.assertIn("No flag overrides a to-do holding the merge", help_text)
        self.assertEqual(self.desk.meta(tid)["state"], "done")

    def test_every_linked_todo_must_close_before_the_usual_merge_gates(self):
        tid = self.finished_for_hold()
        self.record_hold(tid)
        self.record_hold(tid, "Review the fields")
        said = self.refused("merge", tid)
        self.assert_hold_refusal(said)
        self.assert_hold_refusal(said, 2, "Review the fields")
        self.hansa("ask", "--close", "1", "Sample approved")
        said = self.refused("merge", tid)
        self.assertNotIn("#1", said)
        self.assert_hold_refusal(said, 2, "Review the fields")
        self.hansa("ask", "--close", "2", "Fields approved")
        self.desk.update(tid, check={"ok": False, "exit": 1, "note": "failed"})
        self.assertIn("failed the lane's check", self.refused("merge", tid))
        self.assertIn(f"{tid} merged", self.hansa("merge", tid, "--despite-check"))

    def test_unlinked_safety_and_legacy_todos_allow_merge(self):
        tid = self.finished_for_hold()
        self.hansa("ask", "Waiting on access", "--holds")
        self.desk.add_ask("Provider safety review", task=tid, holds=True, by="hansa")
        asks = self.desk.asks()
        asks.append({"id": 3, "text": "Older desk request", "created": 1, "closed": None})
        write_json(self.desk.asks_path, asks)
        self.assertIn("work waits on it", self.hansa("ask"))
        self.assertIn("its provider's safety check stopped it", self.hansa("ask"))
        self.assertIn(f"{tid} merged", self.hansa("merge", tid))
        self.assertEqual(self.desk.asks(), asks)

    def test_merge_hold_follows_retries_and_restored_parent(self):
        tid = self.finished_for_hold()
        self.record_hold(tid)
        retry = self.hansa("retry", tid, "Review the fields").split()[0]
        self.finished_for_hold(retry)
        self.assert_hold_refusal(self.refused("merge", retry))
        said = self.refused("merge", tid)
        self.assertIn(f"{tid} was replaced by {retry}", said)
        self.assertNotIn("held by", said)
        fresh = self.hansa("retry", retry, "--fresh").split()[0]
        self.record_hold(fresh, "Review the fields")
        self.hansa("cancel", fresh)
        said = self.refused("merge", retry)
        self.assert_hold_refusal(said)
        self.assert_hold_refusal(said, 2, "Review the fields")
        fresh = self.hansa("retry", retry, "--fresh").split()[0]
        self.finished_for_hold(fresh)
        self.assert_hold_refusal(self.refused("merge", fresh, "--despite-check"))
        self.assertIn(f"holds the merge of {tid} and its retries", self.hansa("ask"))
        self.hansa("ask", "--close", "1", "Reviewed")
        self.assertIn(f"held the merge of {tid} and its retries", self.hansa("ask", "--closed"))
        self.assert_hold_refusal(self.refused("merge", fresh), 2, "Review the fields")

    def test_todos_opened_during_check_and_in_queue_stop_both_landings(self):
        d, checked, plain = self.waiting_behind_a_merge_check()
        tip = self.git_out("rev-parse", "main")
        for tid in (checked, plain):
            self.record_hold(tid)
        for n, tid in enumerate((checked, plain), 1):
            m = self.settle_merge(d, tid)
            self.assertEqual(m["state"], "done")
            self.assert_hold_note(tid, n, passed=tid == checked)
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        shown = self.hansa("show", checked)
        self.assertIn("passed the check", shown)
        self.assertIn("held by #1", shown)
        self.assertNotIn("FAILED", shown)

    def test_held_parent_cannot_land_if_saving_its_replacement_was_interrupted(self):
        original = self.finished_for_hold()
        self.record_hold(original)
        parent = self.hansa("retry", original, "--fresh").split()[0]
        self.finished_for_hold(parent)
        # retry saved the child, then stopped before marking the parent replaced.
        child = self.desk.new_task("Retry the sample", parent=parent, lane="a", fresh=True)
        self.finished_for_hold(child)
        tip = self.git_out("rev-parse", "main")
        for tid in (parent, child):
            self.assert_hold_refusal(self.refused("merge", tid, "--despite-check"))
            self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertIn(f"holds the merge of {original} and its retries", self.hansa("ask"))
        self.hansa("ask", "--close", "1", "Reviewed")
        self.assertIn(f"held the merge of {original} and its retries", self.hansa("ask", "--closed"))

    def test_todo_opened_during_batch_lands_only_unheld_members(self):
        d, tasks, gates, _, _ = self.batch_queue()
        self.assertEqual(self.desk.meta(tasks[0])["merge_check"]["members"], tasks)
        self.record_hold(tasks[1])
        landed = self.batch_finish(d, tasks, gates)
        self.assertEqual([m["state"] for m in landed], ["merged", "done", "merged"])
        self.assert_hold_note(tasks[1], passed=True)
        self.assertFalse((self.repo / landed[1]["files"][0]).exists())
        shown = self.hansa("show", tasks[1])
        self.assertIn("passed", shown)
        self.assertIn("held by #1", shown)
        self.assertNotIn("FAILED", shown)
        self.assertNotIn("FAILED", self.hansa("show", tasks[1], "--check"))

    def test_unreadable_todos_warn_and_allow_merge_on_request(self):
        for content in (b"[", b"{}", b"[null]", b"\xff"):
            with self.subTest(content=content):
                tid = self.finished_for_hold()
                self.desk.asks_path.write_bytes(content)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    out = self.hansa("merge", tid, "--despite-check")
                self.assertEqual(self.desk.meta(tid)["state"], "merged")
                warnings = [line for line in (out + err.getvalue()).splitlines() if "could not be read" in line]
                self.assertEqual(len(warnings), 1)
                self.assertIn(str(self.desk.asks_path), warnings[0])
                self.assertIn("no to-do holds this merge", warnings[0])
                self.assertEqual(self.desk.asks_path.read_bytes(), content)

    def test_dangling_todo_record_warns_without_being_replaced(self):
        tid = self.finished_for_hold()
        self.desk.asks_path.symlink_to(self.tmp / "unavailable-todos")
        self.assertEqual(self.desk.asks(), [])
        self.assertIn("could not be read", self.refused("ask", "Review the sample"))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIn(f"{tid} merged", self.hansa("merge", tid))
        self.assertIn(str(self.desk.asks_path), err.getvalue())
        self.assertIn("no to-do holds this merge", err.getvalue())
        self.assertTrue(self.desk.asks_path.is_symlink())

    def test_missing_todos_never_reads_the_event_log(self):
        tid = self.finished_for_hold()
        self.record_hold(tid)
        self.desk.asks_path.unlink()
        # A previous ask event is irrelevant, even when the log cannot be opened.
        original = Path.open

        def only_asks(path, *args, **kwargs):
            self.assertEqual(path, self.desk.asks_path)
            return original(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "open", only_asks):
            self.assertEqual(self.desk.merge_hold(tid), ("", ""))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIn(f"{tid} merged", self.hansa("merge", tid))
        self.assertEqual(err.getvalue(), "")

    def test_hold_compares_only_the_readable_ancestry_of_each_branch(self):
        root = self.finished_for_hold()
        siblings = [self.desk.new_task("Another attempt", lane="a", parent=root) for _ in range(2)]
        candidate, linked = map(self.finished_for_hold, siblings)
        self.record_hold(linked)
        self.finished_for_hold()  # unrelated to either branch
        opened = []
        original = Path.open

        def traced(path, *args, **kwargs):
            if path.name == "meta.json":
                opened.append(path.parent.name)
            return original(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "open", traced):
            reason, _ = self.desk.merge_hold(candidate)
        self.assertIn("#1", reason)
        self.assertCountEqual(opened, [candidate, linked, root])
        self.assert_hold_refusal(self.refused("merge", candidate))
        self.assert_hold_refusal(self.refused("merge", root))
        status = self.hansa("status").splitlines()
        for member in (root, candidate, linked):
            self.assertTrue(any(member in line and "merge held by #1" in line for line in status))

    def test_unreadable_ancestor_ends_the_walk_but_keeps_a_readable_link(self):
        missing, link, child, independent = [self.finished_for_hold() for _ in range(4)]
        self.desk.update(link, parent=missing)
        self.desk.update(child, parent=link)
        self.record_hold(link)
        self.desk.update(independent, parent=missing)
        path = self.desk.tasks_dir / missing / "meta.json"
        path.write_text("{")  # a gap both the ordinary task listing and the hold walk can pass
        self.assertIn(str(path), self.hansa("show", child))
        for tid in (child, independent):
            with self.subTest(tid=tid), contextlib.redirect_stderr(io.StringIO()) as err:
                if tid == child:
                    self.assert_hold_refusal(self.refused("merge", child))
                else:
                    self.assertIn(f"{tid} merged", self.hansa("merge", tid))
                self.assertEqual(len(err.getvalue().splitlines()), 1)
                self.assertIn(str(path), err.getvalue())
                self.assertIn("could not be read", err.getvalue())

    def test_task_listings_ignore_plain_files(self):
        tid = self.finished_for_hold()
        names = (".DS_Store", "t9999")
        for name in names:
            (self.desk.tasks_dir / name).write_text("stray")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            for strict in (False, True):
                with self.subTest(strict=strict):
                    self.assertEqual(self.desk.tasks(strict=strict), [self.desk.meta(tid)])
            status = self.hansa("status")
            self.assertIn(tid, status)
            Dispatcher(self.desk).tick()
            merged = self.hansa("merge", tid)
            self.assertIn(f"{tid} merged", merged)
        self.assertEqual(err.getvalue(), "")
        for name in names:
            self.assertNotIn(name, status + merged)

    def test_new_task_ignores_plain_files_and_skips_occupied_names(self):
        (self.desk.tasks_dir / "t0003").mkdir()  # no record yet, but the number is taken
        for name in ("t²", "t0004", "t9999"):
            (self.desk.tasks_dir / name).write_text("stray")
        self.assertEqual(self.desk.new_task("Prepare a sample"), "t0005")
        self.assertEqual((self.desk.tasks_dir / "t0004").read_text(), "stray")

    def test_unreadable_task_stops_task_listings(self):
        free = self.finished_for_hold()
        running = self.desk.new_task("In the worktree", lane="a", state="running")
        path = self.desk.tasks_dir / running / "meta.json"
        write_json(path, {"id": running})
        self.assertIn({"id": running}, self.desk.tasks())
        path.write_bytes(b"\xff")
        for read in (self.desk.tasks, Dispatcher(self.desk).tasks,
                     lambda: self.hansa("status"), lambda: self.hansa("merge", free)):
            with self.subTest(read=read), self.assertRaises(UnicodeDecodeError):
                read()
        self.assertEqual(self.desk.meta(free)["state"], "done")
        self.assertFalse((self.repo / f"{free}.txt").exists())

    def test_hold_refuses_retry_with_unreadable_task_outside_its_chains(self):
        held = self.finished_for_hold()
        self.record_hold(held)
        retry = self.hansa("retry", held, "--fresh").split()[0]
        self.finished_for_hold(retry)
        other = self.desk.new_task("Unrelated", lane="a")
        (self.desk.tasks_dir / other / "meta.json").write_bytes(b"\xff")
        with unittest.mock.patch.object(Desk, "tasks", side_effect=AssertionError("listed all tasks")), \
                unittest.mock.patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as reads:
            self.assert_hold_refusal(self.refused("merge", retry))
        task_paths = {call.args[0] for call in reads.call_args_list if call.args[0].name == "meta.json"}
        self.assertEqual(task_paths, {self.desk.tasks_dir / tid / "meta.json" for tid in (held, retry)})

    def test_unreadable_todos_allow_merge_at_landing(self):
        tid = self.finished_for_hold()
        self.hansa("lane", "set", "a", "merge_check", "true")
        self.hansa("merge", tid)
        d = Dispatcher(self.desk)
        d.tick()
        self.desk.asks_path.write_text("{")
        m = self.settle_merge(d, tid)
        self.assertEqual(m["state"], "merged")
        self.assertTrue((self.repo / f"{tid}.txt").exists())

    def test_hold_after_queueing_prevents_starting_the_merge_check(self):
        tid = self.finished_for_hold()
        self.hansa("lane", "set", "a", "merge_check", "true")
        self.hansa("merge", tid)
        self.record_hold(tid)
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle_merge(d, tid)["state"], "done")
        self.assertFalse(self.events("merge_check_started"))
        self.assertFalse((self.desk.raw_dir(tid) / "merge-check.err").exists())
        shown = self.hansa("show", tid)
        self.assertIn("merge check did not start", shown)
        self.assertNotIn("FAILED", shown)
        self.assert_hold_note(tid)
        self.assertIn(f"{tid}'s merge is held by #1", shown)
        self.hansa("ask", "--close", "1", "Sample approved")
        shown = self.hansa("show", tid)
        self.assertIn("was held by #1", shown)
        self.assertNotIn("ask --close", shown)
        self.assertIn(f"hansa merge {tid} (text only)", shown.splitlines()[-1])
        self.hansa("lane", "set", "a", "merge_check", "none")
        self.hansa("merge", tid)
        self.assertIn("nothing was merged then", self.hansa("show", tid))

    def test_todo_recorded_before_landing_stops_a_passing_merge(self):
        tid = self.finished_for_hold()
        tip = self.git_out("rev-parse", "main")
        self.hansa("lane", "set", "a", "merge_check", f"test -f {tid}.txt")
        self.hansa("merge", tid)
        d = Dispatcher(self.desk)
        d.tick()
        self.hansa("ask", "Show the sample", "--holds", "--task", tid)
        m = self.settle_merge(d, tid)
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertEqual(m["state"], "done")
        self.assertTrue(self.events("merge_checked")[-1]["ok"])
        self.assert_hold_note(tid, passed=True)

    def test_todo_stops_a_queued_plain_merge(self):
        first, tid = self.finished_for_hold(), self.finished_for_hold()
        tip = self.git_out("rev-parse", "main")
        self.hansa("lane", "set", "a", "merge_check", "true")
        self.hansa("merge", first)
        self.hansa("lane", "set", "a", "merge_check", "none")
        self.hansa("merge", tid)
        self.assertTrue(self.desk.meta(tid)["merge_check"]["plain"])
        self.hansa("ask", "Show the sample", "--holds", "--task", tid)
        self.hansa("cancel", first)
        m = self.settle_merge(Dispatcher(self.desk), tid)
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertEqual(m["state"], "done")
        self.assertTrue(m["merge_check_result"]["waited"])
        self.assertFalse(self.events("merge_check_started"))
        self.assert_hold_note(tid)

    def test_status_reports_a_hold_before_check_or_at_landing(self):
        self.hansa("lane", "set", "a", "merge_check", "true")
        for before in (True, False):
            with self.subTest(before_check=before):
                tid = self.finished_for_hold()
                self.hansa("merge", tid)
                d = Dispatcher(self.desk)
                if not before:
                    d.tick()
                n = self.record_hold(tid)
                self.assertEqual(self.settle_merge(d, tid)["state"], "done")
                for closed in (False, True):
                    if closed:
                        self.hansa("ask", "--close", str(n), "Sample approved")
                    row = next(line for line in self.hansa("status").splitlines() if f"{tid} a:" in line)
                    self.assertIn(f"was held by #{n}", row)
                    self.assertNotIn("FAILED", row)
                    self.assertNotIn("ask --close", row)

    def test_old_saved_hold_keeps_its_todo_text_without_the_close_instruction(self):
        tid = self.finished_for_hold()
        text = "Check the note; no flag overrides this. Record the principal's answer with the date"
        self.record_hold(tid, text)
        reason, commands = self.desk.merge_hold(tid)
        self.hansa("ask", "--close", "1", "Reviewed")
        for prefix, flags in (("", {"held_before_check": True}), ("its merge passed the check, but ", {}),
                              ("", {"waited": True})):
            old = f"{prefix}{reason}. Record the principal's answer with {commands}; nothing was merged"
            self.desk.update(tid, merge_check_result={"ok": False, "note": old, **flags})
            for command in (("show", tid), ("status",)):
                with self.subTest(flags=flags, command=command):
                    shown = self.hansa(*command)
                    self.assertIn(f'was held by #1 "{text}"', shown)
                    self.assertNotIn("ask --close", shown)
                    self.assertNotIn("FAILED", shown)

    def test_show_merged_task_with_a_held_retry(self):
        tid = self.finished_for_hold()
        self.hansa("merge", tid)
        retry = self.desk.new_task("Revise the sample", lane="a", parent=tid)
        self.hansa("ask", "Review the revision", "--holds", "--task", retry)
        self.assertIn(f"{retry}'s merge is held by #1", self.hansa("show", retry))
        self.assertNotIn("merge is held by", self.hansa("show", tid))

    def test_queued_batch_skips_a_held_member_before_checking(self):
        d, tasks, gates, _, first = self.batch_queue(start=False)
        held = tasks[1]
        self.record_hold(held)
        (gates / first).touch()
        self.assertEqual(self.settle_merge(d, first)["state"], "merged")
        self.assertEqual(self.desk.meta(tasks[0])["merge_check"]["members"], [tasks[0], tasks[2]])
        self.assert_hold_note(held)
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged", "done", "merged"])

    def test_task_ids_merge_keeps_the_id_in_the_commit_and_event(self):
        tid = self.desk.new_task("Add hello.txt", lane="a")
        self.settle(Dispatcher(self.desk), tid)
        before = self.desk.events_path.read_bytes(), self.desk.meta(tid)
        self.assertIn(f"did you mean {tid}?", self.refused("merge", tid.upper()))
        self.assertEqual((self.desk.events_path.read_bytes(), self.desk.meta(tid)), before)
        self.assertIn(f"{tid} merged", self.hansa("merge", tid))
        message = cli.git("log", "-1", "--format=%s", cwd=self.repo)
        self.assertIn(f"Merge {tid}:", message)
        self.assertEqual(self.events("task_merged")[-1]["task"], tid)

    def test_task_runs_is_recorded_and_merges(self):
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(m["files"], ["hello.txt"])
        self.assertGreaterEqual(m["commits"], 1)  # left uncommitted by the worker, committed by hansa
        self.assertEqual(m["denials"], ["Bash: env JAVA_HOME=/x mvn test"])
        self.assertIn("hello.txt", views.show_text(self.desk, tid))
        self.assertEqual(main(["--desk", str(self.desk.root), "merge", tid]), 0)
        self.assertEqual(self.desk.meta(tid)["state"], "merged")
        self.assertTrue((self.repo / "hello.txt").exists())

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_hansas_commit_exempts_only_merged_project_settings_content_and_mode(self):
        from hansa import run
        for change in ("same", "content", "mode", "deleted"):
            with self.subTest(change=change):
                path = f"{change}/.agents/skills/x.md"
                target = self.repo / path
                target.parent.mkdir(parents=True)
                if change == "deleted":
                    target.write_text("principal skill\n")
                    sh("git", "add", "--", path, cwd=self.repo)
                    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal skill", cwd=self.repo)
                tid, wt, old = self.protected_worktree()
                if change == "deleted":
                    target.unlink()
                else:
                    target.write_text("demo\n")  # the blob used by stage_protected_blob
                sh("git", "add", "-A", cwd=self.repo)
                sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal skill", cwd=self.repo)
                merged = self.git_out("rev-parse", "HEAD")
                if change == "deleted":
                    (wt / path).unlink()
                    head = run.commit_work(self.desk, wt, "merged deletion", f"task/{tid}", [merged])
                    self.assertEqual(self.git_out("ls-tree", head, "--", path), "")
                    continue
                self.stage_protected_blob(wt, path, "100755" if change == "mode" else "100644")
                if change == "content":
                    (wt / "other.txt").write_text("different\n")
                    blob = self.git_out("hash-object", "-w", "other.txt", cwd=wt)
                    sh("git", "update-index", "--cacheinfo", f"100644,{blob},{path}", cwd=wt)
                    sh("git", "update-index", "--skip-worktree", "--", path, cwd=wt)
                if change == "same":
                    # the merge hansa made puts the base's file on disk too
                    (wt / path).parent.mkdir(parents=True, exist_ok=True)
                    (wt / path).write_text("demo\n")
                    head = run.commit_work(self.desk, wt, "merged settings", f"task/{tid}", [merged])
                    self.assertEqual(self.git_out("rev-list", "--parents", "-n", "1", head).split()[1:], [old, merged])
                    self.assertEqual(self.git_out("ls-tree", head, "--", path),
                                     self.git_out("ls-tree", merged, "--", path))
                else:
                    with self.assertRaisesRegex(run.SandboxPathChanged, re.escape(path)):
                        run.commit_work(self.desk, wt, "changed settings", f"task/{tid}", [merged])
                    self.assertEqual(self.git_out("rev-parse", f"task/{tid}", cwd=wt), old)

    def test_hansas_commit_accepts_only_the_merged_bases_content_and_mode(self):
        from hansa import run
        for name, mode, same_blob in (("same", "100644", True), ("mode", "100755", True),
                                      ("content", "100644", False)):
            with self.subTest(name=name):
                tid, wt, old = self.protected_worktree()
                path = f".claude/{name}.json"
                target = self.repo / path
                target.parent.mkdir(exist_ok=True)
                target.write_text("demo\n")  # README's blob is already in the repository
                sh("git", "add", "--", path, cwd=self.repo)
                sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base settings", cwd=self.repo)
                base = self.git_out("rev-parse", "main")
                blob = self.stage_protected_blob(wt, path, mode)
                if not same_blob:
                    # A different existing blob, without writing the protected file on disk.
                    (wt / "other.txt").write_text("different\n")
                    blob = self.git_out("hash-object", "-w", "other.txt", cwd=wt)
                    sh("git", "update-index", "--cacheinfo", f"{mode},{blob},{path}", cwd=wt)
                    sh("git", "update-index", "--skip-worktree", "--", path, cwd=wt)
                if mode == "100644" and same_blob:
                    # the merge hansa made puts the base's file on disk too
                    (wt / path).parent.mkdir(parents=True, exist_ok=True)
                    (wt / path).write_text("demo\n")
                    head = run.commit_work(self.desk, wt, "merged base", f"task/{tid}", [base])
                    self.assertEqual(self.git_out("rev-list", "--parents", "-n", "1", head).split()[1:], [old, base])
                else:
                    with self.assertRaisesRegex(run.SandboxPathChanged, re.escape(path)):
                        run.commit_work(self.desk, wt, "changed base", f"task/{tid}", [base])
                    self.assertEqual(self.git_out("rev-parse", f"task/{tid}"), old)

    def test_finished_merge_checks_keep_both_ends_of_check_and_setup_logs(self):
        from hansa import run
        for setup in (False, True):
            with self.subTest(setup=setup):
                tid, _, done = self.serve_check_exit(Dispatcher(self.desk), merge=True)
                raw, d = done.parent, self.desk.tasks_dir / tid
                name = "merge-setup.log" if setup else "merge-check.log"
                (raw / name).write_bytes(self.large_check_output())
                if setup:
                    (raw / "merge-check.err").write_text("hansa: the lane's setup command failed (exit 9)\n")
                result = run.finish_merge_check(self.desk, tid)["merge_check_result"]
                self.assertEqual(result["tail"], [f"final line {n}" for n in range(10, 25)])
                self.assertFalse((raw / name).exists())
                self.assertLessEqual((d / name).stat().st_size, 4 * 2 ** 20 + 4096)
                shown = self.hansa_out("show", tid, "--merge-check-log")
                header, _, body = shown.partition("\n")
                self.assertIn("the cut output", header)
                self.assertEqual("what the lane's setup printed" in header, setup)
                self.assertTrue(body.startswith("test_a (t.T.test_a) ... ok\n"))
                self.assertEqual(body.count("bytes left out here]"), 1)
                self.assertTrue(body.endswith("final line 24\n"))

    def test_show_and_status_escape_conflict_marker_paths_in_review_and_next_step(self):
        name = 'example\nnext: note · "draft".txt'
        tid = self.desk.new_task("Review a file", state="done", lane="a", commits=1, markers={name: [2]})
        next_step = {}
        shown = views.show_text(self.desk, tid, next_step=next_step)
        said = r'"example\nnext: note - \"draft\".txt"'
        self.assertIn(f"in {said} line 2;", shown)
        self.assertIn(f"holds conflict markers in {said}: cannot be merged", self.hansa("status"))
        self.assertEqual(shlex.split(next_step["text"]),
                         ["hansa", "retry", tid, "--update", f"settle the markers in {said}"])
        self.assertEqual(shown.splitlines()[-1], "next: " + next_step["text"])
        self.assertEqual(notify._next_step(self.desk, tid), f"hansa show {tid} · " + next_step["text"])
        self.assertEqual(self.desk.meta(tid)["markers"], {name: [2]})

    def test_show_keeps_full_indented_check_and_merge_failure_reasons(self):
        first = "details " * 30 + "end"
        note = f"{first}\nlast\x08 detail"
        shown_note = f"{first}\n  last\\x08 detail"
        tid = self.desk.new_task("Read check failures", state="done", lane="a", check={
            "ok": False, "exit": 1, "note": note, "seconds": 1, "command": "check", "tail": [],
            "previous": {"note": note},
        }, merge_check_result={"merge_error": note, "ok": False})
        shown = self.hansa("show", tid)
        self.assertIn(f"\ncheck (run by hansa, not the worker): FAILED ({shown_note}) in 1 s: check\n", shown)
        self.assertIn(f"\nmerge check: {shown_note}\n", shown)
        self.assertIn(f"\n== check (run by hansa, not the worker): FAILED ({shown_note}): check\n",
                      self.hansa("show", tid, "--check"))
        page = views.task_page(self.desk, tid)
        self.assertEqual(page["meta"]["check"]["note"], shown_note)
        self.assertEqual(page["meta"]["check"]["previous"]["note"], shown_note)
        self.desk.update(tid, merge_check_result={"ok": False, "could_not_run": True, "note": note})
        self.assertIn(f"\nmerge check: {shown_note}; nothing was merged\n", self.hansa("show", tid))
        self.assertEqual(views.task_page(self.desk, tid)["meta"]["merge_check_result"]["note"], shown_note)

    def test_merge_looks_for_keys_again_when_it_merges(self):
        later = "sk-saved-later-0789"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE": later}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["leaked"]), ("done", []), m)
        self.desk.write_key("mimo", later)  # that text became a key after the task ended
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "merge", tid])
        self.assertFalse((self.repo / "notes.txt").exists())

    def test_a_merge_lane_sweep_leaves_a_new_tasks_detached_worktree_process_alone(self):
        self.merge_lane_sweep_with_new_work()

    def test_a_merge_check_sweeps_its_detached_process_in_the_task_worktree(self):
        self.merge_check_sweeps_its_worktree()

    def test_a_merge_check_sweeps_its_detached_process_in_the_merge_worktree(self):
        self.merge_check_sweeps_its_worktree(merge_lane=True)

    def test_a_merge_check_folder_scan_never_uses_the_workers_folder_or_start_as_a_fallback(self):
        from hansa import run
        for scope in ("older than merge check", "no merge check start", "no merge check worktree"):
            with self.subTest(scope=scope):
                [pid] = self.unmarked_worktree_process(self.repo)
                when = run.process_table()[pid][2]
                tid = self.desk.new_task("A finished merge check", lane="a")
                mc = {"phase": "running", "worktree": str(self.repo), "started": when + 10, "command": "false"}
                if scope == "no merge check start":
                    mc.pop("started")
                elif scope == "no merge check worktree":
                    mc.pop("worktree")
                    mc["started"] = when - 10
                self.desk.update(tid, state="merging", worktree=str(self.repo), started=when - 20, merge_check=mc)
                (self.desk.raw_dir(tid) / "merge-check.exit").write_text("1\n")
                m = run.finish_merge_check(self.desk, tid)
                self.assertEqual(m["state"], "done")
                self.assertTrue(run.alive(pid))
                self.assertFalse(m.get("left_running"))

    def test_merge_batch_row_1_passes_once_with_each_lanes_commits_and_output(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        onto = self.git_out("rev-parse", "main")
        queued = [self.desk.meta(t)["merge_check"]["queued"] for t in tasks]
        self.assertEqual(queued, sorted(queued))
        for task in tasks:
            shown = self.hansa("show", task)
            for other in tasks:
                self.assertIn(other, shown)
            self.assertIn(f"hansa show {tasks[0]} --merge-check-log", shown)
        status = views.status(self.desk)
        for m in status["merging"]:
            self.assertEqual(m["members"], tasks)
            self.assertEqual(m["check_task"], tasks[0])
        self.assertIn("checked with", self.hansa("status"))
        merged = self.batch_finish(d, tasks, gates)
        self.assertEqual([m["state"] for m in merged], ["merged"] * 3)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0]])
        self.assertEqual(self.git_out("rev-parse", "main"), merged[-1]["merge_commit"])
        self.assertEqual(self.git_out("rev-list", "--first-parent", "--reverse", f"{onto}..main").splitlines(),
                         [m["merge_commit"] for m in merged])
        for m in merged:
            commit = m["merge_commit"]
            self.assertEqual(self.git_out("show", "-s", "--format=%s", commit), f"{m['lane']}: {m['id']} {m['title']}")
            self.assertEqual(self.git_out("show", "-s", "--format=%an|%cn", commit), f"Person {m['lane']}|Person {m['lane']}")
            self.assertEqual(self.git_out("rev-parse", f"{commit}^1"), onto)
            onto = commit
            for other in tasks:
                self.assertIn(other, self.hansa("show", m["id"]))
            self.assertIn("batch-passed", self.hansa("show", m["id"], "--merge-check-log"))
        self.assertEqual(self.events("merge_check_started")[-1]["members"], tasks)
        self.assertEqual([e["members"] for e in self.events("task_merged") if e["task"] in tasks], [tasks] * 3)
        calls = [x for x in self.srt_calls() if "batch-setup" in str(x)]
        self.assertEqual(len(calls), 2)  # blocker, then one setup for all three

    def test_merge_batch_row_2_failure_checks_each_alone_in_order(self):
        d, tasks, gates, runs, blocker = self.batch_queue(fail=True)
        tip = self.git_out("rev-parse", "main")
        places = {t: self.desk.meta(t)["merge_check"]["queued"] for t in tasks}
        (gates / tasks[0]).touch()
        self.soon(lambda: (d.merge_checks(self.desk.settings(), starting=False) or True)
                  and all((self.desk.meta(t).get("merge_check") or {}).get("alone") for t in tasks))
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        for task in tasks:
            self.assertEqual(self.desk.meta(task)["merge_check"]["queued"], places[task])
        merged = self.batch_finish(d, tasks, gates)
        self.assertEqual([m["state"] for m in merged], ["merged", "done", "merged"])
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], *tasks])

    def test_merge_batch_row_3_stops_before_a_conflict(self):
        d, tasks, gates, runs, blocker = self.batch_queue(count=4, conflict=True)
        self.assertEqual(self.desk.meta(tasks[0])["merge_check"].get("members"), tasks[:2])
        merged = self.batch_finish(d, tasks, gates)
        self.assertEqual([m["state"] for m in merged], ["merged", "merged", "done", "merged"])
        self.assertIn("conflict", merged[2]["merge_check_result"]["note"])
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], tasks[3]])

    def test_merge_batch_row_5_one_keeps_individual_checks(self):
        d, tasks, gates, runs, blocker = self.batch_queue(limit=1)
        self.assertEqual(self.desk.meta(tasks[1])["merge_check"]["phase"], "queued")
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged"] * 3)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, *tasks])

    def test_merge_batch_row_7_a_moving_base_checks_every_member_alone(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        self.assertEqual(self.desk.meta(tasks[0])["merge_check"].get("members"), tasks)
        self.move_main()
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged"] * 3)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], *tasks])

    def test_merge_batch_row_9_different_check_lanes_keep_their_own_checks(self):
        commands = {"a": "test -f a.txt && echo checked-a", "b": "test -f b.txt && echo checked-b"}
        d, t1, t2 = self.two_lanes(check="true", more={n: {"merge_check": c} for n, c in commands.items()})
        self.hansa("merge", t1)
        self.hansa("merge", t2)
        d.tick()
        self.assertEqual(self.desk.meta(t2)["merge_check"]["phase"], "queued")
        for task in (t1, t2):
            m = self.settle_merge(d, task)
            self.assertEqual(m["state"], "merged")
            self.assertEqual(m["merge_check_result"]["command"], commands[m["lane"]])
        self.assertEqual([(e["task"], e["lane"]) for e in self.events("merge_check_started")], [(t1, "a"), (t2, "b")])

    def test_merge_batch_default_takes_four_and_leaves_the_fifth(self):
        d, tasks, gates, runs, blocker = self.batch_queue(count=5)
        self.assertEqual(self.desk.meta(tasks[0])["merge_check"]["members"], tasks[:4])
        self.assertEqual(self.desk.meta(tasks[4])["merge_check"]["phase"], "queued")
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged"] * 5)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], tasks[4]])

    def test_merge_batch_a_moved_member_branch_refuses_only_its_own_landing(self):
        d, tasks, gates, runs, blocker = self.batch_queue()
        tip = self.git_out("rev-parse", "main")
        self.git_out("update-ref", f"refs/heads/task/{tasks[1]}", tip)
        (gates / tasks[0]).touch()
        self.soon(lambda: (d.merge_checks(self.desk.settings(), starting=False) or True)
                  and self.desk.meta(tasks[1])["state"] == "done")
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertIn("no longer holds", self.desk.meta(tasks[1])["merge_check_result"]["note"])
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged", "done", "merged"])

    def test_merge_batch_stops_before_a_plain_merge(self):
        d, tasks, gates, runs, blocker = self.batch_queue(start=False)
        mc = self.desk.meta(tasks[1])["merge_check"]
        self.desk.update(tasks[1], merge_check={**mc, "plain": True, "despite": True})
        (gates / blocker).touch()
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged"] * 3)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()], [blocker, tasks[0], tasks[2]])

    def test_merge_batch_stops_before_an_alone_member(self):
        d, tasks, gates, runs, blocker = self.batch_queue(count=4, start=False)
        mc = self.desk.meta(tasks[1])["merge_check"]
        self.desk.update(tasks[1], merge_check={**mc, "alone": True})
        (gates / blocker).touch()
        self.assertEqual([m["state"] for m in self.batch_finish(d, tasks, gates)], ["merged"] * 4)
        self.assertEqual([line.split()[0] for line in runs.read_text().splitlines()],
                         [blocker, tasks[0], tasks[1], tasks[2]])

    def test_merge_batch_settings_validate_default_and_unset(self):
        self.assertIn("merge_batch: 4", self.hansa("explain", "lane", "a"))
        for n in (1, 10):
            self.hansa("lane", "set", "a", "merge_batch", str(n))
            self.assertIn(f"merge_batch: {n}", self.hansa("explain", "lane", "a"))
        before = self.desk.settings()
        for value in ("0", "11", "1.5", "true"):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                self.hansa("lane", "set", "a", "merge_batch", value)
            self.assertEqual(self.desk.settings(), before)
        s = self.desk.settings()
        s["lanes"]["a"]["merge_batch"] = True
        self.assertIn("lane a: merge_batch must be from 1 to 10", self.desk.save_settings(s))
        self.hansa("lane", "set", "a", "merge_batch", "none")
        self.assertNotIn("merge_batch", self.desk.settings()["lanes"]["a"])
        self.assertIn("merge_batch: 4", self.hansa("explain", "lane", "a"))

    def test_merge_lane_settings_and_refusals(self):
        self.merge_lane_for_checks()
        self.hansa("lane", "add", "b", "--like", "a")
        for order in (("a", "b", "m"), ("m", "b", "a")):
            s = self.desk.settings()
            s["lanes"] = {n: s["lanes"][n] for n in order}
            self.assertEqual(self.desk.save_settings(s), [])
            before = self.desk.settings()
            for args, refused in ((["lane", "set", "b", "merge_lane", "true"], "b"),
                                  (["lane", "add", "n", "--like", "m"], "n")):
                with self.subTest(order=order, args=args), self.assertRaises(SystemExit) as e:
                    self.hansa(*args)
                self.assertEqual(str(e.exception), "hansa: nothing was changed:\n"
                                 f"  lane {refused}: lane m is already the merge lane for this repository and "
                                 "base main; at most one merge lane serves each repository and base")
                self.assertEqual(self.desk.settings(), before)
        before = self.desk.settings()
        with self.assertRaises(SystemExit) as e:
            self.hansa("lane", "set", "m", "merge_lane", "yes")
        self.assertIn("takes true or false", str(e.exception))
        self.assertEqual(self.desk.settings(), before)
        s = self.desk.settings()
        s["lanes"]["m"]["merge_lane"] = "false"
        self.assertIn("lane m: merge_lane must be true or false", self.desk.save_settings(s))
        self.hansa("lane", "set", "m", "merge_lane", "false")
        task = self.desk.new_task("work waiting on a", lane="a")
        for state in ("queued", "running"):
            self.desk.update(task, state=state)
            with self.subTest(state=state), self.assertRaises(SystemExit) as e:
                self.hansa("lane", "set", "a", "merge_lane", "true")
            self.assertIn(f"{task} is queued or running there", str(e.exception))
        self.desk.update(task, state="cancelled")
        self.hansa("lane", "set", "a", "merge_lane", "true")
        self.git_out("branch", "other")
        self.hansa("lane", "add", "n", "--like", "a", "--base", "other")  # a different base can have one
        self.assertTrue(self.desk.settings()["lanes"]["n"]["merge_lane"])
        self.hansa("lane", "set", "a", "merge_lane", "none")
        self.assertNotIn("merge_lane", self.desk.settings()["lanes"]["a"])
        with contextlib.redirect_stdout(io.StringIO()) as helped:
            main(["help", "lane", "set"])
        self.assertIn("merge_lane takes true or false", " ".join(helped.getvalue().split()))

    def test_merge_lane_explain_names_its_checks_and_served_lanes(self):
        self.hansa("lane", "add", "b", "--like", "a")
        self.git_out("branch", "other")
        self.hansa("lane", "add", "c", "--like", "a", "--base", "other")
        self.merge_lane_for_checks("echo merge", merge_timeout_min=7)
        self.hansa("lane", "set", "m", "setup", "echo setup")
        self.hansa("lane", "set", "m", "check", "echo check")
        for command, args in (("echo merge", ()), ("echo check", ("lane", "set", "m", "merge_check", "none"))):
            if args:
                self.hansa(*args)
            explained = self.hansa("explain", "lane", "m")
            self.assertIn("  work: none; a merge lane takes no work\n", explained)
            self.assertIn(f"  merge checks for lanes a, b: {command}; in this worktree and sandbox, after its setup, "
                          "stopped at 7 minutes; needed when the base moved or its command differs from the task "
                          "lane's check (or with --recheck)\n", explained)
            self.assertIn("  setup before each merge check: echo setup\n", explained)
            self.assertNotIn("check after each task:", explained)
            self.assertNotIn("setup before each task:", explained)
            self.assertNotIn("before it merges any task", explained)
            self.assertNotIn("per task:", explained)  # it takes no work; its merge check's limit is shown
        self.assertIn("  per task: stopped at 200 turns or 240 minutes", self.hansa("explain", "lane", "a"))

    def test_merge_lane_hansa_merge_says_in_a_sentence_what_its_merge_check_waits_for(self):
        from hansa import run
        _, tid = self.merge_lane_task()
        run.write_try(self.desk, "m", {"id": "y1", "phase": "queued", "asked": now(), "merge": True})
        out = self.hansa("merge", tid)
        self.assertEqual(out, f"{tid} is not merged yet: lane m has a merge check of its own, which hansa runs before "
                         f"every merge, not after each task. hansa merges {tid} onto main as it is now in lane m's "
                         f"worktree, runs the lane's merge check (test -f hello.txt) there, and merges exactly that if "
                         f"it passes. The merge check is queued: waits for lane m, held by a try. Wait for it: hansa "
                         f"wait {tid} (hansa show {tid} says where it is; hansa cancel {tid} stops it)\n")

    def test_merge_lane_merge_check_text_makes_the_sentence_hansa_merge_says(self):
        from hansa import run
        _, tid = self.merge_lane_task()
        m = {**self.desk.meta(tid), "state": "merging", "merge_check": {"phase": "queued"}}
        moved = {**m, "merge_check": {"phase": "queued", "moves": 1}}
        busy = [{"id": "t9", "state": "running", "lane": "m"}]
        full = [{"id": f"t{i}", "state": "running", "lane": "a"} for i in range(3)]  # concurrency 3
        for got, said in (
                ((m, busy), "The merge check is queued: waits for lane m, busy with t9."),
                ((m, full), "The merge check is queued: waits for a free concurrency slot."),
                ((m, []), "The merge check is queued: `hansa serve` is not running."),
                ((moved, busy), "The merge check is queued (again: main moved while it was checked): waits for lane "
                                "m, busy with t9.")):
            with self.subTest(said=said):
                self.assertEqual(views.merge_check_text(self.desk, *got, sentence=True), said)
                self.assertEqual(views.merge_check_text(self.desk, *got),  # the line hansa status and show give
                                 said[4:-1].replace(" is queued", " queued", 1))
        run.write_try(self.desk, "m", {"id": "y1", "phase": "queued", "asked": now(), "merge": True})
        self.assertEqual(views.merge_check_text(self.desk, m, [], sentence=True),
                         "The merge check is queued: waits for lane m, held by a try.")
        self.assertEqual(views.merge_check_text(self.desk, moved, [], sentence=True),
                         "The merge check is queued (again: main moved while it was checked): waits for lane m, "
                         "held by a try.")

    def test_merge_lane_refuses_tasks_verifications_and_retries(self):
        _, tid = self.merge_lane_task()
        before = len(self.desk.tasks())
        for args, linux in ((("add", "--lane", "m", "work"), False), (("verify", tid, "--lane", "m"), False)):
            with self.subTest(args=args, linux=linux), unittest.mock.patch.object(account, "LINUX", linux), self.assertRaises(SystemExit) as e:
                self.hansa(*args)
            self.assertIn("lane m is a merge lane and takes no work", str(e.exception))
            self.assertEqual(len(self.desk.tasks()), before)
        self.hansa("lane", "set", "m", "merge_lane", "false")
        self.hansa("lane", "set", "a", "merge_lane", "true")  # finished work may remain for review
        with self.assertRaises(SystemExit) as e:
            self.hansa("retry", tid, "again")
        self.assertIn("lane a is a merge lane and takes no work", str(e.exception))
        self.assertEqual((len(self.desk.tasks()), self.desk.meta(tid)["state"]), (before, "done"))

    def test_merge_lane_automatic_assignment_skips_it_and_a_try_works(self):
        from hansa import run
        self.hansa("lane", "add", "0", "--like", "a", "--merge-lane", "true", "--check", "true")
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        st = views.status(self.desk)
        self.assertIn("ready for lane a", st["queued"][0]["waiting"])
        self.assertEqual(self.settle(d, tid)["lane"], "a")
        run.write_try(self.desk, "0", {"id": "y1", "phase": "queued", "asked": now(), "merge": True})
        end = time.time() + 20
        while run.read_try(self.desk, "0").get("phase") != "done" and time.time() < end:
            d.tick()
            time.sleep(0.05)
        t = run.read_try(self.desk, "0")
        self.assertEqual((t["phase"], t["ok"]), ("done", True), t)
        self.assertEqual(Path(self.srt_calls()[-1]["cwd"]).resolve(), (self.desk.worktrees_dir / "0").resolve())

    def test_merge_lane_uses_its_settings_but_the_task_lanes_message_and_identity(self):
        cache = self.tmp / "merge-cache"
        cache.mkdir()
        d, tid = self.merge_lane_task("test -f hello.txt && test \"$PIP_CACHE_DIR\" = " + shlex.quote(str(cache)),
                                      network=["registry.npmjs.org"], write=[str(cache)],
                                      timeout_min=90, merge_timeout_min=7)
        self.hansa("lane", "set", "m", "env", f"PIP_CACHE_DIR={cache}")
        self.hansa("lane", "set", "m", "setup", "echo merge setup")
        self.hansa("lane", "set", "m", "identity", "Merge Person <merge@example.org>")
        self.hansa("lane", "set", "m", "merge_message", "Wrong {title} ({lane})")
        self.hansa("lane", "set", "a", "identity", "Task Person <task@example.org>")
        self.hansa("lane", "set", "a", "merge_message", "Checked {task} on {lane}: {title}")
        calls = len(self.srt_calls())
        out = self.hansa("merge", tid)
        self.assertIn("in lane m's worktree", out)
        self.assertIn("lane m has a merge check of its own", out)
        self.assertIn("exactly that if it passes. The merge check is queued: `hansa serve` is not running.", out)
        self.assertNotIn("lane a's worktree", out)
        self.assertNotIn("lane", self.desk.meta(tid)["merge_check"])  # selected only on starting
        m = self.settle_merge(d, tid)
        self.assertEqual((m["state"], m["merge_check_result"]["lane"], m["merge_check_result"]["ok"]), ("merged", "m", True))
        setup, check = self.srt_calls()[calls:]
        for call in (setup, check):
            self.assertEqual(Path(call["cwd"]).resolve(), (self.desk.worktrees_dir / "m").resolve())
            self.assertEqual(call["settings"]["network"]["allowedDomains"], ["registry.npmjs.org"])
            self.assertIn(str(cache), call["settings"]["filesystem"]["allowWrite"])
            self.assertIn(f"PIP_CACHE_DIR={cache}", self.ran(call))
        self.assertIn("echo merge setup", self.ran(setup))
        self.assertEqual(self.git_out("log", "-1", "--format=%s"), f"Checked {tid} on a: Add hello.txt")
        self.assertEqual(self.git_out("log", "-1", "--format=%an <%ae>|%cn <%ce>"),
                         "Task Person <task@example.org>|Task Person <task@example.org>")
        self.assertIn("in lane m's worktree", views.show_text(self.desk, tid))
        self.assertIn("merge lane for lanes a; takes no work", self.hansa("lane"))
        self.assertIn("merge checks on lane m", self.hansa("explain", "lane", "a"))

    def test_merge_lane_needs_check_compares_its_command_with_the_tasks_check(self):
        from hansa import run
        d, t1, t2 = self.two_lanes(check="true")
        self.merge_lane_for_checks("true")
        self.hansa("lane", "set", "m", "check", "false")  # own relative to m, but already passed on a and b
        s = self.desk.settings()
        m = self.desk.meta(t1)
        tip = self.git_out("rev-parse", "main")
        self.assertEqual(run.merge_needs_check(s["lanes"]["a"], m, self.repo, tip, s["lanes"]["m"]), "")
        calls = len(self.srt_calls())
        self.assertIn(f"{t1} merged into main", self.hansa("merge", t1))
        self.assertEqual(len(self.srt_calls()), calls)
        self.hansa("lane", "set", "m", "merge_check", "none")  # now m's check, different from b's
        self.assertIn("in lane m's worktree", self.hansa("merge", t2, "--recheck"))
        result = self.settle_merge(d, t2)["merge_check_result"]
        self.assertEqual((result["command"], result["own"], result["exit"]), ("false", True, 1))
        self.assertEqual(run.merge_needs_check(s["lanes"]["a"], {**m, "commits": 0}, self.repo, tip, s["lanes"]["m"]), "")

    def test_merge_lane_frees_the_task_lane_while_waiting_and_running(self):
        from hansa import run
        d, t1, t2 = self.two_lanes(check="true")
        gate = self.tmp / "merge-go"
        self.merge_lane_for_checks(f"while ! test -f {shlex.quote(str(gate))}; do sleep 0.05; done", merge_batch=1)
        self.hansa("lane", "set", "b", "check", "sleep 30")
        self.hansa("lane", "set", "b", "env", "FAKE_HELLO=new-b.txt")
        self.hansa("merge", t1)
        self.assertIn(f"{t1}'s merge check on lane m", self.hansa("merge", t2))
        work = self.desk.new_task("New work on b", lane="b")
        d.tick()
        self.assertEqual((self.desk.meta(t2)["merge_check"]["phase"], self.desk.meta(work)["state"]), ("queued", "running"))
        self.assertEqual(run.lane_holder(self.desk, "m")["id"], t1)
        self.assertEqual(run.lane_holder(self.desk, "b")["id"], work)
        self.assertIsNone(run.lane_holder(self.desk, "a"))
        self.assertEqual(views.merge_check_busy_with(self.desk, self.desk.meta(t2)), t1)
        self.assertIn(f"{t1}'s merge check on lane m", views.merge_check_text(self.desk, self.desk.meta(t2)))
        self.assertIn(f"merge check on lane m", notify.task_line(self.desk, self.desk.meta(t2)))
        gate.touch()
        self.assertEqual(self.settle_merge(d, t1)["state"], "merged")
        self.assertEqual(self.desk.meta(t2)["merge_check"]["lane"], "m")
        self.assertEqual(self.desk.meta(work)["state"], "running")
        st = views.status(self.desk)
        self.assertEqual(st["merging"][0]["lane"], "m")
        self.assertEqual({l["name"]: l["task"] for l in st["lanes"]}, {"a": None, "b": work, "m": t2})
        self.assertIn("on lane m", st["merging"][0]["where"])
        self.assertEqual(self.settle_merge(d, t2)["state"], "merged")
        self.hansa("cancel", work)
        d.tick()

    def test_merge_lane_runs_two_merges_in_order_while_both_task_lanes_are_busy(self):
        d, t1, t2 = self.two_lanes(check="true")
        self.merge_lane_for_checks(merge_batch=1)
        work = []
        for lane in ("a", "b"):
            self.hansa("lane", "set", lane, "check", "sleep 30")
            self.hansa("lane", "set", lane, "env", f"FAKE_HELLO=new-{lane}.txt")
            work.append(self.desk.new_task(f"New work on {lane}", lane=lane))
        d.tick()
        self.hansa("merge", t2)  # asked in the opposite order to the task IDs
        self.hansa("merge", t1)
        self.assertEqual(views.status(self.desk)["merging"][0]["waits_for"], {"id": t2, "lane": "m"})
        m2, m1 = self.settle_merge(d, t2), self.settle_merge(d, t1)
        self.assertEqual((m2["state"], m1["state"]), ("merged", "merged"))
        self.assertEqual(m1["merge_check_result"]["onto"], m2["merge_commit"])
        self.assertEqual([e["task"] for e in self.events("merge_check_started")], [t2, t1])
        self.assertTrue(all(self.desk.meta(t)["state"] == "running" for t in work))
        for t in work:
            self.hansa("cancel", t)
        d.tick()

    def test_merge_lane_failed_check_does_not_move_the_base(self):
        d, tid = self.merge_lane_task("echo merge failed; exit 4")
        tip = self.git_out("rev-parse", "main")
        self.hansa("merge", tid)
        m = self.settle_merge(d, tid)
        self.assertEqual((m["state"], m["merge_check_result"]["exit"], m["merge_check_result"]["lane"]), ("done", 4, "m"))
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertIn("merge failed", views.show_text(self.desk, tid))

    def test_merge_lane_cancel_queued_and_running_keeps_the_task_lanes_new_work(self):
        from hansa import run
        d, tid = self.merge_lane_task("sleep 30")
        tip = self.git_out("rev-parse", "main")
        self.hansa("merge", tid)
        self.hansa("cancel", tid)
        self.assertEqual((self.desk.meta(tid)["state"], self.events("merge_check_started")), ("done", []))
        self.hansa("merge", tid)
        self.hansa("lane", "set", "a", "check", "sleep 30")
        self.hansa("lane", "set", "a", "env", "FAKE_HELLO=new.txt")
        work = self.desk.new_task("New work", lane="a")
        d.tick()
        self.assertEqual(run.lane_holder(self.desk, "m")["id"], tid)
        self.assertEqual(run.lane_holder(self.desk, "a")["id"], work)
        from hansa import release
        self.assertEqual(release.merging_on(self.desk, self.desk.settings(), self.repo)["id"], tid)
        with self.assertRaises(SystemExit) as e:
            self.hansa("lane", "remove", "m", "--discard")
        self.assertIn(f"lane m still has {tid} queued or running", str(e.exception))
        with self.assertRaises(SystemExit) as e:
            self.hansa("lane", "try", "m", "--merge-check")
        self.assertIn(f"lane m is busy with {tid}", str(e.exception))
        self.hansa("cancel", tid)
        d.tick()
        self.assertEqual((self.desk.meta(tid)["state"], self.desk.meta(work)["state"]), ("done", "running"))
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertIsNone(run.lane_holder(self.desk, "m"))
        self.hansa("cancel", work)
        d.tick()
        self.hansa("lane", "remove", "m", "--discard")
        self.assertNotIn("m", self.desk.settings()["lanes"])

    def test_merge_lane_timeout_uses_its_own_limit(self):
        release = self.tmp / "release-merge-check"
        command = f"while test ! -f {shlex.quote(str(release))}; do sleep 0.05; done"
        d, tid = self.merge_lane_task(command, timeout_min=90, merge_timeout_min=7)
        self.hansa("merge", tid)
        try:
            d.tick()
            mc = self.desk.meta(tid)["merge_check"]
            self.assertEqual(mc["phase"], "running")
            self.desk.update(tid, merge_check={**mc, "started": now() - 6 * 60})
            d.tick()
            self.assertFalse(self.desk.meta(tid)["merge_check"].get("timed_out"))
            self.desk.update(tid, merge_check={**mc, "started": now() - 7.5 * 60})
            d.tick()
            # Check the decision separately from reaping, keeping the command gated until it is stopped.
            self.assertTrue(self.desk.meta(tid)["merge_check"].get("timed_out"))
            m = self.settle_merge(d, tid)
        finally:
            release.touch()
            if self.desk.meta(tid)["state"] == "merging":
                self.settle_merge(d, tid)
        self.assertEqual((m["state"], m["merge_check_result"]["note"], m["merge_check_result"]["lane"]),
                         ("done", "stopped at the lane's time ceiling", "m"))

    def test_merge_lane_base_moved_checks_again_and_still_stops_after_two_moves(self):
        d, tid = self.merge_lane_task()
        self.hansa("merge", tid)
        d.tick()
        self.move_main()
        m = self.settle_merge(d, tid)
        self.assertEqual((m["state"], m["merge_check_result"]["lane"]), ("merged", "m"))
        self.assertEqual([e["moves"] for e in self.events("merge_check_base_moved")], [1])
        self.assertEqual([e["lane"] for e in self.events("merge_check_started")], ["m", "m"])
        again = self.desk.new_task("Add hello again", lane="a")
        self.hansa("lane", "set", "a", "env", "FAKE_HELLO=again.txt")
        self.assertEqual(self.settle(d, again)["state"], "done")
        self.hansa("lane", "set", "m", "merge_check",
                   f"git -C {shlex.quote(str(self.repo))} -c user.name=t -c user.email=t@t commit -q --allow-empty -m moved")
        self.hansa("merge", again)
        m = self.settle_merge(d, again)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("done", False))
        self.assertIn("moved each time", m["merge_check_result"]["note"])

    def test_merge_lane_unmarked_or_removed_while_queued_falls_back_to_task_lane(self):
        d, t1, t2 = self.two_lanes(check="true")
        self.merge_lane_for_checks()
        self.hansa("merge", t1)
        self.hansa("lane", "set", "m", "merge_lane", "false")
        self.assertEqual(views.status(self.desk)["merging"][0]["lane"], "a")
        self.assertNotIn("lane", self.settle_merge(d, t1)["merge_check_result"])
        self.assertEqual(self.events("merge_check_started")[-1]["lane"], "a")
        self.hansa("lane", "set", "m", "merge_lane", "true")
        self.hansa("merge", t2)
        self.hansa("lane", "remove", "m")  # no worktree yet: queued merge does not hold it
        self.assertNotIn("lane", self.settle_merge(d, t2)["merge_check_result"])
        self.assertEqual(self.events("merge_check_started")[-1]["lane"], "b")

    def test_merge_lane_busy_check_holds_it_for_another_base(self):
        d, t1, t2 = self.two_lanes(check="true")
        self.git_out("branch", "other")
        gate = self.tmp / "merge-go"
        self.addCleanup(gate.touch)
        self.merge_lane_for_checks(f"while ! test -f {shlex.quote(str(gate))}; do sleep 0.05; done")
        self.hansa("merge", t1)
        d.tick()
        self.assertEqual(self.desk.meta(t1)["merge_check"]["phase"], "running")
        self.hansa("merge", t2)
        self.assertIn(f"lane m: cannot change base while {t1} is", self.refused("lane", "set", "m", "base", "other"))
        # Keep the old-desk fixture where both bases changed while those merges were in progress.
        settings = self.desk.settings()
        settings["lanes"]["b"]["base"] = "other"
        settings["lanes"]["m"]["base"] = "other"
        write_json(self.desk.settings_path, settings)
        d.tick()  # merge_checks must see that m is held, even though these bases may run together
        self.assertEqual(self.desk.meta(t2)["merge_check"]["phase"], "queued")
        self.assertEqual([e["task"] for e in self.events("merge_check_started")], [t1])
        gate.touch()
        self.assertEqual(self.settle_merge(d, t1)["state"], "merged")
        self.git_out("checkout", "-q", "other")
        self.assertEqual(self.settle_merge(d, t2)["state"], "merged")
        self.assertEqual([(e["task"], e["lane"]) for e in self.events("merge_check_started")], [(t1, "m"), (t2, "m")])

    def test_merge_lane_gets_the_next_free_slot_before_queued_work(self):
        d, tid, _ = self.two_lanes(check="true")
        merge_gate, work_gate = self.tmp / "merge-go", self.tmp / "work-go"
        self.merge_lane_for_checks(f"while ! test -f {shlex.quote(str(merge_gate))}; do sleep 0.05; done")
        s = self.desk.settings()
        s["concurrency"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        work = []
        for lane in ("a", "b"):
            self.hansa("lane", "set", lane, "check",
                       f"while ! test -f {shlex.quote(str(work_gate))}; do sleep 0.05; done" if lane == "a" else "sleep 30")
            self.hansa("lane", "set", lane, "env", f"FAKE_HELLO=new-{lane}.txt")
            work.append(self.desk.new_task(f"New work on {lane}", lane=lane))
        d.tick()
        self.assertTrue(all(self.desk.meta(t)["state"] == "running" for t in work))
        queued = self.desk.new_task("More work on a", lane="a")
        self.hansa("merge", tid)
        d.tick()
        self.assertEqual(self.desk.meta(tid)["merge_check"]["phase"], "queued")
        self.assertIsNone(views.merge_check_busy_with(self.desk, self.desk.meta(tid)))  # m is free; slots aren't
        self.assertEqual(views.status(self.desk)["merging"][0]["waiting_for"], "slot")
        self.assertIn("waits for a free concurrency slot", views.merge_check_text(self.desk, self.desk.meta(tid)))
        work_gate.touch()
        self.assertEqual(self.settle(d, work[0])["state"], "done")
        self.assertEqual((self.desk.meta(tid)["merge_check"]["phase"], self.desk.meta(queued)["state"]), ("running", "queued"))
        merge_gate.touch()
        self.assertEqual(self.settle_merge(d, tid)["state"], "merged")
        self.assertEqual(self.desk.meta(queued)["state"], "running")
        self.hansa("cancel", work[1])
        self.hansa("cancel", queued)
        d.tick()

    def test_merge_check_on_a_free_lane_waits_for_a_concurrency_slot(self):
        # Dispatcher.merge_checks' free: with every slot taken the check does not start, even though its
        # merge lane is free; once a slot frees, it starts.
        d, tid, _ = self.two_lanes(check="true")
        merge_gate, work_gate = self.tmp / "merge-go", self.tmp / "work-go"
        self.addCleanup(merge_gate.touch)
        self.addCleanup(work_gate.touch)
        self.merge_lane_for_checks(f"while ! test -f {shlex.quote(str(merge_gate))}; do sleep 0.05; done")
        self.hansa("lane", "set", "a", "check",
                   f"while ! test -f {shlex.quote(str(work_gate))}; do sleep 0.05; done")
        self.hansa("lane", "set", "a", "env", "FAKE_HELLO=new.txt")
        s = self.desk.settings()
        s["concurrency"] = 1
        self.assertEqual(self.desk.save_settings(s), [])
        work = self.desk.new_task("New work on a", lane="a")
        d.tick()
        self.assertEqual(self.desk.meta(work)["state"], "running")  # the one slot is taken
        self.hansa("merge", tid)
        d.tick()
        self.assertIsNone(views.merge_check_busy_with(self.desk, self.desk.meta(tid)))  # lane m is free
        self.assertEqual(self.desk.meta(tid)["merge_check"]["phase"], "queued")
        self.assertEqual(views.status(self.desk)["merging"][0]["waiting_for"], "slot")
        work_gate.touch()
        self.assertEqual(self.settle(d, work)["state"], "done")
        self.assertEqual(self.desk.meta(tid)["merge_check"]["phase"], "running")
        merge_gate.touch()
        self.assertEqual(self.settle_merge(d, tid)["state"], "merged")

    def test_merge_lane_wait_says_slot_while_no_slot_is_free_and_not_once_one_is(self):
        # views.merge_lane_wait's slot count, as hansa status's merging row gives it: a queued merge check
        # waits for a slot only while every concurrency slot is taken.
        d, t1, t2 = self.two_lanes(check="true")
        merge_gate, work_gate = self.tmp / "merge-go", self.tmp / "work-go"
        self.addCleanup(merge_gate.touch)
        self.addCleanup(work_gate.touch)
        # one merge check per batch: the second waits its turn behind the first, queued rather than run with it
        self.merge_lane_for_checks(f"while ! test -f {shlex.quote(str(merge_gate))}; do sleep 0.05; done",
                                   merge_batch=1)
        self.hansa("lane", "set", "a", "check",
                   f"while ! test -f {shlex.quote(str(work_gate))}; do sleep 0.05; done")
        self.hansa("lane", "set", "a", "env", "FAKE_HELLO=new.txt")
        s = self.desk.settings()
        s["concurrency"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        work = self.desk.new_task("New work on a", lane="a")
        self.hansa("merge", t1)
        self.hansa("merge", t2)
        d.tick()
        self.assertEqual((self.desk.meta(work)["state"], self.desk.meta(t1)["merge_check"]["phase"],
                          self.desk.meta(t2)["merge_check"]["phase"]), ("running", "running", "queued"))

        def waiting_for(tid):
            return next(r for r in json.loads(self.hansa("status", "--json"))["merging"]
                        if r["id"] == tid)["waiting_for"]

        self.assertEqual(waiting_for(t2), "slot")  # the work and t1's check take both slots
        work_gate.touch()
        self.assertEqual(self.settle(d, work)["state"], "done")
        self.assertEqual(waiting_for(t2), "")  # a slot is free: it waits behind t1's check, not a slot
        merge_gate.touch()
        self.assertEqual(self.settle_merge(d, t1)["state"], "merged")
        self.assertEqual(self.settle_merge(d, t2)["state"], "merged")

    def test_merge_lane_changes_between_dispatch_and_start_do_not_use_the_old_choice(self):
        from hansa import run
        d, tid = self.merge_lane_task()
        self.hansa("merge", tid)
        original = run.start_merge_check

        def unmark(*args):
            self.hansa("lane", "set", "m", "merge_lane", "false")
            return original(*args)

        with unittest.mock.patch.object(run, "start_merge_check", unmark):
            d.tick()
        self.assertEqual((self.desk.meta(tid)["merge_check"]["phase"], self.events("merge_check_started")), ("queued", []))
        self.assertNotIn("lane", self.settle_merge(d, tid)["merge_check_result"])
        self.assertEqual(self.events("merge_check_started")[-1]["lane"], "a")
        self.hansa("lane", "add", "0", "--like", "a")
        work = self.desk.new_task("Unassigned work")
        original_worker = run.start

        def mark(*args):
            self.hansa("lane", "set", "0", "merge_lane", "true")
            return original_worker(*args)

        with unittest.mock.patch.object(run, "start", mark):
            d.tick()
        self.assertEqual(self.desk.meta(work)["state"], "queued")
        self.assertEqual(self.settle(d, work)["lane"], "a")

    def test_merge_lane_waits_for_its_try_while_the_task_lane_runs_new_work(self):
        from hansa import run
        d, tid = self.merge_lane_task()
        gate = self.tmp / "try-go"
        self.hansa("lane", "set", "m", "check", f"while ! test -f {shlex.quote(str(gate))}; do sleep 0.05; done")
        self.hansa("lane", "set", "a", "check", "sleep 30")
        self.hansa("lane", "set", "a", "env", "FAKE_HELLO=new.txt")
        work = self.desk.new_task("New work", lane="a")
        self.hansa("merge", tid)
        run.write_try(self.desk, "m", {"id": "y1", "phase": "queued", "asked": now()})
        d.tick()
        self.assertEqual((run.read_try(self.desk, "m")["phase"], self.desk.meta(tid)["merge_check"]["phase"],
                          self.desk.meta(work)["state"]), ("running", "queued", "running"))
        st = views.status(self.desk)
        self.assertEqual((st["merging"][0]["lane"], st["merging"][0]["waiting_for"]), ("m", "try"))
        self.assertIn("waits for lane m, held by a try", views.merge_check_text(self.desk, self.desk.meta(tid)))
        gate.touch()
        self.assertEqual(self.settle_merge(d, tid)["merge_check_result"]["lane"], "m")
        self.assertEqual(self.desk.meta(work)["state"], "running")
        self.hansa("cancel", work)
        d.tick()

    def test_merge_lane_plain_merge_is_upgraded_when_the_base_moves(self):
        d, t1, t2 = self.two_lanes(check="true")
        self.merge_lane_for_checks("true")  # the tasks already passed this command
        self.hansa("merge", t1, "--recheck")
        self.hansa("merge", t2)
        self.assertTrue(self.desk.meta(t2)["merge_check"]["plain"])
        m1, m2 = self.settle_merge(d, t1), self.settle_merge(d, t2)
        self.assertEqual((m1["state"], m2["state"], m2["merge_check_result"]["lane"]), ("merged", "merged", "m"))
        self.assertEqual(m2["merge_check_result"]["onto"], m1["merge_commit"])
        self.assertEqual([e["lane"] for e in self.events("merge_check_started")], ["m", "m"])

    def test_merge_lane_plain_merge_despite_check_keeps_the_task_lane_identity(self):
        d, t1, t2 = self.two_lanes(check="true")
        self.merge_lane_for_checks()
        self.hansa("lane", "set", "b", "identity", "Task Person <task@example.org>")
        self.hansa("lane", "set", "b", "merge_message", "Plain {title} ({lane})")
        self.hansa("merge", t1)
        self.hansa("merge", t2, "--despite-check")
        self.assertTrue(self.desk.meta(t2)["merge_check"]["plain"])
        self.assertEqual(self.settle_merge(d, t1)["state"], "merged")
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m2["state"], m2.get("merge_check_result")), ("merged", None))
        self.assertEqual(self.git_out("log", "-1", "--format=%s"), "Plain Add b.txt (b)")
        self.assertEqual(self.git_out("log", "-1", "--format=%an <%ae>|%cn <%ce>"),
                         "Task Person <task@example.org>|Task Person <task@example.org>")
        self.assertEqual([e["lane"] for e in self.events("merge_check_started")], ["m"])

    def test_two_changes_that_fail_the_check_together_are_not_merged(self):
        d, t1, t2 = self.two_lanes(check="if test -f a.txt && test -f b.txt; then echo a and b clash; exit 1; fi")
        self.assertIn(f"{t1} merged into main", self.hansa("merge", t1))  # the base had not moved: at once
        tip = self.git_out("rev-parse", "main")
        out = self.hansa("merge", t2)
        self.assertIn(f"{t2} is not merged yet: main has 2 commit(s) that {t2}'s branch does not", out)
        self.assertIn(f"hansa wait {t2}", out)
        self.assertEqual(self.desk.meta(t2)["state"], "merging")
        self.assertIn("merge check queued", views.show_text(self.desk, t2))
        self.assertIn(f"{t2} b: Add b.txt\n      merge check queued", views.status_text(views.status(self.desk)))
        m = self.settle_merge(d, t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"], m["merge_check_result"]["exit"]), ("done", False, 1))
        self.assertEqual(self.git_out("rev-parse", "main"), tip)  # nothing was merged
        self.assertFalse((self.repo / "b.txt").exists())
        self.assertEqual(Path(self.srt_calls()[-1]["cwd"]).resolve(), (self.desk.worktrees_dir / "b").resolve())
        shown = views.show_text(self.desk, t2)
        self.assertIn(f"ran the lane's check there): FAILED (exit 1)", shown)
        self.assertIn("a and b clash", shown)
        self.assertIn(f"hansa retry {t2} --update", shown)
        self.assertIn("merge check FAILED", views.status_text(views.status(self.desk)))

    def test_two_changes_that_pass_together_merge_after_their_merge_check(self):
        d, t1, t2 = self.two_lanes(check="test -f README.md")
        self.hansa("merge", t1)
        tip = self.git_out("rev-parse", "main")
        self.hansa("merge", t2)
        d.tick()
        self.assertIn("merge check running", views.show_text(self.desk, t2))
        m = self.settle_merge(d, t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("merged", True), m)
        main = self.git_out("rev-parse", "main")
        self.assertEqual(main, m["merge_commit"])
        self.assertEqual(main, m["merge_check_result"]["commit"])  # exactly the commit that was checked
        self.assertEqual(self.git_out("rev-list", "--parents", "-n", "1", main).split()[1:], [tip, m["head"]])
        self.assertTrue((self.repo / "b.txt").exists())
        self.assertEqual(self.git_out("status", "--porcelain"), "")

    def test_a_merge_checks_setup_and_check_write_into_a_pipe_and_their_output_is_kept(self):
        d, t1, t2 = self.two_lanes()
        s = self.desk.settings()
        s["lanes"]["b"].update(setup="echo set up for the merge", check="echo merged badly; exit 3")
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("merge", t1)
        calls = len(self.srt_calls())
        self.hansa("merge", t2)
        m = self.settle_merge(d, t2)
        self.assertEqual((m["state"], m["merge_check_result"]["exit"]), ("done", 3), m)
        setup, check = self.srt_calls()[calls:]
        self.assertEqual((self.ran(setup), self.ran(check)),  # the lane's env is set inside the sandbox
                         ("exec /usr/bin/env FAKE_HELLO=b.txt /bin/sh -c 'echo set up for the merge'",
                          "exec /usr/bin/env FAKE_HELLO=b.txt /bin/sh -c 'echo merged badly; exit 3'"))
        self.assertEqual((setup["stdout"], check["stdout"]), ("pipe", "pipe"))
        self.assertIn("set up for the merge", (self.desk.tasks_dir / t2 / "merge-setup.log").read_text())
        self.assertIn("merged badly", (self.desk.tasks_dir / t2 / "merge-check.log").read_text())

    def test_a_merge_check_whose_base_keeps_moving_is_checked_once_more_then_stops(self):
        d, t1, t2 = self.two_lanes()
        s = self.desk.settings()  # a check that moves the base each time it runs
        s["lanes"]["b"]["check"] = f"git -C {self.repo} -c user.name=t -c user.email=t@t commit -q --allow-empty -m moved"
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("merge", t1)
        self.hansa("merge", t2)
        m = self.settle_merge(d, t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("done", False), m)
        self.assertIn("moved each time before hansa could merge it; nothing was merged", m["merge_check_result"]["note"])
        self.assertEqual([e["moves"] for e in self.events("merge_check_base_moved")], [1, 2])
        self.assertFalse((self.repo / "b.txt").exists())

    def test_a_lanes_message_forms_name_every_commit_and_merge_it_writes(self):
        got, (t1, t2, t3, title) = self.messages_written({
            "a": {"commit_message": "{title} [{lane}]", "merge_message": "Merge {task} ({lane}): {title}"},
            "b": {"commit_message": "{title}", "merge_message": "Merge: {title}"}})
        self.assertEqual(title, f"Add b.txt (retry of {t2})")  # a form without {task} leaves that out too
        self.assertEqual(got, sorted([
            "init", "moved", "Add a.txt [a]", f"Merge {t1} (a): Add a.txt", "Add b.txt",
            "Merge main into the branch of: Add b.txt", "Add b.txt", "Merge: Add b.txt"]))
        self.assertNotIn(t2, " ".join(got))
        self.assertNotIn(t3, " ".join(got))
        out = self.hansa("lane")
        self.assertIn('commit_message "{title} [{lane}]"  merge_message "Merge {task} ({lane}): {title}"', out)
        shown = self.hansa("explain", "lane", "b")
        self.assertIn('commit_message (the form of the message of the commit of a task\'s work', shown)
        self.assertIn('merge_message (the form of the message of a task\'s merge into the base): "Merge: {title}"',
                      shown)

    def test_a_long_retry_title_is_whole_in_its_commit_and_merge_message_forms(self):
        title = self.LONG_RETRY_TITLE
        self.assertEqual(len(title), 96)
        self.hansa("lane", "set", "a", "commit_message", "{title}")
        self.hansa("lane", "set", "a", "merge_message", "Merge: {title}")
        self.hansa("add", "--lane", "a", "--title", title, "Add hello.txt")
        tid = self.desk.tasks()[-1]["id"]
        self.desk.update(tid, state="done")
        retry, _ = self.follow_up(tid, "--fresh", "Add hello.txt")
        m = self.settle(Dispatcher(self.desk), retry)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(self.git_out("log", "-1", "--format=%s", m["head"]), title)
        self.hansa("merge", retry)
        m = self.desk.meta(retry)
        self.assertEqual(m["state"], "merged", m)
        self.assertEqual(self.git_out("log", "-1", "--format=%s", m["merge_commit"]), f"Merge: {title}")

    def test_a_lanes_identity_is_the_author_and_committer_of_every_commit_and_merge_hansa_writes(self):
        got = self.identities_written({"a": {"identity": "Ada Lane <ada@example.org>"},
                                       "b": {"identity": "  Bo Lane   <bo@example.org> "}})
        self.assertEqual(len(got), 6, got)  # t1, its merge; t2; the update merge, t3, its merge after a merge check
        ada, bo = ("Ada Lane <ada@example.org>",) * 2, ("Bo Lane <bo@example.org>",) * 2
        self.assertEqual({k: v for k, v in got.items() if "Add a.txt" in k}, {k: ada for k in got if "Add a.txt" in k})
        self.assertEqual(sorted(v for k, v in got.items() if "Add a.txt" not in k), [bo] * 4, got)
        self.assertNotIn("hansa", " ".join(a + c for a, c in got.values()))
        shown = self.hansa("explain", "lane", "b")
        self.assertIn("Bo Lane <bo@example.org>, from the lane's identity", shown)
        self.assertIn("the commit hansa lane remove --keep makes)", shown)

    def test_lane_add_and_set_leave_a_merge_lanes_identity_out_of_the_comparison(self):
        repo = self.repo.resolve()
        self.hansa("lane", "set", "a", "identity", "Ada Lane <ada@example.org>")
        self.hansa("lane", "add", "m", "--like", "a", "--merge-lane", "true", "--identity", "Em <m@example.org>")
        for args in (("lane", "add", "c", "--like", "a"),
                     ("lane", "add", "d", "--repo", str(self.repo), "--identity", "Ada Lane <ada@example.org>"),
                     ("lane", "set", "d", "identity", "Ada Lane <ada@example.org>")):
            with self.subTest(args=args):
                self.assertNotIn("commits as", self.hansa(*args))  # m, the merge lane, differs: nothing is said
        out = self.hansa("lane", "set", "d", "identity", "Dee <d@example.org>")
        self.assertIn(f"\nLane d commits as Dee <d@example.org>, unlike the other lanes on {repo}: a, c commit as "
                      f"Ada Lane <ada@example.org>. Set it with: hansa lane set d identity \"Name <email>\"\n", out)

    def test_merge_checks_on_one_repository_run_one_after_the_other_in_the_order_asked(self):
        d, t1, t2 = self.two_lanes(check="test -f README.md")
        s = self.desk.settings()
        s["concurrency"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        tip = self.move_main()  # so both need a merge check
        self.hansa("merge", t1)
        out = self.hansa("merge", t2)
        self.assertIn(f"One merge check runs at a time on main, so it waits for {t1}'s merge check on lane a", out)
        d.tick()
        self.assertEqual(self.desk.meta(t1)["merge_check"]["phase"], "running")
        self.assertEqual(self.desk.meta(t2)["merge_check"]["phase"], "queued")  # lane b is free, but it waits
        waits = f"merge check queued: waits for {t1}'s merge check on lane a"
        self.assertIn(waits, views.show_text(self.desk, t2))
        self.assertIn(waits, views.status_text(views.status(self.desk)))
        self.assertEqual(views.status(self.desk)["merging"][1]["waits_for"], {"id": t1, "lane": "a"})
        self.assertIn(f"waits for {t1}'s merge check on lane a", notify.task_line(self.desk, self.desk.meta(t2)))
        m1 = self.settle_merge(d, t1)
        m2 = self.settle_merge(d, t2)
        self.assertEqual((m1["state"], m2["state"]), ("merged", "merged"), (m1, m2))
        self.assertEqual(m1["merge_check_result"]["onto"], tip)
        self.assertEqual(m2["merge_check_result"]["onto"], m1["merge_commit"])  # checked on the base t1 left
        self.assertEqual(self.git_out("rev-parse", "main"), m2["merge_commit"])
        self.assertEqual(self.events("merge_check_base_moved"), [])  # neither was checked for nothing
        started = [e["task"] for e in self.events("merge_check_started")]
        self.assertEqual(started, [t1, t2])

    def test_a_merge_check_on_another_repository_is_not_held_up(self):
        d, t1, t2 = self.two_lanes(check="test -f README.md")
        other = self.tmp / "other"
        other.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=other)
        (other / "README.md").write_text("other\n")
        sh("git", "add", ".", cwd=other)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=other)
        s = self.desk.settings()
        s["lanes"]["c"] = {**json.loads(json.dumps(s["lanes"]["a"])), "repo": str(other)}
        s["concurrency"] = 3
        self.assertEqual(self.desk.save_settings(s), [])
        t3 = self.desk.new_task("Add a.txt there", lane="c")
        self.assertEqual(self.settle(d, t3)["state"], "done")
        self.move_main()
        self.move_main(other)
        for t in (t1, t2, t3):
            self.hansa("merge", t)
        d.tick()
        phases = {t: self.desk.meta(t)["merge_check"]["phase"] for t in (t1, t2, t3)}
        self.assertEqual(phases, {t1: "running", t2: "queued", t3: "running"})
        for t in (t1, t2, t3):
            self.assertEqual(self.settle_merge(d, t)["state"], "merged")

    def test_a_direct_merge_names_a_failed_check_before_uncommitted_changes(self):
        tid = self.done_with(check="false")
        self.assertFalse(self.desk.meta(tid)["check"]["ok"])
        (self.repo / "README.md").write_text("changed by the principal\n")
        said = self.refused("merge", tid)
        self.assertIn(f"{tid} failed the lane's check", said)
        self.assertNotIn("uncommitted", said)
        said = self.refused("merge", tid, "--despite-check")  # the other refusal holds too
        self.assertIn(f"the checkout at {self.repo.resolve()} has uncommitted changes; nothing was merged", said)

    def test_one_change_merged_by_every_path_leaves_the_same_record(self):
        """The same kind of change (one new file on the same base) merged at once, after waiting its turn, after a
        merge check, and in a batch: each record holds the same merge fields, the same merge_repo, and each closes
        the task's verification."""
        d, members, gates, runs, checked = self.batch_queue(count=2, start=False)
        base = self.desk.meta(checked)["base"]

        def finished(i):
            tid = self.desk.new_task(f"Add file {i}", lane="a")
            self.git_out("checkout", "-qb", f"task/{tid}", base)
            (self.repo / f"m{i}.txt").write_text(f"work of {tid}\n")
            self.git_out("add", f"m{i}.txt")
            self.git_out("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", f"work {tid}")
            head = self.git_out("rev-parse", "HEAD")
            self.git_out("checkout", "-q", "main")
            self.desk.update(tid, state="done", base=base, head=head, branch=f"task/{tid}", commits=1,
                             files=[f"m{i}.txt"], check={"ok": True, "seconds": 0, "command": "true"})
            return tid

        def verified(tid):
            vid = self.desk.new_task(f"Verify {tid}", lane="a", state="done", verdict="holds")
            self.desk.update(tid, verify=vid)
            return vid

        direct, plain, holder = finished(10), finished(11), finished(12)
        checks = {t: verified(t) for t in (checked, *members, direct, plain)}
        earlier = self.desk.new_task("Earlier fix", lane="a", state="replaced", replaced_by=direct, ended_as="failed")
        self.desk.update(direct, parent=earlier)
        noted = (checked, *members, direct, plain)
        gap_verification = self.record_gap_notes(holder, "## Notes\n" + "\n".join(f"- Follow-up for {t}" for t in noted))
        for i, task in enumerate(noted, 1):
            self.hansa("gaps", "mark", f"{gap_verification}.{i}", "queued", earlier if task == direct else task)
        (gates / checked).touch()
        self.assertEqual(self.settle_merge(d, checked)["state"], "merged")  # land_merge
        merged = self.batch_finish(d, members, gates)  # land_merge_batch, record_batch_landing
        self.assertEqual([m["state"] for m in merged], ["merged"] * 2)
        self.assertEqual([m["merge_check_result"]["batch"] for m in merged], [members] * 2)
        self.assertIn(f"{direct} merged into main", self.hansa("merge", direct, "--despite-check"))  # cmd_merge
        self.hansa("merge", holder)
        d.tick()
        self.soon(lambda: holder in runs.read_text())
        self.assertIn(f"{plain} is not merged yet", self.hansa("merge", plain, "--despite-check"))
        self.assertTrue(self.desk.meta(plain)["merge_check"]["plain"])
        (gates / holder).touch()
        self.assertEqual(self.settle_merge(d, holder)["state"], "merged")
        self.assertEqual(self.settle_merge(d, plain)["state"], "merged")  # plain_merge
        self.assertTrue([e for e in self.events("task_merged") if e["task"] == plain and e.get("waited")])
        records = {t: self.desk.meta(t) for t in (checked, members[0], direct, plain)}
        fields = {t: sorted(k for k in m if k.startswith("merge") or k in ("state", "merged", "unverified"))
                  for t, m in records.items()}
        served = ["merge_base", "merge_check", "merge_check_result", "merge_commit", "merge_message_note",
                  "merge_repo", "merged", "state", "unverified"]
        at_once = [k for k in served if k not in ("merge_check", "merge_check_result")]  # hansa merge writes neither
        self.assertEqual(fields, {checked: served, members[0]: served, direct: at_once, plain: served})
        self.assertEqual({t: (m["merge_repo"], m["merge_base"], m.get("merge_check")) for t, m in records.items()},
                         dict.fromkeys(records, (str(self.repo.resolve()), "main", None)))
        for t, m in records.items():  # each merge commit holds its task's head, and main holds every one
            self.assertEqual(self.git_out("rev-parse", m["merge_commit"] + "^2"), m["head"], t)
            self.git_out("merge-base", "--is-ancestor", m["merge_commit"], "main")
        for t, vid in checks.items():
            self.assertEqual(self.desk.meta(vid).get("closed"), f"closed: {t} was merged")
        marks = [n["mark"] for n in self.desk.meta(gap_verification)["verification_notes"]]
        self.assertEqual([(m["kind"], m["why"], m["by"]) for m in marks],
                         [("fixed", f"{t} merged", "hansa") for t in noted])

    def test_a_merge_that_waited_is_checked_when_the_base_moved_meanwhile(self):
        d, t1, _ = self.two_lanes(check="sleep 1; test -f README.md")
        self.move_main()  # so t1 needs a merge check
        t3 = self.desk.new_task("Add b.txt again", lane="b")  # made on the moved base: needs no check now
        self.assertEqual(self.settle(d, t3)["state"], "done")
        self.hansa("merge", t1)
        d.tick()
        self.assertIn(f"so it waits for {t1}'s merge check on lane a", self.hansa("merge", t3))
        m1 = self.settle_merge(d, t1)
        m3 = self.settle_merge(d, t3)
        self.assertEqual((m1["state"], m3["state"], m3["merge_check_result"]["ok"]), ("merged", "merged", True))
        self.assertEqual(m3["merge_check_result"]["onto"], m1["merge_commit"])  # checked on the base t1 left
        self.assertEqual([e["task"] for e in self.events("merge_check_started")], [t1, t3])
        self.assertEqual(self.events("merge_check_base_moved"), [])

    def test_a_merge_needing_no_check_on_another_repository_is_not_held_up(self):
        d, t1, _ = self.two_lanes(check="sleep 1; test -f README.md")
        other = self.tmp / "other"
        other.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=other)
        (other / "README.md").write_text("other\n")
        sh("git", "add", ".", cwd=other)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=other)
        s = self.desk.settings()
        s["lanes"]["c"] = {**json.loads(json.dumps(s["lanes"]["a"])), "repo": str(other)}
        self.assertEqual(self.desk.save_settings(s), [])
        t3 = self.desk.new_task("Add a.txt there", lane="c")
        self.assertEqual(self.settle(d, t3)["state"], "done")
        self.move_main()
        self.hansa("merge", t1)
        d.tick()
        self.assertEqual(self.desk.meta(t1)["merge_check"]["phase"], "running")
        self.assertIn(f"{t3} merged into main", self.hansa("merge", t3))
        self.assertEqual(self.desk.meta(t3)["state"], "merged")
        self.assertEqual(self.settle_merge(d, t1)["state"], "merged")

    def test_a_task_whose_base_did_not_move_merges_at_once(self):
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "test -f hello.txt"
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        self.settle(Dispatcher(self.desk), tid)
        calls = len(self.srt_calls())
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
        self.assertEqual(self.desk.meta(tid)["state"], "merged")
        self.assertEqual(len(self.srt_calls()), calls)  # no check ran for the merge

    def test_recheck_runs_the_check_again_on_an_unmoved_base_and_merges_when_it_passes(self):
        tid, tip, m = self.recheck_after_a_failed_check("test -f hello.txt")
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("merged", True), m)
        self.assertEqual(self.git_out("rev-parse", "main"), m["merge_check_result"]["commit"])
        self.assertEqual(self.git_out("rev-list", "--parents", "-n", "1", "main").split()[1:], [tip, m["head"]])
        self.assertTrue((self.repo / "hello.txt").exists())
        self.assertTrue(self.events("task_merged")[-1]["recheck"])
        self.assertNotIn("lane", m["merge_check_result"])

    def test_recheck_that_fails_merges_nothing(self):
        tid, tip, m = self.recheck_after_a_failed_check("echo still broken; exit 2")
        self.assertEqual((m["state"], m["merge_check_result"]["ok"], m["merge_check_result"]["exit"]), ("done", False, 2))
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertFalse((self.repo / "hello.txt").exists())
        self.assertIn("still broken", views.show_text(self.desk, tid))
        self.assertNotIn("lane", m["merge_check_result"])

    def test_recheck_failed_task_runs_both_commands_on_the_merge_tree(self):
        for separate in (False, True):
            for missing in (False, True):
                with self.subTest(merge_lane=separate, could_not_run=missing):
                    self.hansa("lane", "set", "a", "check", "echo unit-failed; exit 1")
                    name = f"recheck-{separate}-{missing}.txt"
                    self.hansa("lane", "set", "a", "env", f"FAKE_HELLO={name}")
                    d = Dispatcher(self.desk)
                    tid = self.settle(d, self.desk.new_task("Add " + name))["id"]
                    if missing:
                        self.desk.update(tid, check={**self.desk.meta(tid)["check"], "could_not_run": True,
                                                    "note": "could not run"})
                    more = "more-" + name
                    unit = f"test -f {name} && test -f {more} && echo unit-ran"
                    package = f"test -f {more} && echo packaging-ran"
                    self.hansa("lane", "set", "a", "check", unit)
                    self.hansa("lane", "set", "a", "env", "none")
                    if separate:
                        if "m" in self.desk.settings()["lanes"]:
                            self.hansa("lane", "remove", "m")
                        self.merge_lane_for_checks(package)
                    else:
                        self.hansa("lane", "set", "a", "merge_check", package)
                    (self.repo / more).write_text("Only on the merged tree\n")
                    sh("git", "add", more, cwd=self.repo)
                    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "advance", cwd=self.repo)
                    calls = len(self.srt_calls())
                    said = self.hansa("merge", tid, "--recheck")
                    m = self.settle_merge(d, tid)
                    self.assertEqual(m["state"], "merged", m)
                    self.assertEqual([self.ran(c) for c in self.srt_calls()[calls:]], [unit, package])
                    self.assertIn(unit, said)
                    self.assertNotIn("merge check again", said)
                    shown = self.hansa("show", tid)
                    [header] = [line for line in shown.splitlines() if line.startswith("merge check:")]
                    self.assertIn("passed in", header)
                    for command in (unit, package, "&&"):
                        self.assertNotIn(command, header)
                    for command in (unit, package):
                        self.assertIn(command, shown)
                    self.assertEqual([(s["command"], s["exit"], s["ok"]) for s in m["merge_check_result"]["steps"]],
                                     [(unit, 0, True), (package, 0, True)])
                    self.assertEqual(len(self.events("task_merged")[-1]["steps"]), 2)
                    if separate:
                        self.hansa("lane", "remove", "m")

    def test_recheck_failed_unit_or_merge_command_stops_the_merge(self):
        for unit_fails in (True, False):
            with self.subTest(unit_fails=unit_fails):
                d, tid = self.merge_check_lane(check="exit 1", merge_check="echo packaging-ok")
                unit = "echo unit-still-fails; exit 7" if unit_fails else "echo unit-fixed"
                package = "echo packaging-ok" if unit_fails else "echo packaging-fails; exit 8"
                self.hansa("lane", "set", "a", "check", unit)
                self.hansa("lane", "set", "a", "merge_check", package)
                tip = self.git_out("rev-parse", "main")
                self.hansa("merge", tid, "--recheck")
                m = self.settle_merge(d, tid)
                self.assertEqual((m["state"], m["merge_check_result"]["exit"]), ("done", 7 if unit_fails else 8))
                self.assertEqual(self.git_out("rev-parse", "main"), tip)
                steps = m["merge_check_result"]["steps"]
                self.assertEqual([s["exit"] for s in steps], [7, None] if unit_fails else [0, 8])
                shown = self.hansa("show", tid)
                self.assertIn(unit, shown)
                self.assertIn(package, shown)
                [header] = [line for line in shown.splitlines() if line.startswith("merge check")]
                if unit_fails:
                    self.assertIn("ran the task check there", header)
                    self.assertIn("the merge check did not run", header)
                    self.assertIn("task check FAILED (exit 7)", header)
                else:
                    self.assertIn("ran the task check, then the merge check there", header)
                    self.assertIn("merge check FAILED (exit 8)", header)
                    self.assertNotIn("task check FAILED", header)
                for word in ("&&", unit, package):
                    self.assertNotIn(word, header)
                self.assertIn("nothing was merged", header)

    def test_recheck_with_despite_check_merges_as_a_recorded_override(self):
        d, tid = self.merge_check_lane(check="exit 1", merge_check="exit 2")
        calls = len(self.srt_calls())
        said = self.hansa("merge", tid, "--recheck", "--despite-check")
        self.assertIn("merged into main", said)
        self.assertEqual(self.desk.meta(tid)["state"], "merged")
        self.assertEqual(len(self.srt_calls()), calls)
        self.assertTrue(self.events("task_merged")[-1]["despite_check"])

    def test_merge_despite_a_failed_merge_check_shows_the_override_as_history(self):
        from hansa import release, run
        for waited in (False, True):
            with self.subTest(waited=waited):
                d, tid = self.merge_check_lane(check="true", merge_check="echo packaging-failed; exit 1")
                self.hansa("merge", tid)
                failed = self.settle_merge(d, tid)["merge_check_result"]
                self.assertFalse(failed["ok"])
                holding = {"id": 1, "lane": "a"} if waited else None
                with unittest.mock.patch.object(release, "running_on", return_value=holding):
                    self.hansa("merge", tid, "--despite-check")
                if waited:
                    self.assertEqual(self.desk.meta(tid)["state"], "merging")
                    run.plain_merge(self.desk, tid, self.desk.settings()["lanes"]["a"])
                merged = self.desk.meta(tid)
                self.assertEqual(merged["state"], "merged")
                self.assertEqual(merged["merge_check_result"], failed)
                shown = self.hansa("show", tid)
                for words in ("merged despite", "failed check", notify.when(merged["merged"]),
                              "previous merge check", "FAILED (exit 1)", "packaging-failed"):
                    self.assertIn(words, shown)
                self.assertNotIn("nothing was merged", shown)
                self.assertTrue(self.events("task_merged")[-1]["despite_check"])

    def test_recheck_failed_task_keeps_its_results_when_merges_wait_together(self):
        self.hansa("lane", "add", "b", "--like", "a")
        command = "echo merged-tree-checked"
        self.merge_lane_for_checks(command)
        for failed_first in (False, True):
            with self.subTest(failed_first=failed_first):
                settings = self.desk.settings()
                for lane, check in (("a", "true"), ("b", "exit 1")):
                    settings["lanes"][lane].update(check=check, merge_check=command,
                                                   env={"FAKE_HELLO": f"{lane}-{failed_first}.txt"})
                self.assertEqual(self.desk.save_settings(settings), [])
                d = Dispatcher(self.desk)
                passed = self.settle(d, self.desk.new_task("Passed task", lane="a"))["id"]
                failed = self.settle(d, self.desk.new_task("Failed task", lane="b"))["id"]
                self.assertFalse(self.desk.meta(failed)["check"]["ok"])
                settings["lanes"]["b"]["check"] = command
                for lane in ("a", "b"):
                    settings["lanes"][lane]["env"] = {}
                self.assertEqual(self.desk.save_settings(settings), [])
                for tid in ([failed, passed] if failed_first else [passed, failed]):
                    self.hansa("merge", tid, *(["--recheck"] if tid == failed else []))
                for tid in (passed, failed):
                    self.assertEqual(self.settle_merge(d, tid)["state"], "merged")
                result = self.desk.meta(failed)["merge_check_result"]
                self.assertEqual([(s["command"], s["exit"]) for s in result["steps"]], [(command, 0)])
                self.assertEqual(self.desk.meta(passed)["merge_check_result"].get("steps", []), [])

    def test_merge_refuses_a_base_missing_the_start_commit_even_with_override(self):
        sh("git", "branch", "dev", cwd=self.repo)
        self.new_tip()
        d = Dispatcher(self.desk)
        start = self.git_out("rev-parse", "main")
        # An old desk may already have repointed the lane, or git history may be rewritten.
        for renamed in (True, False):
            with self.subTest(base_changed=renamed):
                sh("git", "checkout", "-q", "main", cwd=self.repo)
                sh("git", "reset", "--hard", start, cwd=self.repo)
                sh("git", "branch", "-f", "dev", start + "~1", cwd=self.repo)
                settings = self.desk.settings()
                settings["lanes"]["a"]["base"] = "main"
                write_json(self.desk.settings_path, settings)
                tid = self.settle(d, self.desk.new_task("Add hello.txt"))["id"]
                m = self.desk.meta(tid)
                settings = self.desk.settings()
                settings["lanes"]["a"]["base"] = "dev" if renamed else "main"
                write_json(self.desk.settings_path, settings)
                sh("git", "checkout", "-q", settings["lanes"]["a"]["base"], cwd=self.repo)
                if not renamed:
                    sh("git", "reset", "--hard", "dev", cwd=self.repo)
                tip = self.git_out("rev-parse", "HEAD")
                for flag in ([], ["--despite-check"]):
                    with self.assertRaises(SystemExit) as refused:
                        self.hansa("merge", tid, *flag)
                    said = str(refused.exception)
                    for word in (m["base"], "does not hold", "1 commit", f"hansa retry {tid} --fresh"):
                        self.assertIn(word, said)
                    self.assertEqual(self.git_out("rev-parse", "HEAD"), tip)
        fresh = self.hansa("retry", tid, "--fresh", "Redo on the current base").split()[0]
        self.assertEqual(self.settle(d, fresh)["base"], self.git_out("rev-parse", "main"))
        self.assertIn("merged into main", self.hansa("merge", fresh))

    def test_a_queued_merge_with_its_checks_removed_records_no_lane(self):
        d, tid = self.merge_check_lane(check="true", merge_check="test -f hello.txt")
        self.hansa("merge", tid)
        self.assertEqual(self.desk.meta(tid)["merge_check"]["phase"], "queued")
        self.hansa("lane", "set", "a", "check", "none")
        self.hansa("lane", "set", "a", "merge_check", "none")
        calls = len(self.srt_calls())
        m = self.settle_merge(d, tid)
        result = m["merge_check_result"]
        self.assertEqual((m["state"], result["ok"], result["command"]), ("merged", True, ""))
        self.assertEqual(self.git_out("rev-parse", "main"), result["commit"])
        self.assertEqual(len(self.srt_calls()), calls)
        self.assertNotIn("lane", result)
        events = [e for e in map(json.loads, self.desk.events_path.read_text().splitlines())
                  if e.get("task") == tid and "merge" in e["event"]]
        self.assertEqual([e["event"] for e in events], ["merge_check_queued", "task_merged"])
        for event in events:
            self.assertNotIn("lane", event)

    def test_merge_check_settings_unset_keep_the_check_and_its_limit(self):
        from hansa import run
        lane = {"check": "make test", "timeout_min": 15}
        self.assertEqual((run.merge_command(lane), run.merge_minutes(lane), run.own_merge_check(lane)),
                         ("make test", 15, False))
        self.assertEqual(run.merge_minutes({}), 240)
        lane.update(merge_check="make dist", merge_timeout_min=30)
        self.assertEqual((run.merge_command(lane), run.merge_minutes(lane), run.own_merge_check(lane)),
                         ("make dist", 30, True))
        self.assertFalse(run.own_merge_check({"check": "make test", "merge_check": "make test"}))  # the same command
        self.assertTrue(run.own_merge_check({"merge_check": "make dist"}))  # a lane with only a merge check
        self.assertEqual(run.merge_command({}), "")
        # unset: a base that has not moved merges at once, with no merge check, as before
        d, tid = self.merge_check_lane(check="test -f hello.txt")
        calls = len(self.srt_calls())
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
        self.assertEqual(len(self.srt_calls()), calls)
        self.assertNotIn("  merge check before merging:", views.explain_text(self.desk, "lane", "a"))
        for bad in (0, 1441, "30"):
            s = self.desk.settings()
            s["lanes"]["a"]["merge_timeout_min"] = bad
            self.assertIn("lane a: merge_timeout_min must be from 1 to 1440", validate(s))

    def test_a_lanes_merge_check_runs_its_own_command_before_merging_and_the_check_still_runs_after_a_task(self):
        check, heavy = "test -f README.md", "echo packaged it; test -f hello.txt"
        out = self.hansa("lane", "set", "a", "merge_check", heavy)
        self.assertIn("hansa lane try a --merge-check", out)
        self.assertEqual(self.events("lane_command_changed")[-1]["field"], "merge_check")
        self.hansa("lane", "set", "a", "merge_timeout_min", "30")
        d, tid = self.merge_check_lane(check=check)
        m = self.desk.meta(tid)
        self.assertEqual(m["check"]["command"], check)  # after the task: the check, not the merge check
        self.assertNotIn(heavy, [self.ran(c) for c in self.srt_calls()])
        explained = views.explain_text(self.desk, "lane", "a")
        self.assertIn(f"  merge check before merging: {heavy} (hansa merge runs it in place of the check", explained)
        self.assertIn("stopped at 30 minutes", explained)
        self.assertIn("hansa lane try a --merge-check", explained)
        tip, calls = self.git_out("rev-parse", "main"), len(self.srt_calls())
        out = self.hansa("merge", tid)  # the base has not moved, but the merge check never ran on this tree
        self.assertIn(f"{tid} is not merged yet: lane a has a merge check of its own, which hansa runs before every "
                      f"merge, not after each task", out)
        self.assertIn(f"runs the lane's merge check ({heavy}) there", out)
        self.assertEqual(self.events("merge_check_queued")[-1]["command"], heavy)
        d.tick()
        running = views.show_text(self.desk, tid)
        self.assertIn(f"then merge check: {heavy}", running)
        self.assertIn(f"then merge check: {heavy}", views.status_text(views.status(self.desk)))
        m = self.settle_merge(d, tid)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"], m["merge_check_result"]["command"]),
                         ("merged", True, heavy), m)
        self.assertEqual([self.ran(c) for c in self.srt_calls()[calls:]], [heavy])  # in the sandbox, as the check
        self.assertEqual(Path(self.srt_calls()[-1]["cwd"]).resolve(), (self.desk.worktrees_dir / "a").resolve())
        self.assertEqual(self.git_out("rev-list", "--parents", "-n", "1", "main").split()[1:], [tip, m["head"]])
        self.assertIn(f"merge check: passed in ", views.show_text(self.desk, tid))
        self.assertIn(f"): {heavy}", views.show_text(self.desk, tid))
        self.assertEqual(self.events("merge_check_started")[-1]["command"], heavy)
        self.assertEqual(self.events("merge_checked")[-1]["command"], heavy)
        merged = self.events("task_merged")[-1]
        self.assertEqual(merged["command"], heavy)
        self.assertIn(f"after its merge check passed: Add hello.txt · its merge check ran: {heavy}",
                      notify._item(self.desk, merged)[1])

        # a merge check that fails names the command it ran, in hansa show and in the post
        tid = self.desk.new_task("Add hello.txt again")
        self.assertEqual(self.settle(d, tid)["check"]["ok"], True)
        self.hansa("lane", "set", "a", "merge_check", "echo packaging broke; exit 4")
        self.hansa("merge", tid)
        m = self.settle_merge(d, tid)
        self.assertEqual((m["state"], m["merge_check_result"]["exit"]), ("done", 4), m)
        shown = views.show_text(self.desk, tid)
        self.assertIn("ran the lane's merge check there): FAILED (exit 4) in ", shown)
        self.assertIn(": echo packaging broke; exit 4; nothing was merged", shown)
        self.assertIn("packaging broke", shown)
        ended = self.events("merge_check_ended")[-1]
        self.assertIn("(it ran: echo packaging broke; exit 4)", notify._item(self.desk, ended)[1])
        # --despite-check merges without it, and says which merge check it skipped
        out = self.hansa("merge", tid, "--despite-check")
        self.assertTrue(out.startswith(f"{tid} merged into main at "), out)
        self.assertIn(" (without running the lane's merge check, echo packaging broke; exit 4)", out)
        self.assertTrue(self.events("task_merged")[-1]["merge_not_checked"])

    def test_a_merge_check_is_stopped_at_its_own_time_limit(self):
        d, tid = self.merge_check_lane(check="true", merge_check="sleep 60", timeout_min=240, merge_timeout_min=7)
        self.hansa("merge", tid)
        d.tick()
        mc = self.desk.meta(tid)["merge_check"]
        self.assertEqual((mc["phase"], mc["command"]), ("running", "sleep 60"))
        self.desk.update(tid, merge_check={**mc, "started": now() - 6.5 * 60})
        d.tick()
        self.assertFalse(self.desk.meta(tid)["merge_check"].get("timed_out"))  # under its 7 minutes
        self.desk.update(tid, merge_check={**self.desk.meta(tid)["merge_check"], "started": now() - 7.5 * 60})
        m = self.settle_merge(d, tid, timeout=20)
        r = m["merge_check_result"]
        self.assertEqual((m["state"], r["ok"], r["note"], r["command"]),
                         ("done", False, "stopped at the lane's time ceiling", "sleep 60"), m)
        # unset, the merge check is stopped at the lane's timeout_min, the check after each task's limit
        self.hansa("lane", "set", "a", "merge_timeout_min", "none")
        self.assertNotIn("merge_timeout_min", self.desk.settings()["lanes"]["a"])
        self.hansa("merge", tid, "--recheck")
        d.tick()
        mc = self.desk.meta(tid)["merge_check"]
        self.desk.update(tid, merge_check={**mc, "started": now() - 60 * 60})
        d.tick()
        self.assertFalse(self.desk.meta(tid)["merge_check"].get("timed_out"))  # 60 minutes: under 240
        self.desk.update(tid, merge_check={**self.desk.meta(tid)["merge_check"], "started": now() - 241 * 60})
        self.assertEqual(self.settle_merge(d, tid, timeout=20)["merge_check_result"]["note"], "stopped at the lane's time ceiling")

    def test_a_lane_with_only_a_merge_check_checks_nothing_after_a_task_and_runs_it_before_each_merge(self):
        from hansa import run
        heavy = "test -f hello.txt"
        d, tid = self.merge_check_lane(check="", merge_check=heavy)
        m = self.desk.meta(tid)
        self.assertIsNone(m.get("check"))  # nothing ran after the task
        self.assertEqual(self.srt_calls(), [])
        shown = views.show_text(self.desk, tid)
        self.assertIn(f"check: none after each task. Lane a has only a merge check, which hansa merge runs on this "
                      f"task merged with the base before it merges it: {heavy}", shown)
        self.assertNotIn("merged untested", shown)
        self.assertIn("check after each task: none\n", views.explain_text(self.desk, "lane", "a"))
        note = run.around_note(self.desk, self.desk.settings()["lanes"]["a"], {})
        self.assertIn("- This lane has no check command: hansa runs nothing here after you end.\n", note)
        self.assertIn(f"- Before it merges a task, not after the task ends, hansa runs the lane's merge check on the "
                      f"task merged with the base branch, in this worktree and the same sandbox; a merge check that "
                      f"fails merges nothing: `{heavy}`", note)
        self.assertIn("lane a has a merge check of its own", self.hansa("merge", tid))
        m = self.settle_merge(d, tid)
        self.assertEqual((m["state"], m["merge_check_result"]["command"]), ("merged", heavy), m)
        self.assertEqual([self.ran(c) for c in self.srt_calls()], [heavy])
        # --recheck runs it too
        tid = self.desk.new_task("Add hello.txt again")
        self.settle(d, tid)
        self.assertIn(f"{tid} is not merged yet: hansa runs the lane's checks",
                      self.hansa("merge", tid, "--recheck"))
        self.assertEqual(self.events("check_rerun_queued")[-1]["command"], heavy)
        self.assertEqual(self.settle_merge(d, tid)["merge_check_result"]["command"], heavy)
        self.assertEqual([self.ran(c) for c in self.srt_calls()], [heavy, heavy])
        # a task that changed nothing needs no merge check
        self.desk.update(tid, state="done", commits=0)
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))

    def test_merge_checks_with_their_own_command_queue_per_repository_and_base(self):
        d, t1, t2 = self.two_lanes(check="test -f README.md")
        s = self.desk.settings()
        s["concurrency"] = 2
        for ln in ("a", "b"):
            s["lanes"][ln]["merge_check"] = "test -f README.md && echo heavy"
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("merge", t1)  # the base has not moved: both need their merge check all the same
        out = self.hansa("merge", t2)
        self.assertIn(f"One merge check runs at a time on main, so it waits for {t1}'s merge check on lane a", out)
        d.tick()
        self.assertEqual((self.desk.meta(t1)["merge_check"]["phase"], self.desk.meta(t2)["merge_check"]["phase"]),
                         ("running", "queued"))
        self.assertEqual([self.settle_merge(d, t)["state"] for t in (t1, t2)], ["merged", "merged"])
        self.assertTrue((self.repo / "a.txt").exists() and (self.repo / "b.txt").exists())

    def test_workers_are_told_the_merge_check_only_when_it_differs_from_the_check(self):
        from hansa import run
        same = run.around_note(self.desk, {"check": "make test", "merge_check": "make test"}, {})
        self.assertNotIn("merge check", same)
        own = run.around_note(self.desk, {"check": "make test", "merge_check": "make dist"}, {})
        self.assertIn("After you end, hansa runs the lane's check here, in the same sandbox, and judges the task by "
                      "it: `make test`", own)
        self.assertIn("hansa runs the lane's merge check on the task merged with the base branch, in this worktree "
                      "and the same sandbox; a merge check that fails merges nothing: `make dist`", own)
        verify = run.around_note(self.desk, {"check": "make test", "merge_check": "make dist"},
                                 {"kind": "verify", "parent": "t9999"}, "a")
        self.assertIn("Before it merges a task, not after the task ends", verify)
        self.assertIn("`make dist`", verify)

    def test_a_lane_without_a_check_merges_at_once_and_says_its_tasks_go_untested(self):
        out = self.hansa("lane", "add", "b", "--repo", str(self.repo))
        self.assertIn("Lane b has no check, so its tasks will be merged untested", out)
        self.assertIn('hansa lane set b check "', out)
        self.hansa("lane", "set", "a", "env", "FAKE_HELLO=a.txt")
        self.hansa("lane", "set", "b", "env", "FAKE_HELLO=b.txt")
        d = Dispatcher(self.desk)
        t1, t2 = self.desk.new_task("Add a.txt", lane="a"), self.desk.new_task("Add b.txt", lane="b")
        for t in (t1, t2):
            self.settle(d, t)
        self.assertIn("Lane b has no check, so this task will be merged untested", views.show_text(self.desk, t2))
        self.hansa("merge", t1)
        self.assertIn(f"{t2} merged into main", self.hansa("merge", t2))  # the base moved, but there is no check
        self.assertEqual((self.desk.meta(t2)["state"], (self.repo / "b.txt").exists()), ("merged", True))

    def test_lane_try_merge_check_runs_the_setup_and_the_merge_check_in_place_of_the_check(self):
        self.hansa("lane", "set", "a", "setup", "echo set up")
        self.hansa("lane", "set", "a", "check", "echo the light check")
        self.hansa("lane", "set", "a", "merge_check", "echo the heavy build")
        self.hansa("lane", "set", "a", "merge_timeout_min", "30")
        d, stop_serving = Dispatcher(self.desk), threading.Event()

        def serve():
            while not stop_serving.is_set():
                d.tick()
                time.sleep(0.05)
        held = cli.hold_server_lock(self.desk)
        d.tick()
        server = threading.Thread(target=serve)
        server.start()
        said = io.StringIO()
        try:
            with contextlib.redirect_stdout(said):
                main(["--desk", str(self.desk.root), "lane", "try", "a", "--merge-check", "--every", "0.05"])
        finally:
            stop_serving.set()
            server.join()
            held.close()
        said = said.getvalue()
        self.assertIn("runs its setup and merge check (echo the heavy build, stopped after 30 minutes)", said)
        self.assertIn("merge check: echo the heavy build\n  exit 0", said)
        self.assertNotIn("light check", said)
        self.assertEqual([self.ran(c) for c in self.srt_calls()], ["echo set up", "echo the heavy build"])
        for call in self.srt_calls():
            self.assert_lane_project_denies(call)
        [tried] = self.events("lane_tried")
        self.assertEqual((tried["ok"], tried["merge_check"]["exit"], "check" in tried), (True, 0, False))
        self.assertTrue(self.events("lane_try_queued")[-1]["merge_check"])
        s = self.desk.settings()  # with neither a merge check nor a check there is nothing to try that way
        s["lanes"]["a"].update(check="", merge_check="")
        self.assertEqual(self.desk.save_settings(s), [])
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "try", "a", "--merge-check"])
        self.assertIn("has no merge check and no check", str(e.exception))

    def test_a_merge_check_can_be_cancelled_queued_or_running(self):
        d, t1, t2 = self.two_lanes(check="test -f README.md")
        self.hansa("merge", t1)
        self.hansa("merge", t2)
        self.assertIn("stopped; nothing was merged", self.hansa("cancel", t2))
        m = self.desk.meta(t2)
        self.assertEqual((m["state"], m.get("merge_check")), ("done", None))
        self.assertIn(t2, [r["id"] for r in views.status(self.desk)["review"]])
        s = self.desk.settings()
        s["lanes"]["b"]["check"] = "sleep 30"
        self.assertEqual(self.desk.save_settings(s), [])
        tip = self.git_out("rev-parse", "main")
        self.hansa("merge", t2)
        end = time.time() + 20
        while (self.desk.meta(t2).get("merge_check") or {}).get("phase") != "running" and time.time() < end:
            d.tick()
            time.sleep(0.1)
        self.hansa("cancel", t2)
        d.tick()
        m = self.desk.meta(t2)
        self.assertEqual((m["state"], m.get("merge_check"), self.git_out("rev-parse", "main")), ("done", None, tip))

    def test_a_merge_check_still_running_is_taken_over_by_the_next_server(self):
        proc, t2, runs = self.merge_check_left_running(2)
        reaper = threading.Thread(target=proc.wait)  # as init does for a check whose server is gone
        reaper.start()
        self.addCleanup(reaper.join)
        d = Dispatcher(self.desk)
        d.tick()
        self.assertEqual(self.desk.meta(t2)["state"], "merging")  # left to run, not started again
        m = self.settle_merge(d, t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("merged", True), m)
        self.assertEqual(self.git_out("rev-parse", "main"), m["merge_check_result"]["commit"])
        self.assertEqual(runs.read_text(), "run\n")

    def test_a_merge_check_that_ended_while_no_server_ran_is_finished_by_the_next(self):
        proc, t2, runs = self.merge_check_left_running(0)
        proc.wait()  # it wrote its exit code with no server there
        m = self.settle_merge(Dispatcher(self.desk), t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("merged", True), m)
        self.assertEqual(self.git_out("rev-parse", "main"), m["merge_check_result"]["commit"])
        self.assertEqual(runs.read_text(), "run\n")

    def test_a_merge_check_marked_starting_but_never_started_is_started_again(self):
        runs = self.tmp / "runs.txt"
        d, t1, t2 = self.two_lanes(check=f"echo run >> {runs}")
        runs.unlink()  # the two tasks' own checks
        self.hansa("merge", t1)
        self.hansa("merge", t2)
        mc = self.desk.meta(t2)["merge_check"]  # a server stopped between marking it starting and starting it
        self.desk.update(t2, merge_check={**mc, "phase": "starting", "launch": f"hansa-merge-{t2}-{uuid.uuid4().hex[:8]}",
                                          "started": time.time()})
        m = self.settle_merge(Dispatcher(self.desk), t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("merged", True), m)
        self.assertEqual(runs.read_text(), "run\n")
        self.assertEqual(len(self.events("merge_check_started")), 1)

    def test_git_paths_conflicts(self):
        for quote in ("true", "false"):
            with self.subTest(quote=quote):
                self.git_out("config", "core.quotePath", quote)
                t1 = self.done_with(env={"FAKE_HELLO": "说明.md"})
                t2 = self.done_with(env={"FAKE_HELLO": "说明.md"})
                self.hansa("merge", t1)
                said = self.refused("merge", t2)
                with self.subTest(read="markers"):
                    self.assertIn("说明.md, lines 1-5:", said)
                    self.assertIn(f"hello from {t1}", said)
                    self.assertIn(f"hello from {t2}", said)
                    self.assertNotIn("no conflict markers", said)
                argv = self.tmp / f"argv-{quote}.jsonl"
                s = self.desk.settings()
                s["lanes"]["a"]["env"]["FAKE_SHOW_ARGV"] = str(argv)
                self.assertEqual(self.desk.save_settings(s), [])
                self.hansa("retry", t2, "--update", "settle the greeting")
                t3 = self.desk.meta(t2)["replaced_by"]
                m = self.settle(Dispatcher(self.desk), t3)
                self.assertEqual(m["state"], "done", m)
                with self.subTest(read="update list"):
                    self.assertEqual(m["update_conflicts"], ["说明.md"])
                prompt = json.loads(argv.read_text().splitlines()[-1])
                prompt = prompt[prompt.index("--append-system-prompt") + 1]
                self.assertIn("conflicts in these files", prompt)
                self.assertIn("说明.md", prompt)
                self.hansa("merge", t3)

    def test_a_conflict_lists_its_files_and_lines(self):
        d = Dispatcher(self.desk)
        t1, t2 = self.desk.new_task("Add hello.txt"), self.desk.new_task("Add hello.txt too")
        for t in (t1, t2):
            self.settle(d, t)
        self.hansa("merge", t1)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "merge", t2])
        said = str(e.exception.code)
        self.assertIn(f"{t2} conflicts with main; nothing was merged", said)
        self.assertIn("hello.txt, lines 1-5:", said)
        self.assertIn(f"hello from {t1}", said)
        self.assertIn(f"hello from {t2}", said)
        [legend] = [line for line in said.splitlines() if "Where the two sides meet" in line]
        markers = re.findall(r"^\s+\d+  ((?:<<<<<<<|>>>>>>>) .+)$", said, re.M)
        self.assertEqual(markers, ["<<<<<<< main", f">>>>>>> {t2}"])
        for marker in markers:
            self.assertIn(marker, legend)
        self.assertLess(said.index(f"hansa retry {t2} --update"), said.index(f"hansa retry {t2} --fresh"))
        self.assertEqual(self.git_out("status", "--porcelain"), "")  # the merge was aborted after it was read
        for cmd in re.findall(r"hansa (retry [^;()]*?\"<[^>]*>\")", said):  # the advice is commands that parse
            self.assertEqual(shlex.split(cmd)[:2], ["retry", t2])
            with unittest.mock.patch("hansa.cli.cmd_retry") as retry:
                main(["--desk", str(self.desk.root), *shlex.split(cmd)])
            self.assertTrue(retry.call_args[0][0].note)

    def test_direct_merge_conflict_is_recorded_and_shown(self):
        _, first, second = self.two_lanes(names=("hello.txt", "hello.txt"))
        self.hansa("merge", first)
        tip = self.git_out("rev-parse", "main")
        said = self.refused("merge", second)
        # Reopen the desk as another session would: the printed advice must survive the command.
        saved = Desk(self.desk.root).meta(second)
        self.assertEqual(saved["state"], "done")
        result = saved["merge_check_result"]
        self.assertEqual((result["ok"], result["files"], result["onto"]), (False, ["hello.txt"], tip))
        self.assertEqual(result["conflict"], said)
        [event] = self.events("merge_failed")
        self.assertEqual((event["task"], event["files"], event["ts"]), (second, ["hello.txt"], result["at"]))
        shown = self.hansa("show", second)
        for words in (f"{second} conflicts with main", "hello.txt", notify.when(result["at"]),
                      f"next: hansa retry {second} --update \"<how to settle the conflict>\""):
            self.assertIn(words, shown)
        self.assertNotIn("merge check:", shown)
        status = views.status(self.desk)
        row = next(m for m in status["review"] if m["id"] == second)
        for text in (self.hansa("status"), views.status_text(status)):
            for words in ("merge could not be made", "conflicts with main", "nothing merged"):
                self.assertIn(words, text)
            self.assertNotIn("merge check FAILED", text)
        self.assertTrue(row["merge_direct"])
        page = views.task_page(self.desk, second)["text"]
        self.assertIn("conflicts with main", page)
        self.assertIn("nothing was merged", page)
        self.assertNotIn("merge check FAILED", page)
        post = notify.task_line(self.desk, saved)
        self.assertIn("conflicts with main", post)
        for text in (shown.split("next: ", 1)[1], post.split("next: ", 1)[1]):
            self.assertIn(f'hansa retry {second} --update "<how to settle the conflict>"', text)
            self.assertIn("--fresh", text)
            self.assertNotIn(f"hansa merge {second}", text)
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertEqual(self.git_out("status", "--porcelain"), "")

    def test_untracked_file_blocking_a_merge_is_the_owners_to_fix(self):
        from hansa import run
        for waited in (False, True):
            with self.subTest(waited=waited):
                name = f"owner-{waited}.txt"
                tid = self.done_with(env={"FAKE_HELLO": name})
                tip = self.git_out("rev-parse", "main")
                path = self.repo / name
                path.write_text("the owner's file\n")
                if waited:
                    self.desk.update(tid, state="merging", merge_check={"phase": "queued", "plain": True})
                    run.plain_merge(self.desk, tid, self.desk.settings()["lanes"]["a"])
                    said = self.hansa("show", tid)
                else:
                    said = self.refused("merge", tid)
                for text in (said, self.hansa("show", tid)):
                    for words in ("untracked", "overwritten", name, "nothing was merged", "owner", "moves or commits",
                                  f"hansa merge {tid}"):
                        self.assertIn(words, text)
                    self.assertNotIn("conflicts with", text)
                    self.assertNotIn("--update", text)
                self.assertEqual(path.read_text(), "the owner's file\n")
                self.assertEqual(self.git_out("rev-parse", "main"), tip)
                saved = self.desk.meta(tid)
                self.assertEqual(saved["state"], "done")
                self.assertIn("Next: the owner", self.hansa("show", tid))
                path.rename(self.repo / ("moved-" + name))
                self.assertIn("merged into main", self.hansa("merge", tid))
                for shown in (self.hansa("show", tid), views.task_page(self.desk, tid)["text"]):
                    self.assertIn("previous merge:", shown)
                    self.assertIn("merged later at", shown)
                    self.assertIn("untracked", shown)
                    self.assertIn(name, shown)
                    self.assertNotIn("failed check", shown)
                    self.assertNotIn("nothing was merged", shown)
                    self.assertNotIn("Next:", shown)
                self.assertEqual(self.desk.meta(tid)["merge_check_result"], saved["merge_check_result"])

    def test_merge_git_errors_without_conflicted_files_are_not_conflicts(self):
        from hansa import run, run_checks
        for mode in ("direct", "waited", "checked"):
            with self.subTest(mode=mode):
                tid = self.done_with(env={"FAKE_HELLO": f"{mode}.txt"})
                tip = self.git_out("rev-parse", "main")
                error = "git merge failed: fatal: could not write the index"
                original = run.wgit if mode == "checked" else cli.git if mode == "direct" else run.git

                def refuse_merge(*args, **kwargs):
                    command = args[2:] if mode == "checked" else args
                    if command and command[0] == "merge" and "--abort" not in command:
                        raise RuntimeError(error)
                    return original(*args, **kwargs)

                if mode == "direct":
                    with unittest.mock.patch.object(cli, "git", side_effect=refuse_merge):
                        said = self.refused("merge", tid)
                else:
                    mc = {"phase": "queued", **({"plain": True} if mode == "waited" else {})}
                    self.desk.update(tid, state="merging", merge_check=mc)
                    with unittest.mock.patch.object(run_checks, "wgit" if mode == "checked" else "git", side_effect=refuse_merge):
                        if mode == "checked":
                            run.start_merge_check(self.desk, tid, "a", self.desk.settings()["lanes"]["a"])
                        else:
                            run.plain_merge(self.desk, tid, self.desk.settings()["lanes"]["a"])
                    said = self.hansa("show", tid)
                for text in (said, self.hansa("show", tid)):
                    for words in ("could not write the index", "nothing was merged", f"hansa merge {tid}"):
                        self.assertIn(words, text)
                    self.assertNotIn("conflicts with", text)
                    self.assertNotIn("--update", text)
                result = self.desk.meta(tid)["merge_check_result"]
                self.assertEqual(result["files"], [])
                self.assertNotIn("conflict", result)
                if mode == "direct":
                    status = views.status(self.desk)
                    row = next(m for m in status["review"] if m["id"] == tid)
                    text = views.status_text(status)
                    for words in ("merge could not be made", "could not write the index", "nothing merged"):
                        self.assertIn(words, text)
                    self.assertNotIn("merge check FAILED", text)
                    self.assertTrue(row["merge_direct"])
                    page = views.task_page(self.desk, tid)["text"]
                    self.assertIn("merging " + tid + " into main failed", page)
                    self.assertNotIn("merge check FAILED", page)
                self.assertEqual(self.git_out("rev-parse", "main"), tip)

    def test_merge_check_file_obstruction_keeps_gits_error_and_owner_advice(self):
        from hansa import run, run_checks
        tid = self.done_with()
        tip = self.git_out("rev-parse", "main")
        ready = run.ready_worktree

        def obstruct(desk, repo, wt, task, start):
            ready(desk, repo, wt, task, start)
            run.wgit(desk, wt, "checkout", "-q", "--detach", start)
            (wt / "hello.txt").write_text("the owner's file\n")

        self.desk.update(tid, state="merging", merge_check={"phase": "queued"})
        with unittest.mock.patch.object(run_checks, "ready_worktree", side_effect=obstruct):
            run.start_merge_check(self.desk, tid, "a", self.desk.settings()["lanes"]["a"])
        shown = self.hansa("show", tid)
        for words in ("hello.txt", "untracked", "overwritten", "owner", "moves or commits", f"hansa merge {tid}"):
            self.assertIn(words, shown)
        self.assertNotIn("--update", shown)
        self.assertNotIn("conflicts with", shown)
        self.assertEqual(self.git_out("rev-parse", "main"), tip)
        self.assertEqual((self.desk.worktrees_dir / "a" / "hello.txt").read_text(), "the owner's file\n")

    def test_a_conflict_past_the_first_megabyte_lists_its_file_and_lines(self):
        from hansa import run
        prefix = ("a" * 99 + "\n") * 17000
        self.commit_in_repo("large.txt", prefix + "before\n")
        self.git_out("checkout", "-b", "other-side")
        other = self.commit_in_repo("large.txt", prefix + "theirs\n")
        self.git_out("checkout", "main")
        self.commit_in_repo("large.txt", prefix + "ours\n")
        merged = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "merge", other],
                                cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(merged.returncode, 1, merged.stdout + merged.stderr)
        files = run.conflicted_files(self.git_out)
        self.assertEqual(files, ["large.txt"])
        said = run.conflict_places(self.repo, files)
        self.assertIn("large.txt, lines 17001-17005:", said)
        self.assertIn("17002  ours", said)
        self.assertIn("17004  theirs", said)
        self.assertNotIn("no conflict markers", said)

    def test_a_conflict_file_over_64_mb_is_named_as_too_big(self):
        from hansa import run
        path = self.repo / "oversized.txt"
        with path.open("wb") as file:
            file.write(b"<<<<<<< ours\nours\n=======\ntheirs\n>>>>>>> theirs\n")
            file.truncate(64 * 1024 * 1024 + 1)  # sparse: the limit needs no large allocation
        said = run.conflict_places(self.repo, [path.name])
        for words in (path.name, "too big to look into", "64 MB"):
            self.assertIn(words, said)
        self.assertNotIn("no conflict markers", said)

    def test_a_rename_conflict_explains_the_missing_file(self):
        self.commit_in_repo("a.txt", "before\n")
        fake = self.tmp / "claude"
        fake.write_text(FAKE.replace('hello = os.environ.get("FAKE_HELLO", "hello.txt")',
                                    'subprocess.run(["git", "mv", "a.txt", "c.txt"], check=True)\n'
                                    'hello = os.environ.get("FAKE_HELLO", "hello.txt")'))
        tid = self.desk.new_task("Rename a.txt to c.txt")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(self.git_out("show", f"{m['head']}:c.txt"), "before")
        self.git_out("mv", "a.txt", "b.txt")
        self.git_out("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Rename to b.txt")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "merge", tid])
        said = str(e.exception.code)
        self.assertIn(f"{tid} conflicts with main", said)
        missing = next(line for line in said.splitlines() if line.startswith("  a.txt:"))
        self.assertIn("no conflict markers", missing)
        self.assertIn("one side deleted or renamed it", missing)
        self.assertNotIn("could not look into it", said)
        self.assertEqual(self.git_out("status", "--porcelain"), "")
        self.assertEqual((self.repo / "b.txt").read_text(), "before\n")

    def test_a_conflict_file_that_cannot_be_read_is_named(self):
        if os.geteuid() == 0:
            self.skipTest("root can read a mode 000 file")
        from hansa import run
        path = self.repo / "unreadable.txt"
        path.write_text("<<<<<<< ours\nours\n=======\ntheirs\n>>>>>>> theirs\n")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        said = run.conflict_places(self.repo, [path.name])
        self.assertIn(path.name, said)
        self.assertIn("could not look into it", said)
        self.assertNotIn("no conflict markers", said)

    def test_retry_update_leaves_the_conflict_to_the_worker_and_then_merges_cleanly(self):
        settings = self.repo / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text('{"principal": "before"}\n')
        sh("git", "add", ".claude/settings.json", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal settings", cwd=self.repo)
        d = Dispatcher(self.desk)
        t1, t2 = self.desk.new_task("Add hello.txt"), self.desk.new_task("Add hello.txt too")
        for t in (t1, t2):
            self.settle(d, t)
        self.hansa("merge", t1)
        settings.write_text('{"principal": "after"}\n')
        sh("git", "add", ".claude/settings.json", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "principal updates settings", cwd=self.repo)
        seen, argv = self.tmp / "seen.txt", self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SEE": str(seen), "FAKE_SHOW_ARGV": str(argv)}
        self.assertEqual(self.desk.save_settings(s), [])
        out = self.hansa("retry", t2, "--update", "keep", "the", "newer", "greeting")
        t3 = self.desk.meta(t2)["replaced_by"]
        self.assertIn("with the current main merged into its branch", out)
        m = self.settle(d, t3)
        self.assertEqual(m["state"], "done", m)
        started_with = seen.read_text()  # the markers were in the file when the worker started
        self.assertIn("<<<<<<<", started_with)
        self.assertIn(f"hello from {t1}", started_with)
        self.assertIn(f"hello from {t2}", started_with)
        prompt = json.loads(argv.read_text().splitlines()[-1])
        prompt = prompt[prompt.index("--append-system-prompt") + 1]
        self.assertIn("conflicts in these files, which now hold git's conflict markers", prompt)
        self.assertIn("hello.txt", prompt)
        self.assertEqual(m["base"], self.git_out("rev-parse", "main"))
        self.assertEqual(len(self.git_out("rev-list", "--parents", "-n", "1", m["head"]).split()), 3)  # the merge
        self.assertEqual(self.git_out("show", f"{m['head']}:.claude/settings.json"), '{"principal": "after"}')
        self.assertIn(f"{t3} merged into main", self.hansa("merge", t3))
        self.assertEqual((self.repo / "hello.txt").read_text(), f"hello from {t3}\n")

    def test_diff_new_update_without_a_merge_does_not_claim_conflicts(self):
        tid = self.done_with(env={"FAKE_WRITE": "parent's notes"})
        self.hansa("retry", tid, "--update", "say it again")
        follow = self.desk.meta(tid)["replaced_by"]
        m = self.settle(Dispatcher(self.desk), follow)
        self.assertEqual((m["state"], m["update_conflicts"]), ("done", []), m)
        self.assertEqual(self.git_out("rev-list", "--merges", f"{m['start_from']}..{m['head']}"), "")
        said = self.hansa("diff", follow, "--new")
        self.assertIn(f"+hello from {follow}", said)
        self.assertNotIn("notes.txt", said)
        self.assertNotIn("conflicts", said)
        self.assertNotIn("the base was merged", said)

    def test_diff_new_conflicted_update_shows_resolution_and_later_work_only(self):
        tid = self.done_with(env={"FAKE_WRITE": "parent's notes"})
        self.commit_in_repo("hello.txt", "hello from the base\n")
        self.commit_in_repo("base-only.txt", "only the base added this\n", "Unrelated base work")
        self.hansa("retry", tid, "--update", "settle the greeting")
        follow = self.desk.meta(tid)["replaced_by"]
        m = self.settle(Dispatcher(self.desk), follow)
        self.assertEqual((m["state"], m["update_conflicts"]), ("done", ["hello.txt"]), m)
        # Work committed after the resolution must be included as well as the resolution itself.
        wt = Path(m["worktree"])
        (wt / "later.txt").write_text("work after the merge\n")
        self.git_out("add", "later.txt", cwd=wt)
        self.git_out("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "later work", cwd=wt)
        self.desk.update(follow, head=self.git_out("rev-parse", "HEAD", cwd=wt))
        for flags in ((), ("--stat",)):
            with self.subTest(flags=flags):
                said = self.hansa("diff", follow, "--new", *flags)
                self.assertIn("hello.txt", said)
                self.assertIn("later.txt", said)
                self.assertNotIn("base-only.txt", said)
                self.assertNotIn("notes.txt", said)
                self.assertNotIn("what the base gained is in it too", said)
                if not flags:
                    self.assertIn(f"+hello from {follow}", said)
                    self.assertIn("+work after the merge", said)
                only = self.hansa("diff", follow, "--new", *flags, "hello.txt")
                self.assertIn("hello.txt", only)
                self.assertNotIn("later.txt", only)
                only = self.hansa("diff", follow, "--new", *flags, "later.txt")
                self.assertIn("later.txt", only)
                self.assertNotIn("hello.txt", only)
                empty = self.hansa("diff", follow, "--new", *flags, "base-only.txt")
                self.assertIn("no changes", empty)
                self.assertNotIn("diff --git", empty)

    def test_conflict_markers_a_worker_leaves_are_shown_and_never_merged(self):
        d = Dispatcher(self.desk)
        t1, t2 = self.desk.new_task("Add hello.txt"), self.desk.new_task("Add hello.txt too")
        for t in (t1, t2):
            self.settle(d, t)
        self.hansa("merge", t1)
        s = self.desk.settings()  # the worker writes another file and leaves the conflict in hello.txt as it is
        s["lanes"]["a"]["env"] = {"FAKE_HELLO": "other.txt"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("retry", t2, "--update", "keep the newer greeting")
        t3 = self.desk.meta(t2)["replaced_by"]
        m = self.settle(d, t3)
        self.assertEqual((m["state"], m["markers"]), ("done", {"hello.txt": [1, 3, 5]}), m)
        shown = views.show_text(self.desk, t3)
        self.assertIn("CONFLICT MARKERS IN THE CHANGE", shown)
        self.assertIn("hello.txt lines 1, 3, 5", shown)
        self.assertIn(f"next: hansa retry {t3} --update \"settle the markers in hello.txt\"", shown)
        self.assertIn("holds conflict markers in hello.txt: cannot be merged", views.status_text(views.status(self.desk)))
        tip = self.git_out("rev-parse", "main")
        for flags in ([], ["--despite-check"], ["--recheck"]):  # no flag overrides it
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "merge", t3, *flags])
            said = str(e.exception.code)
            self.assertIn("holds git's conflict markers (hello.txt lines 1, 3, 5); nothing was merged", said)
            self.assertIn(f"hansa retry {t3} --update \"settle the markers in hello.txt\"", said)
        self.assertEqual((self.desk.meta(t3)["state"], self.git_out("rev-parse", "main")), ("done", tip))

    def test_a_markdown_heading_underline_is_not_a_conflict_marker(self):
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_WRITE": "Notes\n=======\n\nplain text", "FAKE_WRITE_FILE": "notes.md"}
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Write notes.md")
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["markers"]), ("done", {}), m)
        self.assertNotIn("CONFLICT MARKERS", views.show_text(self.desk, tid))
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
        self.assertEqual((self.repo / "notes.md").read_text(), "Notes\n=======\n\nplain text\n")

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_merge_setups_and_both_killed_check_runs_keep_their_oom_counts(self):
        with self.oom_counter() as vmstat:
            for merge in (False, True):
                with self.subTest(merge=merge):
                    d, desk, tid, root = self.oom_check_task(f"counted-kills-{merge}", "rise-kill", vmstat, merge)
                    result = self.oom_settle(d, desk, tid)["merge_check_result" if merge else "check"]
                    self.assertEqual((result["retried"]["oom_kills"], result["oom_kills"]), (1, 2))
                    shown = views.check_output_text(desk, tid)
                    for n in (1, 2):
                        self.assertIn(f"out-of-memory killer killed {n} {'process' if n == 1 else 'processes'} while", shown)
                    self.assertIn("failed twice while the out-of-memory killer ran (1, then 2)", result["note"])
            d, desk, tid, root = self.oom_check_task("merge-setup", "pass", vmstat, True)
            s = desk.settings()
            script = root / "setup.py"
            script.write_text(f"from pathlib import Path\nPath({str(vmstat)!r}).write_text('oom_kill 99\\n')\n")
            s["lanes"]["m"]["setup"] = shlex.join([sys.executable, str(script)])
            self.assertEqual(desk.save_settings(s), [])
            vmstat.write_text("oom_kill 96\n")
            m = self.oom_settle(d, desk, tid)
            self.assertEqual((m["state"], m["merge_check_result"]["oom_kills"]), ("merged", 3))
            self.assertNotIn("setup_oom_kills", m["merge_check_result"])
            self.assertIn("merge check: the system's out-of-memory killer killed 3 processes", views.show_text(desk, tid))

    def test_a_failed_merge_lane_setup_is_not_run_again_even_with_a_rising_oom_count(self):
        with self.oom_counter() as vmstat:
            for mode in ("once", "twice", "unchanged", "guarded"):
                with self.subTest(mode=mode):
                    vmstat.write_text("oom_kill 10\n")
                    d, desk, tid, root = self.oom_check_task(f"setup-failure-{mode}", "pass", vmstat, True)
                    s = desk.settings()
                    script = root / "setup.py"
                    script.write_text(textwrap.dedent(f"""\
                        from pathlib import Path
                        count = Path({str(root / 'setup-count')!r})
                        n = int(count.read_text()) + 1 if count.exists() else 1
                        count.write_text(str(n))
                        print('setup output from run', n, flush=True)
                        mode = {mode!r}
                        if mode == 'once' and n == 2:
                            raise SystemExit(0)
                        if mode != 'unchanged':
                            counter = Path({str(vmstat)!r})
                            value = int(counter.read_text().split('oom_kill ')[1].split()[0])
                            counter.write_text('oom_kill ' + str(value + n) + '\\n')
                        if mode == 'guarded':
                            Path('.git').write_text('gitdir: /elsewhere\\n')
                        else:
                            raise SystemExit(23)
                        """))
                    s["lanes"]["m"]["setup"] = shlex.join([sys.executable, str(script)])
                    self.assertEqual(desk.save_settings(s), [])
                    m = self.oom_settle(d, desk, tid)
                    result = m["merge_check_result"]
                    self.assertEqual(m["state"], "done", m)
                    self.assertFalse(result["ok"])
                    self.assertEqual((root / "setup-count").read_text(), "1")
                    self.assertNotIn("retried", result)
                    self.assertFalse((root / "count").exists())  # the check never ran
                    shown = views.check_output_text(desk, tid)
                    self.assertNotIn("ran again", shown)
                    if mode != "guarded":
                        self.assertEqual(result["note"], "the lane's setup failed (exit 23), so the check did not run")
                        self.assertIn("merge-setup.log", shown)
                        self.assertIn("setup output from run 1", shown)
                        self.assertIn("setup failed (exit 23)", shown)
                        self.assertNotIn("merge-check.log", shown)
                    if mode == "unchanged":
                        self.assertNotIn("oom_kills", result)
                    else:
                        self.assertEqual(result["oom_kills"], 1)
                        for display in (shown, views.show_text(desk, tid)):
                            self.assertIn("out-of-memory killer killed 1 process while", display)
                            self.assertIn("a count for the whole machine", display)

    def test_a_merge_merges_after_its_failed_lane_setup_is_fixed(self):
        # A new merge request must not read the previous setup's published error.
        with self.oom_counter() as vmstat:
            d, desk, tid, root = self.oom_check_task("fixed-merge-setup", "pass", vmstat, True)
            repo = Path(desk.settings()["lanes"]["a"]["repo"])
            before = sh_out("git", "rev-parse", "main", cwd=repo)
            script = root / "setup.py"
            script.write_text("print('setup failed before the fix', flush=True)\nraise SystemExit(23)\n")
            s = desk.settings()
            s["lanes"]["m"]["setup"] = shlex.join([sys.executable, str(script)])
            self.assertEqual(desk.save_settings(s), [])
            m = self.oom_settle(d, desk, tid)
            result = m["merge_check_result"]
            self.assertEqual(m["state"], "done")
            self.assertFalse(result["ok"])
            self.assertIn("setup failed (exit 23)", result["note"])
            self.assertNotIn("oom_kills", result)
            self.assertFalse((root / "count").exists())
            self.assertIn("failed (exit 23)", (desk.tasks_dir / tid / "merge-check.err").read_text())
            self.assertEqual(sh_out("git", "rev-parse", "main", cwd=repo), before)

            script.write_text("print('setup passed after the fix', flush=True)\n")
            with contextlib.redirect_stdout(io.StringIO()):
                main(["--desk", str(desk.root), "merge", tid])
            m = self.oom_settle(d, desk, tid)
            self.assertEqual(m["state"], "merged", m)
            self.assertTrue(m["merge_check_result"]["ok"])
            self.assertEqual(m["merge_check_result"]["exit"], 0)
            self.assertEqual((root / "count").read_text(), "1")
            self.assertEqual((desk.tasks_dir / tid / "merge-check.err").read_text(), "")
            self.assertEqual(sh_out("git", "rev-parse", "main", cwd=repo).strip(), m["merge_commit"])
            self.assertNotEqual(sh_out("git", "rev-parse", "main", cwd=repo), before)

    def test_a_killed_checks_rerun_has_a_fresh_ceiling_and_merge_keeps_its_place(self):
        # Rows 7 and 8: the second run stays alive past the first run's ceiling, still ahead of another merge.
        from hansa import run
        with self.oom_counter() as vmstat:
            for merge in (False, True):
                with self.subTest(merge=merge):
                    d, desk, tid, root = self.oom_check_task(f"8-{merge}", "ceiling", vmstat, merge)
                    try:
                        if merge:
                            queued = desk.meta(tid)["merge_check"]["queued"]
                            other = desk.new_task("waiting merge", lane="a")
                            desk.update(other, state="merging", merge_check={"phase": "queued", "plain": True,
                                                                              "queued": queued + 1})
                        self.soon(lambda: (d.tick(), (root / "first-ready").exists())[1])
                        m = desk.meta(tid)
                        if merge:
                            desk.update(tid, merge_check={**m["merge_check"], "started": now() - 100000})
                        else:
                            desk.update(tid, started=now() - 100000, check_started=now() - 100000)
                        (root / "first-go").touch()
                        (d.merge_procs if merge else d.procs)[tid].wait(timeout=15)
                        self.soon(lambda: (d.tick(), (root / "ready").exists())[1])
                        m = desk.meta(tid)
                        self.assertIn("ran again once", views.check_output_text(desk, tid))
                        if merge:
                            self.assertEqual(m["merge_check"]["queued"], queued)
                            self.assertEqual(desk.meta(other)["merge_check"]["phase"], "queued")
                            self.assertEqual(run.merge_check_ahead(desk.settings(), desk.meta(other), desk.tasks())["id"], tid)
                        d.tick()
                        m = desk.meta(tid)
                        self.assertFalse((m["merge_check"] if merge else m).get("timed_out"), m)
                        (root / "go").touch()
                        result = self.oom_settle(d, desk, tid)["merge_check_result" if merge else "check"]
                        self.assertTrue(result["ok"])
                        self.assertGreater(result["retried"]["seconds"], 90000)
                    finally:
                        (root / "first-go").touch()
                        (root / "go").touch()
                        for proc in [*d.procs.values(), *d.merge_procs.values()]:
                            run.stop(proc.pid, proc=proc)

    def test_a_merge_checks_first_oom_run_survives_a_passed_rerun_and_a_moving_base(self):
        # Row 16: first fails with evidence, second passes while main moves, third passes and merges.
        from hansa import run
        with self.oom_counter() as vmstat:
            d, desk, tid, root = self.oom_check_task("retry-base-move", "kill-once", vmstat, True)
            script = root / "check.py"
            script.write_text(script.read_text() + textwrap.dedent(f"""\
                if n == 2:
                    import subprocess
                    subprocess.run(['git', '-C', {str(root / 'repo')!r}, '-c', 'user.name=t', '-c',
                                    'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'base moved'], check=True)
                """))
            m = self.oom_settle(d, desk, tid)
            self.assertEqual((m["state"], (root / "count").read_text()), ("merged", "3"))
            first = m["merge_check_result"]["retried"]
            self.assertEqual((first["exit"], first["oom_kills"]), (137, 1))
            self.assertIn("last output from run 1", first["tail"])
            shown = views.check_output_text(desk, tid)
            for words in ("ran again once", "exit 137", "last output from run 1", "1 process on this machine"):
                self.assertIn(words, shown)

    def test_an_automatic_rerun_starts_from_base_when_the_commit_holds_conflict_markers(self):
        self.automatic_restart_from_base("the interrupted run's commits hold conflict markers",
                                         FAKE_NET_PARTIAL="<<<<<<< ours\nfirst\n=======\nsecond\n>>>>>>> theirs\n")

    def test_an_automatic_follow_up_rerun_keeps_earlier_work_when_the_run_holds_conflict_markers(self):
        self.automatic_follow_up_restart("the interrupted run's commits hold conflict markers",
                                         FAKE_NET_PARTIAL="<<<<<<< ours\nfirst\n=======\nsecond\n>>>>>>> theirs\n")

    def test_unreachable_status_counts_work_after_a_merged_prerequisite(self):
        parent = self.desk.new_task("Prerequisite", lane="a")
        self.desk.update(parent, state="done")
        self.desk.new_task("Dependent work", lane="a", after=[parent])
        self.desk.set_provider_state("claude", unreachable_since=time.time(), unreachable_reason="offline")
        self.assertIn("0 tasks wait for it", self.hansa("status"))
        self.desk.update(parent, state="merged")
        problem = next(p["problem"] for p in views.status(self.desk)["providers"] if p["name"] == "claude")
        for output in (problem, self.hansa("status")):
            with self.subTest(output=output):
                self.assertIn("1 task waits for it", output)

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_startup_repairs_a_merge_check_lost_by_process_exit(self):
        tid = self.desk.new_task("Check the merge", lane="a")
        self.desk.update(tid, state="merging", finished=now() - 120, error="",
                         merge_check={"phase": "running", "command": "false", "started": now() - 30})
        # The worker's end was already delivered; this repair is the merge check's own end.
        self.desk.event("task_finished", task=tid, state="done")
        (self.desk.raw_dir(tid) / "merge-check.exit").write_text("1\n")
        self.stop_before_end_event(tid, "merge_check_ended", "run.finish_merge_check(desk, tid)\n")
        saved = self.desk.meta(tid)
        self.assertEqual(saved["state"], "done")
        self.assertEqual(self.events("merge_check_ended"), [])
        pos = notify.log_end(self.desk)
        Dispatcher(self.desk).tick()
        [event] = self.events("merge_check_ended")
        self.assertEqual(event, {"event": "merge_check_ended", "ts": saved["merge_check_result"]["at"],
                                 "task": tid, "ok": False, "note": "", "command": "false"})
        [item] = notify.items_for(self.desk, notify.read_log(self.desk, pos)[0],
                                 {"key": "probe", "session": None})
        self.assertEqual(item["key"], ["merge", tid])
        self.assertIn("merge check ended", item["line"])
        self.assertIn("false", item["line"])
        Dispatcher(self.desk).tick()
        self.assertEqual(self.events("merge_check_ended"), [event])

    def test_startup_repairs_a_saved_check_and_successful_merge(self):
        self.desk.pause("hold queued work")
        at = now() - 60
        checked = self.desk.new_task("Worker check")
        self.desk.update(checked, state="done", finished=at,
                         check={"ok": None, "exit": None, "note": "could not run", "could_not_run": True})
        self.desk.event("task_finished", task=checked, state="checking")
        merged = self.desk.new_task("Merge passed")
        self.desk.update(merged, state="merged", merged=at, merge_base="main",
                         merge_check_result={"ok": True, "at": at - 1, "onto": "old-tip", "command": "true",
                                             "batch": [merged, "t9999"], "output_task": merged})
        pos = notify.log_end(self.desk)
        Dispatcher(self.desk).tick()
        events, end = notify.read_log(self.desk, pos)
        self.assertEqual(events, [
            {"event": "task_checked", "ts": at, "task": checked, "ok": None, "exit": None,
             "note": "could not run", "could_not_run": True},
            {"event": "task_merged", "ts": at, "task": merged, "into": "main", "merge_checked": True,
             "onto": "old-tip", "command": "true", "members": [merged, "t9999"], "check_task": merged}])
        items = notify.items_for(self.desk, events, {"key": "probe", "session": None})
        self.assertEqual([x["key"] for x in items], [["task", checked], ["merge", merged]])
        Dispatcher(self.desk).tick()
        self.assertEqual(notify.read_log(self.desk, end)[0], [])

    def test_startup_preserves_existing_check_and_merge_end_events(self):
        at = now() - 60
        for kind in ("task_not_started", "task_checked", "merge_check_ended", "task_merged"):
            tid = self.desk.new_task(kind)
            state = "merged" if kind == "task_merged" else "failed" if kind == "task_not_started" else "done"
            self.desk.update(tid, state=state, finished=at, merged=at, merge_base="main",
                             error="could not start: no worker" if kind == "task_not_started" else "",
                             check={"ok": True, "exit": 0, "note": ""} if kind == "task_checked" else None,
                             merge_check_result={"at": at, "note": "failed", "ok": False}
                             if kind in ("merge_check_ended", "task_merged") else None)
            if kind == "merge_check_ended":
                self.desk.event("task_finished", ts=at, task=tid, state="done")
            self.desk.event(kind, ts=at + 1, task=tid)
        pos = notify.log_end(self.desk)
        Dispatcher(self.desk).recover_ends()
        self.assertEqual(notify.log_end(self.desk), pos)

    def test_startup_preserves_merge_events_rounded_before_the_saved_time(self):
        self.desk.pause("hold queued work")
        at = int(now()) - 60 + 0.0004
        for checked in (False, True):
            tid = self.desk.new_task(f"Merged with check: {checked}")
            self.desk.update(tid, state="merged", merged=at, merge_base="main",
                             merge_check_result={"ok": checked, "at": at - 1, "onto": "old-tip"})
            self.desk.event("task_merged", ts=round(at, 3), task=tid, into="main",
                            **({"merge_checked": True} if checked else {}))
        before = self.desk.events_path.read_bytes()
        pos = notify.log_end(self.desk)
        Dispatcher(self.desk).tick()
        Dispatcher(self.desk).tick()
        self.assertEqual(self.desk.events_path.read_bytes(), before)
        feed = notify.handle(self.desk, {"op": "feed", "me": {"key": "5252-0123abcd", "session": None},
                                         "pos": pos, "done": pos})
        self.assertEqual(feed["items"], [])

    def test_startup_merge_writes_use_the_saved_time_for_the_event(self):
        from hansa import run
        for path in ("immediate", "waited", "checked", "batch"):
            with self.subTest(path=path):
                _, tid = self.merge_check_lane()
                m = self.desk.meta(tid)
                lane = self.desk.settings()["lanes"]["a"]
                onto = self.git_out("rev-parse", "main")
                result = {"ok": True, "at": now(), "onto": onto, "commit": m["head"], "command": "true"}
                if path != "immediate":
                    self.desk.update(tid, state="merging", merge_check={"phase": "queued", "plain": True})
                clock = [int(now()) + 0.0004]
                saved_at = round(clock[0], 3)
                update = Desk.update

                def save_then_time_passes(desk, *args, **fields):
                    saved = update(desk, *args, **fields)
                    if fields.get("state") == "merged":
                        clock[0] += 0.007  # closing verifications can take time before the event is written
                    return saved

                with unittest.mock.patch.object(time, "time", side_effect=lambda: clock[0]), \
                        unittest.mock.patch.object(Desk, "update", autospec=True, side_effect=save_then_time_passes):
                    if path == "immediate":
                        self.hansa("merge", tid)
                    elif path == "waited":
                        run.plain_merge(self.desk, tid, lane)
                    elif path == "checked":
                        run.land_merge(self.desk, tid, result)
                    else:
                        result.update(batch=[tid], batch_commits=[{"task": tid, "onto": onto,
                                                                  "commit": m["head"], "message_note": ""}])
                        run.record_batch_landing(self.desk, {"result": result, "leader": tid,
                                                            "repo": lane["repo"], "base": "main"},
                                                 self.tmp / "landing.json")
                [event] = [e for e in self.events("task_merged") if e["task"] == tid]
                self.assertEqual(self.desk.meta(tid)["merged"], saved_at)
                self.assertEqual(event["ts"], saved_at)
                pos = notify.log_end(self.desk)
                Dispatcher(self.desk).recover_ends()
                self.assertEqual(notify.log_end(self.desk), pos)

    def test_startup_repairs_waited_merge_ends_and_retries_a_failed_event_write(self):
        at = now() - 60
        for i in range(2):
            tid = self.desk.new_task(f"Waited merge {i}")
            self.desk.update(tid, state="done", finished=at - 60,
                             merge_check_result={"at": at, "note": "base moved", "waited": True})
            self.desk.event("task_finished", ts=at - 60, task=tid, state="done")
        original = self.desk.event
        d = Dispatcher(self.desk)
        calls = []
        def fail_second(kind, **fields):
            calls.append(fields["task"])
            if len(calls) == 2:
                raise OSError(errno.ENOSPC, "event log full")
            original(kind, **fields)
        with unittest.mock.patch.object(self.desk, "event", side_effect=fail_second), self.assertRaises(OSError):
            d.recover_ends()
        self.assertFalse(d.ends_recovered)
        d.recover_ends()
        self.assertTrue(d.ends_recovered)
        self.assertEqual(self.events("merge_check_ended"), [
            {"event": "merge_check_ended", "ts": at, "task": tid, "ok": False, "note": "base moved", "waited": True}
            for tid in calls])

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    # Tests cannot run as root, so the lookups that decide it are replaced: hansa "runs as root" on
    # "Linux", and the desk's owner is the test's own user, which stands for the account.

    def test_lane_add_write_conflict_is_refused_before_initializing_a_repository(self):
        repo = self.tmp / "future-project"
        self.hansa("lane", "set", "a", "write", str(repo / ".git" / "hooks"))
        before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
        with self.assertRaises(SystemExit) as e:
            self.hansa("lane", "add", "c", "--repo", str(repo))
        for word in ("nothing was changed", "lane a", str(repo / ".git" / "hooks"), "lane c's repository"):
            self.assertIn(word, str(e.exception.code))
        self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)
        self.assertFalse(repo.exists())
        self.assertFalse((self.desk.lanes_dir / "c").exists())

    def test_setup_check_lane_try_and_the_merge_check_get_the_lanes_env_inside_the_sandbox_only(self):
        from hansa import run
        value, out = "it's $HOME and \"more\"", self.tmp / "seen"
        out.mkdir()
        d, t1, t2 = self.two_lanes()
        s = self.desk.settings()
        step = lambda name: f'printf %s "$LANE_VAR" > {out}/{name}-$HANSA_TASK'
        s["lanes"]["b"].update(env={"LANE_VAR": value, "FAKE_HELLO": "c.txt", "TMPDIR": "/tmp"}, setup=step("setup"),
                               check=step("check"))
        self.assertEqual(self.desk.save_settings(s), [])
        calls = len(self.srt_calls(tries=True))
        patch, envs, _ = self.popens()
        with patch:
            t3 = self.desk.new_task("Add c.txt", lane="b")
            m = self.settle(d, t3)  # a task's setup and check
            self.assertEqual((m["state"], m["check"]["ok"]), ("done", True), m)
            self.hansa("merge", t1)
            self.hansa("merge", t3)  # the base has moved: the setup and the check again, for the merge
            self.assertEqual(self.settle_merge(d, t3)["state"], "merged")
            run.write_try(self.desk, "b", {"id": "y1", "phase": "queued", "asked": time.time()})  # hansa lane try
            end = time.time() + 20
            while run.read_try(self.desk, "b").get("phase") != "done" and time.time() < end:
                d.tick()
                time.sleep(0.1)
        self.assertTrue(run.read_try(self.desk, "b").get("ok"), run.read_try(self.desk, "b"))
        # inside the sandbox: each command saw the variable
        self.assertEqual({f.name: f.read_text() for f in out.iterdir()},
                         {f"setup-{t3}": value, f"check-{t3}": value, "setup-": value, "check-": value})
        ran = self.srt_calls(tries=True)[calls:]
        self.assertEqual(len([c for c in ran if c["argv"][-2:] != ["--", "true"]]), 6)  # 2 for each of the three
        for c in ran:  # srt itself: hansa's environment, the variable only in the command it is given to run
            self.assertNotIn("LANE_VAR", c["env"])
            self.assertNotEqual(c["env"].get("TMPDIR"), "/tmp")
            if c["argv"][-2:] != ["--", "true"]:
                self.assert_lane_project_denies(c)
                self.assertTrue(c["argv"][-1].startswith(f"exec /usr/bin/env {shlex.quote('LANE_VAR=' + value)} "
                                                         "FAKE_HELLO=c.txt /bin/sh -c "), c["argv"])
        self.assertTrue(envs)
        self.assertFalse([e for e in envs if "LANE_VAR" in e or "FAKE_HELLO" in e])  # nor the scripts around it

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------

    def test_hansa_commits_and_merges_only_on_the_branch_it_made_for_the_run(self):
        # commit at the run's end (outside the sandbox) does not move the base
        from hansa import run
        first = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(first["state"], "done", first)
        lane = self.desk.settings()["lanes"]["a"]
        for kind in ("task",):
            tid = self.desk.new_task("Make the badge bigger", lane="a")
            wt = run.prepare(self.desk, "a", lane, self.desk.meta(tid))[0]
            base = self.git_out("rev-parse", "main")
            self.desk.update(tid, state="running", lane="a", provider="claude", worktree=str(wt), session_id="sid-x",
                             model_asked="sonnet", branch=f"task/{tid}", base=base)
            own = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=wt))
            (own / "HEAD").write_text("ref: refs/heads/main\n")  # as though it could
            (wt / "left.txt").write_text("left uncommitted\n")
            m = run.finish(self.desk, tid, 0)
            self.assertEqual(self.git_out("rev-parse", "main"), base, kind)  # the base did not move
            self.assertEqual(m["state"], "failed", m)
            self.assertIn("HEAD now holds 'ref: refs/heads/main', not the task's branch", m["error"])
            self.assertEqual((own / "HEAD").read_text(), f"ref: refs/heads/task/{tid}\n")  # put right
            self.assertEqual(next((self.desk.state_dir / "runs" / tid).glob("worktree-git-*/found.HEAD")).read_text(),
                             "ref: refs/heads/main\n")
        # a merge hansa makes in a worktree (hansa retry --update) is refused the same way
        tid = self.desk.new_task("Once more")
        wt = run.prepare(self.desk, "a", lane, self.desk.meta(tid))[0]
        own = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=wt))
        (own / "HEAD").write_text("ref: refs/heads/main\n")
        base = self.git_out("rev-parse", "main")
        with self.assertRaisesRegex(RuntimeError, "HEAD now holds"):
            run.update_branch(self.desk, wt, tid, "main", first["head"])
        self.assertEqual(self.git_out("rev-parse", "main"), base)

    def test_a_worker_cannot_put_a_merge_into_hansas_commit(self):
        # a MERGE_HEAD a worker wrote would make hansa's commit a merge with a commit nobody reviewed as a parent
        from hansa import run
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(m["state"], "done", m)
        own = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=m["worktree"]))
        box = self.sandbox_of(json.loads(seen.read_text().splitlines()[-1]))
        for name in ("MERGE_HEAD", "MERGE_MODE", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
                     "sequencer"):  # workers and verifiers never merge: hansa does
            # on Linux a missing one is left off the list (the sandbox would put a device there, which git takes
            # for a merge under way): check_no_operation stops hansa's commit there instead, as below
            self.assertEqual(may_write(box, own / name), account.LINUX, name)
            self.assertFalse(os.path.lexists(own / name), name)  # and none is made: an empty one says a merge is on
        self.assertTrue(may_write(box, own / "index"))
        sh("git", "checkout", "-q", "-b", "side", "main", cwd=self.repo)
        (self.repo / "side.txt").write_text("nobody reviewed this\n")
        sh("git", "add", "side.txt", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "side", cwd=self.repo)
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        side = self.git_out("rev-parse", "side")
        lane = self.desk.settings()["lanes"]["a"]
        for kind in ("task", "verify"):
            tid = self.desk.new_task("Make the badge bigger", lane="a")
            wt = run.prepare(self.desk, "a", lane, self.desk.meta(tid))[0]
            base = self.git_out("rev-parse", "main")
            self.desk.update(tid, state="running", lane="a", provider="claude", worktree=str(wt), session_id="sid-x",
                             model_asked="sonnet", branch=f"task/{tid}", base=base,
                             **({"kind": "verify"} if kind == "verify" else {}))
            own = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=wt))
            (own / "MERGE_HEAD").write_text(side + "\n")
            (own / "MERGE_MODE").write_text("no-ff")
            (wt / "left.txt").write_text("left uncommitted\n")
            m = run.finish(self.desk, tid, 0)
            on_branch = subprocess.run(["git", "merge-base", "--is-ancestor", side, f"task/{tid}"], cwd=self.repo)
            self.assertNotEqual(on_branch.returncode, 0, kind)  # side is in no history of hansa's making
            self.assertEqual(m["state"], "failed", m)
            self.assertIn("MERGE_HEAD was made", m["error"])
            self.assertEqual(self.git_out("rev-parse", f"task/{tid}"), base)  # nothing committed or stashed
            self.assertFalse(os.path.lexists(own / "MERGE_HEAD"))  # set aside, kept in the run's folder
            self.assertEqual(next((self.desk.state_dir / "runs" / tid).glob("worktree-git-*/found.MERGE_HEAD"))
                             .read_text(), side + "\n")
        # nor into a merge hansa makes (retry --update), nor with a cherry-pick or a rebase under way
        for name in ("CHERRY_PICK_HEAD", "rebase-merge"):
            tid = self.desk.new_task("Once more")
            wt = run.prepare(self.desk, "a", lane, self.desk.meta(tid))[0]
            own = Path(self.git_out("rev-parse", "--absolute-git-dir", cwd=wt))
            if name == "rebase-merge":
                (own / name).mkdir()
            else:
                (own / name).write_text(side + "\n")
            with self.assertRaisesRegex(RuntimeError, f"{name} was made"):
                run.update_branch(self.desk, wt, tid, "main", side)
            self.assertEqual(self.git_out("rev-parse", f"task/{tid}"), self.git_out("rev-parse", "main"))  # no merge
            shutil.rmtree(own / name) if name == "rebase-merge" else (own / name).unlink()

    def test_lane_check_runs_after_the_worker_and_gates_the_merge(self):
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "test -f hello.txt && echo checked"
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        m = self.settle(d, self.desk.new_task("Add hello.txt"))
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True), m)
        self.assertIn("checked", m["check"]["tail"])
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = "echo not good; exit 3"
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.settle(d, self.desk.new_task("Add hello.txt again"))
        self.assertEqual((m["state"], m["check"]["ok"], m["check"]["exit"]), ("done", False, 3), m)
        self.assertEqual(m["check"]["tail"], ["not good"])  # the check's exit code, not the log reader's
        self.assertIn("not good", (self.desk.tasks_dir / m["id"] / "check.log").read_text())
        self.assertIn("FAILED (exit 3)", views.show_text(self.desk, m["id"]))
        self.assertIn("check FAILED", views.status_text(views.status(self.desk)))
        with self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "merge", m["id"]])
        main(["--desk", str(self.desk.root), "merge", m["id"], "--despite-check"])
        self.assertEqual(self.desk.meta(m["id"])["state"], "merged")

    def test_next_steps_for_a_merge_blocked_by_the_owners_uncommitted_changes(self):
        d, tid = self.merge_check_lane(check="true", merge_check="echo checked")
        self.hansa("merge", tid)
        d.tick()
        d.merge_procs[tid].wait(timeout=20)
        (self.repo / "README.md").write_text("the owner's uncommitted work\n")
        m = self.settle_merge(d, tid)
        self.assertIn("has uncommitted changes", m["merge_check_result"]["note"])
        for text in self.review_guidance(tid, self.events("merge_check_ended")[-1]):
            self.assertIn("merge could not be made", text)
            self.assertIn("uncommitted changes", text)
            self.assertNotIn("FAILED", text)
            nxt = text.split("next: ", 1)[1]
            for part in ("owner", "commits", "puts aside", f"hansa merge {tid}"):
                self.assertIn(part, nxt)
            self.assertNotIn("hansa retry", nxt)
            self.assertNotIn("--despite-check", nxt)
        (self.repo / "README.md").rename(self.repo / "owner-work-aside.txt")
        (self.repo / "README.md").write_text("demo\n")
        self.hansa("merge", tid)
        self.assertEqual(self.settle_merge(d, tid)["state"], "merged")
        # An override after the owner fixed the checkout also describes the earlier obstacle accurately.
        self.desk.update(tid, merge_check_result=m["merge_check_result"])
        shown = self.hansa("show", tid)
        self.assertIn("merged later", shown)
        self.assertNotIn("failed check", shown)

    def test_next_steps_for_a_merge_check_whose_setup_failed(self):
        d, tid = self.merge_check_lane(check="true")
        self.hansa("lane", "add", "m", "--like", "a")
        self.hansa("lane", "set", "m", "merge_lane", "true")
        self.hansa("lane", "set", "m", "merge_check", "echo merge checked")
        self.hansa("lane", "set", "m", "setup", "echo missing dependency; exit 3")
        self.hansa("merge", tid)
        m = self.settle_merge(d, tid)
        self.assertIn("setup failed", m["merge_check_result"]["note"])
        # A recheck records steps too: none ran when setup failed, whatever exit it left in the record.
        self.desk.update(tid, merge_check_result={**m["merge_check_result"], "steps": [
            {"what": "task check", "command": "true", "exit": 3, "ok": False},
            {"what": "merge check", "command": "echo merge checked", "exit": None, "ok": False}]})
        for text in self.review_guidance(tid, self.events("merge_check_ended")[-1]):
            self.assertIn("did not run", text)
            self.assertIn("setup failed", text)
            self.assertNotIn("FAILED", text)
            nxt = text.split("next: ", 1)[1]
            self.assertIn('hansa lane set m setup "<command>"', nxt)
            self.assertIn(f"hansa merge {tid}", nxt)
            self.assertNotIn("hansa retry", nxt)
            self.assertNotIn("--despite-check", nxt)
        self.hansa("lane", "set", "m", "setup", "true")
        self.hansa("merge", tid)
        self.assertEqual(self.settle_merge(d, tid)["state"], "merged")

    def test_next_steps_for_a_merge_check_conflict_with_or_without_a_note(self):
        d, first, second = self.two_lanes(check="true", names=("hello.txt", "hello.txt"))
        self.hansa("merge", first)
        self.hansa("merge", second)
        m = self.settle_merge(d, second)
        self.assertTrue(m["merge_check_result"]["conflict"])
        event = self.events("merge_check_ended")[-1]
        for note in (event["note"], ""):
            with self.subTest(note=note):
                self.desk.update(second, merge_check_result={**m["merge_check_result"], "note": note})
                for text in self.review_guidance(second, {**event, "note": note}):
                    self.assertIn("conflicts with main", text)
                    self.assertNotIn("the check failed", text)
                    nxt = text.split("next: ", 1)[1]
                    self.assertIn(f'hansa retry {second} --update "<how to settle the conflict>"', nxt)
                    self.assertIn("--fresh", nxt)
                    self.assertNotIn(f"hansa merge {second}", nxt)

    def test_next_steps_for_a_merge_check_timeout_name_its_execution_lane_and_limit(self):
        tid = self.done_with(check="true")
        self.hansa("lane", "add", "m", "--like", "a")
        self.hansa("lane", "set", "m", "merge_lane", "true")
        for setting in ("merge_timeout_min", "timeout_min"):
            with self.subTest(setting=setting):
                self.hansa("lane", "set", "m", "merge_timeout_min", "9" if setting == "merge_timeout_min" else "none")
                result = {"ok": False, "exit": 143, "note": "stopped at the lane's time ceiling", "lane": "m",
                          "command": "make check", "seconds": 540, "tail": [], "steps": [
                              {"what": "merge check", "command": "make check", "exit": 143, "ok": False}]}
                self.desk.update(tid, merge_check_result=result)
                for text in self.review_guidance(tid, {"event": "merge_check_ended", **result}):
                    self.assertIn("did not finish", text)
                    self.assertNotIn("FAILED", text)
                    nxt = text.split("next: ", 1)[1]
                    self.assertIn(f"hansa lane set m {setting} N", nxt)
                    self.assertIn(f"hansa merge {tid} --recheck", nxt)
                    self.assertNotIn("make the check pass", nxt)
                    self.assertIn(f'hansa retry {tid} "make the check finish: ..."', nxt)
                    self.assertLess(nxt.index("lane set"), nxt.index("--recheck"))
                    self.assertLess(nxt.index("--recheck"), nxt.index("hansa retry"))
                    self.assertNotIn("--despite-check", nxt)

    def test_retry_records_merged_allows_independent_followups(self):
        d = Dispatcher(self.desk)
        first = self.desk.new_task("Add hello.txt", lane="a")
        self.settle(d, first)
        self.hansa("merge", first)
        before = self.desk.meta(first)
        one = self.hansa("retry", first, "More work").split()[0]
        two = self.hansa("retry", first, "Other work").split()[0]
        self.assertNotEqual(one, two)
        self.assertEqual(self.desk.meta(first), before)
        for tid in (one, two):
            self.assertEqual(self.desk.meta(tid)["start_from"], before["head"])
            self.hansa("cancel", tid)
        self.assertEqual(self.desk.meta(first), before)

    def test_retry_records_merged_prerequisite_ignores_later_work(self):
        from hansa import after
        for state in ("queued", "cancelled", "closed"):
            with self.subTest(state=state):
                first = self.desk.new_task("Merged work", lane="a", state="merged")
                other = self.desk.new_task("Another prerequisite", lane="a", state="done")
                dependent = self.hansa("add", "Needs both", "--lane", "a", "--after", first,
                                       "--after", other).split()[0]
                follow = self.hansa("retry", first, "More on top").split()[0]
                if state == "cancelled":
                    self.hansa("cancel", follow)
                elif state == "closed":
                    self.desk.update(follow, state="done")
                    self.hansa("close", follow)
                self.desk.update(other, state="merged")
                self.assertEqual(after.pending(self.desk.meta(dependent), self.desk.tasks()), [])
                later = self.hansa("add", "Queued after the follow-up", "--lane", "a", "--after", first).split()[0]
                self.assertEqual(after.pending(self.desk.meta(later), self.desk.tasks()), [])
                # Exercise dispatch without starting the unrelated follow-up.
                with unittest.mock.patch("hansa.run.start") as start:
                    Dispatcher(self.desk).tick()
                self.assertIn(dependent, [c.args[1] for c in start.call_args_list])
                for tid in (dependent, later):
                    self.assertNotIn("HELD", self.hansa("show", tid))
                    self.hansa("cancel", tid)
                if state == "queued":
                    self.hansa("cancel", follow)

    def test_retry_lane_preserves_the_start_and_merges_for_plain_update_and_fresh(self):
        self.hansa("lane", "add", "b", "--like", "a")
        d = Dispatcher(self.desk)
        for target in ("b", "a", None):  # rows 1, 2, 7 and 8: the start is independent of the lane
            for mode in ((), ("--update",), ("--fresh",)):
                with self.subTest(lane=target, mode=mode):
                    m = self.settle(d, self.desk.new_task("Add hello.txt", lane="a"))
                    self.assertEqual(m["state"], "done", m)
                    vid = self.ended(m["id"], "done", "Previous report", "holds", "Verification report")
                    (self.repo / "README.md").write_text(f"base after {m['id']}\n")
                    sh("git", "add", "README.md", cwd=self.repo)
                    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "advance base",
                       cwd=self.repo)
                    tip = self.git_out("rev-parse", "main")
                    started = self.tmp / f"start-{m['id']}"
                    s = self.desk.settings()
                    s["lanes"][target or "a"]["setup"] = f"git rev-parse HEAD > {shlex.quote(str(started))}"
                    self.assertEqual(self.desk.save_settings(s), [])
                    out = self.hansa("retry", m["id"], *(('--lane', target) if target else ()), *mode, "carry on")
                    tid = out.split()[0]
                    queued = self.desk.meta(tid)
                    self.assertEqual((queued["lane"], queued["parent"]), (target or "a", m["id"]))
                    self.assertEqual("on lane b" in out, target == "b")
                    self.assertNotIn("on lane a", out)  # the old printed line for the own lane
                    self.assertEqual(self.desk.meta(m["id"])["state"], "replaced")
                    self.assertIn(f"{m['id']} was replaced by {tid}", self.desk.meta(vid)["closed"])
                    if mode == ("--fresh",):
                        self.assertNotIn("start_from", queued)
                    else:
                        self.assertEqual(queued["start_from"], m["head"])
                    follow = self.settle(d, tid)
                    self.assertEqual(follow["state"], "done", follow)
                    start = started.read_text().strip()
                    if mode == ("--update",):
                        for ancestor in (m["head"], tip):
                            sh("git", "merge-base", "--is-ancestor", ancestor, start, cwd=self.repo)
                        self.assertEqual(follow["base"], tip)
                    else:
                        self.assertEqual(start, tip if mode else m["head"])
                        self.assertEqual(follow["base"], tip if mode else m["base"])
                    self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))
                    self.assertEqual((self.repo / "hello.txt").read_text(), f"hello from {tid}\n")

    def test_retry_lane_refuses_another_repository_merge_lane_missing_lane_or_another_base(self):
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt", lane="a"))
        self.ended(m["id"], "done", "Earlier report", "holds", "Verification report")
        other = self.tmp / "other"
        sh("git", "clone", "-q", str(self.repo), str(other), cwd=self.tmp)
        self.hansa("lane", "add", "b", "--repo", str(other))
        self.hansa("lane", "add", "c", "--like", "a", "--merge-lane", "true")
        sh("git", "branch", "dev", cwd=self.repo)
        self.hansa("lane", "add", "d", "--like", "a", "--base", "dev")
        for lane, why in (("b", ("another repository", str(other), str(self.repo))),
                          ("c", ("merge lane",)), ("missing", ("no lane missing",)),
                          ("d", ("base branch", "dev", "main"))):
            for mode in ((), ("--fresh",), ("--update",)):
                with self.subTest(lane=lane, mode=mode):
                    self.assert_retry_lane_refused_unchanged(m["id"], ("--lane", lane, *mode), why)

    def test_a_cancel_landing_while_a_resume_is_prepared_prevents_the_resume(self):
        from hansa import run
        seen = self.tmp / "resumed.jsonl"
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://x"}
        s["lanes"]["a"]["providers"] = ["mimo"]
        s["lanes"]["a"]["env"] = {"FAKE_TRANSCRIPT": "bg-cmd", "FAKE_RESUMED": str(seen)}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-01")
        tid = self.desk.new_task("Fix the badge")
        real_sweep, cancelled = run.sweep, []

        def cancelled_meanwhile(desk, task):
            # The worker has ended, but resume has not yet rechecked the task under the desk lock.
            desk.update(task, cancel=True)
            cancelled.append(task)
            return real_sweep(desk, task)
        with unittest.mock.patch("hansa.run_workers.sweep", side_effect=cancelled_meanwhile):
            m = self.settle(Dispatcher(self.desk), tid)
        self.assertIn(tid, cancelled)
        self.assertEqual(m["state"], "cancelled", m)
        self.assertIsNone(m.get("resumed"))
        self.assertFalse(seen.exists())
        self.assertEqual(self.events("task_resumed"), [])

    def test_a_follow_up_with_update_goes_on_and_is_told_what_was_merged(self):
        from hansa import run
        tid = self.continued_parent()
        wt = self.desk.worktrees_dir / "a"  # the parent's work changes a file the base changes too
        (wt / "badge.txt").write_text("bold badge\n")
        sh("git", "add", "badge.txt", cwd=wt)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "badge", cwd=wt)
        self.desk.update(tid, head=self.git_out("rev-parse", "HEAD", cwd=wt))
        self.commit_in_repo("badge.txt", "plain badge\n")
        new, _ = self.follow_up(tid, "--update", "Keep the badge bold")
        m = self.settle(Dispatcher(self.desk), new)
        self.assertEqual(m["update_conflicts"], ["badge.txt"])
        [argv] = [a for a in self.calls_of() if "--fork-session" in a]
        self.assertEqual(argv[argv.index("--resume") + 1], self.desk.meta(tid)["session_id"])
        [seen] = self.calls_of("forked.jsonl")
        said = seen["prompt"]
        told = said[:said.index("Keep the badge bold")]  # before the task text
        for part in (f"task/{new}", "main", "badge.txt", "<<<<<<<", "committed what you had left",
                     self.desk.meta(tid)["head"][:12], m["worktree"]):
            self.assertIn(part, told)
        self.assertNotIn("nothing to commit", told)
        self.assertIn(f"conversation: continued that of task {tid}", views.show_text(self.desk, new))

    def test_verify_lane_cannot_be_merge_lane_or_hold_ordinary_work(self):
        self.merge_lane_for_checks()
        before = self.desk.settings_path.read_bytes()
        with self.assertRaises(SystemExit) as e:
            self.hansa("lane", "set", "m", "verify_for", "a")
        self.assertIn("lane m: a merge lane cannot be a verify lane", str(e.exception))
        self.assertEqual(self.desk.settings_path.read_bytes(), before)
        self.hansa("lane", "add", "v1", "--like", "a")
        tid = self.desk.new_task("ordinary work", lane="v1")
        before = self.desk.settings_path.read_bytes()
        for state in ("queued", "running"):
            self.desk.update(tid, state=state)
            with self.subTest(state=state), self.assertRaises(SystemExit) as e:
                self.hansa("lane", "set", "v1", "verify_for", "a")
            self.assertIn(f"lane v1: cannot become a verify lane while {tid} is queued or running there",
                          str(e.exception))
            self.assertEqual(self.desk.settings_path.read_bytes(), before)
        self.desk.update(tid, state="done")
        vid = self.desk.new_task("verification", lane="v1", kind="verify")
        for state in ("queued", "running"):
            self.desk.update(vid, state=state)
            self.hansa("lane", "set", "v1", "verify_for", "a")
            self.hansa("lane", "set", "v1", "verify_for", "none")

    def test_merge_lane_views_exclude_verify_lanes_from_served_lanes(self):
        self.hansa("lane", "add", "b", "--like", "a")
        self.add_verify_lane("v1", "a", "b")
        self.add_verify_lane("v2")
        self.merge_lane_for_checks()
        status = views.status(self.desk)
        lane = next(ln for ln in status["lanes"] if ln["name"] == "m")
        self.assertEqual(lane["merge_for"], ["a", "b"])
        for args in (("lane",), ("status",), ("explain", "lane", "m")):
            with self.subTest(args=args):
                out = self.hansa(*args)
                self.assertIn("merge lane for lanes a, b; takes no work", out)
                self.assertNotIn("merge lane for lanes a, b, v1", out)
                if args[0] == "explain":
                    self.assertIn("merge checks for lanes a, b:", out)

    def test_verify_runs_the_change_and_holds_the_merge(self):
        seen = self.tmp / "argv.jsonl"
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.settle(d, tid)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_VERDICT": "does not hold", "FAKE_SHOW_ARGV": str(seen)}
        s["lanes"]["a"]["check"] = "exit 1"  # a verification is never merged, so its branch is not checked
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertIn(f"then hansa verify {tid} (code or tests) or hansa merge {tid}", views.show_text(self.desk, tid))
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "verify", tid, "the file's contents"])
        vid = self.desk.meta(tid)["verify"]
        v = self.desk.meta(vid)
        self.assertEqual((v["kind"], v["parent"], v["start_from"]), ("verify", tid, self.desk.meta(tid)["head"]))
        with self.assertRaises(SystemExit):  # not while the verification runs
            main(["--desk", str(self.desk.root), "merge", tid])
        self.assertIn(f"next: wait for the verification: hansa wait {vid}", views.show_text(self.desk, tid))
        v = self.settle(d, vid)
        self.assertEqual((v["state"], v["verdict"], v.get("check")), ("done", "does not hold", None))
        self.assertEqual((v["commits"], v["files"]), (0, []))  # its scratch changes are set aside, not committed
        wt = Path(v["worktree"])
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=wt, capture_output=True,
                                        text=True).stdout, "")
        self.assertEqual(sh_out("git", "stash", "list", cwd=wt), "")
        self.assertEqual(v["scratch_ref"], f"refs/hansa/scratch/{vid}")
        argv = json.loads(seen.read_text().splitlines()[-1])
        self.assertIn("Bash(git checkout:*)", argv)
        self.assertNotIn("Bash(git stash:*)", argv[argv.index("--allowedTools"):])
        self.assertIn("checking another worker's finished task", argv[argv.index("--append-system-prompt") + 1])
        self.assertIn("2. Then run.", (self.desk.tasks_dir / vid / "task.md").read_text())
        st = views.status(self.desk)
        self.assertEqual([m["id"] for m in st["review"]], [tid])  # the verification is not up for review itself
        self.assertIn(f"verification {vid}: does not hold", views.status_text(st))
        self.assertIn(f"{vid}: does not hold", views.show_text(self.desk, tid))
        shown = views.show_text(self.desk, vid)
        self.assertIn(f"more lines; the whole text: hansa show {vid} --full", shown)
        self.assertNotIn("2. Then run.", shown)  # hansa's instructions to the worker are not reprinted
        self.assertNotIn(f"## Task {tid} as it was given", shown)
        report = (self.desk.tasks_dir / vid / "result.md").read_text().strip()
        only = io.StringIO()
        with contextlib.redirect_stdout(only):
            main(["--desk", str(self.desk.root), "show", vid, "--report"])
        self.assertEqual(only.getvalue().strip(), f"verdict: does not hold\n\n{report}")
        self.assertNotIn(str(self.desk.tasks_dir), views.show_text(self.desk, vid))
        for args in (["merge", vid], ["merge", tid]):  # never merged itself; "does not hold" holds the task
            with self.assertRaises(SystemExit):
                main(["--desk", str(self.desk.root), *args])
        with contextlib.redirect_stdout(io.StringIO()):
            main(["--desk", str(self.desk.root), "merge", tid, "--despite-check"])
        self.assertEqual((self.desk.meta(tid)["state"], self.desk.meta(vid)["state"]), ("merged", "done"))
        shown = views.show_text(self.desk, vid)  # kept as it ended, with a plain line about the merge
        self.assertIn(f"{vid} · done · ", shown)
        self.assertIn("verdict: does not hold", shown)
        self.assertIn(f"\nclosed: {tid} was merged\n", shown)
        self.assertNotIn("error:", shown)
        self.assertNotIn("next:", shown)  # nothing left to do with it
        self.assertNotIn(vid, [m["id"] for m in views.status(self.desk)["review"]])

    def test_existing_verdicts_keep_their_record_display_and_merge_behaviour(self):
        for i, verdict in enumerate(("holds", "does not hold", "unsure")):
            with self.subTest(verdict=verdict):
                _, tid, vid = self.task_with_verdict(verdict, f"change{i}.py")
                self.assertEqual(self.desk.meta(vid)["verdict"], verdict)
                self.assertIn(f"{vid}: {verdict}", self.hansa("show", tid))
                self.assertIn(f"verdict: {verdict}\n", self.hansa("show", vid))
                if verdict == "does not hold":
                    self.assertIn("nothing was merged", self.refused("merge", tid))
                    self.hansa("close", tid)
                else:
                    shown = self.hansa("show", tid)
                    next_step = f"hansa merge {tid}" if verdict == "holds" else f"hansa show {vid} --report"
                    self.assertIn(f"next: {next_step}", shown)
                    if verdict == "unsure":
                        self.assertIn(f"hansa merge {tid}", shown)
                        self.assertNotIn("--despite-check", shown)
                    self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))

    def test_merge_says_when_nothing_verified_a_change_to_more_than_text(self):
        d = Dispatcher(self.desk)

        def done(name, text="Add a file"):
            s = self.desk.settings()
            s["lanes"]["a"]["env"] = {"FAKE_HELLO": name, "FAKE_VERDICT": "holds"}
            self.assertEqual(self.desk.save_settings(s), [])
            return self.settle(d, self.desk.new_task(text))["id"]

        def verified(tid):
            self.hansa("verify", tid)
            self.assertEqual(self.settle(d, self.desk.meta(tid)["verify"])["verdict"], "holds")
            return self.desk.meta(tid)["verify"]

        t1 = done("a.py")
        verified(t1)
        out = self.hansa("merge", t1)
        self.assertIn(f"{t1} merged into main", out)
        self.assertNotIn("note:", out)
        t2 = done("b.py")
        out = self.hansa("merge", t2)
        self.assertIn(f"{t2} merged into main", out)  # merged all the same
        self.assertIn(f"note: nothing verified this change: {t2} changed b.py, and no verification of it holds", out)
        self.assertEqual(self.desk.meta(t2)["state"], "merged")
        t3 = done("c.py")
        v3 = verified(t3)
        self.hansa("retry", t3, "more")
        t4 = self.desk.meta(t3)["replaced_by"]
        self.assertEqual(self.settle(d, t4)["files"], ["c.py"])
        out = self.hansa("merge", t4)
        self.assertIn(f"{t4} merged into main", out)
        self.assertIn(f"note: {t4} changed c.py, and no verification of {t4} held; {v3} verified {t3}, the earlier "
                      f"task it retries, not this one", out)
        t5 = done("d.py")
        self.hansa("retry", t5, "more")
        t6 = self.desk.meta(t5)["replaced_by"]
        self.settle(d, t6)
        self.assertIn(f"neither it nor {t5}, the earlier task it retries, has a verification that holds",
                      self.hansa("merge", t6))
        t8 = done("e.py")  # verified; retried twice: the verification of the first attempt still counts, named
        v8 = verified(t8)
        self.hansa("retry", t8, "more")
        t9 = self.desk.meta(t8)["replaced_by"]
        self.settle(d, t9)
        self.hansa("retry", t9, "more again")
        t10 = self.desk.meta(t9)["replaced_by"]
        self.settle(d, t10)
        out = self.hansa("merge", t10)
        self.assertIn(f"{t10} merged into main", out)
        self.assertIn(f"note: {t10} changed e.py, and no verification of {t10} held; {v8} verified {t8}, an earlier "
                      f"task of this change, not this one: what came after that verification (a conflict settled, "
                      f"code changed) is not the code it checked", out)
        self.assertNotIn("nothing verified", out)
        t11 = done("f.py")  # retried twice, never verified: every attempt is named
        self.hansa("retry", t11, "more")
        t12 = self.desk.meta(t11)["replaced_by"]
        self.settle(d, t12)
        self.hansa("retry", t12, "more again")
        t13 = self.desk.meta(t12)["replaced_by"]
        self.settle(d, t13)
        self.assertIn(f"nothing verified this change: {t13} changed f.py, and neither it nor any earlier task it "
                      f"retries ({t12}, {t11}) has a verification that holds", self.hansa("merge", t13))
        t7 = done("guide.md")
        out = self.hansa("merge", t7)
        self.assertIn(f"{t7} merged into main", out)
        self.assertNotIn("note:", out)  # only text: nothing to verify

    def test_a_follow_up_of_a_round_that_did_not_hold_is_not_merged_until_a_verification_holds(self):
        d = Dispatcher(self.desk)

        def done(name):
            s = self.desk.settings()
            s["lanes"]["a"]["env"] = {"FAKE_HELLO": name, "FAKE_VERDICT": "holds"}
            self.assertEqual(self.desk.save_settings(s), [])
            return self.settle(d, self.desk.new_task(f"Add {name}"))["id"]

        def judged(tid, verdict):  # a finished verification of tid with this verdict
            v = self.desk.new_task("Run it", kind="verify", parent=tid)
            self.desk.update(v, state="done", verdict=verdict)
            self.desk.update(tid, verify=v)
            return v

        def retried(tid, *flags):
            self.hansa("retry", tid, *flags, "more")
            new = self.desk.meta(tid)["replaced_by"]
            self.settle(d, new)
            return new

        def refused(tid):
            before = (self.desk.meta(tid), len(self.events("task_merged")))
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "merge", tid])
            self.assertEqual((self.desk.meta(tid), len(self.events("task_merged"))), before)  # nothing changed
            return str(e.exception.code)

        t1 = done("a.py")  # did not hold; its follow-up has no verification of its own: refused
        v1 = judged(t1, "does not hold")
        t2 = retried(t1)
        said = refused(t2)
        self.assertIn(f"no verification of {t2} holds", said)
        self.assertIn(f"{v1}, the latest verification of an earlier round of this change, found that {t1}, the "
                      f"earlier task it retries, does not hold; nothing was merged", said)
        self.assertIn(f"hansa verify {t2}", said)
        self.assertIn(f"hansa merge {t2} --despite-check", said)
        shown = views.show_text(self.desk, t2)
        self.assertIn(f"next: hansa verify {t2} ({v1} found that {t1}", shown)
        self.assertIn(f"hansa merge {t2} --despite-check", shown)
        judged(t2, "unsure")  # its own verification could not tell: still refused
        refused(t2)
        v2 = judged(t2, "holds")  # its own verification holds: merged, as for any task
        out = self.hansa("merge", t2)
        self.assertIn(f"{t2} merged into main", out)
        self.assertNotIn("note:", out)
        self.assertTrue(v2)

        t3 = done("b.py")  # two rounds back: the nearest verdict along the chain is the one that counts
        v3 = judged(t3, "does not hold")
        t4 = retried(t3)
        t5 = retried(t4)
        # A sparse middle round still connects the follow-up to the older verdict.
        path = self.desk.tasks_dir / t4 / "meta.json"
        record = self.desk.meta(t4)
        write_json(path, {"id": t4, "parent": t3})
        from hansa.run import rounds_of
        self.assertEqual([r["id"] for r in rounds_of(self.desk, self.desk.meta(t5))], [t3, t4, t5])
        self.assertIn(f"{v3}, the latest verification of an earlier round of this change, found that {t3}, an "
                      f"earlier task of this change, does not hold", refused(t5))
        write_json(path, record)
        out = self.hansa("merge", t5, "--despite-check")  # past it, as past the task's own "does not hold"
        self.assertIn(f"{t5} merged into main", out)
        self.assertIn(f"note: {t5} changed b.py, and no verification of {t5} held; {v3} verified {t3}", out)
        self.assertTrue(self.events("task_merged")[-1].get("despite_check"))

        t6 = done("c.py")  # the earlier round was unsure: the note, and merged
        v6 = judged(t6, "unsure")
        t7 = retried(t6)
        out = self.hansa("merge", t7)
        self.assertIn(f"{t7} merged into main", out)
        self.assertIn(f"{v6} verified {t6}, the earlier task it retries, and could not tell whether it holds", out)

        t8 = done("d.py")  # did not hold, then a later round held: what came after that one gets the note
        judged(t8, "does not hold")
        t9 = retried(t8)
        v9 = judged(t9, "holds")
        t10 = retried(t9)
        self.assertNotIn("an earlier round of this change, does not hold", views.show_text(self.desk, t10))
        out = self.hansa("merge", t10)
        self.assertIn(f"{t10} merged into main", out)
        self.assertIn(f"{v9} verified {t9}, the earlier task it retries, not this one", out)

        for flag in ("--fresh", "--update"):  # a follow-up started over or brought up to date: the same rule
            t = done(f"e{flag[2:]}.py")
            v = judged(t, "does not hold")
            follow = retried(t, flag)
            self.assertIn(f"{v}, the latest verification of an earlier round of this change, found that {t}",
                          refused(follow))

        t11 = done("f.py")  # its own verification is running: held for that, as now
        judged(t11, "does not hold")
        t12 = retried(t11)
        running = self.desk.new_task("Run it", kind="verify", parent=t12)
        self.desk.update(running, state="running")
        self.desk.update(t12, verify=running)
        self.assertIn(f"{running} is still verifying {t12}; nothing was merged", refused(t12))
        self.desk.update(running, state="done", verdict="does not hold")
        self.desk.update(t12, state="merging", merge_check={"phase": "queued", "queued": time.time(), "moves": 0,
                                                            "plain": True})
        self.assertEqual(self.settle_merge(d, t12)["state"], "merged")  # one already waiting: decided at hansa merge

    def test_a_merge_through_a_merge_check_says_when_nothing_verified_it(self):
        d, t1, t2 = self.two_lanes(check="true", names=("a.py", "b.py"))
        s = self.desk.settings()
        s["lanes"]["a"]["env"]["FAKE_VERDICT"] = "holds"
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("verify", t1)
        self.assertEqual(self.settle(d, self.desk.meta(t1)["verify"])["verdict"], "holds")
        out = self.hansa("merge", t1, "--recheck")  # verified: nothing to say
        self.assertIn(f"{t1} is not merged yet", out)
        self.assertNotIn("note:", out)
        self.assertEqual(self.settle_merge(d, t1)["state"], "merged")
        out = self.hansa("merge", t2)  # main moved: a merge check, and nothing verified it
        self.assertIn(f"{t2} is not merged yet: main has", out)
        self.assertIn(f"note: nothing verified this change: {t2} changed b.py, and no verification of it holds", out)
        self.assertIn("this is a note, not a stop", out)
        self.assertEqual(self.settle_merge(d, t2)["state"], "merged")
        heard = {x["key"][1]: x["line"] for x in notify.items_for(self.desk, self.events("task_merged"),
                                                                   {"key": "k", "session": None})}
        self.assertNotIn("note:", heard[t1])
        self.assertIn(f"after its merge check passed: Add b.py · note: nothing verified this change: {t2} changed "
                      f"b.py", heard[t2])
        self.assertNotIn("note:", views.show_text(self.desk, t1))
        self.assertIn(f"note: nothing verified this change: {t2} changed b.py", views.show_text(self.desk, t2))

    def test_add_after_show_meaning_names_pending_merges(self):
        first = self.desk.new_task("Earlier change", lane="a")
        tid = self.hansa("add", "Needs earlier change", "--lane", "a", "--after", first).split()[0]
        for state in ("queued", "running", "done", "merging"):
            with self.subTest(state=state):
                self.desk.update(first, state=state)
                shown = self.hansa("show", tid)
                meaning = next(line[len("meaning: "):] for line in shown.splitlines()
                               if line.startswith("meaning: "))
                for word in (first, "to be merged", "main"):
                    self.assertIn(word, meaning)
                self.assertNotIn("free lane", meaning)
                self.assertIn(meaning, self.hansa("status"))
                self.assertIn("waits: " + meaning, shown)
        self.desk.update(first, state="merged")
        shown = self.hansa("show", tid)
        meaning = next(line for line in shown.splitlines() if line.startswith("meaning: "))
        self.assertIn("free lane", meaning)
        self.assertNotIn(first, meaning)

    def test_add_after_merge_starts_from_merged_base(self):
        d = Dispatcher(self.desk)
        prerequisite = self.desk.new_task("Add hello.txt", lane="a")
        tid = self.hansa("add", "Build on hello", "--lane", "a", "--after", prerequisite).split()[0]
        first = self.settle(d, prerequisite)
        self.assertEqual(first["state"], "done")
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.hansa("merge", prerequisite)
        merge = self.desk.meta(prerequisite)["merge_commit"]
        m = self.settle(d, tid)
        self.assertEqual(m["state"], "done")
        self.assertEqual(m["base"], merge)
        self.assertEqual(self.git_out("show", f"{m['base']}:hello.txt"), f"hello from {prerequisite}")

    def test_add_after_multiple_prerequisites_wait_only_for_unmerged(self):
        one = self.desk.new_task("First", lane="a")
        two = self.desk.new_task("Second", lane="a")
        for tid in (one, two):
            self.desk.update(tid, state="done")
        tid = self.hansa("add", "Needs both", "--lane", "a", "--after", one, "--after", two,
                         "--after", one).split()[0]
        self.assertEqual(self.desk.meta(tid)["after"], [one, two])
        self.desk.update(one, state="merged")
        d = Dispatcher(self.desk)
        with unittest.mock.patch("hansa.run.start", return_value=None) as start:
            d.tick()
            start.assert_not_called()
            row = next(m for m in views.status(self.desk)["queued"] if m["id"] == tid)
            self.assertNotIn(one, row["waiting"])
            self.assertIn(two, row["waiting"])
            self.desk.update(two, state="merged")
            d.tick()
            self.assertEqual([c.args[1] for c in start.call_args_list], [tid])

    def test_add_after_already_merged_and_without_after_dispatch_normally(self):
        first = self.desk.new_task("Earlier", lane="a")
        self.desk.update(first, state="merged")
        for options in (("--after", first), ()):
            with self.subTest(options=options):
                tid = self.hansa("add", "Ready", "--lane", "a", *options).split()[0]
                self.assertNotIn("waiting for " + first, self.hansa("show", tid))
                self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
                if not options:
                    self.assertNotIn("after", self.desk.meta(tid))

    def test_waiting_own_lane_merge_slot_in_status_and_reply(self):
        self.hansa("lane", "add", "b", "--like", "a")
        tid = self.desk.new_task("Add hello.txt", lane="a")
        self.assertEqual(self.settle(Dispatcher(self.desk), tid)["state"], "done")
        self.hansa("lane", "set", "a", "merge_check", "true")
        running = self.desk.new_task("Other work", lane="b")
        self.desk.change(running, lambda m: {"state": "running", "started": now()})
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        reply = self.hansa("merge", tid)
        for text in (reply, self.hansa("status"), self.hansa("show", tid)):
            self.assertIn("waits for a free concurrency slot", text)
            self.assertNotIn("within seconds", text)
        self.desk.change(running, lambda m: {"state": "done"})
        self.assertNotIn("free concurrency slot", self.hansa("status"))

    def test_work_history_separates_finish_and_merge_periods(self):
        boundary = time.time() - 86400
        tid = self.desk.new_task("Merge later")
        self.desk.update(tid, state="merged", finished=boundary - 86400, merged=boundary + 86400 - 60)
        write_json(self.desk.state_dir / "releases.json", [
            {"id": 1, "state": "done", "asked": boundary - 86400, "ended": boundary + 60}])
        work = cost.report(self.desk, since=boundary)["work"]
        self.assertEqual((work["finished"], work["merged"]), (0, 1))
        self.assertEqual((work["releases_asked"], work["releases_out"]), (0, 1))
        whole = cost.report(self.desk, None)["work"]
        self.assertEqual((whole["finished"], whole["merged"]), (1, 1))
        self.assertEqual((whole["releases_asked"], whole["releases_out"]), (1, 1))

    def test_work_history_first_try_merges_usd_per_merge_and_verdict_share(self):
        ended = time.time() - 60
        for i in range(3):
            tid = self.desk.new_task(f"Done in one try {i}")
            self.desk.update(tid, state="merged", finished=ended, merged=ended, provider="claude",
                             usage={"claude-opus-5": {"in": 100000}})
        original = self.desk.new_task("Sent back twice")
        self.desk.update(original, state="done", finished=ended)
        self.hansa("retry", original, "--fresh", "Do it again")
        [followup] = [m for m in self.desk.tasks() if m.get("parent") == original]
        self.desk.update(followup["id"], state="done", finished=ended)
        self.hansa("retry", followup["id"], "--fresh", "And once more")
        [second] = [m for m in self.desk.tasks() if m.get("parent") == followup["id"]]
        self.desk.update(second["id"], state="merged", finished=ended, merged=ended, provider="claude",
                         usage={"claude-opus-5": {"in": 100000}})
        for verdict in ("holds", "holds, with notes", "holds", "does not hold"):
            vid = self.desk.new_task("Check the work", kind="verify")
            self.desk.update(vid, state="done", finished=ended, verdict=verdict)
        work = cost.report(self.desk)["work"]
        # 4 merged, one of them the second retry: a retry of a retry is sent back once, not twice
        self.assertEqual((work["merged"], work["merged_first_try"]), (4, 3))
        self.assertAlmostEqual(work["usd_per_merged"], 0.5)  # US$2.00 over 4 merges
        self.assertEqual((work["held"], work["did_not_hold"], work["unsure"], work["verdicts"]), (3, 1, 0, 4))

    def test_work_history_new_figures_follow_the_period_and_are_none_without_merges(self):
        boundary = time.time() - 86400
        old = self.desk.new_task("Merged before the period")
        self.desk.update(old, state="merged", finished=boundary - 60, merged=boundary - 60, provider="claude",
                         usage={"claude-opus-5": {"in": 1000000}})
        new = self.desk.new_task("Merged inside the period")
        self.desk.update(new, state="merged", finished=boundary + 60, merged=boundary + 60, provider="claude",
                         usage={"claude-opus-5": {"in": 2000000}})
        for finished, verdict in ((boundary - 60, "holds"), (boundary + 60, "does not hold")):
            vid = self.desk.new_task("Check the work", kind="verify")
            self.desk.update(vid, state="done", finished=finished, verdict=verdict)
        recent = cost.report(self.desk, since=boundary)["work"]
        self.assertEqual((recent["merged"], recent["merged_first_try"], recent["verdicts"]), (1, 1, 1))
        self.assertAlmostEqual(recent["usd_per_merged"], 10.0)  # US$10.00 in the period over its 1 merge
        self.assertEqual((recent["held"], recent["did_not_hold"]), (0, 1))
        whole = cost.report(self.desk, None)["work"]
        self.assertEqual((whole["merged"], whole["merged_first_try"], whole["verdicts"]), (2, 2, 2))
        self.assertAlmostEqual(whole["usd_per_merged"], 7.5)  # US$15.00 over both merges
        self.assertEqual((whole["held"], whole["did_not_hold"]), (1, 1))
        blank = cost.report(self.desk, since=boundary + 120)["work"]
        self.assertEqual((blank["merged"], blank["merged_first_try"], blank["verdicts"]), (0, 0, 0))
        self.assertIsNone(blank["usd_per_merged"])

    def test_work_history_lines_use_only_merged_tasks_saved_stats_and_followups_once(self):
        ended = time.time() - 60
        original = self.desk.new_task("Original work")
        self.desk.update(original, state="done", finished=ended,
                         stat=" 1 file changed, 900 insertions(+), 700 deletions(-)")
        self.hansa("retry", original, "--fresh", "Follow up")
        [followup] = [m for m in self.desk.tasks() if m["id"] != original]
        self.desk.update(followup["id"], state="merged", finished=ended, merged=ended,
                         stat=" 2 files changed, 12 insertions(+), 3 deletions(-)")
        missing = self.desk.new_task("No size recorded")
        self.desk.update(missing, state="merged", finished=ended, merged=ended)
        old = self.desk.new_task("Merged before this period")
        self.desk.update(old, state="merged", finished=1, merged=1, stat="1 file changed, 8 deletions(-)")
        with unittest.mock.patch("hansa.run.git", side_effect=AssertionError("must not read git")) as git, \
                unittest.mock.patch("hansa.run_checks.git", git), \
                unittest.mock.patch("hansa.run_worktrees.git", git):
            recent = cost.report(self.desk)["work"]
            whole = cost.report(self.desk, None)["work"]
        self.assertEqual([recent[k] for k in ("merged", "lines_added", "lines_removed", "lines_omitted")], [2, 12, 3, 1])
        self.assertEqual([whole[k] for k in ("merged", "lines_added", "lines_removed", "lines_omitted")], [3, 12, 11, 1])

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_merge_check_waits_for_memory_then_runs(self):
        d, t1, t2 = self.two_lanes(check="test -f README.md")
        self.hansa("merge", t1)
        self.memory_available = 10 ** 9
        d.tick()
        self.hansa("merge", t2)
        for _ in range(3):
            d.tick()
        m = self.desk.meta(t2)
        self.assertEqual((m["state"], m["merge_check"]["phase"]), ("merging", "queued"))
        self.assertIn("waits for memory", self.hansa("status"))
        self.memory_available = 3 * 10 ** 9
        m = self.settle_merge(d, t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("merged", True))

    def test_a_merge_check_asked_while_the_disk_is_low_waits_and_runs_once_there_is_space(self):
        d, t1, t2 = self.two_lanes(check="test -f README.md")
        self.hansa("merge", t1)
        self.free = 2 * 10 ** 9
        d.tick()
        self.hansa("merge", t2)  # main moved: a merge check, which hansa serve starts
        for _ in range(3):
            d.tick()
        m = self.desk.meta(t2)
        self.assertEqual((m["state"], m["merge_check"]["phase"]), ("merging", "queued"))
        self.assertIn("merge check queued", views.show_text(self.desk, t2))
        self.assertIn("hansa serve starts nothing new while free space is under the floor",
                      views.status_text(views.status(self.desk)))
        self.free = 500 * 10 ** 9
        m = self.settle_merge(d, t2)
        self.assertEqual((m["state"], m["merge_check_result"]["ok"]), ("merged", True), m)

    def test_daily_trim_keeps_the_head_and_tail_of_merged_tasks_passed_logs_at_once(self):
        from hansa import disk
        at = time.time()
        tid = self.desk.new_task("Merged build", state="merged", merged=at - 60, setup_exit=0,
                                 check={"ok": True}, merge_check_result={"ok": True})
        folder = self.desk.tasks_dir / tid
        big = b"build output\n" * 60000
        passed = ("setup.log", "check.log", "merge-check.log", "merge-setup.log")
        for name in (*disk.TRIMMED, "result.md", "run.json", "other.log"):
            (folder / name).write_bytes(big)
        before = self.desk.meta(tid)
        events = self.desk.events_path.read_bytes()
        task = (folder / "task.md").read_bytes()
        Dispatcher(self.desk).tick()  # the same daily trim used by serve
        for name in (*disk.TRIMMED, "result.md", "run.json", "other.log"):
            data = (folder / name).read_bytes()
            if name not in passed:
                self.assertEqual(data, big, name)
                continue
            head, marker, rest = data.partition(b"[hansa trimmed this log on ")
            cut, tail = rest.split(b"\n", 1)
            self.assertEqual(head, big[:big.rfind(b"\n", 0, disk.TRIM_HEAD) + 1], name)
            expected_tail = big[-disk.TRIM_KEEP:]
            self.assertEqual(tail, expected_tail[expected_tail.find(b"\n") + 1:], name)
            self.assertRegex((marker + cut).decode(), rf"^\[hansa trimmed this log on .*: cut "
                            rf"{len(big) - len(head) - len(tail):,} bytes\]$")
        after = self.desk.meta(tid)
        self.assertEqual(after.pop("trimmed").keys(), set(passed))
        self.assertEqual(after, before)  # only the trim record changes
        self.assertEqual((folder / "task.md").read_bytes(), task)
        self.assertTrue(self.desk.events_path.read_bytes().startswith(events))
        [e] = self.events("logs_trimmed")
        self.assertEqual((e["tasks"], e["files"]), ([tid], len(passed)))
        for option in ("--check-log", "--merge-check-log"):
            with self.subTest(option=option):
                header = self.hansa_out("show", tid, option).split("\n", 1)[0]
                self.assertTrue(header.startswith(f"the cut output of {tid}'s "))

    def test_daily_trim_cuts_merge_setup_at_once_only_when_the_merge_check_passed(self):
        from hansa import disk
        at = time.time()
        big = b"merge setup output\n" * 60000
        for ok in (True, False):
            with self.subTest(merge_check_passed=ok):
                tid = self.desk.new_task("Merged build", state="merged", merged=at - 60, setup_exit=0,
                                         merge_check_result={"ok": ok})
                log = self.desk.tasks_dir / tid / "merge-setup.log"
                log.write_bytes(big)
                self.assertEqual(disk.trim(self.desk, at), [(tid, "merge-setup.log", len(big))] if ok else [])
                if ok:
                    self.assertIn(b"[hansa trimmed this log on ", log.read_bytes())
                    self.assertIn("merge-setup.log", self.desk.meta(tid)["trimmed"])
                else:
                    self.assertEqual(log.read_bytes(), big)

    def test_daily_trim_leaves_a_merged_tasks_failed_logs_whole_until_30_days(self):
        from hansa import disk
        at = time.time()
        tid = self.desk.new_task("Merged despite failures", state="merged", merged=at - 60, setup_exit=1,
                                 check={"ok": False}, merge_check_result={"ok": False})
        folder = self.desk.tasks_dir / tid
        big = b"failed build\n" * 60000
        for name in ("setup.log", "check.log", "merge-check.log", "merge-setup.log"):
            (folder / name).write_bytes(big)
        self.assertEqual(disk.trim(self.desk, at), [])
        for name in ("setup.log", "check.log", "merge-check.log", "merge-setup.log"):
            self.assertEqual((folder / name).read_bytes(), big)
        self.assertEqual(len(disk.trim(self.desk, at + 31 * 86400)), 4)
        for name in ("setup.log", "check.log", "merge-check.log", "merge-setup.log"):
            header, tail = (folder / name).read_bytes().split(b"\n", 1)
            self.assertTrue(header.startswith(b"[hansa trimmed"))
            self.assertLessEqual(len(tail), disk.TRIM_KEEP)
            self.assertTrue(big.endswith(tail))

    def test_trimmed_done_logs_are_not_read_by_verify_merge_retry_or_show_report(self):
        from hansa import disk
        s = self.desk.settings()
        s["lanes"]["a"].update(setup="true", check="true", env={"FAKE_VERDICT": "holds"})
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        m = self.settle(d, self.desk.new_task("Add hello.txt"))
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True))
        tid, at = m["id"], time.time()
        folder = self.desk.tasks_dir / tid
        report = (folder / "result.md").read_text().strip()
        self.desk.update(tid, finished=at - 31 * 86400)
        for name in disk.TRIMMED:
            (folder / name).write_bytes(b"build output\n" * 60000)
        self.assertEqual(len(disk.trim(self.desk, at)), len(disk.TRIMMED))
        opened = Path.open

        def no_log_reads(path, mode="r", *args, **kwargs):
            if path.parent == folder and path.name in disk.TRIMMED and ("r" in mode or "+" in mode):
                self.fail(f"a decision read a trimmed log: {path.name}")
            return opened(path, mode, *args, **kwargs)

        with unittest.mock.patch.object(Path, "open", no_log_reads):
            self.assertEqual(self.hansa("show", tid, "--report").strip(), report)
            self.hansa("verify", tid)
            vid = self.desk.meta(tid)["verify"]
            self.assertEqual(self.settle(d, vid)["verdict"], "holds")
            self.hansa("merge", tid)
            self.assertEqual(self.desk.meta(tid)["state"], "merged")
            follow = self.hansa("retry", tid, "Continue the work").split()[0]
            self.assertEqual(self.desk.meta(follow)["state"], "queued")
            self.assertIn(report, (self.desk.tasks_dir / follow / "task.md").read_text())

    def test_after_merge_hold_whose_cause_went_away_starts_as_status_says(self):
        """A tick lapses (an outside file the command names changes, or where it sends), the scheduler holds and
        says so once; while the cause stays, each look tells no more and asks nothing; once it is put back as it
        was, status, the page and the scheduler agree that it starts, and the scheduler asks."""
        from hansa import desk as desk_module, release
        for cause in ("outside file", "destination"):
            with self.subTest(cause=cause):
                c = type(self)(self._testMethodName)
                c.setUp()
                d = None
                try:
                    script = c.tmp / "check.sh"
                    script.write_text("echo checked\n")
                    if cause == "destination":
                        c.add_release_remote("origin")
                        other = c.other_server()
                    c.hansa("lane", "target", "a", "linux", "sh " + shlex.quote(str(script)), "--after-merge", "1")
                    c.tick_targets("linux")
                    c.recorded_after_merge(time.time() - 120)
                    d = Dispatcher(c.desk)

                    def said():  # the hold or start as each output path gives it
                        return [c.hansa("status"), views.status(c.desk)["after_merge_waiting"][0]["what"]]

                    def notices():
                        return len(c.events("release_after_merge_waits"))

                    if cause == "outside file":
                        script.write_text("echo checked # changed after the tick\n")
                    else:
                        c.git_out("remote", "set-url", "origin", str(other))
                    for text in said():
                        c.assertIn("tick no longer counts", text)
                    d.tick()
                    c.assertEqual(release.releases(c.desk), [])
                    c.assertEqual(notices(), 1)
                    # The cause stays: each look reads the tick again, but asks nothing, scans nothing, tells nothing.
                    with unittest.mock.patch.object(release, "ask", wraps=release.ask) as asks, \
                            unittest.mock.patch.object(release, "git", side_effect=AssertionError("held git")), \
                            unittest.mock.patch.object(release, "_git_bytes", side_effect=AssertionError("held scan")), \
                            unittest.mock.patch.object(release.outside, "inspect",
                                                      wraps=release.outside.inspect) as looked, \
                            unittest.mock.patch.object(desk_module, "plain_git", wraps=desk_module.plain_git) as gits:
                        for _ in range(3):
                            d.tick()
                        c.assertEqual(asks.call_count, 0)
                        c.assertEqual(looked.call_count, 3)  # one look at the tick per round
                        c.assertEqual(gits.call_count, 3 * (2 + (cause == "destination")))  # push_record's reads
                    c.assertEqual(notices(), 1)
                    c.assertEqual(release.releases(c.desk), [])
                    if cause == "outside file":
                        script.write_text("echo checked\n")  # put back exactly as the tick saw it
                    else:
                        c.git_out("remote", "set-url", "origin", str(c.tmp / "origin.git"))
                    for text in said():
                        c.assertIn("starts when the server next looks", text)
                    d.tick()
                    [r] = release.releases(c.desk)
                    c.assertEqual((r["by"], r["lane"], r["target"]), ("hansa", "a", "linux"))
                    c.assertTrue(r["after_merge"])
                    c.assertEqual(len(c.events("release_asked")), 1)
                    c.assertEqual(notices(), 1)
                    c.assertEqual(c.settle_release(d, r["id"], timeout=30)["state"], "done")
                finally:
                    c.doCleanups()
                    if d:
                        for proc in d.release_procs.values():
                            proc.wait(timeout=30)

    def test_after_merge_waiting_direct_hold(self):
        from hansa import release
        self.hansa("lane", "target", "a", "linux", "true", "--after-merge", "1")
        self.tick_targets("linux")
        self.recorded_after_merge(time.time() - 120)
        self.assertTrue(self.page_save(lambda s: s.update(release_direct="hold"))["ok"])
        self.assertNotIn("held", self.hansa("status"))  # no direct commits
        direct = self.commit_in_repo("direct.txt", "direct\n")
        for word in (direct[:10], "held", "direct commits", "principal's yes"):
            self.assertIn(word, self.hansa("status"))
        self.assertNotIn("starts at", self.hansa("status"))
        Dispatcher(self.desk).tick()
        self.assertEqual(release.releases(self.desk), [])
        self.assertTrue(self.page_save(lambda s: s.update(release_direct="record"))["ok"])
        self.assertIn("starts when the server next looks", self.hansa("status"))

    def test_after_merge_waiting_due_time_and_one_minute(self):
        from hansa import release
        at = time.time()
        self.hansa("lane", "target", "a", "linux", "true", "--after-merge", "1")
        self.tick_targets("linux")
        self.recorded_after_merge(at)
        with unittest.mock.patch.object(release, "now", return_value=at + 59):
            self.assertIn("starts at " + release.when(at + 60), self.hansa("status"))
            self.assertIn("1 minute after the last merge", self.hansa("status"))
        for elapsed in (60, 120):
            with self.subTest(elapsed=elapsed), unittest.mock.patch.object(release, "now", return_value=at + elapsed):
                self.assertIn("starts when the server next looks", self.hansa("status"))
                self.assertNotIn("starts at", self.hansa("status"))
                self.assertEqual(release.releases(self.desk), [])

    def test_after_merge_waiting_uses_the_schedulers_batch_rules(self):
        from hansa import release
        at = time.time() - 300
        self.hansa("lane", "target", "a", "linux", "true", "--after-merge", "20")
        self.recorded_after_merge(at)
        s, tasks = self.desk.settings(), self.desk.tasks()
        run = {"lane": "a", "target": "linux", "repo": str(self.repo.resolve()), "base": "main", "asked": at + 1}
        for state in (*release.OPEN, "done", "failed", "refused", "void", "stopped", "forbidden"):
            for automatic in (False, True):
                with self.subTest(state=state, automatic=automatic):
                    r = {**run, "state": state, **({"after_merge": {"through": at}} if automatic else {})}
                    with unittest.mock.patch.object(release, "releases", return_value=[r]):
                        rows = release.after_merge_rows(self.desk, s, tasks)
                    consumed = automatic or state in (*release.OPEN, "done", "failed")
                    self.assertEqual(len(rows), 0 if consumed else 1)
        for delay, after in ((0, None), (True, None), ("20", None), (1441, None), (20, "parent")):
            with self.subTest(delay=delay, after=after):
                target = s["lanes"]["a"]["targets"]["linux"]
                target.update(after_merge_min=delay, after=after)
                self.assertEqual(release.after_merge_rows(self.desk, s, tasks), [])
        s = self.desk.settings()
        self.assertEqual(release.after_merge_rows(self.desk, s, [*tasks, {"state": "merging", "lane": "a"}]), [])
        self.assertEqual(release.after_merge_rows(self.desk, s, [{**tasks[0], "merge_base": "other"}]), [])
        with unittest.mock.patch.object(release, "git", side_effect=RuntimeError("unreadable base")):
            self.assertEqual(release.after_merge_rows(self.desk, s, tasks), [])
        # An idle target must not inspect git or outside files just to build status.
        with unittest.mock.patch.object(release, "git", side_effect=AssertionError("idle git")):
            self.assertEqual(release.after_merge_rows(self.desk, s, []), [])

    def test_a_merge_waits_for_a_verification_when_another_lane_on_its_base_lists_the_file(self):
        from hansa.cli import _release_files_touched
        self.hansa("lane", "set", "a", "release_files", "tools/release.sh")
        tid = self.sibling_lane_task("tools/release.sh")
        self.assertNotIn("release_files", self.desk.settings()["lanes"]["b"])
        self.assertEqual(_release_files_touched(self.repo, self.desk.meta(tid), self.desk.settings()),
                         (["tools/release.sh"], ["a"]))
        for extra in ([], ["--despite-check"]):
            said = self.refused("merge", tid, *extra)
            self.assertIn("lane a's", said)
            self.assertIn("release_files", said)
            self.assertIn("which lane b merges into too", said)
            self.assertIn("tools/release.sh", said)
            self.assertIn(f"hansa verify {tid}", said)
        self.assertEqual(self.desk.meta(tid)["state"], "done")
        self.hansa("verify", tid)
        self.assertEqual(self.settle(Dispatcher(self.desk), self.desk.meta(tid)["verify"])["verdict"], "holds")
        self.assertIn(f"{tid} merged into main", self.hansa("merge", tid))

    def test_the_merge_refusal_does_not_say_the_tasks_own_listing_lane_merges_there_too(self):
        self.hansa("lane", "set", "a", "release_files", "tools/release.sh")
        tid = self.sibling_lane_task("tools/release.sh", release_files=["tools/release.sh"])
        said = self.refused("merge", tid)
        self.assertIn("lanes a, b", said)
        self.assertIn("tools/release.sh", said)
        self.assertNotIn("which lane b merges into too", said)

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_timeline_does_not_attach_an_aborted_merge_to_an_older_completed_check(self):
        events = [{"ts": 1, "event": "merge_check_started", "task": "t0001", "lane": "a"},
                  {"ts": 2, "event": "merge_checked", "task": "t0001", "ok": True},
                  {"ts": 200000, "event": "merge_check_ended", "task": "t0001", "ok": False}]
        self.desk.events_path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
        for _ in range(2):
            found = views.timeline_events(self.desk.events_path, 200000 - 86400)
            self.assertEqual(found, events[-1:])
            data = views.timeline_data(["a"], [{"id": "t0001", "lane": "a"}], found, [], {}, 200000)
            self.assertEqual(data["lanes"][0]["segments"], [])

    def test_task_box_steps_single_run_check_and_merge(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                shown = self.task_steps_page(self.task_steps_record(), language)
                steps = shown["steps"]
                self.assertEqual([s["step"] for s in steps], ["queued", "run", "check", "merge-check", "merged"])
                for step, label in zip(steps, ("Queued", "Run 1", "Lane check", "Merge check", "Merged") if language == "en"
                                       else ("排队", "运行 1", "工作线检查", "合并检查", "已合并")):
                    self.assertIn(label, step["text"])
                    self.assertTrue(step["times"])
                    self.assertNotEqual(step.get("current"), "step")
                self.assertIn("2.0 min" if language == "en" else "2.0 分钟", steps[0]["text"])
                self.assertIn("3.0 min" if language == "en" else "3.0 分钟", steps[1]["text"])
                self.assertIn("example-provider", steps[1]["text"])
                self.assertIn("completed" if language == "en" else "已完成", steps[1]["text"])
                self.assertIn("15 s" if language == "en" else "15 秒", steps[2]["text"])
                self.assertIn("passed" if language == "en" else "通过", steps[2]["text"])
                self.assertEqual(steps[3]["times"], ["2023-11-14T22:19:20.000Z"])
                self.assertIn("abcdef012345", steps[4]["text"])
                self.assertNotIn("abcdef0123456789", steps[4]["text"])
                self.assertRegex(shown["css"], r"@media \(max-width:640px\)\s*\{\s*\.task-steps\s*\{[^}]*flex-wrap:wrap")
                self.assertRegex(shown["css"], r"\.task-panel-body > \*\s*\{[^}]*max-width:100%")
                # each card as tall as its own content, at the top, sideways at 1280 and in two columns at 390
                self.assertRegex(shown["css"], r"\n\.task-steps \{[^}]*align-items:flex-start")
                self.assertNotRegex(shown["css"], r"\.task-steps \{[^}]*align-items:stretch")

    def test_task_box_steps_current_queue_verification_and_merge(self):
        for language in ("en", "zh"):
            for state, phase, expected in (("queued", "", "queued"), ("merging", "queued", "merge-check"),
                                           ("merging", "running", "merge-check")):
                with self.subTest(language=language, state=state, phase=phase):
                    meta = self.task_steps_record(state=state, merged=None, merge_check_result=None,
                        merge_check={"phase": phase, "queued": 1700000350,
                                     "started": 1700000360 if phase == "running" else None} if state == "merging" else None)
                    if state == "queued":
                        meta.update(started=None, finished=None, check=None)
                    steps = self.task_steps_page(meta, language)["steps"]
                    self.assertEqual(steps[-1]["step"], expected)
                    self.assertEqual(steps[-1].get("current"), "step")
                    self.assertIn("running" if language == "en" else "进行中", steps[-1]["text"])
            with self.subTest(language=language, verification="running"):
                meta = self.task_steps_record(state="done", verify="t0002", merged=None, merge_check_result=None)
                related = {"id": "t0002", "kind": "verify", "state": "running", "created": 1700000310,
                           "started": 1700000320, "provider": "verifier", "parent": "t0042"}
                steps = self.task_steps_page(meta, language, {"t0002": related})["steps"]
                self.assertEqual(steps[-1]["step"], "verification")
                self.assertEqual(steps[-1].get("current"), "step")
            with self.subTest(language=language, merge="no check ran"):
                meta = self.task_steps_record(merge_check_result={"waited": True, "ok": False})
                self.assertEqual([s["step"] for s in self.task_steps_page(meta, language)["steps"]],
                                 ["queued", "run", "check", "merged"])
            for kind in ("check", "merge-check"):
                with self.subTest(language=language, retry=kind):
                    first = {"ok": False, "exit": 137, "seconds": 22, "at": 1700000350, "note": "killed"}
                    meta = self.task_steps_record(state="running" if kind == "check" else "merging", merged=None,
                        phase="checking", merge_check_result=None,
                        check={**first, "rerun_started": True} if kind == "check" else {"ok": True, "seconds": 15},
                        check_retry=first if kind == "check" else None,
                        merge_check={"phase": "running", "started": 1700000360, "retried": first} if kind == "merge-check" else None)
                    step = self.task_steps_page(meta, language)["steps"][-1]
                    self.assertEqual(step["step"], kind)
                    self.assertEqual(step.get("current"), "step")
                    self.assertIn("137", "".join(step["failures"]))
            with self.subTest(language=language, verification="unavailable"):
                meta = self.task_steps_record(state="done", verify="t0002", merged=None, merge_check_result=None)
                step = self.task_steps_page(meta, language, {"t0002": None})["steps"][-1]
                self.assertIn("unavailable" if language == "en" else "不可用", step["text"])

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------

    def test_a_merge_check_of_only_spaces_written_by_hand_is_unset(self):
        from hansa import run
        s = json.loads(self.desk.settings_path.read_text())
        s["lanes"]["a"].update(check="true", merge_check="   ")
        self.desk.settings_path.write_text(json.dumps(s))
        ln = self.desk.settings()["lanes"]["a"]
        self.assertNotIn("merge_check", ln)
        self.assertEqual(run.merge_command(ln), "true")
        self.assertFalse(run.own_merge_check(ln))

    def test_lane_add_takes_a_merge_check_and_its_time_limit_and_like_copies_them(self):
        said = self.hansa("lane", "add", "b", "--repo", str(self.repo), "--check", "make test",
                          "--merge-check", "make test-all", "--merge-timeout", "30")
        self.assertIn('merge_check "make test-all"; merge_timeout_min 30', said)
        lanes = self.desk.settings()["lanes"]
        self.assertEqual((lanes["b"]["merge_check"], lanes["b"]["merge_timeout_min"]), ("make test-all", 30))
        self.hansa("lane", "add", "c", "--like", "b")
        self.assertEqual((self.desk.settings()["lanes"]["c"]["merge_check"],
                          self.desk.settings()["lanes"]["c"]["merge_timeout_min"]), ("make test-all", 30))
        self.hansa("lane", "add", "d", "--like", "b", "--merge-check", "none", "--merge-timeout", "none")
        self.assertNotIn("merge_check", self.desk.settings()["lanes"]["d"])
        self.assertNotIn("merge_timeout_min", self.desk.settings()["lanes"]["d"])
        self.hansa("lane", "add", "e", "--repo", str(self.repo), "--merge-check", "  ")
        self.assertNotIn("merge_check", self.desk.settings()["lanes"]["e"])
