"""Admission snapshots use local Git and files; no network or VM."""
from collections import Counter
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from hansa import attach, run
from hansa.bench.channel import Channel, claim, submit
from hansa.desk import Desk


class BenchSnapshotTest(unittest.TestCase):
    def setUp(self):
        from hansa.bench import snapshot
        self.s = snapshot
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        clean = patch.dict(os.environ, env, clear=True)
        clean.start()
        self.addCleanup(clean.stop)
        self.repo, self.wt = self.root / "repo", self.root / "tree"
        self.git("init", "-q", str(self.repo))
        (self.repo / "tracked").write_text("committed")
        self.git("-C", str(self.repo), "add", ".")
        self.git("-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "initial")
        self.git("-C", str(self.repo), "worktree", "add", "-q", "--detach", str(self.wt))
        self.desk = Desk(self.root / "desk")
        self.desk.state_dir.mkdir(parents=True)
        run._remember_git_file(self.desk, self.wt, (self.wt / ".git").read_text().strip())
        self.queue = Channel(self.root, "recorded-run", self.wt)
        self.addCleanup(self.queue.close)
        denied = patch.object(run, "worker_read_denials", return_value=[str(self.wt / "blocked")])
        self.denied = denied.start()
        self.addCleanup(denied.stop)

    def git(self, *args):
        subprocess.run(["git", *args], check=True, capture_output=True, timeout=15)

    def contents(self):
        with self.s.export(self.desk, self.queue) as stream, tarfile.open(fileobj=stream) as archive:
            return {f.name: archive.extractfile(f).read() for f in archive}

    def test_changed_untracked_included(self):
        rid = submit(self.queue.directory, self.queue.epoch, "true")
        (self.wt / "tracked").write_text("at admission")
        (self.wt / " new script").write_text("echo new")
        (self.wt / " new script").chmod(0o755)
        (self.wt / ".gitignore").write_text("ignored\n")
        (self.wt / "ignored").write_text("cache")
        for name in ("blocked", ".env", ".env.local", "CLAUDE.md", "AGENTS.md", ".claude/settings.json",
                     ".ssh/key", ".codex/auth.json", ".cache/data"):
            p = self.wt / name
            p.parent.mkdir(exist_ok=True)
            p.write_text("private")
        claim(self.queue, rid)
        self.assertEqual(self.contents(), {"tracked": b"at admission", " new script": b"echo new",
                                          ".gitignore": b"ignored\n"})
        with self.s.export(self.desk, self.queue) as stream, tarfile.open(fileobj=stream) as archive:
            self.assertEqual(archive.getmember(" new script").mode, 0o755)
            self.assertTrue(all((f.uid, f.gid, f.uname, f.gname, f.mtime) == (0, 0, "", "", 0) for f in archive))
        (self.wt / "tracked").unlink()
        self.assertNotIn("tracked", self.contents())

    def test_project_shell_startup_files_are_copied(self):
        (self.wt / ".zshenv").write_text("export PROJECT=value\n")
        (self.wt / ".bash_aliases").write_text("alias project=true\n")
        self.assertEqual(self.contents(), {"tracked": b"committed", ".zshenv": b"export PROJECT=value\n",
                                          ".bash_aliases": b"alias project=true\n"})

    def test_state_walk_once_per_snapshot(self):
        with patch("os.walk", wraps=os.walk) as walk:
            self.assertEqual(self.contents(), {"tracked": b"committed"})
            self.assertNotIn(self.desk.state_dir, [c.args[0] for c in walk.call_args_list])

        original = self.s._open
        link = self.desk.state_dir / "record"

        @contextmanager
        def linked_after_open(channel, name, directories):
            # safe_open itself refuses files that already have a second name.
            with original(channel, name, directories) as source:
                os.link(self.wt / name, link)
                try:
                    yield source
                finally:
                    link.unlink()

        with patch.object(self.s, "_open", linked_after_open), patch("os.walk", wraps=os.walk) as walk:
            self.assertEqual(self.contents(), {})
            self.assertEqual([c.args[0] for c in walk.call_args_list].count(self.desk.state_dir), 1)

    def test_denied_lookups_per_scan_and_ancestors_per_file(self):
        folder = self.wt / "nested"
        folder.mkdir()
        (folder / "first").touch()
        denied = [str(self.root / f"denied-{i}") for i in range(5)]
        Path(denied[0]).mkdir()  # the others do not exist yet
        denied.append(f"/tmp/{self.root.name}-denied")  # /tmp itself is a fixed link on macOS

        def counts(paths):
            calls = Counter()

            def counted(fn):
                def look(path, *args, **kwargs):
                    calls[str(path)] += 1
                    return fn(path, *args, **kwargs)
                return look

            self.denied.return_value = paths
            with patch.object(os, "stat", counted(os.stat)), patch.object(os, "lstat", counted(os.lstat)):
                self.contents()
            return calls

        one = counts(denied[:1])
        few = counts(denied)
        for i in range(7):
            (folder / str(i)).touch()
        many = counts(denied)
        for path in denied:
            self.assertGreater(few[path], 0)
            self.assertEqual(many[path], few[path], path)
        # A shared worktree parent is checked afresh for every sibling in both scans.
        self.assertGreater(one[str(folder)], 0)
        self.assertEqual(few[str(folder)], one[str(folder)])
        self.assertEqual(many[str(folder)], 8 * one[str(folder)])

    def test_denied_folder_and_aliases(self):
        folder = self.wt / "private"
        folder.mkdir()
        (folder / "data").write_text("private")
        link = self.root / "alias"
        link.symlink_to(folder)
        paths = [folder, link]
        upper = self.wt / "PRIVATE"
        if upper.exists() and upper.samefile(folder):
            paths.append(upper)
        for path in paths:
            with self.subTest(path=path):
                self.denied.return_value = [str(path)]
                self.assertEqual(self.contents(), {"tracked": b"committed"})
        # A denial above the tree must also match through a link.
        link.unlink()
        link.symlink_to(self.root)
        self.denied.return_value = [str(link)]
        self.assertEqual(self.contents(), {})

    @unittest.skipUnless(sys.platform == "darwin", "only macOS maps the data volume to /")
    def test_denied_data_volume(self):
        self.denied.return_value = ["/System/Volumes/Data"]
        self.assertEqual(self.contents(), {})

    def test_denied_parent_of_link_target(self):
        outside, target = self.root / "o", self.root / "sub"
        outside.mkdir()
        target.mkdir()
        (outside / "link").symlink_to(target)
        # The parent of the target contains the tree. The parent of the link does not.
        self.denied.return_value = [str(outside / "link" / "..")]
        self.assertEqual(self.contents(), {})

    def test_scan_checks_open_inode_after_hard_link_replaced(self):
        # safe_open already rejects multiple links. Exercise the read check itself.
        private, source = self.root / "private", self.wt / "source"
        private.touch()
        os.link(private, source)
        checks = attach.ScanDenials(self.wt, [str(private)])
        with source.open() as f:
            source.unlink()
            source.touch()
            problem = attach.read_problem(self.desk, source, os.fstat(f.fileno()), checks)
            self.assertIn("workers may not read", problem)
        self.assertEqual(attach.read_problem(self.desk, source, source.stat(), checks), "")

    def test_worktree_denial_refreshed_within_scan(self):
        folder, link = self.wt / "private", self.root / "alias"
        folder.mkdir()
        link.symlink_to(folder)
        checks = [attach.ScanDenials(self.wt, [str(path)]) for path in (folder, link)]
        source = self.wt / "tracked"
        for check in checks:
            self.assertEqual(attach.read_problem(self.desk, source, source.stat(), check), "")
        folder.rmdir()
        folder.symlink_to(self.wt)
        for check in checks:
            self.assertIn("workers may not read", attach.read_problem(self.desk, source, source.stat(), check))

    def test_denied_link_hidden_at_scan_start(self):
        folder = self.root / "writable"
        folder.mkdir()
        link = folder / "link"
        link.symlink_to(self.wt)
        folder.chmod(0)
        try:
            checks = attach.ScanDenials(self.wt, [str(link)])
        finally:
            folder.chmod(0o700)
        source = self.wt / "tracked"
        self.assertIn("workers may not read", attach.read_problem(self.desk, source, source.stat(), checks))

    def test_denied_link_redirected_during_second_scan(self):
        first, data = self.wt / "a", self.wt / "data"
        first.touch()
        data.mkdir()
        (data / "f").write_text("private")
        (self.repo / "f").touch()
        read_problem = attach.read_problem

        for folder in (self.wt / ".venv", self.root / "writable"):
            folder.mkdir()
            link = folder / "link"
            alias = self.root / ("alias-" + folder.name)
            alias.symlink_to(link)
            for denied in (alias, alias / "f"):
                link.unlink(missing_ok=True)
                link.symlink_to(self.repo)
                self.denied.return_value = [str(denied)]
                visits = 0

                def redirect(desk, path, *args):
                    nonlocal visits
                    problem = read_problem(desk, path, *args)
                    if path == first:
                        visits += 1
                        if visits == 2:  # after the scan has checked a, before data/f
                            link.unlink()
                            link.symlink_to(data)
                    return problem

                with self.subTest(denied=denied), patch.object(attach, "read_problem", redirect), \
                        self.assertRaisesRegex(ValueError, "source changed"):
                    self.contents()

    def test_denied_link_rechecked_in_second_scan(self):
        link = self.root / "alias"
        link.symlink_to(self.repo)
        add = tarfile.TarFile.addfile

        def redirect(archive, info, fileobj=None):
            add(archive, info, fileobj)
            link.unlink()
            link.symlink_to(self.wt / "tracked")

        self.denied.return_value = [str(link)]
        with patch.object(tarfile.TarFile, "addfile", redirect), self.assertRaisesRegex(ValueError, "changed"):
            self.contents()

    def test_secret_link_and_mutation_refused(self):
        secret = self.root / "secret"
        secret.write_text("private")
        target = self.wt / "tracked"
        for kind in ("symlink", "hardlink", "fifo", "directory-link"):
            target.unlink()
            if kind == "symlink":
                target.symlink_to(secret)
            elif kind == "hardlink":
                os.link(secret, target)
            elif kind == "fifo":
                os.mkfifo(target)
            else:
                target.symlink_to(self.root, target_is_directory=True)
            with self.subTest(kind=kind), self.assertRaises((OSError, ValueError)):
                self.contents()
            target.unlink()
            target.write_text("committed")
        original = tarfile.TarFile.addfile
        for change in ("write", "replace", "new"):
            def racing(archive, info, fileobj=None):
                original(archive, info, fileobj)
                p = self.wt / ("new" if change == "new" else "tracked")
                before = p.stat() if change == "write" else None
                if change == "replace":
                    p.unlink()
                p.write_text("mutation!")
                if change == "write":
                    # Same inode and size: make the mtime seal change exactly,
                    # even when both writes fall within one filesystem clock tick.
                    os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
                    after = p.stat()
                    self.assertEqual((after.st_dev, after.st_ino, after.st_size),
                                     (before.st_dev, before.st_ino, before.st_size))
                    self.assertNotEqual(after.st_mtime_ns, before.st_mtime_ns)
            with self.subTest(change=change), patch.object(tarfile.TarFile, "addfile", racing), \
                    self.assertRaisesRegex(ValueError, "changed"):
                self.contents()

    def test_mutation_fixture_without_clock_tick(self):
        # Model a filesystem clock that never ticks during write_text. Explicit
        # utime still works; ctime stays fixed because it is clock-generated.
        write_text, stamp = Path.write_text, self.s._stamp
        def frozen_write(path, *args, **kwargs):
            mtime = path.stat().st_mtime_ns if path.exists() else 0
            count = write_text(path, *args, **kwargs)
            os.utime(path, ns=(0, mtime))
            return count
        def frozen_ctime(st):
            return stamp(st)[:-1] + (0,)
        with patch.object(Path, "write_text", frozen_write), patch.object(self.s, "_stamp", frozen_ctime):
            self.test_secret_link_and_mutation_refused()

    def test_tracked_file_under_directory_link_refused(self):
        folder = self.wt / "inner"
        folder.mkdir()
        tracked = folder / "leak.txt"
        tracked.write_text("committed inside the worktree")
        self.git("-C", str(self.wt), "add", "inner/leak.txt")
        self.git("-C", str(self.wt), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "nested tracked file")

        # Ignore the replacement link itself so the final-file guard cannot mask
        # a missing directory guard. The tracked child remains in Git's list.
        (self.wt / ".gitignore").write_text("/inner\n")
        outside = self.root / "outside"
        outside.mkdir()
        secret = b"outside-directory-secret-must-not-enter-the-snapshot"
        (outside / "leak.txt").write_bytes(secret)
        tracked.unlink()
        folder.rmdir()
        folder.symlink_to(outside, target_is_directory=True)

        # Git still lists inner/leak.txt; its parent now leads outside the worktree.
        # Refusing the export or omitting the path are both safe outcomes.
        try:
            stream = self.s.export(self.desk, self.queue)
        except (OSError, ValueError):
            return

        with stream:
            data = stream.read()
            self.assertFalse(secret in data, "outside file contents entered the snapshot")
            stream.seek(0)
            with tarfile.open(fileobj=stream) as archive:
                self.assertNotIn("inner/leak.txt", archive.getnames())

    def test_nested_paths_and_partial_cleanup(self):
        folder = self.wt / "nested"
        folder.mkdir()
        name = "nested/" + "é" * 80
        (self.wt / name).write_bytes(b"\0binary")
        self.git("-C", str(self.wt), "add", "nested")
        self.assertEqual(self.contents()[name], b"\0binary")
        original = tarfile.TarFile.addfile
        def swapped(archive, info, fileobj=None):
            original(archive, info, fileobj)
            if info.name == name:
                folder.rename(self.root / "moved")
                folder.symlink_to(self.root / "moved", target_is_directory=True)
        with tempfile.TemporaryFile() as partial, patch.object(self.s.tempfile, "TemporaryFile", return_value=partial), \
                patch.object(tarfile.TarFile, "addfile", swapped):
            with self.assertRaises((OSError, ValueError)):
                self.contents()
            self.assertTrue(partial.closed)
        with self.assertRaises((OSError, ValueError)):
            self.contents()

    def test_bounds_and_guard(self):
        for limit, value in (("MAX_ENTRIES", 0), ("MAX_BYTES", 4), ("MAX_ARCHIVE", 10239)):
            with self.subTest(limit=limit), patch.object(self.s, limit, value), \
                    self.assertRaisesRegex(ValueError, "limit"):
                self.contents()
        for name in ("../escape", "/absolute", "a/../b", "a\\b", "a\nname", "x" * 4097):
            with self.subTest(name=name[:20]), patch.object(run, "wgit", return_value="H " + name + "\0"), \
                    self.assertRaisesRegex(ValueError, "path"):
                self.contents()
        for output in ("H tracked", "H a\0H b\0"):
            with patch.object(run, "wgit", return_value=output), patch.object(self.s, "MAX_ENTRIES", 1), \
                    self.assertRaisesRegex(ValueError, "paths|limit"):
                self.contents()
        (self.wt / ".git").write_text("gitdir: missing\n")
        with self.assertRaises(run.GitFileChanged):
            self.contents()
