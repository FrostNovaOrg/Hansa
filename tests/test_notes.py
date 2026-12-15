"""The tests of notes and gaps (hansa notes, verification gaps, a task's notes), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import cli, views  # noqa: E402
from hansa.cli import main  # noqa: E402
from hansa.desk import Desk, now  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from tests.kit import setUpModule  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class NotesTest(DeskCase):
    @staticmethod
    def gap_mark_hint(nid):
        return f'next: hansa gaps mark {nid} fixed|later|wontfix "why" or hansa gaps mark {nid} queued T ["why"]'

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_a_run_stopped_at_the_time_ceiling_with_no_call_has_its_notes_alone(self):
        from hansa import run
        rows = [{"type": "assistant", "timestamp": "2026-10-21T15:35:18.038Z", "message": {"content": [
            {"type": "text", "text": "Reading the task."}]}}]
        self.assertEqual(self.stopped_at_the_time_ceiling(rows), run.STOPPED_NOTE + "Reading the task.\n")

    def test_show_escapes_errors_and_background_notes(self):
        first = "first " * 45 + "detail"
        error = first + "\n\tline\x1b[2K\u202e"
        reason = first + "\n  \tline\\x1b[2K\\u202e"
        attempt = 'use another plan · "details"\n' + error
        shown_attempt = 'use another plan · "details"\n  ' + reason
        tid = self.desk.new_task("Read the run", state="failed", lane="a", error=error,
                                 attempts=[{"kind": "credit", "provider": "claude", "error": attempt}],
                                 earlier_runs=[{"why": "closed\nagain\x08"}],
                                 background_left=["finish\nchecking"])
        shown = self.hansa("show", tid)
        self.assertIn(f"\nerror: {reason}\n", shown)
        self.assertIn(f"\nlast run on claude: {shown_attempt} (credit; no try used)\n", shown)
        self.assertIn(r'''(worker's description "finish\nchecking"); its report may be incomplete''', shown)
        page = views.task_page(self.desk, tid)
        part = next(p for p in page["text_parts"] if isinstance(p, dict) and p["code"] == "task_error")
        self.assertEqual(part["values"]["reason"]["text"], reason)
        self.assertEqual(page["meta"]["error"], reason)
        self.assertEqual(page["meta"]["attempts"][0]["error"], shown_attempt)
        self.assertEqual(page["meta"]["earlier_runs"][0]["why"], r"closed\nagain\x08")
        self.assertEqual(self.desk.meta(tid)["error"], error)
        self.desk.update(tid, state="cancelled", error="", failed_error=error)
        self.assertIn(f"\nit had failed before it was closed: {reason}\n", self.hansa("show", tid))

    def test_init_notes_when_it_creates_a_missing_project_and_gives_recovery_paths(self):
        for existed in (False, True):
            with self.subTest(existed=existed):
                name = f"project-notice-{int(existed)}"
                repo = self.tmp / name
                if existed:
                    repo.mkdir()
                lane, said = self.start_empty_project("init", repo, name, "--base", "start")
                self.assert_empty_first_commit(repo, lane, said, "start")
                self.assertIn("desk ready", said)
                notices = [line for line in said.splitlines() if "did not exist" in line]
                self.assertEqual(len(notices), 0 if existed else 1)
                if not existed:
                    self.assertTrue(notices[0].startswith("note:"), notices[0])
                    self.assertNotIn("warning:", notices[0])
                    for words in (str(repo.resolve()), "made", "new project", "existing repository", "remove",
                                  str((self.tmp / f"{name}-desk").resolve()), "desk", "again", "--repo"):
                        self.assertIn(words, notices[0])

    def test_hansa_notes_lists_files_with_sizes_lines_and_headings(self):
        (self.desk.notes_dir / "plan.md").write_text(self.NOTES)
        (self.desk.notes_dir / "archive").mkdir()
        (self.desk.notes_dir / "archive" / "plan.md").write_text("## Round 0\nold\n")
        code, out, _ = self.hansa_notes()
        self.assertEqual(code, 0)
        self.assertIn(f"notes/plan.md  {len(self.NOTES)} bytes, 16 lines", out)
        self.assertRegex(out, r"\n +4 ## Round 1\n +6 ### Detail\n +12 ## Round 2\n +15 ## Round 12")
        self.assertNotIn("in code", out)
        self.assertIn("notes/archive/plan.md  15 bytes, 2 lines (headings not listed", out)
        self.assertNotIn("Round 0", out)
        self.assertIn("1 ## Round 0", self.hansa_notes("archive/plan.md")[1])

    def test_hansa_notes_archive_moves_a_section_with_its_subsections(self):
        src, dst = self.desk.notes_dir / "plan.md", self.desk.notes_dir / "archive" / "plan.md"
        src.write_text(self.NOTES)
        code, out, _ = self.hansa_notes("archive", "plan.md", "Round 1")  # in the middle, with a subsection
        self.assertEqual(code, 0, out)
        self.assertIn("lines 4-11", out)
        self.assertIn("made now", out)
        self.assertEqual(src.read_text(), "# Plan\nintro\n\n## Round 2\nopen\n\n## Round 12\nlast\n")
        moved = dst.read_text().splitlines()
        self.assertEqual(moved[0], "## Round 1")
        self.assertRegex(moved[1], r"moved here from notes/plan.md on \d{4}-\d\d-\d\d \d\d:\d\d")
        self.assertEqual(moved[2:], ["done one", "### Detail", "x", "```", "## in code, not a heading", "```", ""])
        # the whole heading wins over the longer one it starts; the last section; added to the file now there
        self.assertEqual(self.hansa_notes("archive", "plan.md", "## Round 12")[0], 0)
        self.assertEqual(src.read_text(), "# Plan\nintro\n\n## Round 2\nopen\n\n")
        self.assertIn("\n## Round 12\n", dst.read_text())
        self.assertTrue(dst.read_text().startswith("## Round 1\n"))
        self.assertTrue(dst.read_text().endswith("last\n"))
        # --to another file, made with its folder
        self.assertEqual(self.hansa_notes("archive", "plan.md", "Round 2", "--to", "done/r2.md")[0], 0)
        self.assertTrue((self.desk.notes_dir / "done" / "r2.md").read_text().startswith("## Round 2\n"))
        self.assertEqual(src.read_text(), "# Plan\nintro\n\n")
        self.assertFalse(list(self.desk.notes_dir.rglob("*.hansa-tmp")))

    def test_hansa_notes_archive_moves_only_a_whole_heading_so_a_second_run_moves_nothing(self):
        src, dst = self.desk.notes_dir / "plan.md", self.desk.notes_dir / "archive" / "plan.md"
        src.write_text("# Plan\n## Round 1\na\n## Round 10\nb\n")
        self.assertEqual(self.hansa_notes("archive", "plan.md", "Round 1")[0], 0)
        before = self.notes_state()
        code, _, err = self.hansa_notes("archive", "plan.md", "Round 1")  # run again: Round 10 only starts so
        self.assertEqual(code, 1)
        self.assertIn("matches 'Round 1' whole", err)
        self.assertIn("othing was changed", err)
        self.assertRegex(err, r"2 ## Round 10$")  # the heading that starts so, listed
        self.assertEqual(self.notes_state(), before)
        self.assertEqual(src.read_text(), "# Plan\n## Round 10\nb\n")
        self.assertNotIn("Round 10", dst.read_text())

    def test_hansa_notes_quotes_a_path_with_a_space_in_its_hint(self):
        (self.desk.notes_dir / "archive").mkdir()
        (self.desk.notes_dir / "archive" / "my notes.md").write_text("# Old\n")
        out = self.hansa_notes()[1]
        hint = out.split("headings not listed; hansa notes ", 1)[1].split(" lists them", 1)[0]
        self.assertEqual(shlex.split(hint), ["archive/my notes.md"])  # runs as copied: one argument
        self.assertIn("1 # Old", self.hansa_notes(*shlex.split(hint))[1])

    def test_hansa_notes_archives_at_the_same_moment_lose_and_double_nothing(self):
        import multiprocessing
        src = self.desk.notes_dir / "r.md"
        src.write_text("# R\n## A\na\n## B\nb\n## C\nc\n")
        ctx = multiprocessing.get_context("fork")
        start = ctx.Event()
        def run(heading):
            start.wait(60)
            try:
                main(["--desk", str(self.desk.root), "notes", "archive", "r.md", heading])
            except SystemExit as e:
                os._exit(e.code if isinstance(e.code, int) else 1)
            os._exit(0)
        from hansa import notes
        real = notes._write
        def wide(p, data, mode):  # widen the window between reading and the two writes
            real(p, data, mode)
            time.sleep(0.2)
        with unittest.mock.patch.object(notes, "_write", wide):
            procs = [ctx.Process(target=run, args=(h,)) for h in ("A", "B")]
            for p in procs:
                p.start()
            start.set()
            for p in procs:
                p.join(120)
        self.assertEqual([p.exitcode for p in procs], [0, 0])
        archived = (self.desk.notes_dir / "archive" / "r.md").read_text()
        rest = src.read_text()
        for h in ("## A\n", "## B\n"):
            self.assertEqual(archived.count(h) + rest.count(h), 1, (h, archived, rest))
            self.assertIn(h, archived)
        self.assertEqual(rest, "# R\n## C\nc\n")

    def test_hansa_notes_archive_writes_the_other_file_first(self):
        from hansa import notes
        src, dst = self.desk.notes_dir / "plan.md", self.desk.notes_dir / "archive" / "plan.md"
        src.write_text(self.NOTES)
        real, calls = notes._write, []

        def crash_second(p, data, mode):
            calls.append(p)
            if len(calls) == 2:
                raise KeyboardInterrupt  # stopped between the two
            real(p, data, mode)
        with unittest.mock.patch.object(notes, "_write", crash_second), self.assertRaises(KeyboardInterrupt):
            self.hansa_notes("archive", "plan.md", "Round 2")
        self.assertEqual(src.read_text(), self.NOTES)  # the section is in both files, not in neither
        self.assertIn("## Round 2\n", dst.read_text())

    def test_hansa_notes_archive_picks_a_headings_level_by_its_hashes(self):
        src = self.desk.notes_dir / "plan.md"
        src.write_text("# Round 1\ntop\n## Round 1\nsub\n# Round 2\nnext\n")
        code, _, err = self.hansa_notes("archive", "plan.md", "Round 1")
        self.assertEqual(code, 1)
        self.assertIn("2 headings in notes/plan.md match 'Round 1'", err)
        code, out, _ = self.hansa_notes("archive", "plan.md", "## Round 1")
        self.assertEqual(code, 0, out)
        self.assertEqual(src.read_text(), "# Round 1\ntop\n# Round 2\nnext\n")
        self.assertTrue((self.desk.notes_dir / "archive" / "plan.md").read_text().startswith("## Round 1\n"))
        self.assertEqual(self.hansa_notes("archive", "plan.md", "# Round")[0], 1)  # two at level 1 start so
        self.assertEqual(self.hansa_notes("archive", "plan.md", "#Round 1")[0], 0)
        self.assertEqual(src.read_text(), "# Round 2\nnext\n")

    def test_hansa_notes_archive_refuses_and_changes_nothing(self):
        (self.desk.notes_dir / "plan.md").write_text(self.NOTES)
        (self.desk.notes_dir / "twice.md").write_text("# Todo\na\n# Todo\nb\n")
        (self.desk.notes_dir / "archive").mkdir()
        (self.desk.notes_dir / "archive" / "plan.md").write_text("## Round 0\n")
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.desk.notes_dir / "out").symlink_to(outside)
        (self.desk.notes_dir / "out.md").symlink_to(self.tmp / "elsewhere.md")
        before = self.notes_state()
        for args, says in ((["plan.md", "Round 3"], "no heading in notes/plan.md matches 'Round 3'"),
                           (["plan.md", "Round"], "no heading in notes/plan.md matches 'Round' whole"),
                           (["twice.md", "Todo"], "2 headings in notes/twice.md match 'Todo'"),
                           (["plan.md", "in code"], "no heading"),
                           (["../settings.json", "Plan"], "../settings.json is refused"),
                           ([str(self.desk.notes_dir / "plan.md"), "Plan"], "is refused"),
                           (["plan.md", "Round 1", "--to", "../x.md"], "../x.md is refused"),
                           (["plan.md", "Round 1", "--to", str(self.tmp / "x.md")], "is refused"),
                           (["plan.md", "Round 1", "--to", "out/x.md"], "a link that leads out of notes/"),
                           (["plan.md", "Round 1", "--to", "out.md"], "a link that leads out of notes/"),
                           (["out/a.md", "Round 1"], "a link that leads out of notes/"),
                           (["missing.md", "Round 1"], "there is no file notes/missing.md"),
                           (["plan.md", "Round 1", "--to", "plan.md"], "the file it is in"),
                           (["plan.md", "Round 1", "--to", "twice.md/z"], "notes/twice.md is a file"),
                           (["plan.md", "Round 1", "--to", "twice.md/y/z.md"], "notes/twice.md is a file"),
                           (["plan.md", "### Round 1"], "no heading in notes/plan.md matches '### Round 1'")):
            code, _, err = self.hansa_notes("archive", *args)
            self.assertEqual(code, 1, args)
            self.assertIn(says, err, args)
            self.assertIn("othing was changed", err, args)
            self.assertEqual(self.notes_state(), before, args)
        self.assertFalse((self.tmp / "x.md").exists())
        self.assertEqual(list(outside.iterdir()), [])
        err = self.hansa_notes("archive", "plan.md", "Round")[2]
        self.assertRegex(err, r"4 ## Round 1\n +12 ## Round 2\n +15 ## Round 12$")  # those that start so, to pick from
        err = self.hansa_notes("archive", "plan.md", "Nothing")[2]
        self.assertIn("4 ## Round 1", err)  # all the file's headings

    def test_a_forbidden_word_in_a_retrys_note_is_queued_with_a_warning(self):
        tid = self.done_with()
        self.forbid("Falcon")
        said = self.hansa("retry", tid, "--fresh", "Rename it\nto falcon")
        t2 = self.desk.meta(tid)["replaced_by"]
        self.assertGreater(said.index("warning: words the principal keeps"), said.index(f"{t2} queued"))
        for x in ('the note, line 2, holds "Falcon": "to falcon"', "Workers copy what a task quotes",
                  f"cancel {t2} (hansa cancel {t2})", f"send {tid} back again with a neutral one",
                  "go on"):
            self.assertIn(x, said)
        self.hansa("cancel", t2)  # a follow-up cancelled before it starts restores the task it followed
        note = self.tmp / "note.md"
        note.write_text("Rename it\n\nto FALCON\n")
        self.assertIn("the note, line 3, holds", self.hansa("retry", tid, "--fresh", "--file", str(note)))
        t3 = self.desk.meta(tid)["replaced_by"]
        self.hansa("cancel", t3)
        # the task's own text (carried into the follow-up) is not looked at again: only the note
        self.forbid("hello")  # "Add hello.txt", the done task's text
        self.assertNotIn("warning", self.hansa("retry", tid, "--fresh", "Make it longer"))

    def test_a_retry_note_can_come_from_a_file_or_standard_input(self):
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt")
        self.settle(d, tid)
        note = self.tmp / "note.md"
        note.write_text("Make the greeting longer.\n\n- keep it on one line\n- say `hello` first\n")
        self.assertIn("from the base branch", self.hansa("retry", "--file", str(note), tid, "--fresh"))
        t2 = self.desk.meta(tid)["replaced_by"]
        text = (self.desk.tasks_dir / t2 / "task.md").read_text()
        self.assertIn("What to change: Make the greeting longer.\n\n- keep it on one line\n- say `hello` first", text)
        self.settle(d, t2)
        with unittest.mock.patch("sys.stdin", io.StringIO("Now in French, from standard input.")):
            self.assertIn("with the current main merged", self.hansa("retry", t2, "--update", "--file", "-"))
        t3 = self.desk.meta(t2)["replaced_by"]
        self.assertIn("What to change: Now in French, from standard input.",
                      (self.desk.tasks_dir / t3 / "task.md").read_text())
        self.settle(d, t3)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "retry", t3, "words", "--file", str(note)])  # one or the other
        self.assertEqual(self.desk.meta(t3)["state"], "done")

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_codex_login_note_explains_the_default_home_in_both_languages(self):
        self.codex_login_check()
        for language, words in (("en", ("codex login", "Codex's default home", "does not log in this provider")),
                                ("zh", ("codex login", "Codex 自己的默认主目录", "不算这家服务商的登录"))):
            with self.subTest(language=language):
                text = self.message_page(language=language)["providers"]
                for word in words:
                    self.assertIn(word, text)

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_a_request_naming_a_provider_not_set_up_yet_gets_the_note_once_it_is_ready(self):
        self.desk.add_ask("Please set up provider kimi and its key")
        self.assertNotIn("kimi", self.desk.asks()[0]["ready_then"])
        s = self.desk.settings()
        s["providers"]["kimi"] = {"kind": "compatible", "model": "m", "effort": "", "base_url": "https://x"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual([a["note"] for a in views.status(self.desk)["asks"]], [""])  # no key yet
        self.desk.write_key("kimi", "sk-kimi-12345678")
        self.assertEqual([a["note"] for a in views.status(self.desk)["asks"]], ["kimi is ready now: done?"])
        self.assertEqual([(e["provider"], e["ids"]) for e in self.events("ask_ready")], [("kimi", [1])])

    def test_hansa_notes_lists_a_file_whose_links_cannot_be_followed_as_such(self):
        (self.desk.notes_dir / "plan.md").write_text("# Plan\n")
        (self.desk.notes_dir / "odd.md").write_text("# Odd\n")
        with self.unfollowable(self.desk.notes_dir.resolve() / "odd.md"):
            code, out, _ = self.hansa_notes()
        self.assertEqual(code, 0)
        self.assertIn("odd.md  (hansa cannot follow its links to see where it leads; not read)", out)
        self.assertNotIn("leads out of notes/", out)
        self.assertIn("plan.md", out)

    def test_the_coordinator_writes_its_notes_without_asking_and_loads_no_connectors_or_guesses(self):
        show = self.tmp / "argv-claude"  # the session: the one variable, then its options one per line
        show.write_text("#!/bin/sh\necho \"$CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION\"\n"
                        "for x in \"$@\"; do echo \"$x\"; done\n")
        show.chmod(0o755)
        notes = self.desk.root / "notes"
        self.assertTrue(notes.is_dir())  # a new desk has it
        shutil.rmtree(notes)  # a desk made before notes/ (and before notes/PROJECT.md)
        mine = self.desk.root / ".claude" / "settings.json"
        mine.write_text(json.dumps({"permissions": {"allow": ["Bash(hansa:*)"], "deny": []}}))
        r = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root),
                            "coordinator"], capture_output=True, text=True,
                           env={**os.environ, "HANSA_CLAUDE": str(show), "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(notes.is_dir())  # made when it starts
        self.assertEqual(notes.stat().st_uid, self.desk.root.stat().st_uid)
        self.assertFalse((notes / "PROJECT.md").exists())  # only init writes it, once
        root = str(self.desk.root).lstrip("/")
        rules = json.loads(mine.read_text())["permissions"]
        self.assertIn(f"Edit(//{root}/notes/**)", rules["allow"])  # one Edit rule: Write and Edit alike
        self.assertTrue(self.covered(rules["allow"], "Edit", f"/{root}/notes/plan.md"))
        for closed in ("settings.json", "tasks/t0001/task.md", "lanes/a/brief.md", "events.jsonl", "secrets/x.key",
                       ".hansa/web-token"):  # only notes/ is allowed; these stay denied
            self.assertFalse(self.covered(rules["allow"], "Edit", f"/{root}/{closed}"), closed)
            self.assertTrue(self.covered(rules["deny"], "Edit", f"/{root}/{closed}"), closed)
        out = r.stdout.splitlines()
        self.assertEqual(out[0], "false")  # over the principal's own setting
        argv = out[1:]
        given = json.loads(argv[argv.index("--settings") + 1])
        self.assertIs(given["disableClaudeAiConnectors"], True)
        self.assertIs(given["promptSuggestionEnabled"], False)
        self.assertNotIn("--strict-mcp-config", argv)  # the machine's MCP servers stay

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    def test_workers_and_verifiers_cannot_read_the_desks_notes_or_card(self):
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
        notes, card = self.desk.notes_dir, self.desk.root / "CLAUDE.md"
        rules = [run.rule("Read", notes), f"Read(//{str(card).lstrip('/')})"]
        for argv in (task, verify):
            for r in rules:
                self.assertIn(r, self.denied_by(argv))
            deny = self.sandbox_of(argv)["filesystem"]["denyRead"]  # their commands too
            self.assertIn(str(notes), deny)
            self.assertIn(str(card), deny)
        lane, p = self.desk.settings()["lanes"]["a"], self.desk.settings()["providers"]["claude"]
        srt = run.srt_settings(self.desk, lane, "claude", p, self.repo, str(self.tmp / "t"))["filesystem"]["denyRead"]
        self.assertIn(str(notes), srt)  # the setup and the check
        self.assertIn(str(card), srt)

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_a_blocked_end_that_cannot_clear_the_worktree_notes_it_in_hansas_words_only(self):
        from hansa import run
        m, mark, _ = self.blocked_run(Dispatcher(self.desk), "work", "start", self.SAFETY_SHAPES[0][1],
                                      more={"moved": "garbage"})
        self.assertEqual((m["state"], m["blocked"].get("note")), ("blocked", "its worktree could not be cleared; the "
                                                                  "lane's next task removes what is left there"), m)
        [ev] = [e for e in self.events("blocked_set_aside") if e["task"] == m["id"]]
        self.assertEqual(ev["note"], m["blocked"]["note"])
        for f in [self.desk.tasks_dir / m["id"] / "meta.json", self.desk.events_path]:
            self.assertNotIn(mark, f.read_text(), f)

    def test_verification_instructions_allow_notes_but_keep_ordinary_and_unsafe_failures(self):
        from hansa.run import VERIFY_END, VERIFY_TASK
        text = " ".join((VERIFY_TASK + VERIFY_END).split())  # the verifier's instructions, before and after the task
        for words in ('VERDICT: holds, with notes', 'In ordinary use', 'something that worked before',
                      'In any state', 'merges into the wrong branch', 'loses work', 'shows a key',
                      'reports a check passed that did not pass', 'rare combinations of states',
                      'a cancel, a restart, a failed write', 'settings left from before the change',
                      'a setting made by hand', 'under "Notes"', 'each with what it would take to meet it'):
            self.assertIn(words, text)

    def test_a_follow_up_gives_the_original_one_line_per_earlier_round_this_note_and_two_reports(self):
        tid = self.desk.new_task(self.ORIGINAL, lane="a")
        chain, texts = [tid], {}
        # each round: how the earlier task ended, its verification's verdict (None: not verified) and report,
        # and the form of the follow-up
        plan = [("done", None, "", ()), ("failed", "does not hold", "V1 found the badge missing", ("--fresh",)),
                ("done", "holds", "V2 saw the badge", ()), ("done", "unsure", "V3 could not start the page", ()),
                ("done", "", "", ()), ("done", "", "V5 wrote no verdict", ())]
        for k, (state, verdict, vreport, form) in enumerate(plan):
            prev = chain[-1]
            vid = self.ended(prev, state, f"R{k}: the report of round {k}.", verdict, vreport)
            note = f"N{k} start of the note. " + "x" * 200 + f" N{k}-TAIL"
            texts.update({t: (self.desk.tasks_dir / t / "task.md").read_text() for t in chain})
            new, text = self.follow_up(prev, *form, note)
            earlier = [f"N{j}-TAIL" for j in range(k)] + [f"R{j}:" for j in range(k)] + \
                [p[2] for p in plan[:k] if p[2]]
            carried = ["The earlier task's report:\n"
                       + self.quoted(text, f"R{k}: the report of round {k}.", "the earlier task's worker")]
            if vreport:
                carried.append(f"The report of {vid}, the verification of the earlier task (a worker who ran the "
                               f"change to see whether it holds; its verdict: {verdict or 'none'}):\n"
                               + self.quoted(text, vreport, f"the worker who verified it ({vid})"))
            else:
                earlier.append("the verification of the earlier task")
            self.assert_follow_up(new, text, chain, note, carried, earlier)
            line = next(line for line in text.splitlines() if line.startswith(f"- {prev}:"))
            self.assertIn(state, line)
            if verdict is None:
                self.assertIn("not verified", line)
            elif verdict:
                for part in (f"verified by {vid}", f"verdict: {verdict}"):
                    self.assertIn(part, line)
            else:
                for part in (vid, "without a verdict"):
                    self.assertIn(part, line)
                self.assertNotIn("verified by", line)
            self.assertIn(f"\n- {tid}: ", text)
            self.assertIn("; the original task, above; ", text)
            for j, t in enumerate(chain[1:]):  # each earlier follow-up's line: the start of its note, cut
                self.assertIn(f"\n- {t}: ", text)
                self.assertIn(f"; its note: \"N{j} start of the note. {'x' * 128} ...\"; its whole text: "
                              f"hansa show {t} --full\n", text)
            self.assertEqual({t: (self.desk.tasks_dir / t / "task.md").read_text() for t in chain}, texts)  # kept
            self.assertEqual(self.desk.meta(prev)["state"], "replaced")
            chain.append(new)
        self.assertIn(f"\n- {chain[1]}: failed, verified by ", text)  # how it ended, though replaced since
        self.assertNotIn("You start from", text)  # nothing ran: no commit to start from

    def test_a_follow_up_of_a_chain_made_before_notes_were_recorded_says_only_what_is_known(self):
        tid = self.desk.new_task(self.ORIGINAL, lane="a")
        self.ended(tid, "done", "OLD REPORT 1")
        old = self.desk.new_task(self.ORIGINAL + f"\n\n---\nFollow-up to {tid} (done). What to change: OLD NOTE 1"
                                 + "\nThe earlier task's report:\nOLD REPORT 1", parent=tid, lane="a")
        self.desk.update(tid, state="replaced", replaced_by=old)  # as hansa did then: no record of how it ended
        self.ended(old, "done", "OLD REPORT 2")
        new, text = self.follow_up(old, "the new note")
        self.assert_follow_up(new, text, [tid, old], "the new note", ["OLD REPORT 2"], ["OLD NOTE 1", "OLD REPORT 1"])
        self.assertIn(f"\n- {tid}: replaced, not verified; the original task, above; ", text)
        self.assertIn(f"\n- {old}: done, not verified; its note was not recorded on its own (it was sent back before "
                      f"hansa recorded notes); its whole text: hansa show {old} --full\n", text)
        self.ended(new, "failed", "NEW REPORT 3")
        third, text = self.follow_up(new)  # no note this time
        self.assertEqual(text.count(self.ORIGINAL), 1)
        self.assertEqual(re.findall(r"^- (t\d+): ", text, re.M), [tid, old, new])
        self.assertIn(f"\n- {new}: failed, not verified; its note: \"the new note\"; ", text)
        self.assertIn(f"\nFollow-up to {new} (failed).\nThe earlier task's report:\n"
                      + self.quoted(text, "NEW REPORT 3", "the earlier task's worker"), text)
        for x in ("OLD NOTE 1", "OLD REPORT", "What to change"):
            self.assertNotIn(x, text)
        self.ended(third, "done", "REPORT 4")
        _, text = self.follow_up(third, "fourth")
        self.assertIn(f"\n- {third}: done, not verified; no note; its whole text: hansa show {third} --full\n", text)

    def test_a_key_saved_after_a_note_that_held_it_is_removed_from_the_note(self):
        later = "sk-noted-later-0731"
        tid = self.desk.new_task(self.ORIGINAL, lane="a")
        self.ended(tid, "done", "R0")
        new, _ = self.follow_up(tid, f"upload with {later} as before")
        note = self.desk.tasks_dir / new / "note.md"
        self.assertEqual(note.read_text(), f"upload with {later} as before\n")  # not a key yet
        self.desk.write_key("mimo", later)
        self.assertEqual(note.read_text(), "upload with [key of mimo] as before\n")
        self.ended(new, "done", "R1")
        _, text = self.follow_up(new, "next")  # the next round quotes the note as it is now
        self.assertIn(f"\n- {new}: done, not verified; its note: \"upload with [key of mimo] as before\"; ", text)
        self.assertNotIn(later, text)

    def test_the_note_after_the_turn_ceiling_names_its_limit_of_turns(self):
        from hansa import run
        m, [call] = self.turns_run(max_turns=7)
        prompt = " ".join(call["prompt"].split())
        for words in ("its limit of 7 turns", "has been stopped", f"{run.WRAP_UP_MIN} minutes", "will not ask again",
                      "start nothing long", "half-edited", "what is done"):
            self.assertIn(words, prompt)
        self.assertNotIn("time limit", prompt)
        self.assertTrue(m["error"].startswith("stopped at the ceiling of 7 turns;"), m["error"])

    def test_a_failed_continuation_that_wrote_to_the_record_ends_with_the_notes_from_before_it(self):
        from hansa import run
        m, calls = self.ceiling_run(env={"FAKE_RESUME_FAIL": "1", "FAKE_RESUME_FAIL_ROWS": "1"})
        self.assertEqual(len(calls), 1)
        self.assertEqual((m["state"], m["error"]), ("failed", f"stopped at the ceiling of 240 minutes: {run.CEILING}"))
        text = (self.desk.tasks_dir / m["id"] / "result.md").read_text()
        self.assertTrue(text.startswith(run.STOPPED_NOTE + "Working through the slow tests."), text)
        self.assertIn("Bash: python3 -m unittest tests.test_slow", text)
        self.assertNotIn("Half a report", text)
        # the record does hold what the failed continuation wrote: read afresh, the notes would have it
        home = run.config_home(self.desk, "mimo", self.desk.settings()["providers"]["mimo"])
        self.assertIn("Half a report", run.notes_of(home, m["session_id"]))

    def test_a_verification_holds_with_notes_and_suggests_merging(self):
        _, tid, vid = self.task_with_verdict("holds, with notes")
        self.assertEqual(self.desk.meta(vid)["verdict"], "holds, with notes")
        self.assertIn(f"{vid}: holds, with notes", self.hansa("show", tid))
        self.assertIn(f"next: hansa merge {tid}", self.hansa("show", tid))
        self.assertIn(f"{vid} · done", self.hansa("show", vid))
        self.assertIn("verdict: holds, with notes", self.hansa("show", vid))
        self.assertIn("VERDICT: holds, with notes", self.hansa("show", vid, "--report"))

    def test_verification_with_notes_post_reads_notes_before_merge(self):
        tid, vid, nxt = self.verdict_message("holds, with notes")
        self.assertIn(f"hansa show {vid} --report", nxt)
        self.assertIn("its notes", nxt)
        self.assertIn(f"hansa merge {tid}", nxt)
        self.assertLess(nxt.index("--report"), nxt.index("hansa merge"))
        self.assertNotIn("hansa close", nxt)

    def added_gaps(self):
        return json.loads((self.desk.state_dir / "gaps.json").read_text())

    def test_gap_add(self):
        session = {"pid": 123, "start": "session start"}
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_PID": "123", "HANSA_ROLE": "page"}), \
                unittest.mock.patch("hansa.notify.proc_start", return_value=session["start"]), \
                unittest.mock.patch("hansa.gaps.now", return_value=1700000000):
            out = self.hansa("gaps", "add", "Output clips a filename", "Only in narrow windows")
        self.assertEqual(out, self.hansa("gaps", "show", "n1"))
        self.assertEqual(self.added_gaps(), [{
            "id": "n1", "text": "Output clips a filename", "by": "coordinator", "session": session, "kept": 1700000000,
            "mark": {"kind": "later", "why": "Only in narrow windows", "by": "coordinator",
                     "session": session, "at": 1700000000}}])
        with unittest.mock.patch("hansa.cli.getpass.getuser", return_value="operator"):
            shell = self.hansa("gaps", "add", "Old report has a typo", "Archived")
        self.assertEqual(shell, self.hansa("gaps", "show", "n2"))
        note = self.added_gaps()[1]
        for record in (note, note["mark"]):
            self.assertEqual(record["by"], "operator")
            self.assertNotIn("session", record)

    def test_gap_store_denied(self):
        self.hansa("gaps", "add", "Clipped name", "Rare")
        path = self.desk.root / ".hansa" / "gaps.json"
        self.assertTrue(path.is_file())
        settings = json.loads((self.desk.root / ".claude" / "settings.json").read_text())
        for tool in ("Read", "Edit"):
            self.assertIn(f"{tool}(/{path.parent}/**)", settings["permissions"]["deny"])

    def test_gap_store_damage(self):
        _, _, nid = self.queued_gap_note()
        path = self.desk.state_dir / "gaps.json"
        path.write_text('[{"id":"n1","text":"interrupted')
        before = path.read_bytes()
        for args in (("add", "Another gap", "Rare"), ("mark", "n1", "fixed", "Done")):
            self.assertIn("gaps.json", self.refused("gaps", *args))
        with contextlib.redirect_stderr(io.StringIO()) as warning:
            self.assertIn(nid, self.hansa("gaps"))
            self.assertIn("known gaps: 1 not marked", self.hansa("status"))
        self.assertIn("gaps.json", warning.getvalue())
        self.assertEqual(path.read_bytes(), before)

    def test_gap_ids(self):
        self.hansa("gaps", "add", "First", "Rare")
        _, vid, verification = self.queued_gap_note()
        self.desk = Desk(self.desk.root)
        self.hansa("gaps", "add", "Next", "Rare")
        self.assertEqual([n["id"] for n in self.added_gaps()], ["n1", "n2"])
        self.assertIn("First", self.hansa("gaps", "show", "n1"))
        self.assertEqual(verification, f"{vid}.1")
        for unknown in ("n01", "n1.1", "n3", "../n1"):
            self.assertIn("no known gap", self.refused("gaps", "show", unknown))

    def test_gap_add_usage(self):
        for args in ((), ("what",), ("", "rare"), (" \t", "rare"), ("what", ""), ("what", " \n"),
                     ("what", "rare", "extra"), ("what", "rare", "--all")):
            with self.subTest(args=args):
                self.assertIn('hansa gaps add "what" "why it can wait"', self.refused("gaps", "add", *args))
        self.assertFalse((self.desk.state_dir / "gaps.json").exists())
        help_text = " ".join(self.hansa("help", "gaps").split())
        for words in ('hansa gaps add "what" "why it can wait"', "known gaps", "later", "oldest", "wontfix"):
            self.assertIn(words, help_text)

    def test_gap_keys(self):
        from hansa import gaps
        known, saved, current = "sk-before-0001", 'sk-later-\\"quoted', "sk-current-0003"
        self.desk.write_key("first", known)
        both = f"{known} and {saved} and {current}"
        out = self.hansa("gaps", "add", "Seen " + both, "Rare " + both)
        self.assertNotIn(known, out)
        self.assertEqual(out.count("[key of first]"), 2)
        self.desk.write_key("second", saved)
        note = self.added_gaps()[0]
        for text in (note["text"], note["mark"]["why"]):
            self.assertIn("[key of first] and [key of second]", text)
            self.assertNotIn(known, text)
            self.assertNotIn(saved, text)
        # As for the page, also cover a key present at read time without a scrub.
        self.desk.key_file("third").write_text(current + "\n")
        for shown in (self.hansa("gaps", "show", "n1"), self.hansa("gaps", "--all"), json.dumps(gaps.page_list(self.desk))):
            self.assertEqual(shown.count("[key of first] and [key of second] and [key of third]"), 2)
            self.assertNotIn(current, shown)
        self.hansa("gaps", "mark", "n1", "fixed", "Fixed " + current)
        self.assertEqual(self.added_gaps()[0]["mark"]["why"], "Fixed [key of third]")

    def test_gap_duplicates(self):
        with unittest.mock.patch("hansa.gaps.now", return_value=1700000000):
            for _ in range(11):
                self.hansa("gaps", "add", "Same text", "Same reason")
        lines = self.hansa("gaps", "--all").splitlines()
        self.assertEqual([line.split()[0] for line in lines], [f"n{i}" for i in range(1, 12)])
        for line in lines:
            self.assertIn("Same text  [later] Same reason", line)

    def test_gap_marks(self):
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_PID": "123"}), \
                unittest.mock.patch("hansa.notify.proc_start", return_value="original"):
            self.hansa("gaps", "add", "A typo", "Uncommon")
        original = self.added_gaps()[0]
        original.pop("mark")
        for kind in ("fixed", "later", "wontfix"):
            self.assertIn("why is required", self.refused("gaps", "mark", "n1", kind, "  "))
            with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "operator"}), \
                    unittest.mock.patch("hansa.gaps.now", return_value=1800000000):
                self.hansa("gaps", "mark", "n1", kind, "Reconsidered")
            note = self.added_gaps()[0]
            self.assertEqual(note.pop("mark"), {"kind": kind, "by": "operator", "why": "Reconsidered", "at": 1800000000})
            self.assertEqual(note, original)

    def test_gap_queue(self):
        _, vid, _ = self.queued_gap_note()
        self.hansa("gaps", "add", "Missing header", "Only on empty exports")
        self.assertIn("work task", self.refused("gaps", "mark", "n1", "queued", vid))
        self.assertIn("no task", self.refused("gaps", "mark", "n1", "queued", "t9999"))
        # A desk with several targets cannot infer a repository for an unassigned task.
        self.hansa("lane", "add", "other", "--repo", str(self.tmp / "other"))
        task = self.desk.new_task("Fix on either repository", state="failed")
        self.hansa("gaps", "mark", "n1", "queued", task, "Fix the export")
        retry = self.hansa("retry", task, "--fresh").split()[0]
        shown = self.hansa("gaps", "show", "n1")
        self.assertIn(f"fix task: {task}", shown)
        self.assertIn(f"latest retry: {retry}", shown)
        self.assertIn(f"[queued {task}] Fix the export", self.hansa("gaps", "--all"))
        self.desk.update(retry, lane="other", state="merged")
        Dispatcher(Desk(self.desk.root)).tick()
        mark = self.added_gaps()[0]["mark"]
        self.assertEqual((mark["kind"], mark["why"], mark["by"]), ("fixed", f"{retry} merged", "hansa"))
        self.assertIn("mark: fixed", self.hansa("gaps", "mark", "n1", "queued", task))
        for state, command in (("done", "close"), ("queued", "cancel")):
            fix = self.desk.new_task("Try again", lane="other", state=state)
            self.hansa("gaps", "mark", "n1", "queued", fix)
            self.hansa(command, fix)
            self.assertNotIn("mark", self.added_gaps()[0])
            self.assertIn(self.gap_mark_hint("n1"), self.hansa("gaps"))
            self.assertIn("known gaps: 2 not marked", self.hansa("status"))

    def test_gap_merge(self):
        _, fix, _ = self.two_lanes()
        _, _, nid = self.queued_gap_note()
        self.hansa("gaps", "add", "Missing header", "Rare")
        self.hansa("gaps", "add", "Old label", "Rare")
        for gap in (nid, "n1", "n2"):
            self.hansa("gaps", "mark", gap, "queued", fix)
        self.hansa("gaps", "mark", "n2", "later", "Separate change")
        self.hansa("merge", fix)
        for gap in (nid, "n1"):
            self.assertIn(f"why: {fix} merged", self.hansa("gaps", "show", gap))
        self.assertEqual(self.added_gaps()[1]["mark"]["why"], "Separate change")

    def test_gap_show(self):
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "operator"}), \
                unittest.mock.patch("hansa.gaps.now", return_value=1700000000):
            self.hansa("gaps", "add", "Clipped\nmark: fixed", "Rare")
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}), \
                unittest.mock.patch("hansa.gaps.now", return_value=1800000000):
            self.hansa("gaps", "mark", "n1", "wontfix", "Outside scope")
        shown = self.hansa("gaps", "show", "n1")
        stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(t))
        for line in ("n1 · added by operator", "kept: " + stamp(1700000000), "mark: wontfix",
                     "why: Outside scope", "by: coordinator", "marked: " + stamp(1800000000), "  Clipped", "  mark: fixed"):
            self.assertIn(line, shown.splitlines())

    def test_gap_later_summary(self):
        with unittest.mock.patch("hansa.gaps.now", return_value=1600000000):
            self.hansa("gaps", "add", "Oldest", "Rare")
        _, vid, nid = self.queued_gap_note()
        day = time.strftime("%Y-%m-%d", time.localtime(1600000000))
        one = f"later: 1 (oldest kept {day})"
        self.assertEqual(self.hansa("gaps").splitlines()[-2:], [self.gap_mark_hint(nid), one])
        self.hansa("gaps", "mark", nid, "later", "Next release")
        self.hansa("gaps", "mark", "n1", "later", "New reason")
        self.assertEqual(self.hansa("gaps").splitlines(), ["no known gaps not marked", f"later: 2 (oldest kept {day})"])
        self.hansa("gaps", "mark", "n1", "fixed", "Done")
        kept = self.desk.meta(vid)["verification_notes"][0]["kept"]
        self.assertIn("later: 1 (oldest kept " + time.strftime("%Y-%m-%d", time.localtime(kept)), self.hansa("gaps"))
        self.hansa("gaps", "mark", nid, "wontfix", "Out of scope")
        self.assertEqual(self.hansa("gaps").strip(), "no known gaps not marked")

    def test_gap_all(self):
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "operator"}), \
                unittest.mock.patch("hansa.gaps.now", return_value=1600000000):
            self.hansa("gaps", "add", "First", "Rare")
        tid, _, nid = self.queued_gap_note()
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}):
            self.hansa("gaps", "mark", "n1", "fixed", "Done")
            self.hansa("gaps", "add", "Last", "Rare")
        self.assertEqual(self.hansa("gaps", "--all").splitlines(), [
            "n1  added by operator  First  [fixed] Done",
            f"{nid}  {tid}  - A gap.  [not marked]", self.gap_mark_hint(nid),
            "n2  added by coordinator  Last  [later] Rare"])

    def test_gap_helpers(self):
        from hansa import helper_bash
        self.assertIn("gaps add", helper_bash.refusal('hansa gaps add "Missing heading" "Rare"'))
        self.assertEqual(helper_bash.refusal("hansa gaps show n1"), "")

    def test_gap_text_stays(self):
        _, vid, nid = self.queued_gap_note()
        self.hansa("gaps", "add", "Wrong detail", "Rare")
        for gap in ("n1", nid):
            for args in (("edit", gap, "Changed"), ("remove", gap), ("delete", gap)):
                self.assertIn("use hansa gaps", self.refused("gaps", *args))
            self.hansa("gaps", "mark", gap, "wontfix", "Incorrect")
        self.hansa("gaps", "add", "Correct detail", "Rare")
        self.assertEqual([n["text"] for n in self.added_gaps()], ["Wrong detail", "Correct detail"])
        self.assertEqual(self.desk.meta(vid)["verification_notes"][0]["text"], "- A gap.")

    def test_gap_upgrade(self):
        _, vid, nid = self.queued_gap_note()
        self.hansa("gaps", "mark", nid, "later", "Rare")
        path = self.desk.tasks_dir / vid / "meta.json"
        old = path.read_bytes()
        self.assertIn(nid, self.hansa("gaps", "--all"))
        self.assertFalse((self.desk.state_dir / "gaps.json").exists())
        self.hansa("gaps", "add", "Another gap", "Rare")
        self.hansa("gaps", "mark", "n1", "fixed", "Done")
        before = self.hansa("gaps", "--all")
        self.desk = Desk(self.desk.root)
        Dispatcher(self.desk).tick()
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(self.hansa("gaps", "--all"), before)
        self.assertIn("[fixed] Done", before)
        self.assertIn("[later] Rare", before)

    def test_verification_gaps_collect_three_items_and_post_the_count(self):
        from hansa import notify
        before = now()
        tid, vid = self.gaps_verification("## Notes\n- Restart during cleanup.\n- Old settings.\n- Failed write.")
        self.assertEqual(self.hansa("gaps").splitlines(), [
            f"{vid}.1  {tid}  - Restart during cleanup.",
            self.gap_mark_hint(f"{vid}.1"),
            f"{vid}.2  {tid}  - Old settings.",
            self.gap_mark_hint(f"{vid}.2"),
            f"{vid}.3  {tid}  - Failed write.",
            self.gap_mark_hint(f"{vid}.3")])
        shown = self.hansa("gaps", "show", f"{vid}.1")
        for word in (f"{vid}.1", tid, "Add hello.txt", "not marked", "why: —", "kept:", "- Restart during cleanup."):
            self.assertIn(word, shown)
        self.assertEqual(shown.splitlines()[-1],
                         self.gap_mark_hint(f"{vid}.1"))
        notes = self.desk.meta(vid)["verification_notes"]
        self.assertEqual([(n["id"], n["task"], n["title"]) for n in notes],
                         [(f"{vid}.{i}", tid, "Add hello.txt") for i in (1, 2, 3)])
        self.assertTrue(all(before <= n["kept"] <= now() for n in notes))
        post = notify.task_line(self.desk, self.desk.meta(vid))
        self.assertIn("kept 3 notes (hansa gaps)", post)

    def test_verification_gaps_give_each_unmarked_note_the_mark_command(self):
        tid, vid = self.gaps_verification("## Notes\n- First gap.\n- Second gap.")
        self.assertEqual(self.hansa("gaps").splitlines(), [
            f"{vid}.1  {tid}  - First gap.",
            self.gap_mark_hint(f"{vid}.1"),
            f"{vid}.2  {tid}  - Second gap.",
            self.gap_mark_hint(f"{vid}.2")])
        shown = self.hansa("gaps", "show", f"{vid}.2")
        self.assertEqual(shown.splitlines()[-1],
                         self.gap_mark_hint(f"{vid}.2"))

    def test_verification_gaps_show_indents_note_lines_under_a_note_label(self):
        copied = self.gap_mark_hint("t9999.1")
        _, vid = self.gaps_verification("## Notes\n- A gap.\n" + copied)
        nid = f"{vid}.1"
        self.assertEqual(self.desk.meta(vid)["verification_notes"][0]["text"], "- A gap.\n" + copied)
        lines = self.hansa("gaps", "show", nid).splitlines()
        label = lines.index("note:")
        self.assertEqual(lines[label + 1:label + 3], ["  - A gap.", "  " + copied])
        self.assertEqual([x for x in lines if x.startswith("next:")],
                         [self.gap_mark_hint(nid)])
        self.assertEqual(lines[-1], self.gap_mark_hint(nid))

    def test_verification_gaps_show_and_list_write_escapes_as_text(self):
        tid, vid = self.gaps_verification("## Notes\n- Seen \x1b[31mred\x1b[0m twice.")
        nid = f"{vid}.1"
        listed = self.hansa("gaps")
        shown = self.hansa("gaps", "show", nid)
        self.assertIn(f"{nid}  {tid}  - Seen \\x1b[31mred\\x1b[0m twice.", listed.splitlines())
        self.assertIn("  - Seen \\x1b[31mred\\x1b[0m twice.", shown.splitlines())
        for text in (listed, shown):
            self.assertNotIn("\x1b", text)

    def test_verification_gaps_show_and_all_write_a_mark_why_escapes_as_text(self):
        _, vid = self.gaps_verification("## Notes\n- A gap.")
        nid = f"{vid}.1"
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}):
            self.hansa("gaps", "mark", nid, "later", "because \x1b[31mred\x1b[0m")
        shown = self.hansa("gaps", "show", nid)
        listed = self.hansa("gaps", "--all")
        self.assertIn("why: because \\x1b[31mred\\x1b[0m", shown.splitlines())
        self.assertIn("[later] because \\x1b[31mred\\x1b[0m", listed)
        for text in (shown, listed):
            self.assertNotIn("\x1b", text)

    def test_verification_gaps_marked_notes_show_their_mark_and_no_mark_command(self):
        tid, vid = self.gaps_verification("## Notes\n- A gap.")
        nid = f"{vid}.1"
        self.hansa("gaps", "mark", nid, "later", "when that code changes")
        listed = self.hansa("gaps", "--all")
        self.assertIn(f"{vid}.1  {tid}  - A gap.  [later] when that code changes", listed)
        for out in (listed, self.hansa("gaps", "show", nid)):
            self.assertIn("later", out)
            self.assertIn("when that code changes", out)
            self.assertNotIn("next: hansa gaps mark", out)
        self.assertNotIn(nid, self.hansa("gaps"))

    def test_verification_gaps_split_a_plain_notes_line(self):
        tid, vid = self.gaps_verification(
            "Evidence first.\n\nNotes:\n- Restart during cleanup.\n- Old settings.\n- Failed write.")
        self.assertEqual([n["text"] for n in self.desk.meta(vid)["verification_notes"]],
                         ["- Restart during cleanup.", "- Old settings.", "- Failed write."])
        self.assertEqual(len(self.hansa("gaps").splitlines()), 6)
        self.assertIn(f"{vid}.3  {tid}  - Failed write.", self.hansa("gaps"))

    def test_verification_gaps_stop_at_not_looked_at(self):
        tid = None
        gap = "- A gap."
        for before, expected, after in (
            ("Notes:", [gap], "\nNot looked at:\n- Phone width"),
            ("## Notes", [gap], "\nNot looked at: nothing I know of"),
            ("## Notes", [gap], "\n## Not looked at:\n- Phone width"),
            ("## Notes", [gap], "\nNot looked at:\n- Phone width"),
            ("Notes:", [gap], "Not looked at: phone"),
            ("Not looked at:\n- Phone width\n\n## Notes", [gap], ""),
            ("## Notes", [f"{gap}\n  Not looked at: phone", "- Another gap."], ""),
            ("## Notes", [gap], "\n**Not looked at**:\n- Phone width"),
            ("## Notes", [gap], "\n__Not looked at__:\n- Phone width"),
        ):
            report = "\n".join([before, *expected, after]).rstrip()
            with self.subTest(report=report):
                tid, vid = self.gaps_verification(report, tid=tid)
                listed = self.hansa("gaps")
                notes = self.desk.meta(vid)["verification_notes"]
                self.assertEqual([n["text"] for n in notes], expected, listed)
                for i, note in enumerate(expected, 1):
                    self.assertIn(f"{vid}.{i}  {tid}  {note.splitlines()[0]}", listed)
                    self.assertIn("\n".join("  " + line for line in note.splitlines()),
                                  self.hansa("gaps", "show", f"{vid}.{i}"))
                if after:
                    self.assertIn(after.strip(), self.hansa("show", vid, "--report"))

    def test_verification_gaps_recognize_formatted_not_looked_at_outside_code(self):
        from hansa.gaps import split_notes

        report = "```md\nNot looked at: an example\n```\n## Notes\n- A gap.\n"
        for marker in ("not looked at:", "**Not looked at:**", "### __not looked at:__"):
            with self.subTest(marker=marker):
                self.assertEqual(split_notes(report + f"{marker}\n- Phone width\n## Notes\n- Later text"),
                                 ["- A gap."])

    def test_verification_gaps_split_a_bold_notes_line_and_numbered_items(self):
        tid, vid = self.gaps_verification(
            "**Notes:**\n1. Restart during cleanup.\n2. Old settings.\n3. Failed write.")
        self.assertEqual([n["text"] for n in self.desk.meta(vid)["verification_notes"]],
                         ["1. Restart during cleanup.", "2. Old settings.", "3. Failed write."])

    def test_verification_gaps_prefer_a_notes_heading_after_a_plain_line(self):
        tid, vid = self.gaps_verification("Notes:\n- Plain gap.\n\n## Notes\n- Heading gap.")
        self.assertEqual([n["text"] for n in self.desk.meta(vid)["verification_notes"]], ["- Heading gap."])

    def test_verification_gaps_plain_line_without_a_list_keeps_the_report_pointer(self):
        tid, vid = self.gaps_verification("Notes:\nJust prose.")
        notes = self.desk.meta(vid)["verification_notes"]
        self.assertEqual(len(notes), 1)
        self.assertIn("notes could not be split", self.hansa("gaps", "show", f"{vid}.1"))

    def test_verification_gaps_keep_subitems_and_use_the_last_notes_heading(self):
        tid, vid = self.gaps_verification(
            "# Notes\n- Superseded.\n# Evidence\n```md\n## Notes\n- Quoted.\n```\n"
            "###### Notes ######\n- Restart.\n  Continued evidence.\n  - A sub-item.\n    1. More evidence.\n\n"
            "- " + "x" * 180 + "\n# After\n- Not a note.")
        self.assertEqual(self.hansa("gaps").splitlines(),
                         [f"{vid}.1  {tid}  - Restart.",
                          self.gap_mark_hint(f"{vid}.1"),
                          f"{vid}.2  {tid}  - " + "x" * 157 + "…",
                          self.gap_mark_hint(f"{vid}.2")])
        shown = self.hansa("gaps", "show", f"{vid}.1")
        self.assertIn("  - Restart.\n    Continued evidence.\n    - A sub-item.\n      1. More evidence.", shown)
        for word in ("Superseded", "Quoted", "Not a note", "VERDICT:"):
            self.assertNotIn(word, shown)

    def test_verification_gaps_unsplittable_reports_point_to_the_report(self):
        tid = None
        for report in ("No heading.", "## Notes\nNo list.", "## 附注\n- A gap.",
                       "# Notes\n- Earlier list.\n## Notes\n", "## Notes\n```\n- Example only.\n```"):
            with self.subTest(report=report):
                tid, vid = self.gaps_verification(report, tid=tid)
                notes = self.desk.meta(vid).get("verification_notes", [])
                self.assertEqual(len(notes), 1)
                shown = self.hansa("gaps", "show", f"{vid}.1")
                self.assertIn("notes could not be split", shown)
                self.assertIn(f"hansa show {vid} --report", shown)

    def test_verification_gaps_ignore_other_verdicts_and_old_verifications(self):
        tid = None
        for verdict in ("holds", "does not hold", "unsure"):
            tid, vid = self.gaps_verification("## Notes\n- A gap.", verdict, tid)
            self.assertNotIn("verification_notes", self.desk.meta(vid))
        old = self.desk.new_task("Old verification", kind="verify", parent=tid, state="done")
        self.desk.update(old, verdict="holds, with notes", finished=now() - 86400)
        (self.desk.tasks_dir / old / "result.md").write_text("## Notes\n- An old gap.")
        restarted = Dispatcher(Desk(self.desk.root))
        restarted.tick()
        self.assertEqual(self.hansa("gaps").strip(), "no known gaps not marked")
        self.assertEqual(self.hansa("gaps", "--all").strip(), "no known gaps")
        self.assertNotIn("known gaps:", self.hansa("status"))

    def test_verification_gaps_two_verifications_keep_distinct_ids_oldest_first(self):
        tid, first = self.gaps_verification("## Notes\n1. First gap.")
        _, second = self.gaps_verification("Notes\n=====\n* Second gap.", tid=tid)
        self.assertEqual(self.hansa("gaps").splitlines(),
                         [f"{first}.1  {tid}  1. First gap.",
                          self.gap_mark_hint(f"{first}.1"),
                          f"{second}.1  {tid}  * Second gap.",
                          self.gap_mark_hint(f"{second}.1")])
        self.assertIn("known gaps: 2 not marked (hansa gaps)", self.hansa("status"))

    def test_verification_gaps_marks_replace_and_survive_a_server_restart(self):
        tid, vid = self.gaps_verification("## Notes\n- A gap.")
        nid = f"{vid}.1"
        for kind, why in (("later", "when that code changes next"), ("fixed", "covered by the next change"),
                          ("wontfix", "outside the supported states")):
            before = now()
            with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}):
                self.hansa("gaps", "mark", nid, kind, why)
            self.assertNotIn(nid, self.hansa("gaps"))
            for out in (self.hansa("gaps", "--all"), self.hansa("gaps", "show", nid)):
                self.assertIn(kind, out)
                self.assertIn(why, out)
            mark = self.desk.meta(vid)["verification_notes"][0]["mark"]
            self.assertEqual((mark["kind"], mark["why"], mark["by"]), (kind, why, "coordinator"))
            self.assertTrue(before <= mark["at"] <= now())
            self.assertIn("coordinator", self.hansa("gaps", "show", nid))
        before_restart = self.hansa("gaps", "--all")
        self.desk = Desk(self.desk.root)
        Dispatcher(self.desk).tick()
        self.assertEqual(self.hansa("gaps", "--all"), before_restart)
        self.assertNotIn("known gaps:", self.hansa("status"))

    def test_verification_gaps_refuse_invalid_marks_without_changes(self):
        _, vid = self.gaps_verification("## Notes\n- A gap.")
        nid = f"{vid}.1"
        before = (self.desk.tasks_dir / vid / "meta.json").read_bytes()
        for args, words in (((nid, "later"), "why is required"),
                            ((nid, "later", "   "), "why is required"),
                            ((nid, "unknown", "a reason"), "mark must be fixed, later, wontfix or queued"),
                            ((f"{vid}.99", "later", "a reason"), f"no known gap {vid}.99"),
                            (("../../bad.1", "fixed", "a reason"), "no known gap")):
            with self.subTest(args=args):
                self.assertIn(words, self.refused("gaps", "mark", *args))
                self.assertEqual((self.desk.tasks_dir / vid / "meta.json").read_bytes(), before)
        self.assertIn("no known gap", self.refused("gaps", "show", "t9999.1"))

    def queued_gap_note(self):
        subject = self.desk.new_task("The work under review", lane="a", state="done")
        vid = self.record_gap_notes(subject, "## Notes\n- A gap.")
        return subject, vid, f"{vid}.1"

    def test_queued_gap_names_its_task_and_latest_retry_and_leaves_status(self):
        _, vid, nid = self.queued_gap_note()
        task = self.desk.new_task("Fix the gap")
        out = self.hansa("gaps", "mark", nid, "queued", task)
        self.assertIn("mark: queued", out)
        self.assertIn(f"fix task: {task}", out)
        self.assertNotIn("latest retry", out)
        mark = self.desk.meta(vid)["verification_notes"][0]["mark"]
        self.assertEqual((mark["kind"], mark["task"], mark["why"]), ("queued", task, ""))
        self.assertNotIn(nid, self.hansa("gaps"))
        self.assertNotIn("known gaps:", self.hansa("status"))
        self.assertTrue(self.hansa("gaps", "--all").rstrip().endswith(f"[queued {task}]"))
        self.hansa("gaps", "mark", nid, "queued", task, "Handle the old records")
        self.assertIn(f"[queued {task}] Handle the old records", self.hansa("gaps", "--all"))
        self.desk.update(task, state="failed")
        retry = self.hansa("retry", task, "--fresh").split()[0]
        shown = self.hansa("gaps", "show", nid)
        self.assertIn(f"fix task: {task}", shown)
        self.assertIn(f"latest retry: {retry}", shown)

    def test_queued_gap_refuses_unknown_verification_and_different_targets(self):
        subject, vid, nid = self.queued_gap_note()
        self.git_out("branch", "maintenance")
        separate = self.tmp / "separate"
        self.git_out("clone", "-q", str(self.repo), str(separate))
        self.hansa("lane", "add", "other", "--repo", str(separate))
        self.hansa("lane", "add", "backport", "--like", "a", "--base", "maintenance")
        other = self.desk.new_task("Work elsewhere", lane="other")
        backport = self.desk.new_task("Work on maintenance", lane="backport")
        unassigned = self.desk.new_task("Work on any lane")
        review = self.desk.new_task("Attempt to verify the fix", kind="verify", parent=subject)
        self.hansa("gaps", "mark", nid, "later", "Original decision")
        path = self.desk.tasks_dir / vid / "meta.json"
        before = path.read_bytes()
        for args, expected in (((), ("queued", "task id")),
                               (("t9999",), ("t9999", "no task")),
                               ((vid,), (vid, "verification", "work task")),
                               ((review,), (review, "verification", "work task")),
                               ((other,), (other, subject, "another repository")),
                               ((backport,), (backport, subject, "another base branch")),
                               ((unassigned,), (unassigned, "no known repository and base branch")),
                               ((other, "why", "extra"), ('queued T ["why"]',))):
            with self.subTest(args=args):
                out = self.refused("gaps", "mark", nid, "queued", *args)
                for words in expected:
                    self.assertIn(words, out)
                self.assertEqual(path.read_bytes(), before)

    def test_queued_gap_is_fixed_immediately_by_a_merged_task_or_retry(self):
        _, vid, nid = self.queued_gap_note()
        first = self.desk.new_task("Attempt the fix", lane="a", state="failed")
        merged = self.desk.new_task("Finish the fix", lane="a", state="merged", parent=first,
                                    merge_repo=str(self.repo.resolve()), merge_base="main")
        # The retry record is already written even if its parent's replaced_by never reached disk.
        for task in (merged, first):
            with self.subTest(task=task):
                out = self.hansa("gaps", "mark", nid, "queued", task, "Handle the old records")
                self.assertIn("mark: fixed", out)
                self.assertIn(f"why: {merged} merged", out)
                mark = self.desk.meta(vid)["verification_notes"][0]["mark"]
                self.assertEqual(set(mark), {"kind", "why", "by", "at"})
                self.assertEqual((mark["kind"], mark["why"], mark["by"]), ("fixed", f"{merged} merged", "hansa"))

    def test_queued_gap_reopens_when_the_work_is_closed_or_cancelled(self):
        _, vid, nid = self.queued_gap_note()
        for state, command in (("done", "close"), ("failed", "close"), ("blocked", "close"), ("queued", "cancel")):
            with self.subTest(state=state, command=command):
                task = self.desk.new_task("Fix the gap", lane="a", state=state)
                self.hansa("gaps", "mark", nid, "queued", task)
                self.hansa(command, task)
                self.assertNotIn("mark", self.desk.meta(vid)["verification_notes"][0])
                self.assertIn(nid, self.hansa("gaps"))
                self.assertIn("known gaps: 1 not marked", self.hansa("status"))

    def test_queued_gap_follows_open_retries_and_waits_if_the_failed_parent_is_restored(self):
        _, vid, nid = self.queued_gap_note()
        task = self.desk.new_task("Fix the gap", lane="a", state="failed")
        self.hansa("gaps", "mark", nid, "queued", task)
        self.desk.pause("Keep the retry queued")
        Dispatcher(self.desk).tick()
        self.assertIn(f"[queued {task}]", self.hansa("gaps", "--all"))
        retry = self.hansa("retry", task, "--fresh").split()[0]
        self.assertIn(f"{task} restored to failed", self.hansa("cancel", retry))
        self.assertEqual(self.desk.meta(vid)["verification_notes"][0]["mark"]["task"], task)
        self.assertNotIn("latest retry", self.hansa("gaps", "show", nid))
        retry = self.hansa("retry", task, "--fresh").split()[0]
        self.desk.update(retry, state="done")
        self.hansa("close", retry)
        self.assertIn(nid, self.hansa("gaps"))

    def test_queued_gap_reopens_when_a_running_fix_finishes_cancelled(self):
        from hansa import run
        _, vid, nid = self.queued_gap_note()
        task = self.desk.new_task("Fix the gap", lane="a")
        self.hansa("gaps", "mark", nid, "queued", task)
        proc = run.start(self.desk, task, "a", "claude")
        proc.wait(timeout=60)
        self.hansa("cancel", task)
        self.assertIn(f"[queued {task}]", self.hansa("gaps", "--all"))
        self.assertEqual(run.finish(self.desk, task, proc.returncode)["state"], "cancelled")
        self.assertNotIn("mark", self.desk.meta(vid)["verification_notes"][0])

    def test_replacing_a_queued_gap_leaves_only_the_new_mark_in_force(self):
        _, vid, nid = self.queued_gap_note()
        new_task = self.desk.new_task("New fix", lane="a", state="done")
        for kind, args in (("fixed", ("New reason",)), ("later", ("New reason",)), ("wontfix", ("New reason",)),
                           ("queued", (new_task, "New reason"))):
            with self.subTest(kind=kind):
                old = self.desk.new_task("Old fix", lane="a", state="done")
                self.hansa("gaps", "mark", nid, "queued", old, "Old reason")
                self.hansa("gaps", "mark", nid, kind, *args)
                self.hansa("close", old)
                mark = self.desk.meta(vid)["verification_notes"][0]["mark"]
                self.assertEqual((mark["kind"], mark["why"], mark.get("task")),
                                 (kind, "New reason", new_task if kind == "queued" else None))
        self.hansa("close", new_task)
        self.assertIn(nid, self.hansa("gaps"))

    def test_queued_gaps_recover_at_startup_and_on_the_next_merge_or_close(self):
        _, vid, nid = self.queued_gap_note()
        for repair in ("serve", "merge", "close"):
            with self.subTest(repair=repair):
                fix = self.desk.new_task("Fix the gap", lane="a", state="done")
                self.hansa("gaps", "mark", nid, "queued", fix)
                # Save the task's end without its note, as when the process stopped between writes.
                self.desk.update(fix, state="merged" if repair != "close" else "cancelled")
                self.assertIn(f"[queued {fix}]", self.hansa("gaps", "--all"))
                if repair == "serve":
                    Dispatcher(Desk(self.desk.root)).tick()
                elif repair == "merge":
                    _, other, _ = self.two_lanes(names=("repair-a.txt", "repair-b.txt"))
                    self.assertIn("merged into main", self.hansa("merge", other))
                else:
                    other = self.desk.new_task("Finished unrelated work", lane="a", state="done")
                    self.hansa("close", other)
                record = self.desk.meta(vid)["verification_notes"][0]
                if repair == "close":
                    self.assertNotIn("mark", record)
                else:
                    self.assertEqual(record["mark"]["why"], f"{fix} merged")

    def test_a_failed_gap_write_keeps_the_task_end_and_is_retried(self):
        _, vid, nid = self.queued_gap_note()
        task = self.desk.new_task("Finish the fix", lane="a", state="done")
        self.hansa("gaps", "mark", nid, "queued", task)
        update = Desk.update

        def fail_note_write(desk, tid, **fields):
            if tid == vid and "verification_notes" in fields:
                raise OSError("the note could not be saved")
            return update(desk, tid, **fields)

        with unittest.mock.patch.object(Desk, "update", fail_note_write), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIn("closed without merging", self.hansa("close", task))
        self.assertIn("could not settle queued known gaps", err.getvalue())
        self.assertIn(f"[queued {task}]", self.hansa("gaps", "--all"))
        Dispatcher(Desk(self.desk.root)).tick()
        self.assertIn(nid, self.hansa("gaps"))

    def test_verification_gaps_empty_desk_has_no_status_line(self):
        self.assertEqual(self.hansa("gaps").strip(), "no known gaps not marked")
        self.assertEqual(self.hansa("gaps", "--all").strip(), "no known gaps")
        self.assertNotIn("known gaps:", self.hansa("status"))

    def test_merging_with_notes_accepts_checks_and_release_files_and_names_the_report(self):
        for name, release_files, recheck in (("change.py", False, False), ("build.sh", True, False),
                                              ("other.py", False, True)):
            with self.subTest(name=name):
                d, tid, vid = self.task_with_verdict("holds, with notes", name, release_files)
                self.assertTrue(self.desk.meta(tid)["check"]["ok"])
                out = self.hansa("merge", tid, *(["--recheck"] if recheck else []))
                self.assertIn(f"{vid}: holds, with notes", out)
                self.assertIn(f"hansa show {vid} --report", out)
                self.assertNotIn("nothing verified", out)
                m = self.settle_merge(d, tid) if recheck else self.desk.meta(tid)
                self.assertEqual(m["state"], "merged")
                self.assertIsNone(m.get("unverified"))
                event = [e for e in self.events("task_merged") if e["task"] == tid][-1]
                self.assertNotIn("despite_check", event)

    def test_a_follow_up_counts_only_does_not_hold_after_holding_with_notes(self):
        d, tid, vid = self.task_with_verdict("holds, with notes")
        self.assertEqual(self.desk.meta(vid)["verdict"], "holds, with notes")
        new, text = self.follow_up(tid, "Cover the notes")
        self.assertIn(f"its verdict: holds, with notes", text)
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_VERDICT": "does not hold", "FAKE_HELLO": "follow.py"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.settle(d, new)
        from hansa.run import unverified_note
        note = unverified_note(self.desk, self.desk.meta(new))
        self.assertIn(f"{vid} verified {tid}", note)
        self.assertIn("not this one: what came after that verification", note)
        self.hansa("verify", new)
        vnew = self.desk.meta(new)["verify"]
        self.assertEqual(self.settle(d, vnew)["verdict"], "does not hold")
        self.assertIn('judged 0 of them "does not hold"', self.rounds_line(new)[0])  # earlier rounds only
        self.assert_rethink(new, vnew, None)  # one failed verification across both rounds
        later, _ = self.follow_up(new, "Try again")
        self.assertIn('judged 1 of them "does not hold"', self.rounds_line(later)[0])
        self.assert_rethink(later, None, None)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_the_page_shows_holds_with_notes_and_the_verification_with_the_report(self):
        _, tid, vid = self.task_with_verdict("holds, with notes")
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for language, verdict in (("en", "holds, with notes"), ("zh", "通过，有备注")):
            with self.subTest(language=language):
                r = subprocess.run(["node", str(harness), str(page), "status", language],
                                   input=json.dumps({"/api/status": views.status(self.desk)}),
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                text = json.loads(r.stdout)
                self.assertIn(verdict, text)
                self.assertIn(tid, text)
                self.assertIn(vid, text)

    def test_the_unverified_note_names_the_nearest_verdict_along_the_chain_even_one_that_did_not_hold(self):
        from hansa.run import unverified_note
        ids = []
        for i, verdict in enumerate(("holds", "does not hold", None)):  # t1 verified; its retry t2 failed; t3 retries t2
            tid = self.desk.new_task(f"Add a.py {i}", parent=ids[-1] if ids else None)
            fields = {"state": "done", "files": ["a.py"]}
            if verdict:
                v = self.desk.new_task("Run it", kind="verify", parent=tid)
                self.desk.update(v, state="done", verdict=verdict)
                fields["verify"] = v
            self.desk.update(tid, **fields)
            ids.append(tid)
        t1, t2, t3 = ids
        v2 = self.desk.meta(t2)["verify"]
        note = unverified_note(self.desk, self.desk.meta(t3))
        self.assertEqual(note, f"{t3} changed a.py, and no verification of {t3} held; {v2} verified {t2}, the earlier "
                               f"task it retries, and found it does not hold")
        self.assertNotIn(t1, note)  # the older verification that held says nothing of what came after
        self.desk.update(self.desk.meta(t2)["verify"], verdict="unsure")
        self.assertIn(f"{v2} verified {t2}, the earlier task it retries, and could not tell whether it holds",
                      unverified_note(self.desk, self.desk.meta(t3)))
        self.assertEqual(unverified_note(self.desk, self.desk.meta(t2)),
                         f"{t2} changed a.py, and its verification {v2} could not tell whether it holds")

    def test_web_gaps_api_requires_page_key_and_is_read_only(self):
        from hansa import gaps
        token = self.desk.web_token()
        for headers, query in (({}, ""), ({}, "?t=" + token), ({"Cookie": "hansa_t=" + token}, ""),
                               ({"Authorization": "Bearer wrong"}, "")):
            with unittest.mock.patch.object(gaps, "all_notes") as reader:
                self.assertEqual(self.web_request("/api/gaps" + query, headers=headers)[0], 403)
                reader.assert_not_called()
        headers = {"Authorization": "Bearer " + token}
        self.assertEqual(self.web_request("/api/gaps", headers=headers)[:2], (200, []))
        _, vid = self.known_gap_records()
        path = self.desk.tasks_dir / vid / "meta.json"
        before = path.read_bytes()
        self.assertEqual(len(self.web_request("/api/gaps", headers=headers)[1]), 3)
        self.assertEqual(self.web_request("/api/gaps", method="POST", headers={**headers, "X-Hansa": "1"},
                                         data=json.dumps({"id": f"{vid}.1", "kind": "fixed", "why": "No"}).encode())[0], 404)
        self.assertEqual(path.read_bytes(), before)

    def test_web_gaps_latest_mark_redacts_keys_and_keeps_closed_tasks(self):
        from hansa import gaps
        tid, vid = self.known_gap_records()
        nid = f"{vid}.3"
        key = 'example-gap-"quoted"-key'
        self.desk.change(vid, lambda m: {"verification_notes": [
            {**n, "text": n["text"] + key, "title": n["title"] + key} for n in m["verification_notes"]]})
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}), \
                unittest.mock.patch("hansa.gaps.now", return_value=1700000000):
            self.hansa("gaps", "mark", nid, "fixed", "<i>covered-now-key</i> " + key)
        # A key saved after the mark must also be scrubbed when the page reads the records.
        self.desk.secrets_dir.mkdir(exist_ok=True)
        self.desk.key_file("mimo").write_text("covered-now-key\n")
        self.desk.key_file("other").write_text(key + "\n")
        before = (self.desk.tasks_dir / vid / "meta.json").read_bytes()
        self.desk = Desk(self.desk.root)
        headers = {"Authorization": "Bearer " + self.desk.web_token()}
        code, rows, _ = self.web_request("/api/gaps", headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual([n["id"] for n in rows], [f"{vid}.{i}" for i in (1, 2, 3)])
        self.assertEqual(rows, gaps.page_list(self.desk))
        self.assertEqual(rows[2]["mark"], {"kind": "fixed", "why": "<i>[key of mimo]</i> [key of other]",
                                           "by": "coordinator", "at": 1700000000})
        self.assertIn("<b>x</b>", rows[0]["text"])
        self.assertNotIn(key, json.dumps(rows))
        self.assertNotIn("covered-now-key", json.dumps(rows))
        self.assertEqual((self.desk.tasks_dir / vid / "meta.json").read_bytes(), before)
        self.assertEqual(rows[0]["task"], tid)
        self.assertIn("[key of other]", rows[0]["title"])
        code, detail, _ = self.web_request("/api/task?id=" + tid, headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(detail["meta"]["closed"], "no further work")
        self.assertIn("Closed <b>task</b>", detail["text"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_web_gaps_page_filters_translates_plain_text_and_opens_closed_task_details(self):
        from hansa import web
        tid, vid = self.known_gap_records()
        fix = self.desk.new_task("Fix the gap")
        self.desk.change(vid, lambda m: {"verification_notes": [*m["verification_notes"],
                         {"id": f"{vid}.4", "task": tid, "title": m["title"], "kept": now(), "text": "- A queued gap."}]})
        self.hansa("gaps", "mark", f"{vid}.4", "queued", fix, "Use the saved settings")
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "<b>operator</b>"}):
            self.hansa("gaps", "add", "<b>Clipped name</b>", "Only on old reports")
        with unittest.mock.patch.dict(os.environ, {"HANSA_ROLE": "coordinator"}):
            self.hansa("gaps", "mark", "n1", "later", "Only on <i>old</i> reports")
        headers = {"Authorization": "Bearer " + self.desk.web_token()}
        replies = {"/api/gaps": self.web_request("/api/gaps", headers=headers)[1],
                   "/api/task?id=" + tid: self.web_request("/api/task?id=" + tid, headers=headers)[1],
                   "/api/task?id=" + fix: self.web_request("/api/task?id=" + fix, headers=headers)[1],
                   "pagePreferences": {"session": {"hansa.token": "example-page-key"}}}
        self.assertEqual(replies["/api/gaps"][3]["mark"]["task"], fix)
        added = replies["/api/gaps"][4]
        self.assertEqual(set(added), {"id", "by", "text", "mark"})
        self.assertEqual((added["id"], added["by"], added["mark"]["by"]), ("n1", "<b>operator</b>", "coordinator"))
        harness = self.tmp / "gaps-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(web.UI), "gaps", language],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"ok": True})

    def test_web_notes_missing_and_empty(self):
        from hansa import notes
        (self.desk.notes_dir / "PROJECT.md").unlink()
        self.assertEqual(notes.page_list(self.desk), [])
        self.desk.notes_dir.rmdir()
        self.assertEqual(notes.page_list(self.desk, True), [])
        self.assertFalse(self.desk.notes_dir.exists())

    def test_web_notes_list_headings_dates_order_and_archive(self):
        from hansa import notes
        root = self.desk.notes_dir
        (root / "PROJECT.md").unlink()
        text = "# 当前工作\n待办\n```\n# not a heading\n```\n## 下一步 ###\n"
        (root / "中文.md").write_text(text, encoding="utf-8")
        (root / "older.md").write_text("# Older\n")
        (root / "archive").mkdir()
        (root / "archive" / "done.md").write_text("# Done\n")
        (root / "other").mkdir()
        (root / "other" / "hidden.md").write_text("# Hidden\n")
        os.utime(root / "older.md", (10, 10))
        os.utime(root / "中文.md", (20, 20))
        (root / "notes-sub").mkdir()
        (root / "notes-sub" / "deep").mkdir()
        (root / "notes-sub" / "deep" / "deep.md").write_text("# Deep\n")
        (root / "archive" / "sub").mkdir()
        (root / "archive" / "sub" / "old.md").write_text("# Old\n")
        for p in ((root / "other" / "hidden.md"), root / "notes-sub" / "deep" / "deep.md",
                  root / "archive" / "sub" / "old.md"):
            os.utime(p, (5, 5))
        files = notes.page_list(self.desk)
        self.assertEqual([f["name"] for f in files], ["中文.md", "older.md", "notes-sub/deep/deep.md",
                                                      "other/hidden.md"])
        deep = next(f for f in files if f["name"] == "notes-sub/deep/deep.md")
        self.assertEqual(notes.page_note(self.desk, "", deep["id"])["text"], "# Deep\n")
        self.assertIn("notes/notes-sub/deep/deep.md", notes.list_text(self.desk))
        self.assertEqual(files[0]["size"], len(text.encode()))
        self.assertEqual(files[0]["modified"], 20)
        self.assertEqual(files[0]["headings"], notes.headings(text.splitlines(keepends=True)))
        self.assertIn("## 下一步", notes.list_text(self.desk))
        self.assertEqual(notes.page_note(self.desk, "中文.md")["text"], text)
        self.assertEqual(notes.page_note(self.desk, "", files[0]["id"])["text"], text)
        self.assertEqual({f["name"] for f in notes.page_list(self.desk, True)},
                         {"中文.md", "older.md", "archive/done.md", "archive/sub/old.md", "other/hidden.md",
                          "notes-sub/deep/deep.md"})
        self.assertEqual(notes.page_note(self.desk, "archive/done.md")["text"], "# Done\n")

    def test_web_notes_links_and_special_files_are_never_opened(self):
        from hansa import notes
        root = self.desk.notes_dir
        (root / "PROJECT.md").unlink()
        (root / "good.md").write_text("# Good\n")
        outside = self.tmp / "outside-note"
        outside.write_text("private")
        (root / "inside-link").symlink_to(root / "good.md")
        (root / "outside-link").symlink_to(outside)
        os.link(outside, root / "hard-link")
        os.mkfifo(root / "pipe")
        real_open, opened = os.open, []
        def tracked(path, *args, **kwargs):
            opened.append(path)
            return real_open(path, *args, **kwargs)
        with unittest.mock.patch.object(notes.os, "open", tracked):
            self.assertEqual([f["name"] for f in notes.page_list(self.desk)], ["good.md"])
            for name in ("inside-link", "outside-link", "hard-link", "pipe"):
                with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                    notes.page_note(self.desk, name)
                self.assertNotIn(name, opened)
        self.assertEqual(outside.read_text(), "private")

    def test_web_notes_refuse_directory_links(self):
        from hansa import notes
        root = self.desk.notes_dir
        (root / "PROJECT.md").unlink()
        outside = self.tmp / "outside-notes"
        outside.mkdir()
        (outside / "private.md").write_text("private")
        (root / "archive").symlink_to(outside, target_is_directory=True)
        self.assertEqual(notes.page_list(self.desk, True), [])
        with self.assertRaises(OSError):
            notes.page_note(self.desk, "archive/private.md")
        (root / "archive").unlink()
        root.rmdir()
        root.symlink_to(outside, target_is_directory=True)
        self.assertEqual(notes.page_list(self.desk, True), [])
        with self.assertRaises(OSError):
            notes.page_note(self.desk, "private.md")

    def test_web_notes_refuse_paths_before_opening_anything(self):
        from hansa import notes
        for name in ("../settings.json", str(self.desk.settings_path), "other/note.md", "archive/../note.md",
                     "archive/sub/note.md", "", ".", "archive/", "archive//note.md", "bad\0name"):
            with self.subTest(name=name), unittest.mock.patch.object(notes.os, "open") as opened:
                with self.assertRaises(ValueError):
                    notes.page_note(self.desk, name)
                opened.assert_not_called()

    def test_web_notes_recheck_inode_when_a_file_is_replaced_during_open(self):
        from hansa import notes
        root = self.desk.notes_dir
        outside = self.tmp / "outside-note"
        outside.write_text("private")
        original_open = os.open
        for replacement in ("symlink", "hardlink"):
            path = root / (replacement + ".md")
            path.write_text("safe")
            def swapped(name, *args, **kwargs):
                if name == path.name:
                    path.unlink()
                    if replacement == "symlink":
                        path.symlink_to(outside)
                    else:
                        os.link(outside, path)
                return original_open(name, *args, **kwargs)
            with self.subTest(replacement=replacement), unittest.mock.patch.object(notes.os, "open", swapped):
                with self.assertRaises((OSError, ValueError)):
                    notes.page_note(self.desk, path.name)
            path.unlink()

        (root / "fresh.md").write_text("# Safe\n")
        original_headings = notes.headings
        def linked_during_read(lines):
            found = original_headings(lines)
            os.link(root / "fresh.md", self.tmp / "second-link")
            return found
        with unittest.mock.patch.object(notes, "headings", linked_during_read):
            with self.assertRaises(ValueError):
                notes.page_note(self.desk, "fresh.md")

    def test_web_notes_limit_utf8_and_list_binaries_without_text(self):
        from hansa import notes
        root, limit = self.desk.notes_dir, notes.PAGE_LIMIT
        (root / "large.md").write_bytes(b"x" * (5 * limit) + b"\n# Beyond preview\n")
        large = notes.page_note(self.desk, "large.md")
        self.assertEqual(large["text"], "x" * limit)
        self.assertTrue(large["truncated"])
        self.assertEqual(large["headings"][-1][2], "Beyond preview")
        (root / "split.md").write_bytes(b"x" * (limit - 1) + "中文".encode())
        split = notes.page_note(self.desk, "split.md")
        self.assertFalse(split["binary"])
        self.assertEqual(split["text"], "x" * (limit - 1))
        for name, raw in (("nul.bin", b"# heading\n\0"), ("invalid.bin", b"\xff\xfe"),
                          ("tail.bin", b"x" * (limit + 1) + b"\xff")):
            (root / name).write_bytes(raw)
            with self.subTest(name=name):
                item = notes.page_note(self.desk, name)
                self.assertTrue(item["binary"])
                self.assertEqual(item["text"], "")
                self.assertEqual(item["headings"], [])
                listed = next(f for f in notes.page_list(self.desk) if f["name"] == name)
                self.assertTrue(listed["binary"])

    def test_web_notes_redact_keys_in_names_headings_text_and_cut_boundary_without_writing(self):
        from hansa import notes
        key = "sk-test-notes-0123456789"
        self.desk.write_key("mimo", key)
        name = key + ".md"
        raw = f"# {key}\n中文 <b> {key}\n".encode()
        path = self.desk.notes_dir / name
        path.write_bytes(raw)
        listed = notes.page_list(self.desk)
        self.assertNotIn(key, json.dumps(listed))
        entry = next(item for item in listed if item["name"] == "[key of mimo].md")
        item = notes.page_note(self.desk, "", entry["id"])
        self.assertNotIn(key, json.dumps(item))
        self.assertIn("[key of mimo]", item["text"])
        self.assertEqual(path.read_bytes(), raw)
        cut = self.desk.notes_dir / "cut.md"
        cut.write_bytes(b"x" * (notes.PAGE_LIMIT - 10) + key.encode())
        self.assertNotIn(key[:10], notes.page_note(self.desk, "cut.md")["text"])

    def test_web_notes_api_requires_bearer_and_refuses_unsafe_names(self):
        from hansa import notes
        headers = {"Authorization": "Bearer " + self.desk.web_token()}
        handler = self.web_handler(self.desk)
        (self.desk.notes_dir / "read.md").write_text("# Read\n")
        for path in ("/api/notes", "/api/notes?archived=1", "/api/note?name=read.md"):
            for credentials in ({}, {"Authorization": "Bearer wrong"}):
                with unittest.mock.patch.object(notes, "_page_folder") as folder:
                    self.assertEqual(self.web_handler_request(handler, path, headers=credentials)[0], 403)
                    folder.assert_not_called()
            self.assertEqual(self.web_handler_request(handler, path, headers=headers)[0], 200)
        # The handler is already started and the request runs in this thread. notes.os is the os module, so
        # a background thread's (the server's pulse, say) open goes on to the real one, unseen by the test.
        real_open, request_thread = os.open, threading.get_ident()
        for name in ("../settings.json", str(self.desk.settings_path), "other/note.md"):
            opened = unittest.mock.Mock(name="os.open in the request's thread")
            def watched(*args, **kwargs):
                return (opened if threading.get_ident() == request_thread else real_open)(*args, **kwargs)
            with unittest.mock.patch.object(notes.os, "open", watched):
                self.assertEqual(self.web_handler_request(handler, "/api/note?" + urllib.parse.urlencode({"name": name}),
                                                         headers=headers)[0], 404)
                opened.assert_not_called()
        self.assertEqual(self.web_handler_request(handler, "/api/note?id=unknown", headers=headers)[0], 404)

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_known_gaps_tab_is_restored_on_reload(self):
        output = self.page_preferences(actions=[{"tab": "gaps"}, {"reload": True}])
        self.assertEqual([s["tab"] for s in output["snapshots"]], ["status", "gaps", "gaps"])
        self.assertEqual(output["snapshots"][-1]["session"]["hansa.tab"], "gaps")

    def test_web_notes_page_is_plain_text_localized_authenticated_and_read_only(self):
        from hansa import notes, web
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        root = self.desk.notes_dir
        (root / "中文.md").write_text("# 当前工作\n<b>待办</b> & <script>text</script>\n", encoding="utf-8")
        (root / "large.md").write_bytes(b"x" * (5 * notes.PAGE_LIMIT))
        (root / "binary").write_bytes(b"\xff\0")
        files = notes.page_list(self.desk)
        replies = {"/api/notes": files, "noteReplies": {
            f["id"]: notes.page_note(self.desk, "", f["id"]) for f in files},
            "pagePreferences": {"session": {"hansa.token": "example-page-key"}}}
        harness = self.tmp / "notes-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(web.UI), "notes", language],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"ok": True})

    def test_web_notes_tab_is_restored_on_reload(self):
        output = self.page_preferences(actions=[{"tab": "notes"}, {"reload": True}])
        self.assertEqual([s["tab"] for s in output["snapshots"]], ["status", "notes", "notes"])
        self.assertEqual(output["snapshots"][-1]["session"]["hansa.tab"], "notes")

    def test_phone_release_stop_note_is_visible_and_expandable_in_both_languages(self):
        releases = [{"state": "approved", "what": "approved"},
                    {"id": 18, "state": "done", "what": "done", "watch_run": {"state": "running"}}]
        for language, page in zip(("en", "zh"), self.principal_layout_page(releases=releases)):
            nodes = list(self.page_nodes(page["root"]))
            for rid in (17, 18):
                button = next(n for n in nodes if n["attrs"].get("data-status-focus") == f"release:{rid}:stop")
                self.assertNotIn("title", button["attrs"], "the explanation must work without hover")
                note = next(n for n in nodes if n["attrs"].get("data-principal-fold") == f"release-stop:{rid}:note")
                self.assertEqual(note["tag"], "details")
                self.assertNotIn("open", note["attrs"])
                self.assertEqual(note["kids"][0]["tag"], "summary")
                self.assertIn("Stop" if language == "en" else "叫停", note["kids"][0]["text"])
                self.assertIn("TERM", note["kids"][1]["text"])
                self.assertIn("KILL", note["kids"][1]["text"])
                self.assertIn("30", note["kids"][1]["text"])
                self.assertIn("half-switched" if language == "en" else "部分更新", note["kids"][1]["text"])

    def test_phone_release_stop_note_stays_open_while_reading(self):
        for release in ({"state": "approved", "what": "approved"},
                        {"state": "done", "what": "done", "watch_run": {"state": "running"}}):
            for result in self.principal_layout_page(releases=[release], scenario="phone-stop-note"):
                self.assertEqual(result, {"touch": True, "refresh": True, "fullNote": True})

    def test_status_heading_stacks_its_auto_updates_note_under_the_tagline_on_a_phone(self):
        for page in self.principal_layout_page():
            head = next(n for n in page["root"]["kids"] if n["className"] == "page-head")
            intro, aside = head["kids"]
            self.assertEqual(intro["kids"][1]["tag"], "h1")
            self.assertTrue(any((n.get("className") or "").startswith("status-pill") for n in self.page_nodes(aside)))
            # The harness has no layout engine: the phone block's rule puts the aside below the intro,
            # while the wider page keeps the two side by side.
            self.assertRegex(page["css"], r"\.page-head\s*\{\s*display:flex;\s*justify-content:space-between;")
            self.assertRegex(page["css"], r"@media \(max-width:640px\)\s*\{[^@]*?\.page-head\s*\{[^}]*flex-direction:column")

    def test_principal_warnings_and_notes_stay_visible_and_folded_lists_keep_their_style(self):
        release = {"moved": "\n".join(f"Moved target {i}" for i in range(8)),
                   "outside": [{"path": f"/outside/file-{i}", "why": "not readable"} for i in range(8)],
                   "outside_folders": [f"/outside/folder-{i}" for i in range(8)],
                   "direct_count": 8, "direct": [{"sha": "b" * 40, "subject": f"Direct commit {i}"} for i in range(8)],
                   "direct_reason": "\n".join(f"Direct reason {i}" for i in range(8)), "direct_hold": True,
                   "named": ["file-5.txt"]}
        request_note = "\n".join(f"Request note {i}" for i in range(8))
        for page in self.principal_layout_page(releases=[release], asks=[{"id": 7, "text": "Review", "note": request_note}]):
            card, request = self.assert_principal_layout(page, 2)
            visible = "".join(n["text"] for n in card["kids"][4:] if n["tag"] != "details")
            for text in ("Changelog line 7", "Moved target 7", "/outside/file-7", "/outside/folder-7",
                         "Direct commit 7", "Direct reason 7"):
                self.assertIn(text, visible)
            self.assertTrue(any(n["className"] == "bad" and "Moved target 7" in n["text"] for n in card["kids"]))
            self.assertEqual(request["kids"][2]["text"], request_note)
            self.assertEqual(request["kids"][2]["className"], "ok")
            for fold in (n for n in card["kids"] if n["tag"] == "details"):
                self.assertEqual(fold["kids"][1]["className"], "mono")
                self.assertIn("max-height:14em;overflow:auto", fold["kids"][1]["attrs"].get("style", ""))
            self.assertRegex(page["css"], r"\.release-card > \.principal-details > \.mono\s*\{[^}]*padding:8px 10px;[^}]*background:var\(--surface\)")
            named = next(n for n in self.page_nodes(card) if n["className"] == "warn" and "file-5.txt" in n["text"])
            self.assertEqual(named["kids"][0]["tag"], "strong")

    def test_cost_chart_fills_interior_date_gaps_in_both_languages(self):
        for language in ("en", "zh"):
            for days, dates in ((7, ["2026-10-31", "2026-11-01", "2026-11-02"]),
                                (30, ["2028-02-28", "2028-02-29", "2028-03-01"]),
                                (7, ["2026-12-31", "2027-01-01", "2027-01-02"]),
                                (7, ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"])):
                with self.subTest(language=language, days=days, dates=dates):
                    rows = {dates[-1]: {"tokens": 200, "usd": 2, "unpriced_tokens": 0},
                            dates[0]: {"tokens": 100, "usd": 1, "unpriced_tokens": 0}}
                    output = self.cost_chart_page(days, rows, language)
                    self.assertEqual(len(output["bars"]), len(dates), "interior empty days must keep their own tracks")
                    self.assertEqual(output["plot"], f"grid-template-columns:repeat({len(dates)},minmax(0,1fr))")
                    self.assertEqual([bar["label"] for bar in output["bars"]],
                                     [f"{dates[0]} · US$1.00", *dates[1:-1], f"{dates[-1]} · US$2.00"])
                    for bar, day in zip(output["bars"][1:-1], dates[1:-1]):
                        self.assertEqual(bar["title"], day)
                        self.assertEqual(bar["style"], "height:0%")
                        self.assertNotIn("unpriced", bar["tone"].split())
                    self.assertEqual([label["text"] for label in output["labels"]],
                                     [f"{dates[0][5:]}US$1.00", *[day[5:] for day in dates[1:-1]], f"{dates[-1][5:]}US$2.00"])
                    self.assertEqual(output["table"], [[day, str(row["tokens"]), f"US${row['usd']:.2f}", ""]
                                                       for day, row in rows.items()])

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------
    def test_the_card_says_to_read_notes_warn_queued_tasks_and_find_out_before_designing(self):
        """Each in its own section: a note that something broke is sent back, not marked for later; a failure
        the queued tasks will meet goes to their workers first; what is not known is looked up by a task."""
        text = (Path(__file__).resolve().parent.parent / "hansa" / "card.md").read_text()
        section = {s.split("\n", 1)[0]: " ".join(s.split()) for s in text.split("\n## ")}
        merge = section["Checking before you merge"]
        self.assertIn('"Holds, with notes" counts as "holds"', merge)
        self.assertIn("read each note in its report first", merge)
        self.assertIn("worked before the change and no longer does", merge)
        self.assertIn("send the task back naming it; the other notes go to `hansa gaps`", merge)
        result = section["Reading the result"]
        self.assertIn("the tasks queued behind it will meet too", result)
        self.assertIn("`hansa lane brief L`", result)
        self.assertIn("cancel them and add them again with the warning", result)
        writing = section["Writing a task"]
        self.assertIn("do not design from memory", writing)
        self.assertIn("a task that only looks and reports (or ask `scout`)", writing)

    def test_the_coordinators_notes_rule_is_given_for_each_spelling_of_the_desk(self):
        link = self.tmp / "desk-link"
        link.symlink_to(self.desk.root)
        allow = cli.permissions(Desk(str(link)))["allow"]
        for root in (self.desk.root.resolve(), link):
            self.assertIn(f"Edit(//{str(root).lstrip('/')}/notes/**)", allow)
        self.assertEqual(cli.permissions(Desk(str(self.desk.root.resolve())))["allow"].count(
            f"Edit(//{str(self.desk.root.resolve()).lstrip('/')}/notes/**)"), 1)
        real = Path("/private/tmp/x")  # macOS: /tmp leads to /private/tmp
        with unittest.mock.patch.object(Desk, "__init__", lambda d, root: None):
            d = Desk("/private/tmp/x")
        d.root, d.given = real, real
        with unittest.mock.patch.object(cli, "resolved", lambda x: str(real) if x == "/tmp/x" else x):
            self.assertEqual(cli.desk_spellings(d), ["/private/tmp/x", "/tmp/x"])
        with unittest.mock.patch.object(cli, "resolved", lambda x: x):  # where /tmp is a folder of its own
            self.assertEqual(cli.desk_spellings(d), ["/private/tmp/x"])

    def test_closing_a_task_keeps_the_note_its_closed_verification_already_has(self):
        d = Dispatcher(self.desk)
        t1 = self.desk.new_task("Add hello.txt")
        self.settle(d, t1)
        self.hansa("verify", t1)
        vid = self.desk.meta(t1)["verify"]
        self.assertEqual(self.settle(d, vid)["state"], "done")
        self.hansa("close", vid)  # the verification itself, closed first
        self.assertEqual(self.desk.meta(vid)["closed"], f"closed: {vid} was closed with hansa close")
        self.hansa("close", t1)
        self.assertEqual(self.desk.meta(t1)["state"], "cancelled")
        self.assertEqual(self.desk.meta(vid)["closed"], f"closed: {vid} was closed with hansa close")
