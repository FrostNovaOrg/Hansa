"""The tests of lanes and lane tries (hansa lane add, set, remove, brief and try; a lane's repository, identity and env), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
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
from hansa import account, alert, cli, up, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.desk import Desk, now, public_settings, push_record, read_json, validate, write_json  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from hansa.run import RUN_TMP_DIR  # noqa: E402
from tests.kit import setUpModule, sh, as_home  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class LaneTest(DeskCase):
    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_init_and_lane_add_make_repositories_for_empty_folders(self):
        config = self.tmp / "global-gitconfig"
        config.write_text("[init]\n\tdefaultBranch = project-start\n[user]\n\tuseConfigOnly = true\n"
                          "\tname = Global Person\n\temail = global@example.org\n")
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            for mode in ("init", "add"):
                for finder in (False, True):
                    with self.subTest(mode=mode, finder=finder):
                        name = f"{mode}-empty-{int(finder)}"
                        repo = self.tmp / name
                        repo.mkdir()
                        if finder:
                            (repo / ".DS_Store").write_bytes(b"Finder metadata")
                        lane, said = self.start_empty_project(mode, repo, name)
                        self.assert_empty_first_commit(repo, lane, said, "project-start")
                        if finder:
                            self.assertEqual((repo / ".DS_Store").read_bytes(), b"Finder metadata")

    def test_init_and_lane_add_create_missing_project_parents(self):
        config = self.tmp / "global-gitconfig"
        config.write_text("[init]\n\tdefaultBranch = bad..default\n")
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            for mode in ("init", "add"):
                with self.subTest(mode=mode):
                    repo = self.tmp / f"{mode}-missing" / "parents" / "project"
                    lane, said = self.start_empty_project(mode, repo, f"{mode}-missing", "--base", "start/here")
                    self.assert_empty_first_commit(repo, lane, said, "start/here")

    def test_init_and_lane_add_keep_existing_project_modes_and_make_missing_folders_private(self):
        old = os.umask(0o002)
        try:
            for command in ("init", "add"):
                for existing in (False, True):
                    with self.subTest(command=command, existing=existing):
                        name = f"{command}-private-{int(existing)}"
                        parent = self.tmp / name
                        parent.mkdir()
                        parent.chmod(0o775)
                        repo = parent / "parents" / "project"
                        if existing:
                            repo.mkdir(parents=True)
                            repo.chmod(0o755)
                        lane, said = self.start_empty_project(command, repo, name, "--base", "main")
                        self.assert_empty_first_commit(repo, lane, said, "main")
                        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o775)
                        self.assertEqual(stat.S_IMODE(repo.parent.stat().st_mode), 0o775 if existing else 0o700)
                        self.assertEqual(stat.S_IMODE(repo.stat().st_mode), 0o755 if existing else 0o700)
        finally:
            os.umask(old)

    def test_init_and_lane_add_leave_nonempty_folders_for_the_user_to_commit(self):
        for mode in ("init", "add"):
            with self.subTest(mode=mode):
                name = f"{mode}-full"
                repo = self.tmp / f"{name} project"
                repo.mkdir()
                (repo / "notes.txt").write_text("my project\n")
                with self.assertRaises(SystemExit) as e:
                    self.start_empty_project(mode, repo, name)
                q = shlex.quote(str(repo.resolve()))
                for words in ("does not choose which files go into git", f"git -C {q} init",
                              f"git -C {q} add", f"git -C {q} commit"):
                    self.assertIn(words, str(e.exception))
                self.assertEqual(list(repo.iterdir()), [repo / "notes.txt"])
                self.assertEqual((repo / "notes.txt").read_text(), "my project\n")
                self.assertFalse((self.tmp / f"{name}-desk").exists())
                self.assertNotIn(name, self.desk.settings()["lanes"])
                self.assertFalse((self.desk.lanes_dir / name).exists())

    def test_new_repository_waits_for_lane_settings_validation(self):
        cases = (("--providers", "missing"), ("--identity", "bad"), ("--network", "http://bad"),
                 ("--allow", "Bash(git:*)"), ("--merge-timeout", "-1"))
        for i, options in enumerate(cases):
            with self.subTest(options=options):
                name = f"bad-settings-{i}"
                repo = self.tmp / name / "project"
                before = self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()
                with self.assertRaises(SystemExit) as e:
                    self.start_empty_project("add", repo, name, *options)
                self.assertIn({"--providers": "unknown provider", "--identity": "identity", "--network": "network",
                               "--allow": "allow", "--merge-timeout": "merge_timeout_min"}[options[0]], str(e.exception))
                self.assertFalse(repo.parent.exists())
                self.assertFalse((self.desk.lanes_dir / name).exists())
                self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.events_path.read_bytes()), before)

    def test_empty_first_commit_uses_the_lane_then_repository_identity(self):
        for mode in ("init", "add"):
            for override in (False, True) if mode == "add" else (False,):
                with self.subTest(mode=mode, override=override):
                    name = f"{mode}-identity-{int(override)}"
                    repo = self.tmp / name
                    repo.mkdir()
                    sh("git", "init", "-q", "-b", "main", cwd=repo)
                    sh("git", "config", "--local", "user.name", "Repo Person", cwd=repo)
                    sh("git", "config", "--local", "user.email", "repo@example.org", cwd=repo)
                    options = ("--identity", "Lane Person <lane@example.org>") if override else ()
                    with unittest.mock.patch.dict(os.environ, {"GIT_AUTHOR_NAME": "Wrong", "GIT_AUTHOR_EMAIL": "wrong@x",
                                                              "GIT_COMMITTER_NAME": "Wrong", "GIT_COMMITTER_EMAIL": "wrong@x"}):
                        lane, said = self.start_empty_project(mode, repo, name, *options)
                    who = "Lane Person <lane@example.org>" if override else "Repo Person <repo@example.org>"
                    self.assert_empty_first_commit(repo, lane, said, "main", who)
        repo = self.tmp / "new-identity"
        lane, said = self.start_empty_project("add", repo, "new-identity", "--base", "main",
                                             "--identity", "Lane Person <lane@example.org>")
        self.assert_empty_first_commit(repo, lane, said, "main", "Lane Person <lane@example.org>")

    def test_init_and_lane_add_do_not_bootstrap_files_or_broken_links(self):
        for mode in ("init", "add"):
            for kind in ("file", "dangling", "loop", "bad-git"):
                with self.subTest(mode=mode, kind=kind):
                    name = f"{mode}-refused-{kind}"
                    repo = self.tmp / name
                    if kind == "file":
                        repo.write_text("keep\n")
                    elif kind == "dangling":
                        repo.symlink_to(self.tmp / f"{name}-target")
                    elif kind == "loop":
                        repo.symlink_to(repo)
                    else:
                        repo.mkdir()
                        (repo / ".git").write_text("gitdir: missing\n")
                    with self.assertRaises(SystemExit):
                        self.start_empty_project(mode, repo, name)
                    self.assertFalse((self.tmp / f"{name}-desk").exists())
                    self.assertFalse((self.tmp / f"{name}-target").exists())
                    self.assertNotIn(name, self.desk.settings()["lanes"])

    def test_lane_add_like_does_not_bootstrap_an_unborn_repository(self):
        repo = self.tmp / "like-unborn"
        repo.mkdir()
        sh("git", "init", "-q", "-b", "unborn", cwd=repo)
        settings = self.desk.settings()
        settings["lanes"]["a"].update(repo=str(repo.resolve()), base="unborn")
        write_json(self.desk.settings_path, settings)
        said = self.hansa("lane", "add", "copied", "--like", "a")
        self.assertNotIn("empty first commit", said)
        with self.assertRaises(SystemExit) as e:
            self.hansa("lane", "add", "refused", "--like", "a", "--base", "unborn")
        self.assertIn("has no commit yet", str(e.exception))
        self.assertEqual(list((repo / ".git" / "refs" / "heads").iterdir()), [])
        self.assertNotIn("refused", self.desk.settings()["lanes"])

    def test_hansa_git_diffs_two_commits_in_a_bare_lane_repository(self):
        self.commit_in_repo("README.md", "demo\nsecond line\n")
        bare = self.tmp / "bare.git"
        self.git_out("clone", "--bare", "--quiet", str(self.repo), str(bare))
        self.hansa("lane", "add", "b", "--repo", str(bare))

        with self.subTest("commit diff"):
            code, out, err = self.hansa_git("b", "diff", "HEAD~1", "HEAD", "--stat")
            self.assertEqual((code, err), (0, ""))
            self.assertRegex(out, r"README\.md\s+\|\s+1\s+\+")

        for cmd, option, *args in (("diff", "--no-index", "HEAD", "config"),
                                   ("diff", "../repo/README.md", "config"),
                                   ("grep", "--untracked", "demo")):
            with self.subTest(cmd=cmd, option=option):
                code, out, err = self.hansa_git("b", cmd, option, *args)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"{option} is refused", err)
                self.assertIn("Nothing was run", err)

    def test_a_lane_waits_after_a_starting_task_fails_until_its_process_is_known_gone(self):
        from hansa import run
        tid, orphan = self.orphan_starting(lookup_failing_since=time.time() - run.LOOK_LIMIT - 1)
        d = Dispatcher(self.desk)
        with unittest.mock.patch.object(run, "pids_with_arg",
                                        side_effect=run.CannotLook("the process list could not be read")):
            d.tick()
        m = self.desk.meta(tid)
        self.assertEqual((m["state"], m["phase"], m["pid"]), ("failed", "", None), m)
        self.assertIn("could not read the process list for 5 minutes", m["error"])
        self.assertTrue(m.get("lane_wait_since"))
        other = self.desk.new_task("Add second.txt", lane="a")
        d.tick()  # the look works again, and the orphan is still there: its lane waits
        self.assertEqual(self.desk.meta(other)["state"], "queued")
        st = views.status(self.desk)
        row = next(ln for ln in st["lanes"] if ln["name"] == "a")
        self.assertEqual((row["task"], bool(row["waiting"])), (tid, True), row)
        text = views.status_text(st)
        self.assertIn("not known to be gone", text)
        self.assertIn(f"lane a is busy: {tid}'s worker's process is not known to be gone", text)
        orphan.kill()
        orphan.wait()
        d.tick()  # seen gone: the lane takes tasks again
        self.assertIsNone(self.desk.meta(tid).get("lane_wait_since"))
        self.assertEqual(self.settle(d, other)["state"], "done")

    def test_without_a_lane_identity_hansa_takes_the_repositorys_own_and_never_the_accounts_global_one(self):
        globl = self.tmp / "global-gitconfig"
        globl.write_text("[user]\n\tname = Global Person\n\temail = global@example.org\n")
        sh("git", "config", "--local", "user.name", "Repo Person", cwd=self.repo)
        sh("git", "config", "--local", "user.email", "repo@example.org", cwd=self.repo)
        got = self.identities_written({}, {"GIT_CONFIG_GLOBAL": str(globl)})
        self.assertEqual(set(got.values()), {("Repo Person <repo@example.org>",) * 2}, got)
        self.assertIn("Repo Person <repo@example.org>, from the repository's own config",
                      self.hansa("explain", "lane", "a"))

    def test_hansas_own_name_is_written_only_when_neither_the_lane_nor_the_repository_sets_one(self):
        globl = self.tmp / "global-gitconfig"
        globl.write_text("[user]\n\tname = Global Person\n\temail = global@example.org\n")
        got = self.identities_written({}, {"GIT_CONFIG_GLOBAL": str(globl)})
        self.assertEqual(set(got.values()), {("hansa <hansa@localhost>",) * 2}, got)
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(globl)}):
            shown = self.hansa("explain", "lane", "a")
        self.assertIn("hansa <hansa@localhost>, from hansa's own", shown)
        self.assertIn("should have one: hansa lane set a identity", shown)
        self.assertNotIn("Global Person", shown)

    def test_lane_add_and_set_say_when_a_lanes_identity_differs_from_another_lanes_on_its_repository(self):
        repo = self.repo.resolve()
        out = self.hansa("lane", "add", "c", "--repo", str(self.repo), "--identity", "Cee <c@example.org>")
        self.assertIn(f"\nLane c commits as Cee <c@example.org>, unlike the other lanes on {repo}: a commits as "
                      f"hansa <hansa@localhost>. Set it with: hansa lane set c identity \"Name <email>\"\n", out)
        self.assertNotIn("commits as", self.hansa("lane", "set", "a", "identity", "Cee <c@example.org>"))
        out = self.hansa("lane", "add", "d", "--repo", str(self.repo), "--identity", "Cee <c@example.org>")
        self.assertNotIn("commits as", out)  # the same identity: nothing is said
        out = self.hansa("lane", "set", "d", "identity", "Dee <d@example.org>")
        self.assertIn(f"\nLane d commits as Dee <d@example.org>, unlike the other lanes on {repo}: a, c commit as "
                      f"Cee <c@example.org>. Set it with: hansa lane set d identity \"Name <email>\"\n", out)

    def test_lane_add_says_when_a_lane_without_an_identity_takes_another_from_the_repositorys_config(self):
        repo = self.repo.resolve()
        self.hansa("lane", "set", "a", "identity", "hansa <hansa@localhost>")
        self.assertNotIn("commits as", self.hansa("lane", "add", "b", "--repo", str(self.repo)))  # hansa's own, as a
        sh("git", "config", "--local", "user.name", "Repo Person", cwd=self.repo)
        sh("git", "config", "--local", "user.email", "repo@example.org", cwd=self.repo)
        out = self.hansa("lane", "add", "c", "--repo", str(self.repo))
        self.assertIn(f"\nLane c commits as Repo Person <repo@example.org>, from the repository's own config (git "
                      f"config --local user.name and user.email), not from the lane, unlike the other lanes on {repo}: "
                      f"a commits as hansa <hansa@localhost>. Set it with: hansa lane set c identity \"Name <email>\"\n",
                      out)  # b, with none either, commits as the repository's config says, as c does
        self.assertEqual(views.explain_text(self.desk, "lane", "c").count("Repo Person <repo@example.org>, from the "
                                                                          "repository's own config"), 1)

    def test_lane_add_like_says_when_the_copys_identity_differs(self):
        repo = self.repo.resolve()
        self.hansa("lane", "set", "a", "identity", "Ada Lane <ada@example.org>")
        self.assertNotIn("commits as", self.hansa("lane", "add", "c", "--like", "a"))
        out = self.hansa("lane", "add", "d", "--like", "a", "--identity", "Dee <d@example.org>")
        self.assertIn(f"\nLane d commits as Dee <d@example.org>, unlike the other lanes on {repo}: a, c commit as "
                      f"Ada Lane <ada@example.org>. Set it with: hansa lane set d identity \"Name <email>\"\n", out)
        out = self.hansa("lane", "add", "e", "--like", "a", "--identity", "none")
        self.assertIn(f"\nLane e commits as hansa <hansa@localhost>, unlike the other lanes on {repo}: a, c commit as "
                      f"Ada Lane <ada@example.org>; d commits as Dee <d@example.org>. Set it with: hansa lane set e "
                      f"identity \"Name <email>\"\n", out)
        # a merge check commits as the task's lane, so a merge lane's own identity is never compared
        out = self.hansa("lane", "add", "m", "--like", "a", "--merge-lane", "true", "--identity", "Em <m@example.org>")
        self.assertNotIn("commits as", out)

    def test_lane_list_lines_up_its_columns(self):
        s = self.desk.settings()
        s["lanes"]["shop-mimo-cpp"] = {**s["lanes"]["a"], "base": "dev-v2"}
        self.assertEqual(self.desk.save_settings(s), [])
        rows = self.hansa("lane").splitlines()[:-1]
        self.assertEqual(len(rows), 2)
        for word in (str(self.repo), "base ", "providers "):
            self.assertEqual(len({r.index(word) for r in rows}), 1, rows)

    def test_lane_add_says_how_the_new_lane_differs_from_the_others_on_its_repository(self):
        out = self.hansa("lane", "add", "b", "--repo", str(self.repo))
        self.assertNotIn("differs", out)  # the same as lane a
        self.assertNotIn("try it", out)
        self.hansa("lane", "set", "a", "network", "localhost")
        self.hansa("lane", "set", "b", "network", "localhost")
        self.hansa("lane", "set", "b", "timeout_min", "60")
        self.hansa("lane", "set", "a", "env", "PORT_BASE=4000")
        self.hansa("lane", "set", "a", "write", str(self.tmp / "cache"))
        other = self.tmp / "other-repo"
        other.mkdir()
        self.git_out("init", "-q", "-b", "main", cwd=other)
        self.git_out("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init", cwd=other)
        self.assertNotIn("differs", self.hansa("lane", "add", "o", "--repo", str(other)))  # alone on its repository
        before = self.desk.settings()["lanes"]
        out = self.hansa("lane", "add", "c", "--repo", str(self.repo))
        self.assertIn(f"Lane c differs from the other lanes on {self.repo.resolve()}; nothing was copied", out)
        self.assertIn('  network: c has []; a, b have ["localhost"]\n', out)
        self.assertIn(f'  write: c has []; a has {json.dumps([str(self.tmp / "cache")])}\n', out)
        self.assertIn('  env: c has {}; a has {"PORT_BASE": "4000"}\n', out)
        self.assertIn("  timeout_min: c has 240; b has 60\n", out)
        self.assertNotIn("max_turns", out)
        self.assertTrue(out.endswith("try it: hansa lane try c\n"), out)
        c = self.desk.settings()["lanes"]["c"]
        self.assertEqual((c["network"], c["env"], c["timeout_min"], c.get("write", [])), ([], {}, 240, []))
        self.assertEqual({k: v for k, v in self.desk.settings()["lanes"].items() if k != "c"}, before)

    def test_lane_add_like_copies_another_lane_and_says_what_was_changed(self):
        self.hansa("lane", "set", "a", "check", "make test && make lint")
        self.hansa("lane", "set", "a", "setup", "make deps")
        self.hansa("lane", "set", "a", "network", "registry.npmjs.org")
        self.hansa("lane", "set", "a", "env", "PORT_BASE=4000")
        self.hansa("lane", "set", "a", "write", str(self.tmp / "cache"))
        self.hansa("lane", "set", "a", "timeout_min", "90")
        self.hansa("lane", "brief", "a", "Use C++20.")
        s = self.desk.settings()
        s["providers"]["mimo"] = {**s["providers"]["claude"]}
        s["lanes"]["a"]["targets"] = {}  # no targets: even an explicit empty field stays unchanged
        self.assertEqual(self.desk.save_settings(s), [])
        a = self.desk.settings()["lanes"]["a"]
        before = len(self.events("lane_command_changed"))
        out = self.hansa("lane", "add", "m", "--like", "a", "--providers", "mimo")
        m = self.desk.settings()["lanes"]["m"]
        self.assertEqual(m, {**a, "providers": ["mimo"]})
        with contextlib.redirect_stdout(io.StringIO()) as helped, self.assertRaises(SystemExit):
            main(["lane", "add", "--help"])
        said = " ".join(helped.getvalue().split())
        # All it copies, said in its help (the card points there).
        for field in ("setup", "check", "merge_check", "network", "env", "allow", "merge_timeout_min",
                      "commit_message", "merge_message", "identity"):
            self.assertIn(field, said)
        self.assertIn("Release targets are not copied", said)
        self.assertEqual((self.desk.lanes_dir / "m" / "brief.md").read_text(), (self.desk.lanes_dir / "a" /
                                                                                 "brief.md").read_text())
        self.assertIn("Use C++20.", (self.desk.lanes_dir / "m" / "brief.md").read_text())
        self.assertIn("Lane m is a copy of lane a as it is now; later changes to a do not reach it.", out)
        self.assertIn('Changed from a:\n  providers: m has ["mimo"]; a has ["claude"]\n', out)
        self.assertNotIn("differs from the other lanes", out)  # a is the only other lane, and it was copied
        self.assertNotIn("untested", out)
        self.assertIn("they are recorded", out)
        self.assertIn('registry.npmjs.org', out)
        self.assertTrue(out.endswith("try it: hansa lane try m\n"), out)
        self.assertEqual(sorted(e["field"] for e in self.events("lane_command_changed")[before:]),
                         ["check", "setup"])  # each run outside the worker: recorded
        self.assertEqual(self.events("lane_added")[-1].get("like"), "a")
        self.hansa("lane", "set", "a", "check", "make check")  # a copy: a's later changes do not reach m
        self.assertEqual(self.desk.settings()["lanes"]["m"]["check"], "make test && make lint")
        out = self.hansa("lane", "add", "n", "--like", "a", "--check", "none", "--network", "none")
        n = self.desk.settings()["lanes"]["n"]
        self.assertEqual((n.get("check"), n["network"], n["setup"]), (None, [], "make deps"))
        self.assertIn("Lane n has no check", out)
        self.assertIn('  network: n has []; a has ["registry.npmjs.org"]\n', out)
        self.assertIn("Lane n differs from the other lanes on", out)  # from m, which was not copied
        self.assertIn("nothing was copied from them but a", out)
        out = self.hansa("lane", "add", "p", "--like", "m")
        self.assertIn("Nothing was changed from it.", out)
        self.assertNotIn("release targets were not copied", out)
        lanes = self.desk.settings()["lanes"]
        for extra, said in ((["--like", "z"], "there is no lane z to copy"),
                            (["--like", "a", "--repo", str(self.repo)], "cannot come with --repo"),
                            ([], "--repo PATH"), (["--like", "a", "--providers", "none"], "needs a provider")):
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "add", "q", *extra])
            self.assertIn(said, str(e.exception))
        self.assertEqual(self.desk.settings()["lanes"], lanes)
        with contextlib.redirect_stdout(io.StringIO()) as helped, self.assertRaises(SystemExit):
            main(["lane", "add", "--help"])
        self.assertIn("later changes to LANE do not reach the new lane", " ".join(helped.getvalue().split()))

    def test_lane_add_like_says_that_standing_instructions_were_copied(self):
        self.hansa("lane", "brief", "a", "Use C++20.")
        out = self.hansa("lane", "add", "v", "--like", "a")
        lines = [x for x in out.splitlines() if "standing instructions" in x]
        self.assertEqual(lines, ["Lane a's standing instructions were copied too; read them with: hansa lane brief v"])
        self.assertEqual(self.hansa("lane", "brief", "v").strip(), "Use C++20.")  # the command it names shows them

    def test_lane_add_like_says_nothing_of_standing_instructions_when_there_are_none(self):
        brief = self.desk.lanes_dir / "a" / "brief.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        for name, text in (("v", None), ("w", ""), ("x", " \n")):  # no file, an empty one, a blank one
            with self.subTest(text=text):
                if text is None:
                    brief.unlink(missing_ok=True)
                else:
                    brief.write_text(text)
                out = self.hansa("lane", "add", name, "--like", "a")
                self.assertIn(f"Lane {name} is a copy of lane a", out)
                self.assertNotIn("standing instructions", out)
                self.assertNotIn("hansa lane brief", out)

    def test_lane_add_without_like_sets_an_earlier_brief_aside_and_starts_empty(self):
        repo = self.desk.settings()["lanes"]["a"]["repo"]
        self.hansa("lane", "add", "g", "--repo", repo)
        self.hansa("lane", "brief", "g", "Old rules for g.")
        self.hansa("lane", "remove", "g")
        brief = self.desk.lanes_dir / "g" / "brief.md"
        self.assertEqual(brief.read_text(), "Old rules for g.")  # remove keeps them in the desk
        out = self.hansa("lane", "add", "g", "--repo", repo)
        self.assertEqual(brief.read_text(), "")
        kept = list((self.desk.lanes_dir / "g").glob("brief-before-*.md"))
        self.assertEqual([k.read_text() for k in kept], ["Old rules for g."])
        self.assertIn(str(kept[0]), out)
        self.assertIn("now has none", out)
        self.assertIn("no standing instructions", self.hansa("lane", "brief", "g"))
        self.hansa("lane", "remove", "g")
        self.assertNotIn("kept in", self.hansa("lane", "add", "g", "--repo", repo))  # empty: nothing to set aside
        self.assertEqual(len(list((self.desk.lanes_dir / "g").glob("brief-before-*.md"))), 1)

    def test_lane_brief_none_empties_them(self):
        brief = self.desk.lanes_dir / "a" / "brief.md"
        self.hansa("lane", "brief", "a", "Use C++20.")
        out = self.hansa("lane", "brief", "a", "none")
        self.assertEqual(brief.read_text(), "")
        self.assertIn("now empty", out)
        self.assertNotIn("characters", out)
        self.assertIn("no standing instructions", self.hansa("lane", "brief", "a"))
        out = self.hansa("lane", "brief", "a", "None of the tests may be skipped.")
        self.assertEqual(brief.read_text(), "None of the tests may be skipped.")
        self.assertIn("replaced", out)

    def test_lane_remove_removes_its_worktree_as_git_does(self):
        wt = self.run_on("a")
        (wt / ".bashrc").write_text("")  # a sandbox's placeholder: nobody's work
        out = self.hansa("lane", "remove", "a")
        self.assertNotIn("a", self.desk.settings()["lanes"])
        self.assertFalse(os.path.lexists(wt))
        self.assertNotIn(str(wt.resolve()), self.worktrees())
        self.assertIn(f"Its worktree {wt} is removed, with git worktree remove", out)
        self.assertNotIn("dropped", out)
        self.assertNotIn(str(wt), json.loads((self.desk.state_dir / "worktrees.json").read_text()))
        self.assertEqual(self.events("lane_worktree_removed")[-1]["worktree"], str(wt))

    def test_lane_remove_keeps_work_no_branch_holds_until_told(self):
        wt = self.run_on("a")
        sh("git", "checkout", "-q", "--detach", cwd=wt)
        (wt / "loose.txt").write_text("loose\n")
        sh("git", "add", "loose.txt", cwd=wt)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "on no branch", cwd=wt)
        (wt / "README.md").write_text("changed\n")
        (wt / "new.txt").write_text("new\n")
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "remove", "a"])
        said = str(e.exception.code)
        self.assertIn("lane a was not removed", said)
        self.assertIn("not committed: README.md, new.txt", said)
        self.assertIn("on no branch: ", said)
        self.assertIn(" on no branch\n", said)
        self.assertIn("hansa lane remove a --keep", said)
        self.assertIn("hansa lane remove a --discard", said)
        self.assertIn("a", self.desk.settings()["lanes"])
        self.assertTrue((wt / "new.txt").exists())
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "remove", "a", "--keep", "--discard"])
        self.assertIn("choose one", str(e.exception.code))
        self.hansa("lane", "set", "a", "identity", "Kip Keep <kip@example.org>")
        out = self.hansa("lane", "remove", "a", "--keep")
        self.assertFalse(wt.exists())
        branch = re.search(r"on branch (hansa-kept/a-\S+) there", out).group(1)
        # the lane is gone from the settings by then, but the kept commit is still made as it
        self.assertEqual(self.git_out("log", "-1", "--format=%an <%ae>|%cn <%ce>", branch),
                         "Kip Keep <kip@example.org>|Kip Keep <kip@example.org>")
        files = subprocess.run(["git", "show", "--format=", "--name-only", branch], cwd=self.repo,
                               capture_output=True, text=True).stdout.split()
        self.assertEqual(sorted(files), ["README.md", "new.txt"])
        shown = subprocess.run(["git", "show", f"{branch}~1:loose.txt"], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(shown.stdout, "loose\n")

    def test_lane_remove_leaves_a_worktree_whose_git_file_was_changed(self):
        wt = self.run_on("a")
        (wt / ".git").write_text(f"gitdir: {self.tmp}\n")
        out = self.hansa("lane", "remove", "a")
        self.assertNotIn("a", self.desk.settings()["lanes"])
        self.assertIn(f"Its worktree {wt} stays: the worktree's .git file was changed", out)
        self.assertTrue(wt.exists())

    def test_lane_add_sets_the_check_setup_and_allowed_commands(self):
        out = self.hansa("lane", "add", "c", "--repo", str(self.repo), "--check", "make test", "--setup", "make deps",
                         "--allow", "Bash(make test:*)", "Bash(make lint:*)")
        c = self.desk.settings()["lanes"]["c"]
        self.assertEqual((c["check"], c["setup"], c["allow"]),
                         ("make test", "make deps", ["Bash(make test:*)", "Bash(make lint:*)"]))
        self.assertNotIn("untested", out)
        self.assertIn("Tell the principal", out)
        self.assertEqual(sorted(e["field"] for e in self.events("lane_command_changed")), ["check", "setup"])

    def test_lane_try_runs_the_setup_and_check_once_and_leaves_the_worktree_clean(self):
        from hansa import run
        self.hansa("lane", "set", "a", "setup", "echo set up for the try; echo left > left.txt")
        out = self.hansa("lane", "set", "a", "check", "echo checked badly; exit 3")
        self.assertTrue(out.rstrip().endswith("hansa lane try a"), out)
        d, stop_serving = Dispatcher(self.desk), threading.Event()

        def serve():  # hansa serve, which runs the try
            while not stop_serving.is_set():
                d.tick()
                time.sleep(0.05)
        held = cli.hold_server_lock(self.desk)  # as hansa serve holds it: it says the server runs
        d.tick()
        server = threading.Thread(target=serve)
        server.start()
        said = io.StringIO()
        try:
            with contextlib.redirect_stdout(said), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "try", "a", "--every", "0.05"])
        finally:
            stop_serving.set()
            server.join()
            held.close()
        said = said.getvalue()
        self.assertEqual(e.exception.code, 1)
        self.assertIn("set up for the try", said)
        self.assertIn("checked badly", said)
        self.assertIn("exit 3", said)
        self.assertIn("exit 0", said)  # the setup's
        tried_srt, setup, check = self.srt_calls(tries=True)
        self.assertEqual(tried_srt["argv"][-2:], ["--", "true"])  # srt is tried first, in the lane's sandbox
        self.assertEqual((self.ran(setup), self.ran(check)),
                         ("echo set up for the try; echo left > left.txt", "echo checked badly; exit 3"))
        wt = self.desk.worktrees_dir / "a"
        self.assertEqual(Path(check["cwd"]).resolve(), wt.resolve())
        self.assertEqual(self.git_out("status", "--porcelain", "--ignored", cwd=wt), "")
        self.assertEqual(self.git_out("rev-parse", "HEAD", cwd=wt), self.git_out("rev-parse", "main"))
        self.assertFalse(Path(setup["tmpdir"]).exists() or Path(check["tmpdir"]).exists())
        tried = self.events("lane_tried")
        self.assertEqual([(e["ok"], e["setup"]["exit"], e["check"]["exit"]) for e in tried], [(False, 0, 3)])
        self.assertEqual(run.tried_lanes(self.desk), set())
        m = self.settle(d, self.desk.new_task("Add hello.txt"))  # the next task runs there as before
        self.assertEqual((m["state"], m["files"], m["check"]["exit"]), ("done", ["hello.txt"], 3), m)

    def test_lane_try_on_a_busy_lane_runs_nothing_and_names_the_task(self):
        from hansa import run
        self.hansa("lane", "set", "a", "check", "echo checked")
        tid = self.desk.new_task("Add hello.txt")
        self.desk.update(tid, state="running", lane="a")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "try", "a"])
        self.assertIn(f"lane a is busy with {tid}", str(e.exception.code))
        self.assertIn("nothing was run", str(e.exception.code))
        self.assertEqual(self.srt_calls(), [])
        self.assertFalse(run.try_file(self.desk, "a").exists())

    def test_a_lane_try_no_server_started_is_withdrawn_when_the_command_gives_up(self):
        from types import SimpleNamespace
        from hansa import cli, run
        self.hansa("lane", "set", "a", "check", "echo checked")
        clock = [1000.0]
        fake_time = SimpleNamespace(time=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + 30))
        up = {"state": "up", "pid": 4321, "quiet": 0, "answers": True}
        for later in ("gone", "stuck"):  # a stuck server runs no rounds: it neither starts nor ends the try
            for phase in ("queued", "running"):
                sts = iter([up])  # up when the try is asked for, then gone or stuck before it starts
                then = {"state": later, "pid": 4321 if later == "stuck" else None, "quiet": 400, "answers": True}
                if phase == "running":  # a try that started is left to the server
                    run.write_try(self.desk, "a", {"id": "t1", "phase": "running", "asked": time.time()})
                with unittest.mock.patch.object(cli, "server_state", lambda desk: next(sts, then)), \
                        unittest.mock.patch.object(cli, "time", fake_time), \
                        contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                    main(["--desk", str(self.desk.root), "lane", "try", "a"])
                said = str(e.exception.code)
                self.assertEqual("busy or stuck" in said, later == "stuck", said)
                if phase == "queued":
                    self.assertIn("so it was withdrawn and lane a is free again; nothing was run", said)
                    self.assertFalse(run.try_file(self.desk, "a").exists())
                    self.assertEqual(run.tried_lanes(self.desk), set())
                else:
                    self.assertIn("waits for this try's result", said)
                    self.assertEqual(run.read_try(self.desk, "a")["phase"], "running")
                    run.try_file(self.desk, "a").unlink()
        self.assertEqual(len(self.events("lane_try_withdrawn")), 2)

    def test_lane_try_against_a_stuck_server_runs_nothing(self):
        from hansa import run
        self.hansa("lane", "set", "a", "check", "echo checked")
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(run.STUCK_AFTER + 60)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "try", "a"])
        self.assertIn(f"hansa serve (pid {os.getpid()}) is busy or stuck: no round finished for 6 minutes",
                      str(e.exception.code))
        self.assertIn("nothing was run", str(e.exception.code))
        self.assertFalse(run.try_file(self.desk, "a").exists())

    def test_lane_try_without_a_server_names_the_command_that_starts_it(self):
        from hansa import run
        self.hansa("lane", "set", "a", "check", "echo checked")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "try", "a"])
        said = str(e.exception.code)
        self.assertIn("hansa serve is not running", said)
        self.assertIn("nothing was run", said)
        self.assertRegex(said, r"Start it with hansa( --desk \S+)? up")
        self.assertFalse(run.try_file(self.desk, "a").exists())

    def test_lane_try_at_waits_for_a_try_at_another_commit_and_never_takes_its_result(self):
        from hansa import run
        self.hansa("lane", "set", "a", "check", "echo checked here")
        old, tip = self.new_tip()
        d = Dispatcher(self.desk)
        held = cli.hold_server_lock(self.desk)
        d.tick()  # a round, so the server is seen to run
        run.write_try(self.desk, "a", {"id": "t0", "phase": "running", "asked": time.time(), "onto": old,
                                       "check": "echo checked here", "started": time.time()})
        waiting_for_old_try = threading.Event()
        guard_ran_out = threading.Event()
        stop_serving = threading.Event()
        real_await_try = cli._await_try

        def await_try(desk, a, tid, other=False):
            if other:
                waiting_for_old_try.set()
            return real_await_try(desk, a, tid, other=other)

        def serve():  # the try at the older commit passes; only then does the server run rounds again
            if not waiting_for_old_try.wait(60):
                # The command never asked to wait for the older try: it took it for the one asked for. End
                # the wait it holds, and say the guard rather than the command ended it, so the test fails
                # at once instead of waiting for hansa to call the server stuck minutes later.
                guard_ran_out.set()
                run.write_try(self.desk, "a", {"id": "t0", "phase": "done", "ok": True, "onto": old, "steps": {}})
                return
            run.write_try(self.desk, "a", {"id": "t0", "phase": "done", "ok": True, "onto": old, "steps": {}})
            while not stop_serving.is_set():
                d.tick()
                stop_serving.wait(0.05)
        server = threading.Thread(target=serve)
        with unittest.mock.patch.object(cli, "_await_try", await_try):
            server.start()
            try:
                code, said = self.lane_try("--at", tip[:8])
            finally:
                stop_serving.set()
                server.join()
                held.close()
        self.assertFalse(guard_ran_out.is_set(),
                         "the stand-in server's 60 s guard ran out: the command never waited for the older try")
        self.assertEqual(code, 0, said)
        self.assertIn(f"a try of lane a is running at {old[:10]}, not the one asked for at {tip[:10]}; waiting for "
                      f"it to end, then trying at {tip[:10]}", said)
        self.assertIn(f"lane a tried at {tip[:10]}: ok", said)
        [check] = self.srt_calls()  # it ran its own check, at the tip
        self.assertEqual(self.ran(check), "echo checked here")
        t = run.read_try(self.desk, "a")
        self.assertEqual((t["onto"], t["at"]), (tip, tip))  # the commit asked for is kept after the try ends
        self.assertIsInstance(t["ended"], float)
        self.assertEqual(self.events("lane_try_queued")[-1]["at"], tip)

    def test_lane_try_at_exits_0_only_when_the_try_at_that_commit_passed(self):
        from hansa import run
        _, tip = self.new_tip()
        self.hansa("lane", "set", "a", "check", "echo failing; exit 3")
        with self.try_server():
            code, said = self.lane_try("--at", tip)
        self.assertEqual(code, 1, said)
        self.assertIn(f"lane a tried at {tip[:10]}: FAILED", said)
        self.hansa("lane", "set", "a", "check", "echo passing")
        with self.try_server():
            code, said = self.lane_try("--at", tip[:7])
            self.assertEqual(code, 0, said)
            code, said = self.lane_try("--at", tip[:7], "--merge-check")  # the check, as the lane's merge check
        self.assertEqual(code, 0, said)
        self.assertIn("merge check: echo passing\n  exit 0", said)
        # the base moved between the ask and the start: nothing runs, and the try did not pass
        run.write_try(self.desk, "a", {"id": "t9", "phase": "queued", "asked": time.time(), "at": "0" * 40})
        calls = len(self.srt_calls(tries=True))
        Dispatcher(self.desk).tick()
        t = run.read_try(self.desk, "a")
        self.assertEqual((t["phase"], t["ok"], t["steps"]), ("done", False, {}), t)
        self.assertIn(f"main's tip moved from 0000000000 to {tip[:10]} before the try started; nothing was run",
                      views.try_text("a", t))
        self.assertEqual(len(self.srt_calls(tries=True)), calls)

    def test_a_failed_trys_whole_output_is_kept_keys_removed_and_a_new_try_replaces_it(self):
        from hansa import run
        key = "sk-registry-0123456789abcdef"
        self.desk.secrets_dir.mkdir(parents=True, exist_ok=True)
        (self.desk.secrets_dir / "registry.key").write_text(key)
        self.hansa("lane", "set", "a", "check",
                   f"x=first; echo \"FAIL: test_the_$x\"; echo 'token {key}'; seq 1 400; exit 1")
        with self.try_server():
            code, said = self.lane_try()
        self.assertEqual(code, 1, said)
        self.assertNotIn("test_the_first", said)  # its last lines only
        log = run.try_log(self.desk, "a")
        self.assertIn(f"each step's whole output, keys removed: {log} (hansa lane try a --log)", said)
        kept = log.read_text()
        self.assertIn("FAIL: test_the_first\n", kept)
        self.assertIn("token [key of registry]", kept)
        self.assertNotIn(key, kept)
        self.assertIn("\n400\n", kept)
        self.assertEqual(run.read_try(self.desk, "a")["log"], str(log))
        code, printed = self.lane_try("--log")
        self.assertEqual((code, printed), (0, kept))
        code, _ = self.lane_try("--log", "--merge-check")  # a merge-check try's output is kept on its own
        self.assertIn("lane a has no kept output of a merge-check try yet", str(code))
        self.hansa("lane", "set", "a", "check", "echo the second try")
        with self.try_server():
            code, said = self.lane_try()
        self.assertEqual(code, 0, said)
        kept = log.read_text()
        self.assertIn("the second try", kept)
        self.assertNotIn("test_the_first", kept)

    def test_diff_after_lane_removal_names_the_branch_when_no_lane_reaches_it(self):
        tid = self.done_with()
        self.hansa("close", tid)
        self.hansa("lane", "remove", "a")
        # An unrelated lane must not be mistaken for the repository holding the task.
        self.hansa("lane", "add", "b", "--repo", str(self.tmp / "other"))
        said = self.hansa("diff", tid)
        self.assertEqual(len(said.splitlines()), 1, said)
        for words in ("hansa:", "lane a", "removed", f"task/{tid}", str(self.repo)):
            self.assertIn(words, said)
        self.assertNotIn("diff --git", said)

    # -- the coordinator's mod (hansa/plugin.py, hansa/mod/) ------------------------------------------------------

    def test_a_desk_in_a_lanes_repository_and_a_checks_desks_in_hansa_tmp_are_taken_from_a_run(self):
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        holder = init_desk(self.tmp / "repo" / "desk", str(self.repo), "a")  # a desk inside a lane's repository
        # what a lane's check running hansa's own tests makes on Linux: its TMPDIR in the desk's .hansa/tmp
        tests_tmp = self.desk.state_dir / RUN_TMP_DIR / "hansa-check-x" / "tmpabc"
        made = init_desk(tests_tmp / "desk", str(self.repo), "a")
        inner = self.look_alike(made.root / "notes" / "x")  # inside that one's notes/: no desk
        for env in ({"HANSA_TASK": "t0001"}, {"CLAUDECODE": "1"}):
            with self.subTest(env=env), unittest.mock.patch.dict(os.environ, env):
                self.assertEqual(Desk.find(str(holder.root)).root, holder.root)
                self.assertEqual(Desk.find(str(made.root)).root, made.root)
                os.chdir(made.tasks_dir)
                self.assertEqual(Desk.find().root, made.root)
                with self.assertRaises(SystemExit) as said:
                    Desk.find(str(inner))
                self.assertIn(f"lies inside the desk at {made.root}", str(said.exception))
                # no switch of the caller's moves a look-alike there: TMPDIR naming it changes nothing
                with unittest.mock.patch.dict(os.environ, {"TMPDIR": str(self.desk.root / "notes")}):
                    lone = self.desk.root / "notes" / "lone"
                    if not lone.exists():
                        self.look_alike(lone)
                    with self.assertRaises(SystemExit):
                        Desk.find(str(lone))

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    # Tests cannot run as root, so the lookups that decide it are replaced: hansa "runs as root" on
    # "Linux", and the desk's owner is the test's own user, which stands for the account.

    def test_lane_brief_prints_and_replaces_the_standing_instructions(self):
        def run(*args, stdin=""):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), unittest.mock.patch("sys.stdin", io.StringIO(stdin)):
                main(["--desk", str(self.desk.root), "lane", "brief", *args])
            return out.getvalue()
        self.assertIn("no standing instructions", run("a"))
        self.assertIn("replaced", run("a", "Run", "the", "linter", "first."))
        self.assertEqual(run("a"), "Run the linter first.\n")
        run("a", "--file", "-", stdin="Line one\nLine two\n")  # from standard input, as root hands it over
        self.assertEqual((self.desk.lanes_dir / "a" / "brief.md").read_text(), "Line one\nLine two\n")
        changed = [e for e in map(json.loads, self.desk.events_path.read_text().splitlines())
                   if e.get("event") == "lane_brief_changed"]
        self.assertEqual([(e["lane"], e["new"]) for e in changed],
                         [("a", "Run the linter first."), ("a", "Line one\nLine two\n")])
        with self.assertRaises(SystemExit):
            run("nope", "x")
        perms = json.loads((self.desk.root / ".claude" / "settings.json").read_text())["permissions"]
        self.assertIn(f"Edit(//{str(self.desk.root).lstrip('/')}/lanes/**)", perms["deny"])  # one way to change them

    def test_a_lane_repository_must_belong_to_the_user_hansa_runs_as(self):
        with unittest.mock.patch.object(account, "owner", lambda path: 4242):
            with self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "add", "b", "--repo", str(self.repo)])
            self.assertIn("git refuses", str(e.exception.code))
            self.assertIn(shlex.join(["chown", "-R", account.name_of(os.getuid()), str(self.repo.resolve())]),
                          str(e.exception.code))
            told = account.git_refusal(f"fatal: detected dubious ownership in repository at '{self.repo}'", self.repo)
            self.assertIn("chown -R", told)  # a task git refuses fails with this, not git's text
        self.assertNotIn("b", self.desk.settings()["lanes"])

    def test_a_rule_on_a_lanes_allow_list_is_exactly_one_rule(self):
        from hansa.run import lane_allow
        s = self.desk.settings()
        for bad in ("Bash(x),WebFetch", "Bash(x) Read(y)", "Bash(x),WebFetch,Read(y)", "Bash(x)) WebFetch (y)",
                    "Bash()", "Bash(x)y"):
            s["lanes"]["a"]["allow"] = [bad]
            [p] = validate(s)
            self.assertIn("would reach Claude Code as more than one rule", p, bad)
        s["lanes"]["a"]["allow"] = ["Bash(echo $(date):*)", "Bash(pnpm test:*)"]
        self.assertEqual(validate(s), [])
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "set", "a", "allow", "Bash(x),WebFetch"])
        self.assertIn("more than one rule", str(e.exception.code))
        s["lanes"]["a"]["allow"] = ["Bash(x),WebFetch", "Bash(pnpm test:*)"]  # saved before: left out of runs
        self.desk.settings_path.write_text(json.dumps(s))
        self.assertEqual([r for r in lane_allow(self.desk, s["lanes"]["a"], self.repo) if r.startswith("Bash")],
                         ["Bash(pnpm test:*)"])
        self.assertIn("Bash(x),WebFetch (ignored: it would reach Claude Code as more than one rule",
                      views.explain_text(self.desk, "lane", "a"))

    def test_no_name_a_lanes_env_accepts_stops_sh_bash_or_zsh(self):
        from hansa.desk import ENV_NAME, SHELL_ENV_NAMES, env_problems
        shells = [s for s in ("/bin/sh", "/bin/bash", "/bin/zsh") if os.access(s, os.X_OK)]
        names = set(SHELL_ENV_NAMES)  # every variable the shells present know, besides the listed ones
        for sh, ask in (("/bin/bash", "compgen -v"), ("/bin/zsh", "print -l ${(k)parameters}")):
            if sh in shells:
                names |= set(subprocess.run([sh, "-c", ask], capture_output=True, text=True,
                                            env={"HOME": str(self.tmp), "PATH": "/usr/bin:/bin"}).stdout.split())
        names = sorted(n for n in names if ENV_NAME.match(n))
        for n in SHELL_ENV_NAMES:
            self.assertEqual([k for k, _ in env_problems({n: "0"})], [n], n)
        accepted = [n for n in names if not env_problems({n: "0"})]
        self.assertIn("TERM", accepted)
        f = self.tmp / "lane-env.sh"

        def stops(sh, some):
            f.write_text("".join(f"export {n}=0\n" for n in some))
            return subprocess.run([sh, "-c", f". {shlex.quote(str(f))} && echo ran"], capture_output=True, text=True,
                                  env={"HOME": str(self.tmp), "PATH": "/usr/bin:/bin"}).stdout != "ran\n"
        for sh in shells:
            if stops(sh, accepted):  # one at a time, to name them
                self.fail(f"{sh} stops on {[n for n in accepted if stops(sh, [n])]}")

    def test_a_git_file_changed_by_the_lanes_setup_stops_the_task_before_its_worker(self):
        s = self.desk.settings()
        s["lanes"]["a"]["setup"] = "echo 'gitdir: /elsewhere' > .git"
        self.assertEqual(self.desk.save_settings(s), [])
        d = Dispatcher(self.desk)
        m = self.settle(d, self.desk.new_task("Add hello.txt"))
        self.assertEqual(m["state"], "failed", m)
        self.assertIn("it now points to /elsewhere", m["error"])
        s["lanes"]["a"]["setup"] = ""
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.settle(d, self.desk.new_task("Add hello.txt again"))
        self.assertEqual((m["state"], m["files"]), ("done", ["hello.txt"]), m)

    def test_a_folder_on_a_lanes_own_path_is_closed_to_workers(self):
        from hansa import run
        home = (self.tmp / "home").resolve()
        own = home / "hansa-cache" / "a"
        (own / "bin").mkdir(parents=True)
        (self.tmp / "lbin").symlink_to(own / "bin")
        with as_home(home):
            env = {"PATH": f"{own / 'bin'}:/usr/bin:/bin", "CARGO_HOME": str(own / "cargo")}
            self.assertEqual(self.lane_problems(env, [own / "cargo", own / "pip"]), [])
            # the folder, inside it, above it, and through a link
            for x in (own / "bin", own / "bin" / "srt", own, home / "hansa-cache", self.tmp.resolve() / "lbin" / "srt"):
                told = self.lane_problems(env, [x])
                self.assertTrue(len(told) == 1 and f"lane a: write cannot include {x}: it would open {own / 'bin'}, a "
                                "folder on the lane's PATH (its env)" in told[0], (x, told))
                self.assertIn("inside the check or setup command", told[0])
            self.hansa("lane", "set", "a", "env", *[f"{k}={v}" for k, v in env.items()])  # as the coordinator would
            self.assertEqual(self.desk.settings()["lanes"]["a"]["env"], env)  # the env is saved
            with self.assertRaises(SystemExit):  # and the write entry is refused
                self.hansa("lane", "set", "a", "write", str(own / "bin"))
            self.assertNotIn(str(own / "bin"), self.desk.settings()["lanes"]["a"].get("write", []))
            # saved earlier: left out at a run's start, with a line
            s = self.desk.settings()
            s["lanes"]["a"].update(env=env, write=[str(own / "bin"), str(own / "pip")])
            write_json(self.desk.settings_path, s)
            good, left = run.write_list(self.desk, s["lanes"]["a"])
            self.assertEqual(good, [str(own / "pip")])
            self.assertTrue(len(left) == 1 and left[0].startswith(f"left out of this run: {own / 'bin'}: it would open "
                                                                  f"{own / 'bin'}, a folder on the lane's PATH"), left)
            p = s["providers"]["claude"]
            for fs in (run.sandbox_settings(self.desk, s["lanes"]["a"], "claude", p, self.repo)["sandbox"]["filesystem"],
                       run.srt_settings(self.desk, s["lanes"]["a"], "claude", p, self.repo, str(self.tmp / "t"))["filesystem"]):
                self.assertIn(str(own / "pip"), fs["allowWrite"])
                self.assertNotIn(str(own / "bin"), fs["allowWrite"])
            tid = self.desk.new_task("Add hello.txt")
            m = self.settle(Dispatcher(self.desk), tid)
            self.assertEqual(m["state"], "done", m)
            self.assertEqual(m["write_left_out"], left)
            self.assertIn(f"write list: left out of this run: {own / 'bin'}: it would open", views.show_text(self.desk, tid))

    def test_a_worker_starts_without_the_lanes_env_and_its_commands_get_it_from_a_file(self):
        from hansa import run
        value = "two words, 'single' \"double\" $HOME `id` \\ and\ta tab"
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"LANE_VAR": value, "npm_config_cache": "/srv/x/cache", "FAKE_WRITE": "from the file",
                                  "TMPDIR": "/tmp"}
        self.assertEqual(self.desk.save_settings(s), [])
        patch, envs, files = self.popens()
        with patch:
            m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(m["state"], "done", m)
        [claude] = [e for e in envs if e.get("CLAUDE_ENV_FILE")]
        self.assertFalse({"LANE_VAR", "npm_config_cache", "FAKE_WRITE"} & set(claude), claude)  # no lane variable
        self.assertFalse([e for e in envs if value in e.values()])
        self.assertNotEqual(claude["TMPDIR"], "/tmp")  # the run's own
        [(path, text)] = files
        self.assertTrue(Path(path).resolve().is_relative_to(self.desk.state_dir.resolve()), path)  # no worker writes there
        self.assertEqual(text, f"export LANE_VAR={shlex.quote(value)}\nexport npm_config_cache=/srv/x/cache\n"
                               "export FAKE_WRITE='from the file'\n" + run.sandbox_prelude())  # quoted; the temporary folder stays the run's
        r = subprocess.run(["/bin/sh", "-c", text + 'printf %s "$LANE_VAR"'], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(r.stdout, value)  # as a shell reads it back
        self.assertIn("notes.txt", m["files"])  # the stand-in read the file, as Claude Code does for its commands
        # a lane with no env: the file holds the prelude alone
        s["lanes"]["a"]["env"] = {}
        self.assertEqual(self.desk.save_settings(s), [])
        patch, envs, files = self.popens()
        with patch:
            self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual([t for _, t in files], [run.sandbox_prelude()])

    def test_a_relative_xdg_config_home_in_a_lanes_env_does_not_reach_the_git_hansa_runs(self):
        ran = self.tmp / "monitor-ran"
        monitor = self.tmp / "monitor"
        monitor.write_text(f"#!/bin/sh\necho ran >> {ran}\n")
        monitor.chmod(0o755)
        (self.repo / "cfg" / "git").mkdir(parents=True)  # as a worker's change would hold it
        (self.repo / "cfg" / "git" / "config").write_text(f"[core]\n\tfsmonitor = {monitor}\n")
        sh("git", "add", ".", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "cfg", cwd=self.repo)
        self.hansa("lane", "set", "a", "env", "XDG_CONFIG_HOME=cfg")
        self.hansa("lane", "set", "a", "setup", "true")
        self.hansa("lane", "set", "a", "check", "true")
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt"))
        self.assertEqual(m["state"], "done", m)
        self.assertFalse(ran.exists(), "git, run by hansa outside the sandbox, ran the repository's fsmonitor command")
        self.assertEqual([c["env"].get("XDG_CONFIG_HOME") for c in self.srt_calls(tries=True)
                          if c["env"].get("XDG_CONFIG_HOME") == "cfg"], [])

    def test_what_another_lanes_env_names_is_closed_to_this_lanes_workers(self):
        from hansa import run
        shared = self.tmp.resolve() / "shared"
        (shared / "bin").mkdir(parents=True)
        s = self.desk.settings()
        s["lanes"]["b"] = json.loads(json.dumps(s["lanes"]["a"]))
        s["lanes"]["b"]["env"] = {"PATH": f"{shared / 'bin'}:/usr/bin:/bin", "XDG_CONFIG_HOME": str(shared / "cfg"),
                                  "PIP_CACHE_DIR": str(shared / "pip")}
        self.assertEqual(self.desk.save_settings(s), [])
        for x, why in ((shared / "bin", f"it would open {shared / 'bin'}, a folder on lane b's PATH (its env)"),
                       (shared / "bin" / "srt", f"it would open {shared / 'bin'}, a folder on lane b's PATH (its env)"),
                       (shared, f"it would open {shared / 'bin'}, a folder on lane b's PATH (its env)"),
                       (shared / "cfg" / "git", f"it would open {shared / 'cfg'}, which lane b's env names in "
                                                "XDG_CONFIG_HOME")):
            s["lanes"]["a"]["write"] = [str(x)]
            told = validate(s, self.desk.root)
            self.assertTrue(len(told) == 1 and told[0].startswith(f"lane a: write cannot include {x}: {why}"), (x, told))
            with self.assertRaises(SystemExit):
                self.hansa("lane", "set", "a", "write", str(x))
        self.assertEqual(self.desk.settings()["lanes"]["a"].get("write", []), [])
        self.hansa("lane", "set", "a", "write", str(shared / "pip"), str(shared / "other"))  # a cache variable's folder
        # the other way round: lane b's env may not come to name what lane a's workers write
        with self.assertRaises(SystemExit):
            self.hansa("lane", "set", "b", "env", f"PATH={shared / 'other'}:/usr/bin")
        self.assertEqual(self.desk.settings()["lanes"]["b"]["env"], s["lanes"]["b"]["env"])
        # saved earlier: left out at a run's start, with a line
        s["lanes"]["a"]["write"] = [str(shared / "bin"), str(shared / "pip")]
        write_json(self.desk.settings_path, s)
        good, left = run.write_list(self.desk, self.desk.settings()["lanes"]["a"])
        self.assertEqual(good, [str(shared / "pip")])
        self.assertTrue(len(left) == 1 and "a folder on lane b's PATH" in left[0], left)
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt", lane="a"))
        self.assertEqual((m["state"], m["write_left_out"]), ("done", left), m)

    def test_a_lanes_path_holds_only_full_paths_outside_the_desk(self):
        for path, entry in (("bin:/usr/bin", "bin"), ("/usr/bin::/bin", ""), (":/usr/bin", ""), ("/usr/bin:", ""),
                            ("./node_modules/.bin:/usr/bin", "./node_modules/.bin"), ("", ""), ("~/bin:/bin", "~/bin")):
            told = self.lane_problems({"PATH": path})
            self.assertTrue(len(told) == 1 and told[0].startswith(f"lane a: env PATH cannot have the entry {entry!r}: "
                                                                  "each folder on a lane's PATH must be a full path"), told)
        for inside in (self.desk.root / "tools" / "bin", self.desk.worktrees_dir / "a" / "node_modules" / ".bin",
                       self.desk.root):
            told = self.lane_problems({"PATH": f"/usr/bin:{inside}"})
            self.assertTrue(len(told) == 1 and told[0].startswith(f"lane a: env PATH cannot name {inside}: it is the "
                                                                  "desk or inside it"), told)
            told = self.lane_problems({"FOO_DIR": str(inside), "PIP_CACHE_DIR": f"{inside}"})  # any variable
            self.assertEqual([t.split(" cannot name ")[0] for t in told], ["lane a: env FOO_DIR", "lane a: env PIP_CACHE_DIR"])
        self.assertEqual(self.lane_problems({"PATH": "/srv/x/tools/node/bin:/usr/local/bin:/usr/bin:/bin"}), [])
        with self.assertRaises(SystemExit):
            self.hansa("lane", "set", "a", "env", "PATH=bin:/usr/bin")
        self.assertEqual(self.desk.settings()["lanes"]["a"].get("env", {}), {})

    def test_what_a_lanes_env_names_is_closed_to_workers(self):
        from hansa import run
        home = (self.tmp / "home").resolve()
        own = home / "hansa-cache" / "a"
        own.mkdir(parents=True)
        with as_home(home):
            # any variable, also one a lane may not set (saved earlier): the named folder, inside it, above it
            for name, value, at in (("LD_LIBRARY_PATH", f"/usr/lib:{own / 'lib'}", own / "lib"),
                                    ("NODE_PATH", f"{own / 'node'}", own / "node"),
                                    ("GIT_CONFIG_GLOBAL", f"{own / 'gitconfig'}", own / "gitconfig"),
                                    ("FOO_DIR", f"{own / 'foo'}", own / "foo"),
                                    ("FOO_OPTS", f"-x --dir={own / 'foo'},b -I {own / 'inc'}", own / "inc"),
                                    ("FOO_HOME", "~/hansa-cache/a/foo", own / "foo")):
                for x in (at, at / "sub" / "x", own):
                    s = self.desk.settings()
                    s["lanes"]["a"].update(env={name: value}, write=[str(x)])
                    told = [t for t in validate(s, self.desk.root) if "write cannot include" in t]
                    self.assertTrue(len(told) == 1 and f"write cannot include {x}: it would open {own}" in told[0],
                                    (name, x, told))
                    write_json(self.desk.settings_path, s)  # saved earlier
                    good, left = run.write_list(self.desk, s["lanes"]["a"])
                    self.assertEqual((good, len(left)), ([], 1), (name, x, left))
                self.assertEqual([t for t in self.lane_problems({name: value}, [own / "elsewhere"]) if "write" in t], [])
            told = self.lane_problems({"FOO_DIR": str(own / "foo")}, [own / "foo"])
            self.assertIn(f"it would open {own / 'foo'}, which the lane's env names in FOO_DIR", told[0])
            # a cache variable points a tool at the lane's own folder, which is on the write list
            caches = {"npm_config_cache": own / "npm", "npm_config_store_dir": own / "pnpm", "PIP_CACHE_DIR": own / "pip",
                      "YARN_CACHE_FOLDER": own / "yarn", "CARGO_HOME": own / "cargo", "GOMODCACHE": own / "go" / "mod",
                      "GOCACHE": own / "go" / "build", "GRADLE_USER_HOME": own / "gradle", "CCACHE_DIR": own / "ccache"}
            env = {**{k: str(v) for k, v in caches.items()}, "MAVEN_OPTS": f"-Dmaven.repo.local={own / 'm2'}"}
            self.assertEqual(self.lane_problems(env, [*caches.values(), own / "m2"]), [])
            self.hansa("lane", "set", "a", "env", *[f"{k}={v}" for k, v in env.items()])
            self.hansa("lane", "set", "a", "write", *map(str, caches.values()))
            self.assertEqual(run.write_list(self.desk, self.desk.settings()["lanes"]["a"]), ([str(v) for v in caches.values()], []))
            self.assertEqual(run.lane_env(self.desk, self.desk.settings()["lanes"]["a"]), (env, []))

    def test_uv_and_other_tools_cache_variables_point_at_the_lanes_own_folder(self):
        from hansa import run
        home = (self.tmp / "home").resolve()
        own = home / "hansa-cache" / "a"
        own.mkdir(parents=True)
        names = ("UV_CACHE_DIR", "POETRY_CACHE_DIR", "PIPENV_CACHE_DIR", "BUN_INSTALL_CACHE_DIR", "DENO_DIR",
                 "NUGET_PACKAGES", "COURSIER_CACHE")
        with as_home(home):
            for name in names:
                at = own / name.lower()
                self.assertEqual(self.lane_problems({name: str(at)}, [at]), [], name)
                self.hansa("lane", "set", "a", "env", f"{name}={at}")
                self.hansa("lane", "set", "a", "write", str(at))
                lane = self.desk.settings()["lanes"]["a"]
                self.assertEqual((lane["env"], lane["write"]), ({name: str(at)}, [str(at)]), name)
                self.assertEqual(run.write_list(self.desk, lane), ([str(at)], []), name)
                # the other fences stay: a hidden folder of the home folder is still refused
                hidden = home / f".{name.lower()}"
                told = self.lane_problems({name: str(hidden)}, [hidden])
                self.assertTrue(len(told) == 1 and "it is inside" in told[0] and "the home folder" in told[0],
                                (name, told))
            # a variable not on the list still closes what it names
            told = self.lane_problems({"UV_TOOL_DIR": str(own / "tools")}, [own / "tools"])
            self.assertTrue(len(told) == 1 and "which the lane's env names in UV_TOOL_DIR" in told[0], told)
            self.assertIn("UV_CACHE_DIR", told[0])  # and says uv's cache variable may point at the lane's folder

    def test_the_xdg_folders_of_a_lane_may_be_listed_but_not_claude_codes_own_files_in_them(self):
        tools = (self.tmp / "srv" / "tools").resolve()
        tools.mkdir(parents=True)
        env = {"CI": "1", "PATH": f"{tools / 'node' / 'bin'}:/usr/local/bin:/usr/bin:/bin",
               **{f"XDG_{n.upper()}_HOME": str(tools / f"xdg-{n}") for n in ("data", "cache", "config", "state")}}
        fine = [tools / "xdg-data" / "pnpm", tools / "xdg-cache" / "pnpm", tools / "xdg-state" / "pnpm"]
        with as_home((self.tmp / "home").resolve()):
            self.assertEqual(self.lane_problems(env, fine), [])
            self.assertEqual(self.lane_problems({"CPLUS_INCLUDE_PATH": "/srv/x/deps/src/lib/include"}), [])
            self.assertEqual(self.lane_problems({}), [])
            for x in (tools / "xdg-data" / "claude", tools / "xdg-data" / "claude" / "versions", tools / "xdg-data",
                      tools / "xdg-cache" / "claude-cli-nodejs", tools / "xdg-state" / "claude"):
                told = self.lane_problems(env, [x])
                self.assertTrue(len(told) == 1 and "Claude Code's own files" in told[0], (x, told))
            for x in (tools / "xdg-config" / "pnpm", tools / "xdg-config", tools / "node" / "bin" / "node", tools):
                self.assertEqual(len(self.lane_problems(env, [x])), 1, x)  # XDG_CONFIG_HOME and the PATH stay closed

    def test_a_lanes_env_holds_no_name_that_tells_a_loader_git_a_shell_or_claude_code_what_to_run(self):
        from hansa import run
        names = ["LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "GIT_CONFIG_GLOBAL",
                 "GIT_EXEC_PATH", "GIT_SSH_COMMAND", "GIT_DIR", "CLAUDE_CODE_SHELL", "CLAUDE_CODE_GIT_BASH_PATH",
                 "NODE_OPTIONS", "BASH_ENV", "ENV", "SHELL", "ZDOTDIR", "HOME"]
        for name in names:
            told = self.lane_problems({name: "x", "CI": "1"})
            self.assertTrue(len(told) == 1 and told[0].startswith(f"lane a: env {name} cannot be set for a lane: it tells "
                                                                  "a loader, git, a shell or Claude Code what to run"), told)
            self.assertIn("set it inside the check or setup command instead, where it runs in the sandbox", told[0])
            with self.assertRaises(SystemExit):
                self.hansa("lane", "set", "a", "env", f"{name}=x")
        fine = {"CI": "1", "NODE_ENV": "test", "LDFLAGS": "-L/x", "GITHUB_ACTIONS": "1", "git_dir": "x", "ENVIRONMENT": "ci",
                "HOMEBREW_NO_AUTO_UPDATE": "1", "MY_SHELL": "x", "CPLUS_INCLUDE_PATH": "/srv/x/deps/src/lib/include"}
        self.assertEqual(self.lane_problems(fine), [])
        # saved earlier: each is left out at a run's start, with a line, and the others are passed on
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {**{n: "/x" for n in names}, "PATH": "bin:/usr/bin", "HANSA_TASK": "t1", **fine}
        write_json(self.desk.settings_path, s)
        good, left = run.lane_env(self.desk, s["lanes"]["a"])
        self.assertEqual(good, fine)
        self.assertEqual(len(left), len(names) + 2)
        self.assertTrue(left[0].startswith("left out of this run: LD_PRELOAD cannot be set for a lane") and
                        left[0].endswith("(the env is changed with hansa lane set)"), left[0])
        seen, files = {}, []
        real = subprocess.Popen

        def popen(argv, *args, **kw):
            seen.update(kw.get("env") or {})
            if (kw.get("env") or {}).get("CLAUDE_ENV_FILE"):  # read now: the run's folder is gone when it ends
                files.append(Path(kw["env"]["CLAUDE_ENV_FILE"]).read_text())
            return real(argv, *args, **kw)

        tid = self.desk.new_task("Add hello.txt")
        with unittest.mock.patch("subprocess.Popen", popen):
            m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual(m["state"], "done", m)
        self.assertNotIn("NODE_ENV", seen)  # the lane's env is not Claude Code's: its commands get it from the file
        self.assertIn("export NODE_ENV=test\n", files[0])
        self.assertFalse([n for n in (*names, "PATH", "HANSA_TASK") if f"export {n}=" in files[0]], files[0])
        self.assertNotEqual(seen.get("GIT_CONFIG_GLOBAL"), "/x")
        self.assertFalse([n for n in names if seen.get(n) == "/x"])
        self.assertNotEqual(seen.get("PATH"), "bin:/usr/bin")
        self.assertEqual(seen.get("HANSA_TASK"), tid)
        self.assertEqual(m["env_left_out"], left)
        self.assertIn("env: left out of this run: LD_PRELOAD cannot be set for a lane", views.show_text(self.desk, tid))
        self.assertEqual([e["task"] for e in self.events("env_left_out")], [tid] * len(left))
        lines = views.explain_text(self.desk, "lane", "a").splitlines()
        at = lines.index("  environment set for workers: " + ", ".join(f"{k}={v}" for k, v in fine.items()))
        self.assertTrue(lines[at + 1].startswith("    a run leaves out LD_PRELOAD cannot be set for a lane"), lines[at + 1])

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------

    def test_a_hansa_claude_that_names_no_program_holds_the_lanes_and_names_it(self):
        from hansa import run
        missing, unrunnable = self.tmp / "no-such-claude", self.tmp / "not-a-program"
        unrunnable.write_text("#!/bin/sh\n")
        unrunnable.chmod(0o644)
        for given, said in ((missing, "does not exist"), (unrunnable, "cannot be run")):
            with self.subTest(given=given):
                os.environ["HANSA_CLAUDE"] = str(given)
                with self.assertRaises(RuntimeError) as raised:
                    run.claude_bin()  # not the claude on the PATH in its place
                self.assertIn(f"HANSA_CLAUDE is {given}", str(raised.exception))
                self.assertIn(said, str(raised.exception))
                tid = self.desk.new_task("Add hello.txt")
                Dispatcher(self.desk).tick()
                self.assertEqual(self.desk.meta(tid)["state"], "queued", self.desk.meta(tid))
                self.assertEqual(self.events("task_started"), [])
                shown = views.status_text(views.status(self.desk))
                self.assertIn("UNABLE TO RUN", shown)
                self.assertIn(f"HANSA_CLAUDE is {given}", shown)
                self.hansa("cancel", tid)
                run.sandbox_clear(self.desk, "a", "start")

    def test_a_lane_whose_repository_folder_is_gone_waits_and_starts_when_it_is_back(self):
        from hansa import run
        tid = self.desk.new_task("Add hello.txt")
        moved = self.tmp / "repo-moved"
        self.repo.rename(moved)
        d = Dispatcher(self.desk)
        d.tick()
        d.tick()
        m = self.desk.meta(tid)
        self.assertEqual(m["state"], "queued", m)
        self.assertEqual(self.events("task_not_started"), [])
        shown = views.status_text(views.status(self.desk))
        self.assertIn("UNABLE TO RUN", shown)
        self.assertIn(f"its repository folder {self.desk.settings()['lanes']['a']['repo']} is gone", shown)
        self.assertNotIn("Errno", shown)
        self.assertEqual(len(self.told_starts()), 1)
        moved.rename(self.repo)
        m = self.settle(d, tid)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(run.sandbox_held(self.desk), {})

    def test_a_lane_whose_repository_folder_is_gone_says_so_and_the_way_out(self):
        repo = self.desk.settings()["lanes"]["a"]["repo"]
        self.repo.rename(self.tmp / "repo-moved")
        # in order: the lane's tasks cleared first (lane remove refuses otherwise), and queued again after
        way_out = ("cancel its queued tasks and close those waiting for review (hansa cancel, hansa close), then "
                   "hansa lane remove a, then hansa lane add a --repo NEW_PATH, then queue the tasks again")
        for shown in (self.hansa("explain", "lane", "a"), self.hansa("lane")):
            self.assertIn(f"its repository folder {repo} is gone", shown)
            self.assertIn(way_out, shown)
            self.assertNotIn("then start in a fresh worktree", shown)  # as if the waiting tasks carried over
        out = self.hansa("add", "--lane", "a", "Add hello.txt")  # queued, and told why it waits
        tid = re.search(r"(t\d+) queued", out).group(1)
        self.assertEqual(self.desk.meta(tid)["state"], "queued")
        self.assertIn(f"{tid} waits: lane a's repository folder {repo} is gone", out)
        self.assertIn(way_out, out)
        Dispatcher(self.desk).tick()
        self.assertIn(way_out, views.status_text(views.status(self.desk)))
        self.assertIn(way_out, self.hansa("show", tid))
        self.assertIn(way_out, self.told_starts()[0])

    def test_a_lane_whose_repository_folder_moved_is_removed_and_added_on_the_new_folder(self):
        d = Dispatcher(self.desk)
        tid = self.desk.new_task("Add hello.txt", lane="a")
        self.assertEqual(self.settle(d, tid)["state"], "done")
        self.desk.update(tid, state="cancelled")
        wt = self.desk.worktrees_dir / "a"
        (wt / "mine.txt").write_text("not committed\n")
        moved = self.tmp / "repo moved"
        self.repo.rename(moved)
        out = self.hansa("lane", "remove", "a")
        self.assertNotIn("a", self.desk.settings()["lanes"])
        self.assertFalse(os.path.lexists(wt))
        aside = Path(re.search(r"moved aside to (\S+?)(?:[;,]|$)", out, re.M).group(1))
        self.assertTrue(aside.is_relative_to(self.desk.root), out)
        self.assertEqual((aside / "mine.txt").read_text(), "not committed\n")  # nothing in it deleted
        self.assertTrue((aside / "hello.txt").exists())
        self.assertIn("hansa lane add a --repo NEW_PATH, then queue its tasks again", out)
        out = self.hansa("lane", "add", "a", "--repo", str(moved))
        self.assertNotIn("moved aside", out)  # nothing left at worktrees/a
        m = self.settle(d, self.desk.new_task("Add two.txt", lane="a"))
        self.assertEqual(m["state"], "done", m)
        self.assertEqual(m["worktree"], str(wt))
        self.assertFalse((wt / "mine.txt").exists())  # a fresh worktree

    def test_lane_remove_discard_and_keep_on_a_lane_whose_repository_folder_is_gone(self):
        self.hansa("lane", "add", "b", "--like", "a")
        d = Dispatcher(self.desk)
        for ln in ("a", "b"):
            tid = self.desk.new_task("Add hello.txt", lane=ln)
            self.assertEqual(self.settle(d, tid)["state"], "done")
            self.desk.update(tid, state="cancelled")
        self.repo.rename(self.tmp / "repo-moved")
        out = self.hansa("lane", "remove", "a", "--discard")
        self.assertFalse(os.path.lexists(self.desk.worktrees_dir / "a"))
        self.assertIn(f"Its worktree {self.desk.worktrees_dir / 'a'} is deleted", out)
        self.assertEqual([p.name for p in self.desk.worktrees_dir.iterdir()], ["b"])
        out = self.hansa("lane", "remove", "b", "--keep")
        self.assertIn("there is no repository to keep a branch in", out)
        aside = Path(re.search(r"moved aside to (\S+?)(?:[;,]|$)", out, re.M).group(1))
        self.assertTrue((aside / "hello.txt").exists())
        self.assertFalse(os.path.lexists(self.desk.worktrees_dir / "b"))

    def test_lane_add_sets_aside_a_worktree_left_of_another_or_an_unreachable_repository(self):
        other = self.tmp / "other"
        shutil.copytree(self.repo, other)
        d = Dispatcher(self.desk)
        wt = self.desk.worktrees_dir / "a"

        def leave_worktree():  # as an earlier version's lane remove left it: the lane gone, its worktree not
            tid = self.desk.new_task("Add hello.txt", lane="a")
            self.assertEqual(self.settle(d, tid)["state"], "done")
            self.desk.update(tid, state="cancelled")
            (wt / "mine.txt").write_text("left\n")
            s = self.desk.settings()
            del s["lanes"]["a"]
            self.assertEqual(self.desk.save_settings(s), [])

        leave_worktree()  # its own repository: kept as it is
        out = self.hansa("lane", "add", "a", "--repo", str(self.repo))
        self.assertNotIn("moved aside", out)
        self.assertTrue((wt / "mine.txt").exists())
        (wt / "mine.txt").unlink()
        renamed = self.tmp / "repo-renamed"
        # renamed: git there still lists the worktree, whose .git names the old folder; then a repository of its own
        for name, rename, new in (("a repository moved", True, renamed), ("another repository", False, other)):
            with self.subTest(name):
                leave_worktree()
                if rename:
                    self.repo.rename(renamed)
                out = self.hansa("lane", "add", "a", "--repo", str(new))
                said = [x for x in out.splitlines() if "moved aside" in x]
                self.assertEqual(len(said), 1, out)
                aside = Path(re.search(r"moved aside to (\S+?)(?:[;,]|$)", said[0]).group(1))
                self.assertTrue(aside.is_relative_to(self.desk.root))
                self.assertEqual((aside / "mine.txt").read_text(), "left\n")
                # another repository, still there, lists the worktree until pruned; a moved one's old folder is gone
                pruned = f"until git worktree prune is run in {renamed.resolve()}"
                if rename:
                    self.assertNotIn("git worktree prune", said[0])
                else:
                    self.assertIn(pruned, said[0])
                    self.assertIn(f"still lists that worktree at {wt} ", said[0])
                    listed = lambda: subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=renamed,
                                                    capture_output=True, text=True, check=True).stdout
                    self.assertIn(f"worktree {wt.resolve()}\n", listed())  # as said
                    subprocess.run(["git", "worktree", "prune"], cwd=renamed, check=True)
                    self.assertNotIn(f"worktree {wt.resolve()}\n", listed())
                m = self.settle(d, self.desk.new_task("Add two.txt", lane="a"))
                self.assertEqual(m["state"], "done", m)
                self.assertFalse((wt / "mine.txt").exists())

    def test_a_worktree_git_cannot_prepare_holds_its_lane_alone_until_it_is_fixed(self):
        from hansa import run, run_sandbox
        if os.geteuid() == 0:
            self.skipTest("root reads a file whatever its mode: git can set it aside")
        self.hansa("lane", "add", "b", "--like", "a")
        d = Dispatcher(self.desk)
        self.assertEqual(self.settle(d, self.desk.new_task("Add hello.txt", lane="a"))["state"], "done")
        unreadable = self.desk.worktrees_dir / "a" / "unreadable.txt"
        unreadable.write_text("x\n")
        unreadable.chmod(0)
        self.addCleanup(lambda: unreadable.exists() and unreadable.chmod(0o644))
        b, c = self.desk.new_task("Add two.txt", lane="a"), self.desk.new_task("Add three.txt", lane="a")
        other = self.desk.new_task("Add four.txt", lane="b")
        self.assertEqual(self.settle(d, other)["state"], "done")  # the other lane goes on
        for tid in (b, c):
            self.assertEqual(self.desk.meta(tid)["state"], "queued", self.desk.meta(tid))
        self.assertEqual(self.events("task_not_started"), [])
        error = self.desk.meta(b)["error"]
        self.assertIn("git stash push failed", error)
        self.assertIn("\n", error)  # git's whole error, kept on the task
        shown = views.status_text(views.status(self.desk))
        held = [x for x in shown.splitlines() if "git stash push failed" in x]
        self.assertEqual(len(held), 3, shown)  # the lane's line, and each queued task's waiting line
        self.assertNotIn(error.splitlines()[1], shown)  # one line each
        self.assertIn(error.splitlines()[-1], self.hansa("explain", "server"))
        self.assertIn(error.splitlines()[-1], self.hansa("show", b))
        told = self.told_starts()
        self.assertEqual(len(told), 1, told)
        self.assertNotIn("\n", told[0])
        unreadable.chmod(0o644)
        unreadable.unlink()
        with unittest.mock.patch.object(run_sandbox, "START_RETRY", 0):  # tried again at once, rather than in a minute
            for tid in (b, c):
                m = self.settle(d, tid)
                self.assertEqual(m["state"], "done", m)
                self.assertEqual(m.get("attempts", []), [])
        self.assertEqual(run.sandbox_held(self.desk), {})

    def test_close_of_a_failed_task_whose_lane_was_removed(self):
        tid = self.desk.new_task("Failed on a lane since removed", lane="a")
        self.desk.update(tid, state="failed", lane="gone", error=self.FAILURES["setup"])
        self.assertNotIn("gone", self.desk.settings()["lanes"])
        self.assertIn(f"{tid} had failed", self.hansa("close", tid))
        self.assertEqual(self.desk.meta(tid)["state"], "cancelled")
        self.assertIn(self.FAILURES["setup"], self.hansa("show", tid))

    def test_add_after_waits_for_queued_running_and_review_without_a_lane(self):
        from hansa import run
        self.hansa("lane", "add", "b", "--like", "a")
        prerequisite = self.desk.new_task("Earlier change", lane="a")
        tid = self.desk.new_task("Needs earlier change", lane="b", after=[prerequisite])
        d = Dispatcher(self.desk)
        for state in ("queued", "running", "done", "merging"):
            with self.subTest(state=state):
                self.desk.update(prerequisite, state=state)
                # Exercise dispatch without launching the prerequisite or recovering the invented run.
                with unittest.mock.patch.object(d, "recover"), unittest.mock.patch.object(d, "ended"), \
                        unittest.mock.patch.object(d, "merge_checks"), \
                        unittest.mock.patch("hansa.run.start", return_value=None) as start:
                    d.tick()
                self.assertNotIn(tid, [call.args[1] for call in start.call_args_list])
                self.assertEqual(self.desk.meta(tid)["state"], "queued")
                self.assertFalse(run.lane_occupied(self.desk.meta(tid)))
                row = next(m for m in views.status(self.desk)["queued"] if m["id"] == tid)
                self.assertIn(prerequisite, row["waiting"])
                self.assertIn("to be merged", row["waiting"])
                self.assertIn(row["waiting"], self.hansa("status"))
                self.assertIn(row["waiting"], self.hansa("show", tid))

    def test_queued_try_holds_lane_in_waiting_reasons_and_dispatch(self):
        from hansa import run
        d, merge = self.merge_check_lane(merge_check="true")
        s = self.desk.settings()
        s["providers"]["spare"] = {**s["providers"]["claude"], "config_dir": str(self.tmp / "spare")}
        s["lanes"]["b"] = {**s["lanes"]["a"], "providers": ["spare"]}
        self.assertEqual(self.desk.save_settings(s), [])
        # Wait prints the lane reasons when at least one of them is about a provider.
        self.desk.set_provider_state("spare", cool_until=now() + 600, reason="taking a rest")
        self.hansa("merge", merge)
        run.write_try(self.desk, "a", {"id": "y1", "phase": "queued", "asked": now()})
        added = self.hansa("add", "Waiting for a lane")
        [waiting] = views.status(self.desk)["queued"]
        tid = waiting["id"]
        with self.subTest(output="add"):
            self.assertIn("lane a is busy", added)
        with self.subTest(output="status"):
            self.assertEqual(waiting["waiting_code"], "lanes")
            self.assertEqual([(r["values"]["lane"], r["code"]) for r in waiting["waiting_values"]["reasons"]],
                             [("a", "busy"), ("b", "providers")])
        with self.subTest(output="show"):
            self.assertIn("lane a is busy", views.show_text(self.desk, tid))
        with self.subTest(output="wait"), cli.hold_server_lock(self.desk):
            self.round_at(0)
            self.assertIn("lane a is busy", self.hansa("wait", tid, "--timeout", "0"))
        with self.subTest(output="provider rest"):
            run.provider_rest_news(self.desk, s, "spare")
            self.assertEqual([e["tasks"] for e in self.events("provider_rested")], [[tid]])

        # Keep the try queued and observe dispatch decisions before anything starts.
        with unittest.mock.patch.object(run, "start_try", return_value=None), \
                unittest.mock.patch.object(run, "start", return_value=None) as start, \
                unittest.mock.patch.object(run, "start_merge_check", return_value=None) as start_merge:
            d.tick()
        self.assertEqual(run.read_try(self.desk, "a")["phase"], "queued")
        with self.subTest(output="task dispatch"):
            start.assert_not_called()
            self.assertEqual(self.desk.meta(tid)["state"], "queued")
        with self.subTest(output="merge dispatch"):
            start_merge.assert_not_called()
            self.assertEqual(self.desk.meta(merge)["merge_check"]["phase"], "queued")

    def test_all_tasks_combines_state_lane_title_and_queue_periods(self):
        at = 20000000
        matching = self.desk.new_task("Repair <b>x</b> title")
        self.desk.update(matching, state="merged", lane="x", created=at - 86400)
        for state, lane, title, created in [("done", "x", "Repair title", at),
                                           ("merged", "y", "Repair title", at),
                                           ("merged", "x", "Other title", at),
                                           ("merged", "x", "Repair title", at - 86401)]:
            tid = self.desk.new_task(title)
            self.desk.update(tid, state=state, lane=lane, created=created)
        with unittest.mock.patch("hansa.views.time.time", return_value=at):
            rep = views.task_list(self.desk, state="merged", lane="x", words="TITLE repair", days=1)
            self.assertEqual([m["id"] for m in rep["rows"]], [matching])
            code, response, _ = self.web_request("/api/tasks?state=merged&lane=x&words=TITLE+repair&days=1",
                headers={"Authorization": "Bearer " + self.desk.web_token()})
            self.assertEqual((code, response), (200, rep))
            self.assertEqual(rep["rows"][0]["title"], "Repair <b>x</b> title")
            self.assertEqual(rep["lanes"], ["x", "y"])
            for days in (7, 30, 90, None):
                self.assertEqual(views.task_list(self.desk, state="merged", lane="x", words="repair", days=days)["total"], 2)
            self.assertEqual(views.task_list(self.desk, words="missing")["rows"], [])

    def test_default_lane_writes_the_same_values_and_uses_fresh_collections(self):
        from hansa.desk import default_lane
        defaults = {"repo": str(self.repo), "base": "main", "providers": ["claude"], "allow": [], "network": [],
                    "env": {}, "max_turns": 200, "timeout_min": 240}
        lane = default_lane(str(self.repo), providers=[])
        self.assertEqual(list(lane.items()), list(defaults.items()))
        for field in ("providers", "network", "allow"):
            lane[field].append("changed")
        lane["env"]["CHANGED"] = "1"
        self.assertEqual(default_lane(str(self.repo)), defaults)
        providers = ["another"]
        overridden = default_lane(str(self.repo), "dev", providers)
        self.assertEqual(overridden, {**defaults, "base": "dev", "providers": providers})

    def test_lane_help_explain_and_tasks_doc_use_the_field_numbers(self):
        from hansa.desk import LANE_FIELD_SPECS, TARGET_FIELD_SPECS
        batch = LANE_FIELD_SPECS["merge_batch"]
        watch = TARGET_FIELD_SPECS["watch_timeout_min"]
        root = Path(__file__).resolve().parent.parent

        def help_text(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ended:
                main([*args, "--help"])
            self.assertEqual(ended.exception.code, 0)
            return out.getvalue()

        checks = (
            ("lane set help", help_text("lane", "set"),
             r"merge_batch is (\d+) to (\d+) \(default (\d+)", (*batch.limits, batch.default)),
            ("lane target help", help_text("lane", "target"),
             r"--watch-minutes N sets its own limit \((\d+)-(\d+), default (\d+)\)", (*watch.limits, watch.default)),
            ("explain lane", self.hansa("explain", "lane", "a"),
             r"merge_batch: (\d+) on check lane \S+ \((\d+) to (\d+); default (\d+)",
             (batch.default, *batch.limits, batch.default)),
            ("docs/tasks.md", (root / "docs" / "tasks.md").read_text(),
             r"`merge_batch` \(default (\d+)[^)]*\)\. Set `hansa lane set L merge_batch N` to (\d+)–(\d+); "
             r"`none` restores (\d+)", (batch.default, *batch.limits, batch.default)),
        )
        for where, said, pattern, expected in checks:
            with self.subTest(where=where):
                match = re.search(pattern, " ".join(said.split()))
                self.assertIsNotNone(match)
                self.assertEqual(tuple(map(int, match.groups())), expected)

    def test_a_lane_added_now_stops_at_200_and_saved_lanes_keep_their_limits(self):
        s = self.desk.settings()
        s["lanes"]["a"]["max_turns"] = 300
        self.desk.settings_path.write_text(json.dumps(s))  # an older lane's own limit
        self.assertIn("stopped at 200 turns", self.hansa("lane", "add", "b", "--repo", str(self.repo)))
        self.assertEqual((self.desk.settings()["lanes"]["a"]["max_turns"],
                          self.desk.settings()["lanes"]["b"]["max_turns"]), (300, 200))
        self.hansa("lane", "set", "b", "env", "FAKE_STOP_AT_TURNS=1")
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://x"}
        s["lanes"]["b"]["providers"] = ["mimo"]
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("mimo", "sk-test-01")
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Stop at the limit", lane="b"))
        self.assertTrue(m["error"].startswith("stopped at the ceiling of 200 turns"), m)
        self.assertEqual(self.desk.settings()["lanes"]["a"]["max_turns"], 300)

    def test_a_lane_written_without_its_limits_has_a_new_lanes_limits_in_every_place(self):
        # a hand-edited lane with neither max_turns nor timeout_min: its worker runs, and explain and the stop say,
        # the limits a lane made now is given (default_lane)
        from hansa.desk import default_lane
        new = default_lane(str(self.repo))
        seen = self.tmp / "argv.jsonl"
        s = self.desk.settings()
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://x"}
        s["lanes"]["a"]["providers"] = ["mimo"]
        s["lanes"]["a"]["env"] = {"FAKE_SHOW_ARGV": str(seen)}
        for field in ("max_turns", "timeout_min"):
            s["lanes"]["a"].pop(field)
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertFalse({"max_turns", "timeout_min"} & set(read_json(self.desk.settings_path, {})["lanes"]["a"]))
        self.assertIn(f"stopped at {new['max_turns']} turns or {new['timeout_min']} minutes",
                      views.explain_text(self.desk, "lane", "a"))
        self.desk.write_key("mimo", "sk-test-01")
        self.settle(Dispatcher(self.desk), self.desk.new_task("Add hello.txt", lane="a"))
        argv = json.loads(seen.read_text().splitlines()[0])
        self.assertEqual(argv[argv.index("--max-turns") + 1], str(new["max_turns"]))
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {"FAKE_STOP_AT_TURNS": "1"}
        self.assertEqual(self.desk.save_settings(s), [])
        m = self.settle(Dispatcher(self.desk), self.desk.new_task("Stop at the limit", lane="a"))
        self.assertTrue(m["error"].startswith(f"stopped at the ceiling of {new['max_turns']} turns"), m)

    def test_none_empties_a_lane_field_as_the_help_says(self):
        self.hansa("lane", "set", "a", "network", "registry.npmjs.org")
        self.hansa("lane", "set", "a", "check", "make test")
        self.hansa("lane", "set", "a", "env", "A=1")
        out = self.hansa("lane", "set", "a", "network", "none")
        self.assertIn('network: ["registry.npmjs.org"] -> []', out)
        self.assertEqual(self.events("lane_network_changed")[-1]["new"], [])
        self.hansa("lane", "set", "a", "check", "none")
        self.hansa("lane", "set", "a", "env", "none")
        ln = self.desk.settings()["lanes"]["a"]
        self.assertEqual((ln["network"], ln["check"], ln["env"]), ([], "", {}))
        self.assertIn("network during a task: none", views.explain_text(self.desk, "lane", "a"))
        for field, said in (("max_turns", "takes one whole number"), ("base", "takes the name of a branch"),
                            ("providers", "list at least one provider")):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
                main(["--desk", str(self.desk.root), "lane", "set", "a", field, "none"])
            self.assertIn(said, str(e.exception.code))

    # -- releases (hansa release; hansa/release.py) --------------------------------------------------------------
    def test_a_lane_the_principal_lists_goes_out_without_asking(self):
        from hansa import release
        out = self.tmp / "ran.txt"
        self.with_release(f"touch {out}")
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        told = self.hansa("release", "a")
        self.assertIn("on the principal's list of releases without asking", told)
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")
        r = self.settle_release(Dispatcher(self.desk), 1)
        self.assertEqual(r["state"], "done", r)
        self.assertTrue(out.exists())
        self.assertEqual(self.events("release_answered"), [])  # nobody was asked
        # taken off the list before it ran: it waits for the yes after all
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        self.commit_in_repo("b.txt", "b\n")
        self.hansa("release", "a")
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=[])), {"ok": True, "problems": []})
        Dispatcher(self.desk).tick()
        self.assertEqual(release.get(self.desk, 2)["state"], "waiting")

    def test_a_listed_lane_goes_out_without_asking_only_while_it_is_what_the_principal_listed(self):
        from hansa import release
        from hansa.desk import public_settings
        out = self.tmp / "ran.txt"
        self.with_release(f"touch {out}")
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])), {"ok": True, "problems": []})
        [entry] = self.desk.settings()["releases_without_asking"]
        # the repository has no remote: where it sends is no address, and the settings that choose one
        self.assertEqual(entry, {"lane": "a", "target": "default", "repo": str(self.repo.resolve()), "base": "main",
                                 "command": f"touch {out}", "after": "", "push_to": {},
                                 "push_config": push_record(self.repo, "main")["push_config"], "release_files": ""})
        self.assertEqual(public_settings(self.desk)["release_unmatched"], [])

        def asked():
            self.hansa("release", "a")
            return release.releases(self.desk)[-1]

        def take_back_in():  # the page saves the list again
            self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"])),
                             {"ok": True, "problems": []})
            self.assertEqual(public_settings(self.desk)["release_unmatched"], [])
            r = asked()
            self.assertEqual(r["state"], "approved")
            release.change(self.desk, r["id"], lambda x: {"state": "void", "void": "not run in this test"})

        # its base branch changed: it waits for the yes, and the page shows the entry as no longer matching
        sh("git", "branch", "dev", cwd=self.repo)
        self.hansa("lane", "set", "a", "base", "dev")
        self.assertEqual(asked()["state"], "waiting")
        [u] = public_settings(self.desk)["release_unmatched"]
        self.assertEqual((u["lane"], u["why"]), ("a", "its base branch changed since the list was saved"))
        self.assertIn("基础分支", u["why_zh"])
        self.assertIn("Take it back in on the page, or untick and tick it again, then Save; a plain Save keeps the old entry.",
                      self.hansa("explain", "lane", "a"))
        self.assertEqual(self.desk.settings()["releases_without_asking"], [entry])  # hansa leaves the list as it is
        take_back_in()
        # its release command changed
        self.hansa("lane", "target", "a", "default", f"touch {out}; true")
        self.assertEqual(asked()["state"], "waiting")
        self.assertIn("release command changed", public_settings(self.desk)["release_unmatched"][0]["why"])
        take_back_in()
        # removed and added again, under the same name, on another repository: the same base branch (dev, as it
        # was taken back in) and command, so only the repository differs
        other = self.tmp / "other-repo"
        other.mkdir()
        sh("git", "init", "-q", "-b", "dev", cwd=other)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init", cwd=other)
        self.hansa("lane", "remove", "a")
        self.hansa("lane", "add", "a", "--repo", str(other), "--base", "dev")
        self.hansa("lane", "target", "a", "default", f"touch {out}; true")
        [entry] = self.desk.settings()["releases_without_asking"]
        self.assertEqual((entry["base"], entry["command"]), ("dev", f"touch {out}; true"))
        r = asked()
        self.assertEqual((r["state"], r["repo"]), ("waiting", str(other.resolve())))
        self.assertEqual(public_settings(self.desk)["release_unmatched"][0]["why"],
                         "its repository changed since the list was saved")
        # one listed and asked, then changed before it ran: back to waiting for the yes
        take_back_in()
        rid = asked()["id"]
        self.assertEqual(release.get(self.desk, rid)["state"], "approved")
        self.hansa("lane", "target", "a", "default", f"touch {out}")
        Dispatcher(self.desk).tick()
        self.assertEqual(release.get(self.desk, rid)["state"], "waiting")
        self.assertFalse(out.exists())

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_on_linux_the_floor_looks_at_where_lane_commands_tmpdir_is(self):
        from hansa import disk
        with unittest.mock.patch.object(hansa.account, "LINUX", True):
            where = dict(disk.places(self.desk, self.desk.settings()))
            self.assertEqual(where["lane commands' TMPDIR"], self.desk.state_dir / RUN_TMP_DIR)  # run.run_tmp
            self.free_at = {str(self.desk.root): 2 * 10 ** 9}  # the desk's volume, where .hansa/tmp is, is low
            volumes, failed = disk.measure(self.desk, self.desk.settings())
            self.assertEqual(failed, [])
            [low] = [v for v in volumes if "lane commands' TMPDIR" in v["what"]]
            self.assertIn("the desk's folder", low["what"])
            self.assertEqual(low["free"], 2 * 10 ** 9)
        with unittest.mock.patch.object(hansa.account, "LINUX", False):  # elsewhere the run's folder is its TMPDIR
            self.assertNotIn("lane commands' TMPDIR", dict(disk.places(self.desk, self.desk.settings())))

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_timeline_kinds_history_batch_and_empty_lane(self):
        at, tasks, events, releases = self.timeline_fixture()
        data = views.timeline_data(["a", "v", "m", "empty"], tasks, events, releases, {}, at)
        self.assertEqual((data["start"], data["end"]), (at - 86400, at))
        rows = {row["lane"]: row["segments"] for row in data["lanes"]}
        self.assertEqual(list(rows), ["a", "v", "m", "empty"])
        self.assertEqual(rows["empty"], [])
        runs = [s for s in rows["a"] if s["kind"] == "worker"]
        self.assertEqual([(s["started"], s["ended"], s["failed"]) for s in runs],
                         [(at - 9000, at - 8000, True), (at - 6000, at - 5400, False)])
        self.assertEqual(runs[0]["tasks"], [{"id": "t0001", "title": "Two runs <&>"}])
        self.assertEqual(len(rows["m"]), 1)
        self.assertEqual([t["id"] for t in rows["m"][0]["tasks"]], ["t0001", "t0002"])
        self.assertEqual(rows["m"][0]["started"], at - 4500)
        self.assertEqual(rows["m"][0]["ended"], at - 4200)
        self.assertTrue(rows["v"][0]["failed"])
        self.assertEqual(rows["v"][0]["result"], "does not hold")
        segments = [s for row in rows.values() for s in row]
        self.assertEqual({s["kind"] for s in segments}, {"worker", "check", "verification", "merge", "try", "release"})
        self.assertTrue(all(s["failed"] for s in segments if s["kind"] in ("merge", "try", "release")))
        self.assertEqual(next(s for s in segments if s["kind"] == "release")["release"], {"id": 7, "target": "preview"})
        self.assertTrue(any(s["could_not_run"] for s in rows["a"] if s["kind"] == "check"))

    def test_timeline_remembers_a_crossing_try_start_after_its_record_was_replaced(self):
        at = 200000
        events = [{"ts": at - 90000, "event": "lane_try_started", "lane": "a"}]
        events += [{"ts": at - 89999 + i / 3, "event": "old_note"} for i in range(10000)]
        events += [{"ts": at - 86000, "event": "lane_tried", "lane": "a", "ok": True,
                    "check": {"exit": 0, "seconds": 4000}},
                   {"ts": at - 60, "event": "lane_try_started", "lane": "a"}]
        raw = b"\n".join(json.dumps(e).encode() for e in events) + b"\n"
        self.desk.events_path.write_bytes(raw)
        found = views.timeline_events(self.desk.events_path, at - 86400)
        segments = views.timeline_data(["a"], [], found, [], {}, at)["lanes"][0]["segments"]
        self.assertEqual(len(segments), 2)
        self.assertEqual((segments[0]["started"], segments[0]["start"], segments[0]["ended"]),
                         (at - 90000, at - 86400, at - 86000))
        self.assertTrue(segments[1]["running"])
        # The older start is retained, so each minute's refresh reads only the current tail.
        source = io.BytesIO(raw)
        source.read = unittest.mock.Mock(wraps=source.read)
        with unittest.mock.patch("builtins.open", return_value=source):
            self.assertEqual(views.timeline_events(self.desk.events_path, at - 86400), found)
        self.assertLessEqual(sum(call.args[0] for call in source.read.call_args_list), 65536)
        # Replacing or truncating a log invalidates its remembered boundaries.
        replacement = self.tmp / "replacement.jsonl"
        replacement.write_bytes(raw.replace(b'"ts": 110000,', b'"ts": 109000,', 1))
        replacement.replace(self.desk.events_path)
        self.assertEqual(views.timeline_events(self.desk.events_path, at - 86400)[0]["ts"], at - 91000)
        events = [{"ts": at - 92000, "event": "lane_try_started", "lane": "a"}, events[-2]]
        self.desk.events_path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
        self.assertEqual(views.timeline_events(self.desk.events_path, at - 86400)[0]["ts"], at - 92000)

    def test_required_warnings_and_lane_permissions_stay_visible(self):
        self.run_settings_fix_scenario("visible")

    # -- the one-time code of a release's alert --

    def test_yes_and_no_are_not_lane_names(self):
        from hansa import alert, release
        for name in ("yes", "NO", "No"):
            with self.assertRaises(SystemExit) as e:
                self.hansa("lane", "add", name, "--like", "a")
            self.assertIn("cannot name a lane", str(e.exception.code))
        self.assertEqual(sorted(self.desk.settings()["lanes"]), ["a"])
        s = self.desk.settings()
        s["lanes"]["yes"] = s["lanes"]["a"]  # wherever a lane is named: the settings refuse it too
        self.assertIn("yes and no (in any case) are not lane names", " ".join(self.desk.save_settings(s)))
        # a desk that already has such a lane: the answer form records nothing, and says to remove it first
        self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        s = json.loads(self.desk.settings_path.read_text())
        s["lanes"]["yes"] = s["lanes"]["a"]
        self.desk.settings_path.write_text(json.dumps(s))
        before = self.desk.events_path.read_text()
        refused = self.code_answer("yes", "1", code)[1]
        self.assertIn("lane named yes: that lane must be removed first", refused)
        self.assertEqual(self.desk.events_path.read_text(), before)
        self.assertIsNone(release.get(self.desk, 2))
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertIn("lane named yes", self.code_answer("NO", "1", code)[1])
        # once it is gone, the code answers
        del s["lanes"]["yes"]
        self.desk.settings_path.write_text(json.dumps(s))
        self.assertEqual(self.code_answer("Yes", "1", code)[1], "")
        self.assertEqual(release.get(self.desk, 1)["state"], "approved")

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------

    def test_on_linux_a_lane_commands_tmpdir_is_a_folder_of_its_own_on_the_desks_disk(self):
        from hansa import run
        lane, p = self.desk.settings()["lanes"]["a"], self.desk.settings()["providers"]["claude"]
        got, folders = {}, {}
        for linux in (False, True):
            with unittest.mock.patch.object(account, "LINUX", linux):
                tmp, own = folders[linux] = run.run_tmp(self.desk, "check")
                self.addCleanup(shutil.rmtree, own, ignore_errors=True)
                self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
                got[linux] = run.srt_settings(self.desk, lane, "claude", p, self.repo, tmp, own=own)["filesystem"]
                prelude = run.with_prelude("true")
                worker = run.sandbox_settings(self.desk, lane, "claude", p, self.repo)["sandbox"]["filesystem"]
            self.assertEqual(run.LINUX_PRELUDE in prelude, linux)
            self.assertTrue(prelude.startswith(run.sandbox_prelude(linux)))
            self.assertEqual(Path(tmp).parent, Path(tempfile.gettempdir()))  # srt's, its sockets in it, as before
            self.assertEqual(stat.S_IMODE(os.stat(own).st_mode), 0o700)
            self.assertIn(str(self.desk.state_dir), got[linux]["denyRead"])  # hidden from every other run's sandbox:
            self.assertIn(str(self.desk.state_dir), worker["denyRead"])  # a lane command's, a worker's
        tmp, own = folders[False]
        self.assertEqual((own, os.listdir(tmp)), (tmp, []))  # macOS: one folder, as it was
        tmp, own = folders[True]
        self.assertEqual(Path(own).parent, self.desk.state_dir / run.RUN_TMP_DIR)  # under the desk, on its disk
        self.assertTrue(Path(own).name.startswith("hansa-check-"))
        self.assertEqual(stat.S_IMODE(os.stat(Path(own).parent).st_mode), 0o700)
        self.assertEqual(os.readlink(Path(tmp) / run.RUN_TMP_LINK), own)  # what the prelude follows
        self.assertEqual(os.listdir(tmp), [run.RUN_TMP_LINK])
        fs, mac = got[True], got[False]
        self.assertEqual(fs["denyRead"], mac["denyRead"])  # no folder of its own denied any more
        self.assertEqual(fs["denyWrite"], mac["denyWrite"])
        # under this desk's state folder, not any ".hansa": run as a lane's check, the test's TMPDIR is in one
        state = [Path(x) for x in run.full_paths([self.desk.state_dir])]
        in_state = lambda allow: [x for x in allow if any(p in Path(x).parents for p in state)]
        self.assertEqual(in_state(fs["allowWrite"]), run.full_paths([own]))
        self.assertEqual(in_state(mac["allowWrite"]), [])
        self.assertIn(tmp, fs["allowWrite"])
        # a desk whose path holds a space: the run's folder alone, a TMPDIR no build tool breaks on
        spaced = types.SimpleNamespace(state_dir=self.tmp / "a desk" / ".hansa")
        with unittest.mock.patch.object(account, "LINUX", True):
            tmp, own = run.run_tmp(spaced, "setup")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.assertEqual((own, os.listdir(tmp)), (tmp, []))
        self.assertFalse(spaced.state_dir.exists())

    def test_on_linux_a_lane_commands_tmpdir_on_disk_is_removed_when_it_ends(self):
        from hansa import run
        s = self.desk.settings()
        step = 'echo "tmp=$TMPDIR" && echo kept > "$TMPDIR/f" && ls "$TMPDIR"'
        s["lanes"]["a"].update(setup=step, check="test -f hello.txt && " + step, network=["pypi.org"])
        self.assertEqual(self.desk.save_settings(s), [])
        with unittest.mock.patch.object(account, "LINUX", True):
            tid = self.desk.new_task("Add hello.txt")
            m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["check"]["ok"]), ("done", True), m)
        root = self.desk.state_dir / run.RUN_TMP_DIR
        for log, name in ((self.desk.tasks_dir / tid / "setup.log").read_text(), "setup"), ("\n".join(m["check"]["tail"]), "check"):
            [said] = [x for x in log.splitlines() if x.startswith("tmp=")]
            own = Path(said[4:])
            self.assertEqual(own.parent, root, log)  # the prelude followed the run folder's link to it
            self.assertTrue(own.name.startswith(f"hansa-{name}-"))
            self.assertIn("f", log.splitlines())  # written there, beside the git files the prelude made
        calls = self.srt_calls()
        self.assertEqual(len(calls), 2)
        for call in calls:
            allow = call["settings"]["filesystem"]["allowWrite"]
            self.assertTrue([x for x in allow if Path(x).parent == root], allow)
            self.assertIn(call["tmpdir"], allow)  # srt's own: its TMPDIR and CLAUDE_CODE_TMPDIR, as before
            self.assertFalse(Path(call["tmpdir"]).exists())
        self.assertEqual(os.listdir(root), [])  # each removed when its command ended
        self.assertEqual(self.desk.meta(tid)["sandbox_tmp"], [])
