"""The tests of the pictures a run leaves, and the page's pictures of status, moved out of tests/test_hansa.py's DeskTest."""
import errno
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import views  # noqa: E402
from hansa.desk import now, write_json  # noqa: E402
from hansa.web import start_web  # noqa: E402
from tests.kit import setUpModule  # noqa: E402,F401 - unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class PictureTest(DeskCase):
    # -- pictures a run leaves for the principal (hansa/pictures.py) ---------------------------------------------
    def test_pictures_folder_is_made_for_every_run_and_named_to_its_commands(self):
        from hansa import run
        tmp, folder = self.picture_run()
        self.assertTrue(folder.is_dir())
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(str(folder.parent), run.commands_tmp(tmp), "where the worker's commands may write")
        s = self.desk.settings()
        env = run.worker_env(self.desk, "t0001", "a", s["lanes"]["a"], "claude", s["providers"]["claude"], tmp)
        self.assertEqual(env["HANSA_PICTURES_DIR"], str(folder))

    def test_worker_and_verifier_instructions_match_picture_formats_and_limits(self):
        from hansa import pictures, run
        mib = str(pictures.LIMIT / (1024 * 1024)).removesuffix(".0")
        for role, prompt in (("worker", run.PROTOCOL), ("verifier", run.VERIFY_PROTOCOL)):
            with self.subTest(role=role):
                self.assertIn(f"`{pictures.ENV}`", prompt)
                for kind in sorted(set(pictures.EXTENSIONS.values())):
                    self.assertRegex(prompt.lower(), rf"\b{kind}\b")
                self.assertIn(f"up to {pictures.MOST} per run and {mib} MiB each", prompt)

    def test_pictures_are_kept_with_the_task_under_safe_names(self):
        tmp, folder = self.picture_run()
        files = {"Shot one!.PNG": self.PNG, "page.jpeg": self.JPEG, "c.webp": self.WEBP,
                 "x y.png": self.PNG + b"1", "x?y.png": self.PNG + b"2", "été.png": self.PNG + b"3",
                 "L" * 120 + ".png": self.PNG + b"4"}
        for name, data in files.items():
            (folder / name).write_bytes(data)
        m = self.end_picture_run()
        self.assertFalse(os.path.exists(tmp), "the run's folder is removed after")
        kept = self.kept_pictures()
        self.assertEqual(set(kept), {"Shot-one-.png", "page.jpeg", "c.webp", "x-y.png", "x-y-2.png", "-t-.png",
                                     "L" * 76 + ".png"})
        self.assertEqual(kept["page.jpeg"], self.JPEG)
        self.assertEqual({kept["x-y.png"], kept["x-y-2.png"]}, {self.PNG + b"1", self.PNG + b"2"})
        rec = {p["name"]: p for p in m["pictures"]}
        self.assertEqual(rec["c.webp"], {"name": "c.webp", "bytes": len(self.WEBP), "kind": "webp", "run": 1})
        self.assertFalse(m.get("pictures_left_out"))
        self.assertEqual(stat.S_IMODE((self.desk.tasks_dir / "t0001" / "pictures").stat().st_mode), 0o700)

    def test_pictures_with_the_wrong_extension_keep_the_one_their_bytes_say(self):
        _, folder = self.picture_run()
        (folder / "a.jpg").write_bytes(self.PNG)
        (folder / "b.png").write_bytes(self.JPEG)
        (folder / "c.JPG").write_bytes(self.WEBP)
        self.end_picture_run()
        self.assertEqual(set(self.kept_pictures()), {"a.png", "b.jpg", "c.webp"})

    def test_pictures_that_are_not_pictures_are_left_out(self):
        _, folder = self.picture_run()
        files = {"d.svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>", "e.png": b"<svg/>",
                 "f.html": b"<html></html>", "g.jpg": b"%PDF-1.7\n", "h.sh": b"#!/bin/sh\nrm -rf ~\n",
                 "i.webp": b"RIFF\x00\x00\x00\x00WAVE", "j.txt": self.PNG}
        for name, data in files.items():
            (folder / name).write_bytes(data)
        m = self.end_picture_run()
        self.assertEqual(self.kept_pictures(), {})
        self.assertEqual(self.picture_left_out(m), {"not a picture": 7})
        self.assertIn("pictures left out: not a picture: 7 files (run 1)", self.hansa("show", "t0001"))

    def test_pictures_larger_than_2_mb_are_left_out(self):
        _, folder = self.picture_run()
        (folder / "big.png").write_bytes(self.PNG + b"\x00" * (2 * 1024 * 1024 - len(self.PNG) + 1))
        (folder / "edge.png").write_bytes(self.PNG + b"\x00" * (2 * 1024 * 1024 - len(self.PNG)))
        m = self.end_picture_run()
        self.assertEqual(set(self.kept_pictures()), {"edge.png"})
        self.assertEqual(self.picture_left_out(m), {"too large": 1})

    def test_pictures_past_the_eighth_by_name_are_left_out(self):
        _, folder = self.picture_run()
        for i in reversed(range(10)):
            (folder / f"p{i:02}.png").write_bytes(self.PNG + bytes([i]))
        m = self.end_picture_run()
        self.assertEqual(sorted(self.kept_pictures()), [f"p{i:02}.png" for i in range(8)])
        self.assertEqual(self.picture_left_out(m), {"more than 8": 2})

    def test_pictures_links_fifos_and_folders_are_never_read(self):
        from hansa import pictures
        _, folder = self.picture_run()
        outside = self.tmp / "outside.png"
        outside.write_bytes(self.PNG + b"outside")
        (folder / "sym.png").symlink_to(outside)
        os.link(outside, folder / "hard.png")
        os.mkfifo(folder / "fifo.png")
        (folder / "sub").mkdir()
        (folder / "sub" / "in.png").write_bytes(self.PNG)
        (folder / "own.png").write_bytes(self.PNG + b"own")
        os.link(folder / "own.png", folder / "own-too.png")  # both names in the folder: no file elsewhere
        opened = []
        real_read = pictures._read
        with unittest.mock.patch.object(pictures, "_read", lambda d, n, st: opened.append(n) or real_read(d, n, st)):
            m = self.end_picture_run()
        self.assertEqual(sorted(opened), ["own-too.png", "own.png"], "no link, FIFO or folder is opened")
        self.assertEqual(set(self.kept_pictures()), {"own.png", "own-too.png"})
        self.assertEqual(self.picture_left_out(m), {"not a plain file": 4})
        self.assertEqual(outside.read_bytes(), self.PNG + b"outside")

    def test_pictures_folder_replaced_by_a_link_or_a_file_or_missing_keeps_and_says_nothing(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "a.png").write_bytes(self.PNG)
        for how in ("link", "file", "missing", "empty"):
            with self.subTest(how=how):
                _, folder = self.picture_run()
                if how != "empty":
                    folder.rmdir()
                if how == "link":
                    folder.symlink_to(elsewhere)
                elif how == "file":
                    folder.write_bytes(self.PNG)
                m = self.end_picture_run()
                self.assertEqual(self.kept_pictures(), {})
                self.assertFalse(m.get("pictures") or m.get("pictures_left_out") or m.get("pictures_failed"))
                self.assertNotIn("pictures", self.hansa("show", "t0001"))
        self.assertTrue((elsewhere / "a.png").exists())

    def test_pictures_that_change_or_vanish_while_read_are_left_out_and_the_run_ends(self):
        from hansa import pictures
        _, folder = self.picture_run()
        for name in ("a-grows.png", "b-gone.png", "c-stays.png"):
            (folder / name).write_bytes(self.PNG)
        real_read, real_os_read = pictures._read, os.read

        def growing(fd, n):  # the worker's process left running writes on while hansa reads
            data = real_os_read(fd, n)
            with open(folder / "a-grows.png", "ab") as f:
                f.write(b"more")
            return data

        def look(d, name, st):
            if name == "b-gone.png":
                (folder / name).unlink()
                return real_read(d, name, st)
            if name == "a-grows.png":
                with unittest.mock.patch.object(pictures.os, "read", growing):
                    return real_read(d, name, st)
            return real_read(d, name, st)
        with unittest.mock.patch.object(pictures, "_read", look):
            m = self.end_picture_run()
        self.assertEqual(set(self.kept_pictures()), {"c-stays.png"})
        self.assertEqual(self.picture_left_out(m), {"changed while hansa read it": 2})
        self.assertEqual(m.get("worker_tmp"), "", "the run's end went on")

    def test_pictures_swapped_for_a_symbolic_link_after_the_look_are_not_followed(self):
        _, folder = self.picture_run()
        outside = self.tmp / "outside.png"
        outside.write_bytes(self.PNG + b"outside")
        (folder / "a.png").write_bytes(self.PNG + b"a")
        (folder / "b.png").write_bytes(self.PNG + b"b")

        def to_link():
            (folder / "a.png").unlink()
            (folder / "a.png").symlink_to(outside)
        patch, opened = self.swap_at_open(folder, {"a.png": to_link})
        with patch:
            m = self.end_picture_run()
        st = outside.stat()
        self.assertNotIn((st.st_dev, st.st_ino), opened, "the link's target is never opened")
        self.assertEqual(self.kept_pictures(), {"b.png": self.PNG + b"b"})
        self.assertEqual(self.picture_left_out(m), {"changed while hansa read it": 1})

    def test_pictures_swapped_for_another_file_after_the_look_are_not_read(self):
        for tid, how in (("t0001", "hard link"), ("t0002", "other file"), ("t0003", "fifo")):
            with self.subTest(how=how):
                _, folder = self.picture_run(tid)
                outside = self.tmp / f"outside-{how}.png"
                outside.write_bytes(self.PNG + b"outside")
                (folder / "own.png").write_bytes(self.PNG + b"own")
                if how == "hard link":  # two names in the folder, as many links as one elsewhere and one here
                    os.link(folder / "own.png", folder / "own-too.png")
                else:  # one link, as the file moved in has
                    (folder / "own-too.png").write_bytes(self.PNG + b"own")

                def swap():
                    (folder / "own.png").unlink()
                    if how == "hard link":
                        os.link(outside, folder / "own.png")
                    elif how == "other file":
                        os.rename(outside, folder / "own.png")
                    else:
                        os.mkfifo(folder / "own.png")
                st = outside.stat()
                patch, opened = self.swap_at_open(folder, {"own.png": swap})
                real_read, read = os.read, []

                def reading(fd, n):
                    f = os.fstat(fd)
                    read.append((f.st_dev, f.st_ino))
                    return real_read(fd, n)
                with patch, unittest.mock.patch.object(os, "read", reading):
                    m = self.end_picture_run(tid)
                self.assertNotIn((st.st_dev, st.st_ino), read, "the other file is never read")
                self.assertEqual(self.kept_pictures(tid), {"own-too.png": self.PNG + b"own"})
                self.assertEqual(self.picture_left_out(m), {"changed while hansa read it": 1})

    def test_pictures_changed_in_place_while_read_are_left_out(self):
        from hansa import pictures
        _, folder = self.picture_run()
        (folder / "a.png").write_bytes(self.PNG + b"first")
        (folder / "b.png").write_bytes(self.PNG + b"b")
        target = (folder / "a.png").stat()
        real_read = os.read

        def rewriting(fd, n):  # same size, other bytes, once the first are read: only the times say so
            data = real_read(fd, n)
            f = os.fstat(fd)
            if (f.st_dev, f.st_ino) == (target.st_dev, target.st_ino) and data:
                with open(folder / "a.png", "r+b") as w:
                    w.write(self.PNG + b"other")
                os.utime(folder / "a.png", ns=(target.st_atime_ns, target.st_mtime_ns + 10 ** 9))
            return data
        with unittest.mock.patch.object(pictures.os, "read", rewriting):
            m = self.end_picture_run()
        self.assertEqual(self.kept_pictures(), {"b.png": self.PNG + b"b"})
        self.assertEqual(self.picture_left_out(m), {"changed while hansa read it": 1})

    def test_pictures_holding_a_key_are_left_out(self):
        key = "sk-picture-key-0123456789"
        self.desk.write_key("claude", key)
        _, folder = self.picture_run()
        (folder / "key.png").write_bytes(self.PNG + b"tEXt" + key.encode())
        (folder / "fine.png").write_bytes(self.PNG)
        m = self.end_picture_run()
        self.assertEqual(set(self.kept_pictures()), {"fine.png"})
        self.assertEqual(self.picture_left_out(m), {"holds a key": 1})
        self.assertNotIn(key, json.dumps(m))

    def test_pictures_are_not_kept_under_the_desks_floor_or_when_the_copy_fails(self):
        from hansa import pictures
        for how in ("floor", "copy"):
            with self.subTest(how=how):
                _, folder = self.picture_run()
                (folder / f"{how}.png").write_bytes(self.PNG)
                (folder / "z.png").write_bytes(self.PNG)
                if how == "floor":
                    self.free = 10 ** 9  # under the default floor of 10 GB
                    m = self.end_picture_run()
                    self.free = 500 * 10 ** 9
                else:
                    real_open = os.open

                    def failing(path, flags, *a, **k):
                        if str(path).endswith(".part") and "z.png" in str(path):
                            raise OSError(errno.ENOSPC, "No space left on device")
                        return real_open(path, flags, *a, **k)
                    with unittest.mock.patch.object(pictures.os, "open", failing):
                        m = self.end_picture_run()
                self.assertEqual(self.kept_pictures(), {}, "nothing of this run, not even the first")
                self.assertFalse(m.get("pictures"))
                self.assertEqual(m.get("worker_tmp"), "")
        out = self.hansa("show", "t0001")
        self.assertIn("pictures not kept: the desk's disk is under its floor of free space (hansa disk-floor); "
                      "2 pictures of run 1 lost", out)
        self.assertIn("pictures not kept: the copy failed (No space left on device); 2 pictures of run 2 lost", out)

    def test_pictures_never_hold_up_a_runs_end(self):
        from hansa import pictures
        _, folder = self.picture_run()
        (folder / "a.png").write_bytes(self.PNG)
        with unittest.mock.patch.object(pictures, "gather", side_effect=RuntimeError("boom")):
            m = self.end_picture_run()
        self.assertEqual(m.get("worker_tmp"), "")

    def test_picture_readers_hide_kept_names_and_bytes_as_soon_as_the_provider_stops(self):
        from hansa import pictures
        tid = self.desk.new_task("Show the page", state="running", lane="a")
        _, folder = self.picture_run(tid)
        (folder / "sample.png").write_bytes(self.PNG)
        m = self.end_picture_run(tid)
        self.assertIn("sample.png", "\n".join(pictures.own_lines(self.desk, m)))
        self.assertEqual(pictures.kept_bytes(self.desk, tid, 0), (self.PNG, "png", "sample.png"))

        write_json(self.desk.raw_dir(tid) / "run.json", self.SAFETY_SHAPES[0][1])
        self.assertEqual(pictures.own_lines(self.desk, m), [])
        self.assertIsNone(pictures.kept_bytes(self.desk, tid, 0))

    def test_a_blocked_runs_pictures_are_set_aside_as_files_of_its_own(self):
        def fill(folder):
            (folder / "a.png").write_bytes(self.PNG + b"a")
            (folder / "b.png").write_bytes(self.PNG + b"b")
        m, kept, _ = self.block_picture_run(fill)
        self.assertEqual({p.name: p.read_bytes() for p in kept.iterdir()}, {"a.png": self.PNG + b"a",
                                                                          "b.png": self.PNG + b"b"})
        for p in kept.iterdir():
            self.assertEqual((stat.S_IMODE(p.stat().st_mode), p.stat().st_nlink), (0o600, 1), p)
        self.assertEqual(stat.S_IMODE(kept.stat().st_mode), 0o700)
        self.assertNotIn("note", m["blocked"])

    def test_a_blocked_runs_pictures_folder_replaced_by_a_link_is_not_followed_or_kept(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "a.png").write_bytes(self.PNG)

        def fill(folder):
            folder.rmdir()
            folder.symlink_to(elsewhere)
        m, kept, _ = self.block_picture_run(fill)
        self.assertFalse(os.path.lexists(kept))
        self.assertEqual([p.name for p in elsewhere.iterdir()], ["a.png"])
        self.assertNotIn("note", m["blocked"])

    def test_a_blocked_run_keeps_at_most_eight_pictures_and_counts_the_rest(self):
        def fill(folder):
            for i in range(10):  # first by name: ten pictures, then 2990 other files
                (folder / f"a{i:02}.png").write_bytes(self.PNG + bytes([i]))
            for i in range(2990):
                (folder / f"z{i:04}.txt").write_bytes(b"x")
        m, kept, _ = self.block_picture_run(fill)
        self.assertEqual(sorted(p.name for p in kept.iterdir()), [f"a{i:02}.png" for i in range(8)])
        self.assertEqual(m["blocked"]["note"], "pictures left out: not a picture: 990 files, more than 8: 2 files, "
                                               "not looked at (more than 1000 names): 2000 files")

    def test_a_blocked_run_keeps_no_picture_holding_a_key(self):
        key = "sk-picture-key-0123456789"
        self.desk.write_key("claude", key)

        def fill(folder):
            (folder / "key.png").write_bytes(self.PNG + b"tEXt" + key.encode())
            (folder / "fine.png").write_bytes(self.PNG)
        m, kept, _ = self.block_picture_run(fill)
        self.assertEqual([p.name for p in kept.iterdir()], ["fine.png"])
        self.assertEqual(m["blocked"]["note"], "pictures left out: holds a key: 1 file")
        for f in (self.desk.tasks_dir / "t0001" / "meta.json", self.desk.events_path):
            self.assertNotIn(key, f.read_text(), f)

    def test_a_blocked_run_under_the_desks_floor_keeps_no_pictures_and_says_so(self):
        def fill(folder):
            (folder / "a.png").write_bytes(self.PNG)
            (folder / "b.png").write_bytes(self.PNG)
        self.free = 10 ** 9  # under the default floor of 10 GB
        m, kept, _ = self.block_picture_run(fill)
        self.free = 500 * 10 ** 9
        self.assertFalse(os.path.lexists(kept))
        self.assertEqual(m["blocked"]["note"], "its 2 pictures were not kept: the desk's disk is under its floor of "
                                               "free space")
        [ev] = [e for e in self.events("blocked_set_aside") if e["task"] == "t0001"]
        self.assertEqual(ev["note"], m["blocked"]["note"])

    def test_hansa_show_lists_the_pictures_the_verifications_and_only_counts_the_earlier_tasks(self):
        tmp, folder = self.picture_run()
        (folder / "before.png").write_bytes(self.PNG)
        (folder / "notes.txt").write_bytes(b"text")
        self.end_picture_run()
        _, folder = self.picture_run()  # a second run of the same task
        (folder / "after.png").write_bytes(self.PNG)
        self.end_picture_run()
        vid = self.desk.new_task("Verify t0001", kind="verify", parent="t0001")
        self.desk.update("t0001", verify=vid)
        _, folder = self.picture_run(vid)
        (folder / "seen.webp").write_bytes(self.WEBP)
        self.end_picture_run(vid)
        out = self.hansa("show", "t0001")
        where = self.desk.tasks_dir / "t0001" / "pictures"
        self.assertIn(f"pictures: 2 pictures in {where}", out)
        self.assertIn(f"  before.png ({len(self.PNG)} bytes, png, run 1)", out)
        self.assertIn(f"  after.png ({len(self.PNG)} bytes, png, run 2)", out)
        self.assertIn("pictures left out: not a picture: 1 file (run 1)", out)
        self.assertIn(f"verification {vid}'s pictures: 1 picture in {self.desk.tasks_dir / vid / 'pictures'}", out)
        self.assertIn(f"  seen.webp ({len(self.WEBP)} bytes, webp, run 1)", out)
        self.assertIn(f"pictures: 1 picture in {self.desk.tasks_dir / vid / 'pictures'}", self.hansa("show", vid))
        follow = self.desk.new_task("Again", parent="t0001")
        shown = self.hansa("show", follow)
        self.assertIn("pictures: earlier: t0001 has 2", shown)
        self.assertNotIn("before.png", shown)
        _, folder = self.picture_run(follow)
        (folder / "before.png").write_bytes(self.JPEG)
        m = self.end_picture_run(follow)
        self.assertEqual([p["name"] for p in m["pictures"]], ["before.jpg"], "its own list")
        self.assertEqual(len(self.desk.meta("t0001")["pictures"]), 2)

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_web_picture_answers_the_kept_bytes_with_headers_that_let_it_do_nothing(self):
        auth = self.kept_picture_task()
        for n, data, ctype, name in ((0, self.PNG, "image/png", "a.png"), (1, self.JPEG, "image/jpeg", "b.jpg"),
                                     (2, self.WEBP, "image/webp", "c.webp")):
            with self.subTest(n=n):
                code, body, headers = self.web_request(f"/api/picture?task=t0001&n={n}",
                                                       headers={**auth, "Accept-Encoding": "gzip"})
                self.assertEqual((code, body), (200, data))
                self.assertEqual(headers["Content-Type"], ctype)
                self.assertEqual(headers["Content-Length"], str(len(data)))
                self.assertNotIn("Content-Encoding", headers)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
                self.assertIn("sandbox", headers["Content-Security-Policy"])
                self.assertEqual(headers["Content-Disposition"], f'inline; filename="{name}"')
                self.assertIn("private", headers["Cache-Control"])
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertEqual(headers["X-Hansa-Serve"], "1")

    def test_web_picture_needs_the_pages_key_as_every_api_route(self):
        self.kept_picture_task()
        token = self.desk.web_token()
        for headers, query in (({}, ""), ({"Authorization": "Bearer wrong"}, ""), ({}, "&t=" + token),
                               ({"Cookie": "hansa_t=" + token}, "")):
            with self.subTest(headers=headers, query=query):
                self.assertEqual(self.web_request("/api/picture?task=t0001&n=0" + query, headers=headers)[:2],
                                 self.web_request("/api/goals" + query.replace("&", "?"), headers=headers)[:2])
                self.assertEqual(self.web_request("/api/picture?task=t0001&n=0" + query, headers=headers)[0], 403)
        self.assertEqual(self.web_request("/api/picture?task=t0001&n=0", headers={"Authorization": "Bearer " + token})[:2],
                         (200, self.PNG))

    def test_web_picture_unknown_task_or_number_is_not_found(self):
        auth = self.kept_picture_task()
        self.hansa("add", "No pictures")
        for query in ("task=t0009&n=0", "task=t0002&n=0", "task=t0001&n=3", "task=t0001&n=-1", "task=t0001&n=1.0",
                      "task=t0001&n=a", "task=t0001&n=", "task=t0001", "n=0", "task=t0001&n=" + "0" * 400 + "1",
                      "task=t0001&n=" + "9" * 400, "task=../t0001&n=0", "task=t0001/pictures&n=0",
                      "task=t0001&n=%EF%BC%91", "task=t0001&n=+1", "task=t0001&n=0x1"):
            with self.subTest(query=query):
                self.no_picture("/api/picture?" + query, auth)

    def test_web_picture_whose_file_changed_since_is_not_found_and_nothing_is_followed(self):
        auth = self.kept_picture_task()
        d = self.desk.tasks_dir / "t0001" / "pictures"
        outside = self.tmp / "outside.png"
        outside.write_bytes(self.PNG)
        (d / "a.png").unlink()
        (d / "a.png").symlink_to(outside)  # a link put there since: same size, same first bytes
        self.no_picture("/api/picture?task=t0001&n=0", auth)
        (d / "a.png").unlink()
        self.no_picture("/api/picture?task=t0001&n=0", auth)  # gone
        os.link(outside, d / "a.png")  # a hard link to a file elsewhere
        self.no_picture("/api/picture?task=t0001&n=0", auth)
        (d / "a.png").unlink()
        (d / "a.png").mkdir()
        self.no_picture("/api/picture?task=t0001&n=0", auth)
        (d / "b.jpg").write_bytes(self.JPEG + b"x")  # another size
        self.no_picture("/api/picture?task=t0001&n=1", auth)
        (d / "c.webp").write_bytes(self.PNG[:len(self.WEBP)].ljust(len(self.WEBP), b"\0"))  # other first bytes
        self.no_picture("/api/picture?task=t0001&n=2", auth)
        # the folder itself replaced by a link to one that holds the same files
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "c.webp").write_bytes(self.WEBP)
        shutil.rmtree(d)
        d.symlink_to(elsewhere)
        self.no_picture("/api/picture?task=t0001&n=2", auth)
        # a record that names a path, as no kept record does
        d.unlink()
        d.mkdir()
        (d / "c.webp").write_bytes(self.WEBP)
        self.assertEqual(self.web_request("/api/picture?task=t0001&n=2", headers=auth)[:2], (200, self.WEBP))
        self.desk.update("t0001", pictures=[{"name": "../../meta.json", "bytes": 10, "kind": "png", "run": 1},
                                            {"name": str(outside), "bytes": len(self.PNG), "kind": "png", "run": 1}])
        self.no_picture("/api/picture?task=t0001&n=0", auth)
        self.no_picture("/api/picture?task=t0001&n=1", auth)

    def test_web_picture_ignores_other_parameters_reads_from_outside_and_refuses_what_reads_refuse(self):
        from hansa import web
        auth = self.kept_picture_task()
        for extra in ("&name=../../x", "&path=/etc/passwd", "&name=b.jpg&n=1", "&task=t0002"):
            with self.subTest(extra=extra):
                self.assertEqual(self.web_request("/api/picture?task=t0001&n=0" + extra, headers=auth)[:2],
                                 (200, self.PNG))
        for outside in ({"Host": "hansa.example.com"}, {"X-Forwarded-For": "203.0.113.9"}):
            with self.subTest(outside=outside):
                self.assertTrue(web.from_outside({"Host": "127.0.0.1:8765", **outside}))
                self.assertEqual(self.web_request("/api/picture?task=t0001&n=0", headers={**auth, **outside})[:2],
                                 (200, self.PNG))
        post = {**auth, "X-Hansa": "1"}
        self.assertEqual(self.web_request("/api/picture?task=t0001&n=0", method="POST", headers=post, data=b"{}")[:2],
                         self.web_request("/api/goals", method="POST", headers=post, data=b"{}")[:2])
        with unittest.mock.patch.object(web.http.server, "ThreadingHTTPServer") as server, \
                unittest.mock.patch.object(web.threading, "Thread"):
            start_web(self.desk, "127.0.0.1", 0)
        handler = server.call_args.args[1]
        for method in ("HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"):  # http.server answers 501 for each route
            self.assertFalse(hasattr(handler, "do_" + method), method)

    def test_task_page_text_leaves_the_pictures_lines_to_hansa_show(self):
        self.kept_picture_task()
        _, folder = self.picture_run()
        (folder / "notes.txt").write_bytes(b"text")
        self.end_picture_run()
        page = views.task_page(self.desk, "t0001")
        self.assertEqual([p["name"] for p in page["meta"]["pictures"]], ["a.png", "b.jpg", "c.webp"])
        self.assertNotIn("left out", page["text"])
        self.assertNotIn(str(self.desk.tasks_dir / "t0001" / "pictures"), page["text"])
        self.assertIn("pictures left out: not a picture", self.hansa("show", "t0001"))

    def pictures_page(self):
        """The "pictures" page scenario on goal g1 (t0001's three pictures, its verification's one), t0003 with none
        and t0004 whose picture is gone: (language, what it gives) for each language."""
        from hansa import goals, web
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        vid = self.goal_with_pictures()
        self.hansa("add", "Plain task")  # t0003, no pictures
        self.hansa("add", "Gone picture")  # t0004: its record names one the route no longer answers
        self.desk.update("t0004", pictures=[{"name": "lost.png", "bytes": 10, "kind": "png", "run": 1}])
        given = {"goalRows": goals.page_list(self.desk),
                 "pictures": {"t0001/0": "image/png", "t0001/1": "image/jpeg", "t0001/2": "image/webp",
                              f"{vid}/0": "image/webp"},
                 "pagePreferences": {"session": {"hansa.token": "example-page-key"}},
                 **{f"/api/task?id={t}": views.task_page(self.desk, t) for t in ("t0001", vid, "t0003", "t0004")}}
        harness = self.tmp / "pictures-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            r = subprocess.run(["node", str(harness), str(web.UI), "pictures", language], input=json.dumps(given),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            yield language, vid, json.loads(r.stdout)

    def test_page_arrow_keys_page_with_the_focus_on_the_pages_body(self):
        for language, _, out in self.pictures_page():
            with self.subTest(language=language):
                # the view's arrow keys are the document's while it is open: the focus need not be in the view
                self.assertEqual(out["bodyKeys"], ["2 / 3 · b.jpg", "1 / 3 · a.png"])

    def test_page_a_paging_button_disabled_with_the_focus_gives_it_to_a_control_in_the_view(self):
        for language, _, out in self.pictures_page():
            with self.subTest(language=language):
                # Next pressed to the last, Previous to the first: the focus goes to the other one, never to the body
                # (where a browser puts it when a focused control becomes disabled), and the arrow keys go on
                self.assertEqual(out["nextToLast"], {"count": "3 / 3 · c.webp", "inView": True, "enabled": True,
                                                     "which": "previous", "arrowAfter": "2 / 3 · b.jpg"})
                self.assertEqual(out["previousToFirst"], {"count": "1 / 3 · a.png", "inView": True, "enabled": True,
                                                          "which": "next", "arrowAfter": "2 / 3 · b.jpg"})

    def test_page_a_closed_picture_view_leaves_the_keys_alone(self):
        for language, _, out in self.pictures_page():
            with self.subTest(language=language):
                self.assertEqual(out["closedKeys"], {"listeners": 0, "views": 0, "focus": True})

    def test_page_a_click_in_the_picture_views_row_that_hits_no_button_does_nothing(self):
        for language, _, out in self.pictures_page():
            with self.subTest(language=language):
                # the count, a gap in the paging group, a gap in the row and the hint line: the view stays, the
                # picture and its size too (a click on the dimmed page still closes it: zoom["outsideCloses"])
                self.assertEqual(out["rowClicks"], [{"where": where, "open": True, "count": "2 / 3 · b.jpg", "size": None}
                                                    for where in ("count", "group", "row", "hint")])
                self.assertTrue(out["zoom"]["outsideCloses"])

    def test_page_the_picture_views_controls_keep_their_places(self):
        for language, _, out in self.pictures_page():
            with self.subTest(language=language):
                # the controls are the page's buttons, as the panel's Close (not the underlined link style)
                classes, close = out["controls"]["classes"], out["controls"]["panelClose"]
                self.assertEqual(classes, [close, close, close])
                self.assertNotIn("link", close.split())
                # the count's box has a width of its own, set by the style sheet and never by the name; the name is
                # whole in its title
                self.assertEqual((out["controls"]["title"], out["controls"]["inlineWidth"]), ("b.jpg", None))
                css = out["css"]
                count = re.search(r"\ndialog\.picture-view \.picture-count \{([^}]*)\}", css)[1]
                self.assertIn("flex:none; width:min(26em, calc(100vw - 420px))", count)
                self.assertIn("white-space:nowrap; overflow:hidden; text-overflow:ellipsis", count)
                self.assertRegex(css, r"dialog\.picture-view p\.picture-bar \{[^}]*display:grid; "
                                      r"grid-template-columns:minmax\(0,1fr\) auto minmax\(0,1fr\)")
                # the view keeps one size, the picture's area takes what the rows leave, the row stays at the bottom;
                # fitted, nothing scrolls; the hint keeps its line, shown or not
                view = re.search(r"\ndialog\.picture-view \{([^}]*)\}", css)[1]
                self.assertIn("width:calc(100vw - 32px); height:calc(100vh - 32px)", view)
                self.assertRegex(css, r"\.picture-body \{[^}]*grid-template-columns:minmax\(0,1fr\); "
                                      r"grid-template-rows:minmax\(0,1fr\) auto auto")
                self.assertRegex(css, r"\ndialog\.picture-view \.picture-frame \{[^}]*overflow:hidden")
                self.assertRegex(css, r"\.picture-frame img \{[^}]*max-width:100%; max-height:100%; object-fit:contain")
                self.assertRegex(css, r"dialog\.picture-view\[data-size=real\] \.picture-frame \{ overflow:auto; \}")
                self.assertRegex(css, r"p\.picture-hint\[hidden\] \{ display:block !important; visibility:hidden; \}")
                # at 390 the count takes what the buttons leave (fixed by the screen, not by the name)
                phone = re.search(r"@media \(max-width:640px\) \{\n  dialog\.picture-view p button.*?\n\}", css, re.S)[0]
                self.assertIn("dialog.picture-view .picture-count { flex:1 1 0; width:auto; }", phone)

    def test_page_shows_a_tasks_and_its_verifications_pictures_from_memory_in_the_task_panel_and_pages_through_them(self):
        for language, vid, out in self.pictures_page():
            with self.subTest(language=language):
                en = language == "en"
                self.assertEqual(out["count"], "4 pictures" if en else "4 张图片")
                self.assertEqual(out["beforeOpen"], 0, "pictures load when the panel opens, not with the page")
                self.assertTrue(out["foldOpen"], "the count opens the page's one task panel")
                self.assertEqual(out["opens"], "dialog")
                self.assertTrue(out["picturesInView"], "a count scrolls the panel to the task's pictures")
                task, seen = sorted(out["lists"], key=lambda x: x["task"] != "t0001")
                self.assertEqual(task["heading"], "Pictures" if en else "图片")
                self.assertEqual(task["alts"], ["a.png", "b.jpg", "c.webp"])
                self.assertEqual(task["names"], ["a.png", "b.jpg", "c.webp"])
                self.assertTrue(task["afterReport"], "under the report")
                self.assertTrue(all(s.startswith("blob:") for s in task["srcs"]), task["srcs"])
                self.assertEqual((seen["task"], seen["step"], seen["alts"]), (vid, "verification", ["seen.webp"]))
                self.assertEqual(seen["heading"], "What the verifier saw" if en else "核验者看到的")
                self.assertEqual(sorted(x["path"] for x in out["requests"]),
                                 sorted(["/api/picture?task=t0001&n=0", "/api/picture?task=t0001&n=1",
                                         "/api/picture?task=t0001&n=2", f"/api/picture?task={vid}&n=0"]))
                token = "Bearer example-page-key"
                for x in out["requests"]:
                    self.assertEqual((x["auth"], x["cache"], x["mode"], x["redirect"]),
                                     (token, "no-store", "same-origin", "manual"))
                    self.assertNotIn("example-page-key", x["path"])
                self.assertTrue(out["thumbEnabled"])
                self.assertEqual((out["view"]["alt"], out["view"]["label"], out["view"]["open"]), ("b.jpg", "b.jpg", True))
                self.assertTrue(out["view"]["src"].startswith("blob:"))
                self.assertEqual(out["view"]["focused"], "button")
                self.assertIn("Close" if en else "关闭", out["view"]["text"])
                # paging: Previous and Next, the arrow keys and a swipe move through the list, with no going round
                prev, nxt = ("Previous", "Next") if en else ("上一张", "下一张")
                self.assertIn(prev, out["view"]["text"])
                self.assertIn(nxt, out["view"]["text"])
                self.assertEqual([(x["count"], x["alt"], x["label"], x["previous"], x["next"]) for x in out["paging"]], [
                    ("2 / 3 · b.jpg", "b.jpg", "b.jpg", True, True),     # the second of three
                    ("3 / 3 · c.webp", "c.webp", "c.webp", True, False),  # Next: the last, Next disabled
                    ("3 / 3 · c.webp", "c.webp", "c.webp", True, False),  # the right arrow at the last: no going round
                    ("2 / 3 · b.jpg", "b.jpg", "b.jpg", True, True),     # the left arrow
                    ("1 / 3 · a.png", "a.png", "a.png", False, True),    # Previous: the first, Previous disabled
                    ("1 / 3 · a.png", "a.png", "a.png", False, True),    # the left arrow at the first
                    ("2 / 3 · b.jpg", "b.jpg", "b.jpg", True, True),     # a swipe to the left: the next
                    ("2 / 3 · b.jpg", "b.jpg", "b.jpg", True, True),     # at real size a swipe scrolls, and stays
                    ("1 / 3 · a.png", "a.png", "a.png", False, True),    # fitted again, a swipe to the right
                    ("1 / 3 · a.png", "a.png", "a.png", False, True)])   # a short one: nothing
                self.assertEqual(out["swipeClick"], {"open": True, "count": "2 / 3 · b.jpg"},
                                 "the click a browser sends after a swipe neither closes nor zooms")
                self.assertEqual(out["paging"][7]["size"], "real")
                self.assertEqual(out["paging"][8]["size"], None, "another picture is shown fitted")
                self.assertTrue(all(x["src"].startswith("blob:") and not x["missing"] for x in out["paging"]))
                self.assertTrue(out["panelAfterEscape"], "Escape in the view leaves the panel to the view's own cancel")
                self.assertEqual(out["escape"], {"closed": True, "focusBack": False, "panelOpen": True})
                self.assertEqual(out["closeAfterPaging"], {"focus": "t0001/2", "closed": True, "panelOpen": True},
                                 "Close gives the focus to the small picture of the one last shown")
                # a list of one, as before: no buttons, no count
                self.assertEqual((out["one"]["count"], out["one"]["previous"], out["one"]["next"]), ("seen.webp", None, None))
                self.assertNotIn("1 / 1", out["one"]["text"])
                # one that cannot be loaded: the view says so, and Previous and Next still work
                missing = "picture could not be loaded" if en else "图片无法加载"
                self.assertEqual([(x["count"], x["missing"], x["previous"], x["next"]) for x in out["missingPaging"]], [
                    ("1 / 3 · a.png", False, False, True), ("2 / 3 · gone.png", True, True, True),
                    ("3 / 3 · c.webp", False, True, False), ("2 / 3 · gone.png", True, True, True)])
                self.assertEqual(out["missingPaging"][1]["missingText"], missing)
                self.assertTrue(out["clickCloses"])
                self.assertEqual(out["reread"], 0)
                zoom, real, fit = out["zoom"], ("Tap or click the picture to see it at its real size" if en else
                                                 "点按图片查看原尺寸"), ("Tap or click it again to fit it" if en else "再点按图片恢复")
                self.assertEqual(zoom["first"]["size"], "fit", "shown fitted first")
                self.assertIn(real, zoom["first"]["hint"])
                self.assertEqual(zoom["focused"], "button", "Close has the focus, as before")
                self.assertEqual(zoom["real"]["size"], "real")
                self.assertIn(fit, zoom["real"]["hint"])
                self.assertTrue(zoom["real"]["open"], "a tap on the picture does not close it")
                self.assertEqual(zoom["fitAgain"]["size"], "fit")
                self.assertTrue(zoom["fitAgain"]["src"].startswith("blob:"))
                self.assertNotEqual(zoom["nextFitted"]["size"], "real", "Next from real size shows the next one fitted")
                self.assertEqual(zoom["escape"], {"closed": True, "focusBack": True})
                self.assertTrue(zoom["outsideCloses"])
                self.assertEqual((zoom["fits"]["size"], zoom["fits"]["hint"]), (None, None), "one that fits: no switch, no hint")
                self.assertTrue(zoom["fitsClickCloses"])
                self.assertEqual(zoom["reads"], 0, "switching size and paging fetch nothing again")
                self.assertEqual(out["panelEscape"], {"closed": True, "focusBack": True},
                                 "Escape with no picture open closes the panel and gives the focus back to the count")
                self.assertEqual(out["none"], {"headings": 0, "text": True})
                self.assertEqual(len(out["missing"]), 1)
                self.assertIn("lost.png", out["missing"][0]["text"])
                self.assertEqual(out["missing"][0]["tone"], "bad")
                css = out["css"]
                self.assertRegex(css, r"\.task-pictures ul \{[^}]*flex-wrap:wrap")
                self.assertRegex(css, r"\.task-pictures li \{[^}]*max-width:100%")
                self.assertRegex(css, r"dialog\.picture-view \.picture-frame img \{[^}]*max-width:100%; max-height:100%")
                self.assertRegex(css, r"dialog\.picture-view\[data-size=real\] img \{[^}]*max-width:none; max-height:none")
                self.assertRegex(css, r"dialog\.picture-view\[data-size=real\] \.picture-frame \{[^}]*overflow:auto")
                # the view's controls are the page's buttons: Previous, the count and Next as one group in the
                # middle column, Close apart in the last; a long name is cut with an ellipsis
                self.assertRegex(css, r"dialog\.picture-view \.picture-nav \{[^}]*grid-column:2")
                self.assertRegex(css, r"dialog\.picture-view \[data-picture-close\] \{[^}]*grid-column:3")
                self.assertRegex(css, r"dialog\.picture-view \.picture-count \{[^}]*min-width:0;[^}]*white-space:nowrap; "
                                      r"overflow:hidden; text-overflow:ellipsis")
                self.assertRegex(css, r"dialog\.picture-view \.picture-nav > button, dialog\.picture-view "
                                      r"\[data-picture-close\] \{[^}]*flex:none")
                # at phone width a press area of 44px for the view's buttons and the picture counts; desktop keeps
                # button.link as it was
                phone = re.search(r"@media \(max-width:640px\) \{\n  dialog\.picture-view p button.*?\n\}", css, re.S)
                self.assertIsNotNone(phone)
                for selector in ("dialog.picture-view p button", "button.link[data-goal-pictures]",
                                 "button.link[data-release-picture]"):
                    self.assertRegex(phone[0], re.escape(selector) + r"[^{]*\{[^}]*min-height:44px")
                self.assertRegex(phone[0], r"dialog\.picture-view p button \{[^}]*min-width:44px")
                self.assertRegex(phone[0], r"\.release-pictures \{[^}]*align-items:center")
                self.assertRegex(css, r"\nbutton\.link \{[^}]*min-height:0;")

    def test_goal_chains_count_the_pictures_of_the_task_and_its_verification(self):
        from hansa import goals
        self.goal_with_pictures()
        [chain] = goals.page_list(self.desk)[0]["chains"]
        self.assertEqual((chain["id"], chain["pictures"], chain["verification_pictures"]), ("t0001", 3, 1))

    def test_release_rows_name_the_tasks_they_send_that_kept_pictures_from_records_only(self):
        from hansa import pictures, release, views, web
        vid, second, sv, plain, unsent, _ = self.release_with_pictures()
        shutil.rmtree(self.desk.tasks_dir / "t0001" / "pictures")  # a file gone since: the count is the record's
        with unittest.mock.patch.object(pictures, "kept_bytes", side_effect=AssertionError("a file was read")), \
                unittest.mock.patch.object(release, "_git_bytes", side_effect=AssertionError("git was read")):
            rows = {r["id"]: r for r in release.page_rows(self.desk, self.desk.settings())}
        self.assertEqual(rows[1]["picture_tasks"], [
            {"id": "t0001", "title": "Show the page", "pictures": 4},
            {"id": second, "title": "Second task with a verification that saw something", "pictures": 1}])
        self.assertEqual(rows[1]["picture_tasks_count"], 2)
        self.assertNotIn(plain, json.dumps(rows[1]["picture_tasks"]))
        self.assertNotIn(unsent, json.dumps(rows[1]["picture_tasks"]))
        self.assertEqual((rows[2]["picture_tasks"], rows[2]["picture_tasks_count"]), ([], 0))  # a direct commit only
        # the same from outside, as the other read parts
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        for outside in ({}, {"Host": "hansa.example.com"}, {"X-Forwarded-For": "203.0.113.9"}):
            with self.subTest(outside=outside):
                code, body, _ = self.web_request("/api/status", headers={**auth, **outside})
                self.assertEqual(code, 200)
                [shown] = [r for r in body["releases"] if r["id"] == 1]
                self.assertEqual([(t["id"], t["pictures"]) for t in shown["picture_tasks"]], [("t0001", 4), (second, 1)])
        # nothing else of the release changes
        self.assertNotIn("picture", release.show_text(self.desk, release.get(self.desk, 1)).lower())

    def test_release_rows_name_ten_tasks_with_pictures_and_count_the_rest(self):
        from hansa import release
        *_, more = self.release_with_pictures(extra=10)
        [row] = [r for r in release.page_rows(self.desk, self.desk.settings()) if r["id"] == 1]
        self.assertEqual(len(row["picture_tasks"]), 10)
        self.assertEqual(row["picture_tasks_count"], 12)
        self.assertEqual(row["picture_tasks"][0]["id"], "t0001")
        cut = row["picture_tasks"][-1]["title"]
        self.assertLessEqual(len(cut), release.PICTURE_TITLE)
        self.assertTrue(cut.endswith("…") and cut.startswith("Extra task"), cut)

    def test_page_release_card_names_the_tasks_with_pictures_and_each_count_opens_them(self):
        from hansa import release, web
        vid, second, sv, plain, unsent, more = self.release_with_pictures(extra=10)
        self.desk.update(more[0], pictures=[{"name": "lost.png", "bytes": 10, "kind": "png", "run": 1}])
        rows = sorted(release.page_rows(self.desk, self.desk.settings()), key=lambda r: r["id"])
        given = {"releaseRows": rows, "open": "t0001",
                 "pictures": {"t0001/0": "image/png", "t0001/1": "image/jpeg", "t0001/2": "image/webp",
                              f"{vid}/0": "image/webp"},
                 "pagePreferences": {"session": {"hansa.token": "example-page-key"}},
                 **{f"/api/task?id={t}": views.task_page(self.desk, t) for t in ("t0001", vid)}}
        harness = self.tmp / "release-pictures-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                r = subprocess.run(["node", str(harness), str(web.UI), "release-pictures", language],
                                   input=json.dumps(given), capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                out = json.loads(r.stdout)
                en = language == "en"
                card, direct = out["cards"]
                self.assertIsNone(direct, "a release of a direct commit only: no line")
                self.assertTrue(card["text"].startswith("Pictures: " if en else "图片: "), card["text"])
                self.assertEqual([c["task"] for c in card["counts"]], ["t0001", second, *more[:8]])
                self.assertEqual(card["counts"][0]["text"], "4 pictures" if en else "4 张图片")
                self.assertEqual(card["counts"][1]["text"], "1 picture" if en else "1 张图片")
                self.assertIn("Second task with a verification", card["text"])
                self.assertIn("…", card["text"])
                self.assertTrue(card["text"].endswith("and 2 more" if en else "另有 2 个任务"), card["text"])
                self.assertNotIn(plain, card["text"])
                self.assertNotIn("Change made on the base by hand", card["text"])
                self.assertTrue(card["afterCommits"])
                self.assertEqual(out["beforeOpen"], 0, "pictures load when a count opens them, not with the card")
                self.assertTrue(out["foldOpen"], "the count opens the page's one panel and the card stays as it was")
                self.assertEqual(out["opens"], "dialog")
                self.assertEqual({c["controls"] for c in card["counts"]}, {"task-panel"})
                self.assertEqual(sorted((l["task"], tuple(l["alts"])) for l in out["lists"]),
                                 sorted([("t0001", ("a.png", "b.jpg", "c.webp")), (vid, ("seen.webp",))]))
                self.assertTrue(all(s.startswith("blob:") for l in out["lists"] for s in l["srcs"]))
                for x in out["requests"]:
                    self.assertEqual(x["auth"], "Bearer example-page-key")
                    self.assertNotIn("example-page-key", x["path"])
                self.assertRegex(out["css"], r"\.release-pictures \{[^}]*flex-wrap:wrap")

    def test_page_release_card_count_of_a_gone_picture_opens_what_the_fold_shows(self):
        from hansa import release, web
        vid, *_ = self.release_with_pictures()
        shutil.rmtree(self.desk.tasks_dir / "t0001" / "pictures")
        rows = sorted(release.page_rows(self.desk, self.desk.settings()), key=lambda r: r["id"])
        given = {"releaseRows": rows[:1], "open": "t0001", "pictures": {f"{vid}/0": "image/webp"},
                 "pagePreferences": {"session": {"hansa.token": "example-page-key"}},
                 **{f"/api/task?id={t}": views.task_page(self.desk, t) for t in ("t0001", vid)}}
        harness = self.tmp / "release-pictures-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                r = subprocess.run(["node", str(harness), str(web.UI), "release-pictures", language],
                                   input=json.dumps(given), capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                out = json.loads(r.stdout)
                self.assertEqual(out["cards"][0]["counts"][0]["text"], "4 pictures" if language == "en" else "4 张图片")
                [own] = [l for l in out["lists"] if l["task"] == "t0001"]
                self.assertEqual(len(own["missing"]), 3)
                self.assertIn("a.png", own["missing"][0])

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_status_picture_review_excludes_running_verification(self):
        st = self.picture_status()
        st["running"] = [self.picture_worker()]
        st["review"] = [{"id": "parent", "title": "Being verified", "lane": "b", "check": True,
                         "verify": {"task": "t0042", "state": "running", "lane": "a"}},
                        {"id": "waiting", "title": "Queued verification", "lane": "b", "check": True,
                         "verify": {"task": "next", "state": "queued", "lane": "a"}},
                        {"id": "ready", "title": "Ready", "lane": "b", "check": True}]
        for language, [page] in self.picture_pages(st):
            with self.subTest(language=language):
                counts = {box["step"]: box["count"] for box in page["boxes"]}
                self.assertEqual((counts["review"], counts["verification"]), (2, 1))
                self.assertEqual(page["lists"]["review"], 3)  # all review links remain available

    def test_status_picture_running_limits_follow_server(self):
        settings = self.desk.settings()
        settings["lanes"]["a"].update(timeout_min=27, merge_timeout_min=4)
        settings["lanes"]["v"] = {**settings["lanes"]["a"], "timeout_min": 17, "verify_for": ["a"]}
        settings["lanes"]["m"] = {**settings["lanes"]["a"], "timeout_min": 80, "merge_timeout_min": 9, "merge_lane": True}
        self.assertEqual(self.desk.save_settings(settings), [])
        task = self.desk.new_task("Task check", lane="a", state="running")
        self.desk.update(task, phase="checking", started=now() - 22 * 60, check_started=now() - 2 * 60)
        parent = self.desk.new_task("Review", lane="a", state="done")
        verify = self.desk.new_task("Verification", kind="verify", parent=parent, lane="v", state="running")
        self.desk.update(verify, phase="checking", started=now() - 12 * 60, check_started=now() - 12 * 60)
        self.desk.update(parent, verify=verify)
        merge = self.desk.new_task("Merge", lane="a", state="merging")
        self.desk.update(merge, merge_check={"lane": "m", "phase": "running", "started": now() - 8 * 60})
        # Explicit merge limit, fallback to timeout_min, then both defaults; tasks and verifiers
        # always use timeout_min, even when their lane has a different merge limit.
        for defaults, expected in ((0, {"a": 27, "v": 17, "m": 9}),
                                   (1, {"a": 27, "v": 17, "m": 80}),
                                   (2, {"a": 240, "v": 240, "m": 240})):
            if defaults:
                settings["lanes"]["m"].pop("merge_timeout_min", None)
                if defaults == 2:
                    for lane in settings["lanes"].values():
                        lane.pop("timeout_min", None)
                self.assertEqual(self.desk.save_settings(settings), [])
            st = views.status(self.desk)
            for language, [page] in self.picture_pages(st):
                with self.subTest(language=language, defaults=defaults):
                    for row in page["rows"]:
                        self.assertEqual(row["bars"][0]["max"], str(expected[row["lane"]]))
                    for item in st["running"] + st["merging"]:
                        self.assertIn("limit_min", item)
                        self.assertEqual(item["limit_min"], expected[item["lane"]])
                    merge_bar = next(row for row in page["rows"] if row["lane"] == "m")["bars"][0]
                    self.assertEqual("warn" in merge_bar["tone"], defaults == 0)

    def test_status_picture_unmarked_merge_matches_lane_task(self):
        st = self.picture_status()
        st["lanes"][0]["task"] = "t0042"
        # The lane's occupied task still identifies the run if its merge row names the task lane.
        for phase in ("starting", "running"):
            st["merging"] = [{"id": "t0042", "lane": "b", "title": "Merge task", "phase": phase,
                              "minutes": 5, "limit_min": 9}]
            for language, [page] in self.picture_pages(st):
                with self.subTest(language=language, phase=phase):
                    row = page["rows"][0]
                    self.assertEqual(row["step"], "merge")
                    self.assertEqual(row["marked"], ["Merge check" if language == "en" else "合并检查"])
                    self.assertNotIn("free" if language == "en" else "空闲", row["pills"])
                    self.assertEqual(row["bars"][0]["max"], "9")

    def test_status_picture_mobile_labels_wrap_between_words(self):
        st = self.picture_status()
        st["running"] = [self.picture_worker()]
        for language, [page] in self.picture_pages(st, "status-picture-mobile"):
            with self.subTest(language=language):
                # PAGE_HARNESS has no layout engine: check the CSS used by the rendered labels.
                css = page["css"]
                self.assertRegex(css, r"\.pipeline-box, \.lane-steps \.status-pill\s*\{[^}]*overflow-wrap:\s*normal;")
                self.assertRegex(css, r"@media \(max-width:640px\)\s*\{\s*\.pipeline-strip\s*\{[^}]*grid-template-columns:\s*minmax\(0,1fr\);")
                self.assertRegex(css, r"@media \(max-width:640px\)\s*\{[\s\S]*?\.lane-steps\s*\{[^}]*grid-template-columns:\s*repeat\(3,minmax\(0,1fr\)\)")
                self.assertIn("Awaiting review" if language == "en" else "待审", page["rows"][0]["pills"])

    def test_status_picture_empty_free_lane_is_one_line(self):
        st = self.picture_status()
        st["lanes"] += [{**st["lanes"][0], "name": "m", "merge_lane": True, "merge_for": ["a"]},
                        {**st["lanes"][0], "name": "v", "verify_for": ["a"]}]
        for language, [page] in self.picture_pages(st):
            with self.subTest(language=language):
                for row in page["rows"]:
                    self.assertEqual(row["tracks"], 0)
                    self.assertEqual(row["sections"], ["lane-track-head"])
                    self.assertEqual(row["text"], row["heads"][0])
                    self.assertEqual(row["pills"], ["free" if language == "en" else "空闲"])
                    self.assertIn("claude (" + st["providers"][0]["model"] + ")", row["text"])
                    if row["lane"] == "m":
                        for word in (("merge lane", "lanes a", "takes no work") if language == "en"
                                     else ("工作线 a", "合并检查工作线", "不接任务")):
                            self.assertIn(word, row["text"])
                    elif row["lane"] == "v":
                        for word in (("verify lane", "lanes a", "takes only verifications") if language == "en"
                                     else ("工作线 a", "核验工作线", "只接核验")):
                            self.assertIn(word, row["text"])

    def test_status_picture_sandbox_hold_pill_is_held(self):
        st = self.picture_status()
        for queued in (False, True):
            if queued:
                st["queued"] = [{"id": "next", "lane": "a", "title": "Next", "waiting": "sandbox"}]
            st["lanes"][0]["held"] = {"work": {"why": "sandbox unavailable <&>"}}
            for language, [page] in self.picture_pages(st):
                with self.subTest(language=language, queued=queued):
                    row = page["rows"][0]
                    self.assertIn("Sandbox held" if language == "en" else "沙箱暂缓", row["pills"])
                    self.assertNotIn("free" if language == "en" else "空闲", row["pills"])
                    self.assertIn("sandbox unavailable <&>", row["text"])

    def test_status_picture_free_lanes_keep_order_and_provider_models(self):
        st = self.picture_status()
        st["lanes"] += [{**st["lanes"][0], "name": "b", "providers": []}]
        for language, [page] in self.picture_pages(st):
            self.assertEqual(page["first"], "page-head")
            self.assertEqual([r["lane"] for r in page["rows"]], ["a", "b"])
            row = page["rows"][0]
            self.assertIn("dimmed", row["tone"])
            self.assertIn("free" if language == "en" else "空闲", row["text"])
            self.assertIn("claude (" + st["providers"][0]["model"] + ")", row["text"])
            self.assertFalse(row["marked"])
            self.assertFalse(any("Providers in order" in t or "用哪家" in t for t in page["tables"]))
            self.assertTrue(all("dimmed" in b["tone"] for b in page["boxes"]))

    def test_status_picture_active_lanes_first_in_status_order(self):
        cases = (("worker", "abcd", "cabd"),
                 ("worker-merge", "abcd", "bdac"),
                 ("try", "abc", "cab"),
                 ("free", "ab", "ab"),
                 ("queued-held", "abc", "abc"),
                 ("check", "abcd", "cabd"),
                 ("verification", "abcd", "cabd"),
                 ("review", "abc", "abc"))
        for scenario, names, expected in cases:
            st = self.picture_status()
            st["lanes"] = [{**st["lanes"][0], "name": name} for name in names]
            active = set()
            if scenario in ("worker", "check", "verification", "worker-merge"):
                lane = "b" if scenario == "worker-merge" else "c"
                st["running"] = [self.picture_worker(lane=lane, checking=scenario == "check")]
                active.add(lane)
            if scenario == "worker-merge":
                st["merging"] = [{"id": "merge", "lane": "d", "title": "Merge task",
                                  "phase": "running", "minutes": 5, "limit_min": 9}]
                active.add("d")
            elif scenario == "verification":
                st["review"] = [{"id": "parent", "lane": "a", "title": "Being verified",
                                 "verify": {"task": "t0042", "state": "running", "lane": "c"}}]
            elif scenario == "try":
                st["lanes"][2]["trying"] = True
                active.add("c")
            elif scenario == "queued-held":
                st["queued"] = [{"id": "next", "lane": "b", "title": "Next", "waiting": "busy"}]
                st["lanes"][2]["held"] = {"work": {"why": "sandbox unavailable"}}
            elif scenario == "review":
                st["lanes"][2]["task"] = "waiting"
                st["review"] = [{"id": "waiting", "lane": "c", "title": "Awaiting review"}]
            for language, [page] in self.picture_pages(st):
                with self.subTest(scenario=scenario, language=language):
                    self.assertEqual([row["lane"] for row in page["rows"]], list(expected))
                    self.assertEqual(page["laneCount"], str(len(names)))
                    for row in page["rows"]:
                        self.assertEqual("dimmed" in row["tone"], row["lane"] not in active)

    def test_status_picture_worker_progress_start_and_timeout_warning(self):
        st = self.picture_status()
        st["running"] = [self.picture_worker(browser=True)]
        st["queued"] = [{"id": "next", "lane": "a", "title": "Next", "waiting": "busy"}]
        for language, [page] in self.picture_pages(st):
            row = page["rows"][0]
            self.assertEqual(row["step"], "worker")
            self.assertIn("1 queued" if language == "en" else "1 件排队", row["text"])
            self.assertEqual(row["marked"], ["Worker" if language == "en" else "工作智能体"])
            for word in ("t0042", "Picture task <&>", "claude (test-model)", "7", "3", "Last note <&>",
                         "browser" if language == "en" else "浏览器"):
                self.assertIn(word, row["text"])
            self.assertNotIn("Hidden second line", row["text"])
            self.assertFalse(any("t0042" in table for table in page["tables"]))
            self.assertEqual(row["bars"], [{"value": "16", "max": "20", "tone": "lane-budget warn"}])
            from datetime import datetime
            start = datetime.fromisoformat(row["start"].replace("Z", "+00:00")).timestamp()
            self.assertAlmostEqual(start, time.time() - 16 * 60, delta=15)
        st["running"][0]["minutes"] = 15
        for _, [page] in self.picture_pages(st):
            self.assertNotIn("warn", page["rows"][0]["bars"][0]["tone"])

    def test_status_picture_check_uses_its_own_minutes(self):
        st = self.picture_status()
        st["running"] = [self.picture_worker(checking=True, check_minutes=2, progress=None)]
        for language, [page] in self.picture_pages(st):
            row = page["rows"][0]
            self.assertEqual((row["step"], row["bars"][0]["value"]), ("check", "16"))
            self.assertIn("2 min so far (16 min in all)" if language == "en" else "检查已跑 2 分钟（一共 16 分钟）", row["text"])

    def test_status_picture_check_budget_follows_server_start(self):
        tid = self.desk.new_task("Check budget", lane="a")
        at = time.time()
        for retry, expected in ((None, 16), ({"ok": False}, 2)):
            self.desk.update(tid, state="running", phase="checking", started=at - 16 * 60,
                             check_started=at - 2 * 60, check_retry=retry)
            st = views.status(self.desk)
            for language, [page] in self.picture_pages(st):
                with self.subTest(language=language, retry=bool(retry)):
                    row = page["rows"][0]
                    self.assertEqual(row["bars"][0]["value"], str(expected))
                    self.assertIn("2 min so far (16 min in all)" if language == "en"
                                  else "检查已跑 2 分钟（一共 16 分钟）", row["text"])

    def test_status_picture_warning_pills_use_warning_icon(self):
        for held in (False, True):
            st = self.picture_status()
            st["queued"] = [{"id": "t0042", "lane": "a", "title": "Next", "waiting": "busy"}]
            if held:
                st["lanes"][0]["held"] = {"work": {"why": "sandbox unavailable"}}
            for language, [page] in self.picture_pages(st):
                with self.subTest(language=language, held=held):
                    label = ("Sandbox held" if held else "1 queued") if language == "en" else ("沙箱暂缓" if held else "1 件排队")
                    pills = [p for p in page["warningPills"] if p["text"] == label]
                    self.assertEqual(len(pills), 1)
                    pill = pills[0]
                    self.assertEqual(pill["paths"], ["M12 3l10 18H2zM12 9v5m0 3h.01"])

    def test_status_picture_waiting_reasons_use_page_language(self):
        tid = self.desk.new_task("Queued", lane="a")
        self.desk.pause("pause detail")
        st = views.status(self.desk)
        # Also exercise multi-lane reasons and an unknown code from a newer server.
        st["queued"] += [{"id": "t0043", "lane": "a", "title": "Busy", "waiting": "English fallback",
                           "waiting_code": "lanes", "waiting_values": {"reasons": [
                               {"code": "busy", "values": {"lane": "a"}, "text": "lane a is busy"},
                               {"code": "missing_lane", "values": {"lane": "b"}, "text": "lane b is not in settings"}]}},
                          {"id": "t0044", "lane": "a", "title": "Future", "waiting": "future reason <&>",
                           "waiting_code": "future", "waiting_values": {}}]
        for language, [page] in self.picture_pages(st):
            with self.subTest(language=language):
                self.assertIn("dispatch is paused" if language == "en" else "派发任务已暂停", page["rows"][0]["text"])
                self.assertIn("lane a is busy" if language == "en" else "工作线 a 正忙", page["text"])
                self.assertIn("lane b is not in settings" if language == "en" else "设置中没有工作线 b", page["text"])
                self.assertIn("future reason <&>", page["text"])
                self.assertNotIn("English fallback", page["text"])
        self.assertEqual(st["queued"][0]["waiting_code"], "paused")
        self.assertEqual(st["queued"][0]["waiting_values"], {})
        self.assertIn("waiting: dispatch is paused", views.status_text(st))

    def test_status_picture_server_warnings_keep_server_text(self):
        st = self.picture_status()
        st.update(serve_code="restart hansa <&>", alert_failed="alert exit 4 <&>",
                  unreached=["no listening session <&>", "review waits <&>"])
        for language, [page] in self.picture_pages(st):
            with self.subTest(language=language):
                labels = ("Server code", "Alert failed", "Coordinator unreached") if language == "en" else ("后台代码", "提醒失败", "协调员未收到")
                for label, raw in ((labels[0], st["serve_code"]), (labels[1], st["alert_failed"]),
                                   *((labels[2], raw) for raw in st["unreached"])):
                    self.assertIn(label + ": " + raw, page["warnings"])
        for value in (st["serve_code"], st["alert_failed"], *st["unreached"]):
            self.assertIn(value, views.status_text(st).splitlines())

    def test_status_picture_verification_names_its_parent(self):
        st = self.picture_status()
        st["running"] = [self.picture_worker()]
        st["review"] = [{"id": "t0009", "lane": "b", "title": "Original", "check": True,
                         "verify": {"task": "t0042", "state": "running", "lane": "a"}}]
        for language, [page] in self.picture_pages(st):
            row = page["rows"][0]
            self.assertEqual(row["step"], "verification")
            self.assertIn("t0009", row["text"])
            self.assertIn("t0042", row["text"])
            self.assertEqual(row["marked"], ["Verification" if language == "en" else "核验"])

    def test_status_picture_verify_lane_keeps_its_role_when_free_or_running(self):
        st = self.picture_status()
        st["lanes"][0]["verify_for"] = ["b", "c"]
        for running in (False, True):
            if running:
                st["running"] = [self.picture_worker()]
                st["review"] = [{"id": "parent", "lane": "b", "title": "Original", "check": True,
                                 "verify": {"task": "t0042", "state": "running", "lane": "a"}}]
            for language, [page] in self.picture_pages(st):
                with self.subTest(language=language, running=running):
                    row = page["rows"][0]
                    for word in (("verify lane", "b, c", "takes only verifications") if language == "en"
                                 else ("工作线 b、c", "核验工作线", "只接核验")):
                        self.assertIn(word, row["text"])

    def test_status_picture_merge_lane_uses_merge_task_minutes(self):
        st = self.picture_status()
        st["lanes"][0].update(merge_lane=True, merge_for=["b", "c"], task="t0042")
        st["merging"] = [{"id": "t0042", "lane": "a", "title": "Merge task", "phase": "running", "minutes": 5, "limit_min": 20}]
        for language, [page] in self.picture_pages(st):
            row = page["rows"][0]
            self.assertEqual((row["step"], row["bars"][0]["value"]), ("merge", "5"))
            for word in ("t0042", "Merge task", "b", "c"):
                self.assertIn(word, row["text"])
            for word in (("merge lane", "b, c", "takes no work") if language == "en"
                         else ("工作线 b、c", "合并检查工作线", "不接任务")):
                self.assertIn(word, row["text"])
            self.assertEqual(row["marked"], ["Merge check" if language == "en" else "合并检查"])

    def test_status_picture_lane_try(self):
        st = self.picture_status()
        st["lanes"][0]["trying"] = True
        for language, [page] in self.picture_pages(st):
            self.assertIn("trying" if language == "en" else "试跑中", page["rows"][0]["text"])
            self.assertFalse(page["rows"][0]["marked"])

    def test_status_picture_sandbox_hold_shows_all_reasons(self):
        st = self.picture_status()
        st["lanes"][0]["held"] = {"work": {"why": "sandbox unavailable <&>"}, "merge": {"why": "merge sandbox refused"}}
        for language, [page] in self.picture_pages(st):
            row = page["rows"][0]
            for reason in ("sandbox unavailable <&>", "merge sandbox refused"):
                self.assertIn(reason, row["text"])
            self.assertIn("held" if language == "en" else "暂缓", row["text"])

    def test_status_picture_queued_lane_shows_first_wait_and_count(self):
        st = self.picture_status()
        st["queued"] = [{"id": "t0042", "lane": "a", "title": "First", "waiting": "first wait <&>"},
                        {"id": "t0043", "lane": "a", "title": "Next", "waiting": "next wait"}]
        for language, [page] in self.picture_pages(st):
            row = page["rows"][0]
            self.assertIn("dimmed", row["tone"])
            self.assertIn("2 queued" if language == "en" else "2 件排队", row["text"])
            self.assertIn("first wait <&>", row["text"])
            self.assertNotIn("next wait", row["text"])

    def test_status_picture_lane_timeout_is_in_status(self):
        self.hansa("lane", "set", "a", "timeout_min", "27")
        st = views.status(self.desk)
        self.assertEqual(st["lanes"][0]["timeout_min"], 27)
        settings = self.desk.settings()
        settings["lanes"]["a"].pop("timeout_min")
        self.assertEqual(self.desk.save_settings(settings), [])
        self.assertEqual(views.status(self.desk)["lanes"][0]["timeout_min"], 240)
        st["server_up"] = True
        st["running"] = [self.picture_worker(minutes=8, limit_min=27, progress=None)]
        for _, [page] in self.picture_pages(st):
            self.assertEqual(page["rows"][0]["bars"][0]["max"], "27")

    def test_status_picture_server_down_keeps_lane_tasks_and_warns_once(self):
        st = self.picture_status()
        st["server_up"] = False
        st["lanes"] += [{**st["lanes"][0], "name": "v", "verify_for": ["a"]},
                        {**st["lanes"][0], "name": "m", "merge_lane": True, "merge_for": ["a"]}]
        st["running"] = [self.picture_worker(), self.picture_worker(id="verifier", lane="v", title="Verify task")]
        st["review"] = [{"id": "parent", "lane": "a", "title": "Original", "check": True,
                         "verify": {"task": "verifier", "state": "running", "lane": "v"}}]
        st["merging"] = [{"id": "merge", "lane": "m", "title": "Merge task", "phase": "running", "minutes": 5, "limit_min": 20}]
        for language, [page] in self.picture_pages(st):
            self.assertEqual([row["lane"] for row in page["rows"]], ["a", "v", "m"])
            for row, tid, title in zip(page["rows"], ("t0042", "verifier", "merge"),
                                       ("Picture task <&>", "Verify task", "Merge task")):
                self.assertIn(tid, row["text"])
                self.assertIn(title, row["text"])
            self.assertEqual(len(page["boxes"]), 7)
            self.assertFalse(page["alerts"])
            warning = "new tasks will not start" if language == "en" else "新任务不会开始"
            self.assertEqual((page["state"] + page["text"]).count(warning), 1)

    def test_status_picture_fetch_failure_keeps_last_status_and_recovers(self):
        st = self.picture_status()
        st["running"] = [self.picture_worker()]
        # The lane's started time and the header's "now" clock are drawn from the page's clock: pin it just before
        # a minute boundary, so the loads' renders compare equal whatever the wall clock does between them.
        clock = "2026-11-13T08:00:59Z"
        for language, [initial, stopped, shown, failed, events_failed, recovered] in self.picture_pages(
                st, "status-picture-errors", clock=clock):
            self.assertEqual(failed["boxes"], shown["boxes"])
            self.assertEqual(failed["rows"], shown["rows"])
            self.assertEqual(failed["text"], shown["text"])
            self.assertEqual(failed["state"], shown["state"])
            self.assertEqual(failed["header"], shown["header"])
            self.assertFalse(failed["alerts"])
            self.assertFalse(failed["connection"]["hidden"])
            self.assertEqual(failed["connection"]["lastGood"], shown["connection"]["lastGood"])
            self.assertIn("Reconnecting" if language == "en" else "重新连接", failed["connection"]["text"])
            self.assertIn(failed["connection"]["time"], failed["connection"]["text"])
            # Stopped dispatch and unavailable events still leave the desk's records available.
            for page in (stopped, events_failed, recovered):
                self.assertEqual(initial["boxes"], page["boxes"])
                for row, original in zip(page["rows"], initial["rows"]):
                    self.assertEqual({k: v for k, v in row.items() if k != "start"},
                                     {k: v for k, v in original.items() if k != "start"})
                self.assertEqual(len(page["rows"]), len(initial["rows"]))
                self.assertFalse(page["alerts"])
            self.assertIn("events connection lost", events_failed["text"])
            self.assertTrue(recovered["connection"]["hidden"])

    def test_status_picture_initial_fetch_failure_recovers(self):
        st = self.picture_status()
        for language, pages in self.picture_pages(st, "status-picture-initial-error"):
            self.assertEqual(pages[0]["first"], "status-picture")
            self.assertFalse(pages[0]["boxes"])
            self.assertEqual(pages[0]["alerts"], ["status connection lost"] * 2)
            self.assertEqual(pages[0]["header"], {"text": "status connection lost", "tone": "bad"})
            self.assertFalse(pages[0]["connection"]["hidden"])
            self.assertEqual(pages[0]["connection"]["lastGood"], 0)
            self.assertIn("No data received yet" if language == "en" else "尚未收到数据", pages[0]["connection"]["text"])
            self.assertEqual(len(pages[1]["boxes"]), 7)
            self.assertEqual(len(pages[1]["rows"]), 1)
            self.assertTrue(pages[1]["connection"]["hidden"])

    def test_status_picture_events_failure_then_status_failure_keeps_last_status(self):
        st = self.picture_status()
        st["running"] = [self.picture_worker()]
        # Two loads are compared: pin the page's clock (the lane's started time and the header's "now") just
        # before a minute boundary, as those texts otherwise change between renders.
        clock = "2026-11-13T08:00:59Z"
        for _, [shown, failed, recovered] in self.picture_pages(st, "status-picture-events-initial-error", clock=clock):
            self.assertIn("events connection lost", shown["text"])
            self.assertEqual(shown["connection"]["lastGood"], 0)
            self.assertEqual(shown["text"], failed["text"])
            self.assertEqual(shown["state"], failed["state"])
            self.assertEqual(shown["header"], failed["header"])
            self.assertEqual(shown["boxes"], failed["boxes"])
            self.assertEqual(shown["rows"], failed["rows"])
            self.assertFalse(failed["alerts"])
            self.assertTrue(recovered["connection"]["hidden"])

    def test_status_picture_pipeline_counts_match_the_counted_lists(self):
        st = self.picture_status()
        st["lanes"] = []
        for i, step in enumerate(("worker", "check", "verification", "merge")):
            lane = str(i)
            st["lanes"].append({"name": lane, "providers": ["claude"], "timeout_min": 20})
            if step == "merge":
                st["merging"] = [{"id": "tmerge", "lane": lane, "title": "Merge", "phase": "running", "minutes": 3, "limit_min": 20}]
            else:
                st["running"].append(self.picture_worker(id="t" + lane, lane=lane, checking=step == "check", check_minutes=2))
        st["review"] = [{"id": "parent", "lane": "0", "title": "Parent", "check": True,
                         "verify": {"task": "t2", "state": "running", "lane": "2"}},
                        {"id": "ready", "lane": "0", "title": "Ready", "check": True}]
        st["queued"] = [{"id": "queued", "lane": "0", "title": "Queued", "waiting": "busy"}]
        st["asks"] = [{"id": 1, "text": "Answer"}]
        st["releases"] = [{"id": 7, "state": "waiting", "lane": "0", "base": "main", "commit": "abc",
                           "command": "true", "asked": 1, "count": 0, "since_release": 0, "files_count": 0},
                          {"id": 8, "state": "done", "lane": "0", "command": "true"}]
        for _, [page] in self.picture_pages(st):
            counts = {box["step"]: box["count"] for box in page["boxes"]}
            self.assertEqual(counts, {"queued": len(st["queued"]), "worker": 1, "check": 1,
                                      "review": len(st["review"]) - 1, "verification": 1, "merge": len(st["merging"]), "principal": 2})
            for step in ("worker", "check", "verification"):
                self.assertEqual(counts[step], sum(r["step"] == step for r in page["rows"]))
            self.assertEqual(counts["review"], page["lists"]["review"] - 1)
            for step in ("queued", "merge", "principal"):
                self.assertEqual(counts[step], page["lists"][step])
            self.assertTrue(all(page["clicks"]))
            self.assertIn("warn", page["boxes"][-1]["tone"])
