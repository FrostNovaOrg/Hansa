"""The kit makes the fake programs runnable, and nothing else found beside them makes its import fail."""
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from .codexkit import make_runnable


class MakeRunnable(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="fakes-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.program = self.folder / "agy"
        self.program.write_text("#!/bin/sh\n")
        self.program.chmod(0o644)
        self.sub = self.folder / "sub"
        self.dot = self.folder / ".claude"  # as Claude Code's sandbox leaves one
        for d in (self.sub, self.dot):
            d.mkdir()
            d.chmod(0o700)

    def mode(self, p):
        return stat.S_IMODE(p.lstat().st_mode)

    def test_the_program_is_made_runnable_and_the_folders_left_as_they_were(self):
        make_runnable(self.folder)
        self.assertTrue(os.access(self.program, os.X_OK))
        self.assertEqual(self.mode(self.program), 0o755)
        self.assertEqual((self.mode(self.sub), self.mode(self.dot)), (0o700, 0o700))

    def test_a_dot_folder_that_refuses_a_change_does_not_raise(self):
        chmod = Path.chmod

        def refusing(path, *args, **kwargs):
            if path.name == ".claude":
                raise PermissionError(1, "Operation not permitted", str(path))
            return chmod(path, *args, **kwargs)
        with mock.patch.object(Path, "chmod", refusing):
            make_runnable(self.folder)  # the old loop chmod-ed everything there and raised here
        self.assertEqual(self.mode(self.program), 0o755)

    def test_a_link_and_a_missing_folder(self):
        outside = Path(tempfile.mkdtemp(prefix="outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        target = outside / "target"
        target.write_text("x")
        target.chmod(0o600)
        (self.folder / "link").symlink_to(target)
        make_runnable(self.folder)
        self.assertEqual(self.mode(target), 0o600)  # a link is left alone: its target is not changed through it
        make_runnable(self.folder / "missing")  # raises nothing


if __name__ == "__main__":
    unittest.main()
