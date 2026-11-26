"""The settings srt is given, from the box hansa passes, and the runs refused before agy starts."""
import contextlib
import copy
import io
import json
import os
import sys
import unittest
from unittest import mock

from .agykit import Scratch, hansa_run, shim


def walk_paths(settings):
    fs = settings["filesystem"]
    return [p for k in ("allowWrite", "denyRead", "allowRead", "denyWrite") for p in fs[k]]


class WhatSrtWasGiven(Scratch):
    def test_settings_from_the_box(self):
        run, code = self.run_worker()
        self.assertEqual(code, 0, self.err)
        srt = self.srt_called()
        s = srt["settings"]
        paths = walk_paths(s)
        self.assertTrue(paths)
        self.assertEqual([p for p in paths if not p.startswith("/")], [])  # absolute: srt expands ~ from $HOME
        self.assertIs(s["allowPty"], True)
        self.assertEqual(s["network"]["allowedDomains"], ["pypi.org", "daily-cloudcode-pa.googleapis.com",
                                                          "www.googleapis.com", "oauth2.googleapis.com"])
        self.assertIs(s["network"]["allowLocalBinding"], True)
        fs = s["filesystem"]
        both = shim.both
        self.assertEqual(fs["denyRead"], hansa_run.full_paths([self.secret]) + [str(self.root / "principal-denied")])
        own = os.path.realpath(os.path.join(self.wt, (self.wt / ".git").read_text().split(":", 1)[1].strip()))
        home = [self.home / ".gemini/antigravity-cli", self.home / "Library/Application Support/antigravity",
                self.home / "Library/Caches"]
        self.assertEqual(set(fs["allowWrite"]), set(both([self.wt, own, self.tmp, *home, self.cache])))
        self.assertEqual([p for p in fs["allowWrite"] if shim.under(p, str(self.home)) and
                          not any(shim.under(p, str(h)) for h in home)], [])
        for d in shim.config_deny(str(self.wt)):
            self.assertIn(d, fs["denyWrite"])
        for d in self.box["sandbox"]["filesystem"]["denyWrite"]:
            self.assertIn(d, fs["denyWrite"])
        for h in home:
            self.assertTrue(h.is_dir())
        # srt runs the lane env, then agy, in the worktree
        self.assertEqual(os.path.realpath(srt["cwd"]), os.path.realpath(self.wt))
        self.assertEqual(srt["command"][:2], ["/bin/sh", "-c"])
        self.assertEqual(srt["command"][5], str(self.home))

    def test_a_first_run_makes_the_three_folders(self):
        self.assertEqual(list(self.home.iterdir()), [])
        run, code = self.run_worker()
        self.assertEqual(code, 0, self.err)
        for n in shim.HOME_WRITE:
            self.assertTrue((self.home / n).is_dir() and not (self.home / n).is_symlink())

    def test_a_workers_home_with_dot_dot_is_normalised(self):
        given = f"{self.home}/../{self.home.name}/./"
        run, code = self.run_worker(HANSA_ANTIGRAVITY_HOME=given)
        self.assertEqual(code, 0, self.err)
        srt = self.srt_called()
        paths = walk_paths(srt["settings"])
        self.assertEqual([p for p in paths if "/../" in p or "/./" in p or p.endswith(("/..", "/."))], [])
        self.assertIn(str(self.home / "Library/Caches"), srt["settings"]["filesystem"]["allowWrite"])
        self.assertEqual(self.agy_called()["env"]["HOME"], str(self.home))

    def test_a_tilde_is_spelled_out_from_the_accounts_home(self):
        box = copy.deepcopy(self.box)
        box["sandbox"]["filesystem"]["denyRead"].append("~/.ssh")
        s = shim.srt_settings(box, str(self.wt), str(self.tmp), str(self.home), str(self.account))
        self.assertIn(str(self.account / ".ssh"), s["filesystem"]["denyRead"])
        box["sandbox"]["filesystem"]["denyRead"].append("relative/path")
        with self.assertRaises(ValueError):
            shim.srt_settings(box, str(self.wt), str(self.tmp), str(self.home), str(self.account))

    def test_git_denies_are_hansas(self):
        self.assertEqual(shim.GIT_COMMON_DENY, hansa_run.GIT_COMMON_DENY)
        self.assertEqual(shim.GIT_OWN_DENY, hansa_run.GIT_OWN_DENY)

    @unittest.skipUnless(sys.platform.startswith("linux"), "on macOS a box without local binding is refused")
    def test_without_local_binding_on_linux_agy_starts_and_none_is_asked_for(self):
        box = copy.deepcopy(self.box)
        del box["sandbox"]["network"]["allowLocalBinding"]
        run, code = self.run_worker(argv=self.worker_argv(box=box))
        self.assertEqual(code, 0, self.err)
        self.assertNotIn("allowLocalBinding", self.srt_called()["settings"]["network"])


class Refused(Scratch):
    def refused(self, box=None, **extra):
        run, code = self.run_worker(argv=self.worker_argv(box=box), **extra)
        self.assertEqual((code, run["subtype"], run["is_error"]), (1, "error_during_execution", True))
        self.assertTrue(run["result"].startswith("hansa-antigravity-shim: "), run["result"])
        self.assertFalse((self.root / "srt-record.json").exists())
        self.assertFalse((self.root / "agy-record.json").exists())
        return run

    def test_a_box_not_enabled_is_refused(self):
        box = copy.deepcopy(self.box)
        box["sandbox"]["enabled"] = False
        run = self.refused(box)
        self.assertIn("no sandbox", run["result"])
        self.assertIn("Antigravity runs only in one", run["result"])

    def test_without_local_binding_on_macos_agy_is_not_started(self):
        box = copy.deepcopy(self.box)
        del box["sandbox"]["network"]["allowLocalBinding"]
        argv = self.worker_argv(box=box)
        out = io.StringIO()
        with mock.patch.object(shim.sys, "platform", "darwin"), contextlib.redirect_stdout(out), \
                mock.patch.object(shim.subprocess, "Popen", side_effect=AssertionError("started")):
            code = shim.run_agy(argv, self.env())
        run = json.loads(out.getvalue())
        self.assertEqual((code, run["is_error"]), (1, True))
        for words in ("local port", "`localhost`", "network list", "macOS", "every service", "loopback"):
            self.assertIn(words, run["result"])
        self.assertFalse((self.root / "agy-record.json").exists())
        self.assertEqual(shim.local_binding_problem(box, "linux"), "")
        self.assertEqual(shim.local_binding_problem(self.box, "darwin"), "")

    @unittest.skipUnless(sys.platform == "darwin", "macOS alone needs local binding for agy to start")
    def test_without_local_binding_through_the_wrapper(self):
        box = copy.deepcopy(self.box)
        del box["sandbox"]["network"]["allowLocalBinding"]
        self.assertIn("`localhost`", self.refused(box)["result"])

    def test_a_write_grant_over_the_workers_home_is_refused(self):
        box = copy.deepcopy(self.box)
        box["sandbox"]["filesystem"]["allowWrite"].append(str(self.root))
        self.assertIn("HANSA_ANTIGRAVITY_HOME", self.refused(box)["result"])

    def test_a_write_grant_inside_the_workers_home_is_refused(self):
        box = copy.deepcopy(self.box)
        box["sandbox"]["filesystem"]["allowWrite"].append(str(self.home / ".gemini"))
        self.assertIn("only", self.refused(box)["result"])

    def test_a_workers_home_the_box_may_not_read_is_refused(self):
        box = copy.deepcopy(self.box)
        box["sandbox"]["filesystem"]["denyRead"].append(str(self.root))
        self.assertIn("may not read", self.refused(box)["result"])

    def test_missing_git_denies_are_refused(self):
        box = copy.deepcopy(self.box)
        box["sandbox"]["filesystem"]["denyWrite"] = []
        self.assertIn("do not deny writing", self.refused(box)["result"])

    def test_caches_a_link_to_the_workers_home_is_refused(self):
        (self.home / "Library").mkdir()
        (self.home / "Library/Caches").symlink_to(self.home)
        run = self.refused()
        self.assertIn(str(self.home / "Library/Caches"), run["result"])
        self.assertIn("must be a real folder", run["result"])

    def test_antigravity_cli_a_link_outside_is_refused(self):
        (self.home / ".gemini").mkdir()
        (self.home / ".gemini/antigravity-cli").symlink_to(self.account)
        run = self.refused()
        self.assertIn(str(self.home / ".gemini/antigravity-cli"), run["result"])
        self.assertIn("must be a real folder", run["result"])

    def test_gemini_itself_a_link_is_refused(self):
        outside = self.root / "outside-gemini"
        (outside / "antigravity-cli").mkdir(parents=True)
        (self.home / ".gemini").symlink_to(outside)
        run = self.refused()
        self.assertIn(f"{self.home / '.gemini'} is a symbolic link", run["result"])

    def test_a_missing_setting_is_refused(self):
        run = self.refused(HANSA_ANTIGRAVITY_HOME="")
        self.assertIn("HANSA_ANTIGRAVITY_HOME is not set", run["result"])

    def test_a_dangling_link_in_place_of_a_writable_folder_is_refused(self):
        for n in shim.HOME_WRITE:
            with self.subTest(folder=n):
                link = self.home / n
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(self.root / "nowhere" / n.replace("/", "-"))
                self.assertFalse(link.exists())  # dangling
                run = self.refused()
                self.assertIn(f"{link} is a symbolic link", run["result"])
                self.assertIn("must be a real folder", run["result"])
                link.unlink()
                self.assertFalse((self.root / "nowhere").exists(), "nothing was made through the link")

    def test_a_link_at_library_or_application_support_is_refused(self):
        target = self.root / "outside-library"
        (target / "Application Support").mkdir(parents=True)
        for n in ("Library", "Library/Application Support"):
            with self.subTest(folder=n):
                for x in (self.home / "Library/Application Support", self.home / "Library"):
                    if x.is_symlink():
                        x.unlink()
                link = self.home / n
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target if n == "Library" else target / "Application Support")
                run = self.refused()
                self.assertIn(f"{link} is a symbolic link", run["result"])
                self.assertEqual(sorted(p.name for p in target.rglob("*")), ["Application Support"])
