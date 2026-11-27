"""Exercise the copied kit against temporary projects through its command line."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests import git_env


KIT = Path(__file__).resolve().parents[1]


class ProjectMapTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.project = self.root / "project"
        self.project.mkdir()
        shutil.copyfile(KIT / "check_map.py", self.project / "check_map.py")
        self.env = os.environ.copy()
        git_env.apply(self.env)
        self.config = {"map": "MAP.md", "cards": ["cards/*.md"], "modules": ["src/*.py"]}
        self.write_config()
        self.write("src/run.py", "class Run:\n    def start(self):\n        return 1")
        self.write("cards/run.md", "# `src/run.py`\n")
        self.write("MAP.md", "# Map\n\n[Run](cards/run.md)\n")

    def write(self, name, content):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)

    def write_config(self, name="project-map.json", **settings):
        self.config.update(settings)
        self.write(name, json.dumps(self.config))

    def command(self, program, *args, cwd=None):
        result = subprocess.run([sys.executable, "-E", "-s", str(self.project / program), *args],
                                cwd=cwd or self.project, env=self.env, text=True,
                                capture_output=True, timeout=20)
        self.assertEqual(result.stderr, "", result)
        return result.returncode, result.stdout.splitlines()

    def check(self, *args, cwd=None):
        return self.command("check_map.py", *args, cwd=cwd)

    def assert_passes(self, modules=1, cards=1, args=(), cwd=None):
        self.assertEqual(self.check(*args, cwd=cwd), (0, [f"project map: ok ({modules} modules, {cards} cards)"]))

    def assert_problems(self, *messages):
        self.assertEqual(self.check(), (1, list(messages)))

    def git(self, *args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd or self.project, env=self.env,
                       check=True, capture_output=True, timeout=20)

    def copy_lister(self):
        shutil.copyfile(KIT / "list_files.py", self.project / "list_files.py")

    def test_card_heading_reports_paths_that_are_not_modules(self):
        self.write("src/alert.py", "alert = True\n")
        self.write("cards/alert.md", "# `src/alert.py`\n")
        self.write("MAP.md", "[Run](cards/run.md) [Alert](cards/alert.md)\n")
        self.assert_passes(2, 2)
        (self.project / "src/alert.py").unlink()
        self.write("src/notes.txt", "This path exists but isn't a module.\n")
        self.write("cards/run.md", "# `src/run.py` `src/notes.txt`\n")
        reason = 'which is not a module: removed, renamed, or not matched by "modules" in the config'
        self.assert_problems(f"cards/alert.md:1: names src/alert.py, {reason}",
                             f"cards/run.md:1: names src/notes.txt, {reason}")

    def test_card_heading_rejects_text_outside_backticks(self):
        self.assert_passes()
        self.write("MAP.md", "[Run](cards/run.md) [Old](cards/old.md)\n")
        for heading in ("\n# `src/run.py`", "## `src/run.py`", "#`src/run.py`", "# ", "# src/run.py",
                        "# `src/run.py` extra", "# extra `src/run.py`", "# `src/run.py` and `src/run.py`",
                        "# `src/run.py`; `src/run.py`", "# `src/run.py`\t`src/run.py`",
                        "# `run.py``run.py`"):
            with self.subTest(heading=heading):
                self.write("cards/old.md", heading + "\n")
                self.assert_problems("cards/old.md:1: the first line must name the card's modules, "
                                     "as in: # `path/of/module`")

    def test_card_heading_accepts_bom_and_trailing_spaces_or_tabs(self):
        for prefix, suffix in (("\ufeff", ""), ("", " "), ("", "\t"), ("\ufeff", " \t ")):
            with self.subTest(prefix=prefix, suffix=suffix):
                self.write("cards/run.md", f"{prefix}# `src/run.py`{suffix}\n")
                self.assert_passes()

    def test_card_can_cover_several_modules_with_spaces_or_commas(self):
        self.write("src/alert.py", "alert = True\n")
        self.write("src/push tests/test.py", "assert True\n")
        self.write_config(modules=["src/*.py", "src/push tests/"])
        for separator in (" ", ",", ", "):
            with self.subTest(separator=separator):
                spans = separator.join(("`src/run.py`", "`src/alert.py`", "`src/push tests`"))
                self.write("cards/run.md", f"# {spans}\n")
                self.assert_passes(3, 1)

    def test_card_heading_reports_a_repeated_module(self):
        self.write("src/alert.py", "alert = True\n")
        self.write("cards/run.md", "# `src/run.py`, `src/alert.py` `src/run.py`\n")
        self.assert_problems("cards/run.md:1: src/run.py: named twice")

    def test_each_module_needs_exactly_one_card(self):
        self.assert_passes()
        self.write("src/alert.py", "alert = True\n")
        self.write("src/second.py", "second = True\n")
        self.write("cards/second.md", "# `src/second.py` `src/run.py`\n")
        self.write("MAP.md", "[Run](cards/run.md) [Second](cards/second.md)\n")
        self.assert_problems("project-map.json:1: no card for module src/alert.py",
                             "project-map.json:1: two cards for module src/run.py: cards/run.md, cards/second.md")
        self.write("cards/second.md", "# `src/second.py` `src/alert.py`\n")
        self.assert_passes(3, 2)

    def test_three_cards_are_all_named_in_the_module_problem(self):
        self.write("cards/zebra.md", "# `src/run.py`\n")
        self.write("cards/alpha.md", "# `src/run.py`\n")
        self.write("MAP.md", "[Run](cards/run.md) [Zebra](cards/zebra.md) [Alpha](cards/alpha.md)\n")
        self.assert_problems("project-map.json:1: 3 cards for module src/run.py: "
                             "cards/alpha.md, cards/run.md, cards/zebra.md")

    def test_card_with_invalid_utf8_has_one_read_error(self):
        self.write("cards/run.md", b"# `src/run.py`\n\xff\n")
        for limit in (6000, 10):
            with self.subTest(max_card_bytes=limit):
                self.write_config(max_card_bytes=limit)
                self.assert_problems("cards/run.md:1: cannot be read as UTF-8",
                                     "project-map.json:1: no card for module src/run.py")

    def test_unreadable_card_has_one_read_error(self):
        card = self.project / "cards/run.md"
        card.chmod(0)
        if os.access(card, os.R_OK):
            self.skipTest("the test user can read a file with no read permissions")
        code, lines = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("cards/run.md:1: cannot read file"), lines[0])
        self.assertEqual(lines[1], "project-map.json:1: no card for module src/run.py")

    def test_map_must_link_to_each_card_relative_to_its_own_folder(self):
        self.write_config(map="guide/MAP.md")
        self.write("guide/MAP.md", "A [run card][run]\n\n[run]: <../cards/run.md#unverified-fragment>\n")
        self.assert_passes()
        self.write("guide/MAP.md", "~~~md\n[Run](../cards/run.md)\n~~~\n`[Run](../cards/run.md)`\n"
                   "![Run](../cards/run.md)\n")
        self.assert_problems("guide/MAP.md:1: no link to the card cards/run.md")

    def test_relative_links_must_lead_to_files_or_folders(self):
        self.write("src/data (v1).txt", "data")
        self.write("cards/run.md", "# `src/run.py`\n[File](../src/run.py#anything) [Folder](../src/)\n"
                   '[Data](<../src/data (v1).txt> "Data") [Encoded](../src/data%20(v1).txt)\n'
                   "[Web](https://example.invalid) [Mail](mailto:example@example.invalid) [Section](#anything)\n"
                   "[Absolute](/web-root) [Network](//example.invalid/path)\n")
        self.assert_passes()
        self.write("cards/run.md", "# `src/run.py`\n" + "\n" * 12 + "[Broken](../x.py)\n")
        self.assert_problems("cards/run.md:14: link to ../x.py: no such file")
        self.write("MAP.md", "[Run](cards/run.md) [Missing](missing.md)\n")
        self.assert_problems("MAP.md:1: link to missing.md: no such file", "cards/run.md:14: link to ../x.py: no such file")

    def test_backtick_references_check_paths_and_whole_dotted_names(self):
        self.write("src/data/file.txt", "data")
        self.write("cards/run.md", "# `src/run.py`\n`src/run.py::Run.start` `src/data` `src/run.py`\n"
                   "`missing/path` `src/path with spaces` `src/*.py` `src/<file>` `src/…` `src/some>file`\n")
        self.assert_passes()
        self.write("cards/run.md", "# `src/run.py`\n"
                   + "\n" * 18 + "`src/run.py::Run.star`\n`src/removed.py`\n`src/data::name`\n")
        self.assert_problems("cards/run.md:20: src/run.py::Run.star: no such name in the file",
                             "cards/run.md:21: src/removed.py: no such file or folder",
                             "cards/run.md:22: src/data::name: not a file")

    def test_backtick_names_in_a_top_level_file_are_held_too(self):
        self.write("install.sh", "install_dir() {\n  :\n}\n")
        self.write("cards/run.md", "# `src/run.py`\n`install.sh::install_dir` `Vec::new` `std::io` `src::x`\n"
                   "`install.sh`\n")
        self.assert_problems("cards/run.md:2: src::x: not a file")
        self.write("cards/run.md", "# `src/run.py`\n`install.sh::install_dir` `Vec::new` `std::io`\n")
        self.assert_passes()
        self.write("cards/run.md", "# `src/run.py`\n`install.sh::install_folder`\n")
        self.assert_problems("cards/run.md:2: install.sh::install_folder: no such name in the file")

    def test_both_size_limits_count_bytes(self):
        self.write("cards/run.md", "# `src/run.py`\r\né\n")
        self.write_config(max_card_bytes=19)
        self.assert_passes()
        self.write_config(max_card_bytes=18)
        self.write("MAP.md", "[Run](cards/run.md)\n".ljust(12544))
        self.assert_problems("MAP.md:1: 12544 bytes, over the limit of 12000",
                             "cards/run.md:1: 19 bytes, over the limit of 18")

    def test_generated_output_must_match_the_files_bytes(self):
        self.write("src/input.bin", b"\xffa\r\n\0")
        self.write("guide/files.md", b"\xffa\r\n\0")
        self.write_config(generated=[{"file": "guide/files.md", "command": "cat src/input.bin"}])
        self.assert_passes()
        self.write("guide/files.md", b"\xffa\n\0")
        self.assert_problems("guide/files.md:1: not what its command prints; run: cat src/input.bin > guide/files.md")
        self.write_config(generated=[{"file": "guide/files.md", "command": "echo failed >&2; exit 7"}])
        self.assert_problems("guide/files.md:1: command failed with exit code 7")

    def test_generated_command_timeout_reports_exit_code(self):
        self.write_config(generated=[{"file": "guide/files.md", "command": "sleep 120 & wait"}])
        self.write("short_timeout.py", "import runpy\n"
                   "main = runpy.run_path('check_map.py')['main']\n"
                   "main.__globals__['GENERATED_TIMEOUT'] = 2\n"
                   "raise SystemExit(main())\n")
        self.assertEqual(self.command("short_timeout.py"),
                         (1, ["guide/files.md:1: command timed out after 2 seconds (exit code -9)"]))

    def test_missing_non_object_and_unknown_config(self):
        self.assertEqual(self.check("--config", "missing.json"), (2, ["missing.json:1: config file not found"]))
        self.write("project-map.json", "[]")
        self.assertEqual(self.check(), (2, ["project-map.json:1: config must be a JSON object"]))
        self.write_config(moudles=[])
        self.assertEqual(self.check(), (2, ["project-map.json:1: unknown config key: moudles"]))

    def test_invalid_config_values(self):
        cases = [("map", "/outside.md"), ("cards", "cards/*.md"), ("modules", ["../other/*.py"]),
                 ("modules", ["src/**.py"]), ("ignore", [7]), ("max_map_bytes", True), ("max_card_bytes", -1),
                 ("generated", [{"file": "files.md", "command": " "}])]
        for key, value in cases:
            with self.subTest(key=key):
                self.write("bad.json", json.dumps({**self.config, key: value}))
                code, lines = self.check("--config", "bad.json")
                self.assertEqual(code, 2)
                self.assertEqual(len(lines), 1)
                self.assertIn(key, lines[0])

    def test_config_folder_controls_globs_and_generated_commands(self):
        self.write_config("alternate.json", generated=[{"file": "src/run.py", "command": "cat src/run.py"}])
        self.assert_passes(args=("--config", "project/alternate.json"), cwd=self.root)

    def test_hidden_segments_and_ignored_matches_are_not_modules(self):
        self.write("src/.secret.py", "secret = True\n")
        self.write("src/.scratch/hidden.py", "secret = True\n")
        self.write("src/visible/ignored.py", "ignored = True\n")
        self.write("cards/.secret.md", "This isn't a card.\n")
        self.write_config(modules=["src/*.py", "src/*/*.py", "src/.scratch/*.py", "src/.secret.py"],
                          ignore=["src/visible/ignored.*"], cards=["cards/*.md", "cards/.secret.md"])
        self.assert_passes()

    def test_ignore_alone_removes_a_matching_module(self):
        self.write("src/skipped.py", "skip = True\n")
        self.assert_problems("project-map.json:1: no card for module src/skipped.py")
        self.write_config(ignore=["src/skipped.*"])
        self.assert_passes()

    def test_fences_hide_links_and_backtick_spans_but_keep_line_numbers(self):
        prefix = ("# `src/run.py`\n   ````md\n`src/no.py` [No](none.md)\n```\n"
                  "`src/still-in-fence.py`\n   ````\n~~~txt\n`src/no.py` [No](none.md)\n~~~\n")
        self.write("cards/run.md", prefix + "```\n`src/unclosed.py` [No](none.md)\n")
        self.assert_passes()
        self.write("cards/run.md", prefix + "`src/visible.py`\n")
        self.assert_problems("cards/run.md:10: src/visible.py: no such file or folder")

    def test_fences_in_quotes_and_list_items_hide_links_until_the_container_ends(self):
        self.write("cards/run.md", "# `src/run.py`\n\n> ```md\n> `src/quoted.py` [No](none.md)\n\n"
                   "- ~~~md\n  `src/list.py` [No](none.md)\n  ~~~\n\n[Visible](missing.md)\n")
        self.assert_problems("cards/run.md:10: link to missing.md: no such file")

    def test_file_list_is_the_same_before_and_after_git_add_and_commit(self):
        self.copy_lister()
        self.git("init", "-q", cwd=self.root)
        self.write_config(modules=["tests", "src/", "src/run.py"])
        self.write(".gitignore", "src/ignored.txt\n")
        self.write("src/ignored.txt", "ignored\n")
        self.write("src/.hidden.txt", "hidden\n")
        self.write("src/.hidden/visible.txt", "hidden\n")
        self.write("src/data/last.txt", b"first\r\nlast")
        self.write("tests/empty.txt", "")
        self.write("src/deleted.txt", "removed from worktree\n")
        self.git("add", "--", ".gitignore", "src/.hidden.txt", "src/deleted.txt")
        (self.project / "src/deleted.txt").unlink()
        expected = (0, ["## `src`", "- `src/data/last.txt`", "- `src/run.py`", "",
                        "## `src/run.py`", "- `src/run.py`", "", "## `tests`", "- `tests/empty.txt`"])
        args = ("--config", "project/project-map.json")
        before = self.command("list_files.py", *args, cwd=self.root)
        self.assertEqual(before, expected)
        self.git("add", "--", "src/data/last.txt", "src/run.py", "tests/empty.txt")
        self.assertEqual(self.command("list_files.py", *args, cwd=self.root), before)
        self.git("-c", "user.name=Map Test", "-c", "user.email=map@example.invalid", "commit", "-qm", "File list")
        self.assertEqual(self.command("list_files.py", *args, cwd=self.root), before)

    def test_file_list_is_the_same_when_a_file_is_only_edited(self):
        self.copy_lister()
        before = self.command("list_files.py")
        self.write("src/run.py", "class Run:\n    def start(self):\n        return 1\n\n# one more line\n")
        self.assertEqual(self.command("list_files.py"), before)

    def test_file_list_changes_when_a_file_is_added_removed_or_renamed(self):
        self.copy_lister()
        self.write_config(modules=["src"])
        self.assertEqual(self.command("list_files.py"), (0, ["## `src`", "- `src/run.py`"]))
        self.write("src/added.py", "")
        self.assertEqual(self.command("list_files.py"), (0, ["## `src`", "- `src/added.py`", "- `src/run.py`"]))
        (self.project / "src/added.py").rename(self.project / "src/renamed.py")
        self.assertEqual(self.command("list_files.py"), (0, ["## `src`", "- `src/renamed.py`", "- `src/run.py`"]))
        (self.project / "src/renamed.py").unlink()
        self.assertEqual(self.command("list_files.py"), (0, ["## `src`", "- `src/run.py`"]))

    def test_file_list_walks_the_modules_outside_git(self):
        self.copy_lister()
        self.write_config(modules=["src", "src/nested/file.txt", "__pycache__"])
        self.write("src/nested/file.txt", "a line\n")
        self.write("src/.hidden.txt", "hidden\n")
        self.write("src/.hidden/visible.txt", "hidden\n")
        self.assertEqual(self.command("list_files.py"),
                         (0, ["## `src`", "- `src/nested/file.txt`", "- `src/run.py`", "",
                              "## `src/nested/file.txt`", "- `src/nested/file.txt`"]))
        self.assertFalse((self.project / "__pycache__").exists())
