"""The tests of a task's attachments, moved out of tests/test_hansa.py's DeskTest."""
import json
import os
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import account  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from tests.kit import setUpModule  # noqa: E402,F401 - unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class AttachmentTest(DeskCase):
    def test_attachments_reach_run_start_with_claude_and_a_compatible_provider(self):
        files, args = self.attachment_files()
        s = self.desk.settings()
        s["providers"]["compatible"] = {"kind": "compatible", "model": "test-model", "effort": "",
                                         "base_url": "https://example.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("compatible", "sk-attachment-test-1234")
        for provider in ("claude", "compatible"):
            with self.subTest(provider=provider):
                self.hansa("add", "Read the attachments", *args)
                tid = self.desk.tasks()[-1]["id"]
                got = self.attachment_run(tid, provider)
                self.assert_attachment_run(got, files)

    def test_attachments_are_snapshots_at_add_and_at_every_run_start(self):
        from hansa import run
        files, args = self.attachment_files()
        self.hansa("add", "Read the attachments", *args)
        (self.tmp / "shot.png").write_bytes(b"changed after add")
        got = self.attachment_run("t0001")
        self.assert_attachment_run(got, files)
        (Path(got["folder"]) / "shot.png").write_bytes(b"changed by worker")
        run.remove_sandbox_tmp(self.desk, "t0001")
        self.desk.update("t0001", state="queued")
        again = self.attachment_run("t0001")
        self.assert_attachment_run(again, files)
        self.assertNotEqual(got["folder"], again["folder"])

    def test_attachment_snapshots_are_denied_by_run_sandboxes(self):
        files, args = self.attachment_files()
        seen = self.tmp / "attachment-argv.jsonl"
        s = self.desk.settings()
        s["lanes"]["a"].update(setup="true", check="true", env={"FAKE_SHOW_ARGV": str(seen)})
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("add", "Add hello.txt", *args)
        # Find the queue-time copy independently of the implementation's chosen location.
        [stored] = self.desk.root.rglob("shot.png")
        self.assertEqual(stored.read_bytes(), files["shot.png"])
        self.assertEqual(self.settle(Dispatcher(self.desk), "t0001")["state"], "done")
        # Another task's worker must also be unable to read the first task's stored copies.
        self.hansa("add", "Read the repository")
        self.assertEqual(self.settle(Dispatcher(self.desk), "t0002")["state"], "done")
        workers = [self.sandbox_of(json.loads(line))["filesystem"] for line in seen.read_text().splitlines()]
        self.assertEqual(len(workers), 2)
        commands = [call["settings"]["filesystem"] for call in self.srt_calls()]
        self.assertEqual(len(commands), 4)  # setup and check for each task
        for i, fs in enumerate([*workers, *commands]):
            with self.subTest(sandbox=i):
                self.assertTrue(any(Path(d).resolve() == stored.parent.resolve()
                                    or Path(d).resolve() in stored.parent.resolve().parents
                                    for d in fs["denyRead"]),
                                f"sandbox leaves stored attachments readable: {stored.parent}")
        self.assertIn(self.desk.state_dir.resolve(), stored.resolve().parents)
        self.assertFalse((self.desk.tasks_dir / "t0001" / "attach").exists())

    def test_attachments_reach_the_codex_adapter(self):
        from hansa import run
        from contrib.codex.tests.codexkit import FAKES, FIXTURES, WRAPPER, shim
        files, args = self.attachment_files()
        record = self.tmp / "codex-record.json"
        # Keep the existing fake's protocol; make it read attachments from the developer text it receives.
        fake = self.tmp / "codex"
        fake.write_text((FAKES / "codex").read_text().replace("def save():", '''
for arg in argv:
    if arg.startswith("developer_instructions="):
        system = json.loads(arg.split("=", 1)[1])
        lines = [line for line in system.splitlines() if line.startswith("Attachments: ")]
        folder = json.JSONDecoder().raw_decode(lines[0][len("Attachments: "):])[0] if lines else ""
        record["attachments"] = {"lines": lines, "folder": folder, "tmp": os.environ["CLAUDE_CODE_TMPDIR"],
            "files": {name: open(os.path.join(folder, name), "rb").read().hex() for name in os.listdir(folder)} if folder else {}}

def save():'''))
        fake.chmod(0o755)
        s = self.desk.settings()
        s["providers"]["codex"] = {"kind": "compatible", "model": "codex", "effort": "",
                                   "base_url": shim.PLACEHOLDER}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("codex", "sk-placeholder-1234")
        os.environ["HANSA_CLAUDE"] = str(WRAPPER)
        adapter_env = dict(HANSA_CODEX_BIN=str(fake), HANSA_CODEX_HOME=str(self.tmp / "codex-home"),
                           HANSA_CODEX_LOGS=str(self.tmp / "codex-logs"), HANSA_CODEX_SRT=str(FAKES / "srt"),
                           HANSA_REAL_CLAUDE=str(FAKES / "claude"), FAKE_CODEX_RECORD=str(record),
                           FAKE_CODEX_FIXTURE=str(FIXTURES / "success.jsonl"))
        self.hansa("add", "Read attachments", *args)
        given = run.provider_env
        with unittest.mock.patch("hansa.run_workers.provider_env", lambda *a: {**given(*a), **adapter_env}):
            proc = run.start(self.desk, "t0001", "a", "codex")
        self.addCleanup(run.remove_sandbox_tmp, self.desk, "t0001")
        self.addCleanup(proc.wait, timeout=15)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        self.assertEqual(proc.wait(timeout=60), 0, (self.desk.raw_dir("t0001") / "run.err").read_text())
        self.assert_attachment_run(json.loads(record.read_text())["attachments"], files)

    def test_verify_inherits_attachments_and_gives_them_to_its_worker(self):
        files, args = self.attachment_files()
        self.hansa("add", "Add hello.txt", *args)
        self.settle(Dispatcher(self.desk), "t0001")
        self.hansa("verify", "t0001")
        vid = self.desk.meta("t0001")["verify"]
        self.assert_attachment_run(self.attachment_run(vid), files)

    def test_retry_inherits_attachments_and_snapshots_its_new_ones(self):
        files, args = self.attachment_files()
        self.hansa("add", "Add hello.txt", *args)
        self.settle(Dispatcher(self.desk), "t0001")
        extra = self.tmp / "b.txt"
        extra.write_bytes(b"follow-up")
        self.hansa("retry", "t0001", "--attach", str(extra), "Read b too")
        tid = self.desk.meta("t0001")["replaced_by"]
        extra.write_bytes(b"later")
        (self.tmp / "shot.png").unlink()
        self.assert_attachment_run(self.attachment_run(tid), {**files, "b.txt": b"follow-up"})

    def test_attachments_refuse_folders_and_missing_files(self):
        for path, why in ((self.tmp, "is a folder"), (self.tmp / "missing.txt", "does not exist")):
            with self.subTest(path=path):
                self.attachment_refused([path], why)

    def test_attachments_refuse_desk_secrets_state_and_links(self):
        self.desk.secrets_dir.mkdir(exist_ok=True)
        for folder in (self.desk.secrets_dir, self.desk.state_dir):
            path = folder / "private.txt"
            path.write_text("private")
            link = self.tmp / (folder.name + "-link.txt")
            link.symlink_to(path)
            hard = self.tmp / (folder.name + "-hard.txt")
            if folder == self.desk.secrets_dir:
                os.link(path, hard)
            for source in [path, link] + ([hard] if hard.exists() else []):
                with self.subTest(source=source):
                    self.attachment_refused([source], "which no agent reads")

    def test_attachments_refuse_principals_no_read_list_and_symlinks(self):
        private = self.tmp / "private"
        private.mkdir()
        path = private / "log.txt"
        path.write_text("private")
        s = self.desk.settings()
        s["workers_may_not_read"] = [str(private)]
        self.assertEqual(self.desk.save_settings(s), [])
        link = self.tmp / "log-link.txt"
        link.symlink_to(path)
        for source in (path, link):
            with self.subTest(source=source):
                self.attachment_refused([source], "workers may not read")

    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_attachments_refuse_builtin_notes_logins_and_provider_folders(self):
        from hansa import run_sandbox
        home = self.tmp / "home"
        (home / ".ssh").mkdir(parents=True)
        login = home / ".ssh" / "id_test"
        login.write_text("private")
        note = self.desk.notes_dir / "note.txt"
        note.write_text("coordinator knowledge")
        provider = self.tmp / "provider-home"
        provider.mkdir()
        settings = provider / "settings.json"
        settings.write_text("private")
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(provider)
        self.assertEqual(self.desk.save_settings(s), [])
        with unittest.mock.patch.object(run_sandbox, "account_home", lambda: str(home)):
            for source in (note, login, settings, self.desk.root / "CLAUDE.md"):
                with self.subTest(source=source):
                    self.attachment_refused([source], "workers may not read")

    def test_attachments_refuse_provider_keys_in_binary_without_showing_them(self):
        key = "sk-attachment-private-1234"
        self.desk.write_key("compatible", key)
        path = self.tmp / "binary.log"
        path.write_bytes(b"\x00\xff" + key.encode() + b"\xfe")
        said = self.attachment_refused([path], "holds the key of compatible")
        self.assertNotIn(key, said)

    def test_attachments_refuse_more_than_twenty_files(self):
        paths = [self.tmp / f"file-{i}.txt" for i in range(21)]
        for path in paths:
            path.write_text("x")
        self.attachment_refused(paths, "more than 20 files")

    def test_attachments_refuse_more_than_twenty_mb_in_total(self):
        paths = [self.tmp / "a.bin", self.tmp / "b.bin"]
        for path, size in zip(paths, (11, 10)):
            with path.open("wb") as f:
                f.truncate(size * 1024 * 1024)
        self.attachment_refused(paths, "more than 20 MB in all")

    def test_attachments_refuse_duplicate_names_including_inherited_ones(self):
        first = self.tmp / "one" / "log.txt"
        second = self.tmp / "two" / "log.txt"
        for path in (first, second):
            path.parent.mkdir()
            path.write_text("log")
        self.attachment_refused([first, second], "same name")
        self.hansa("add", "Add hello.txt", "--attach", str(first))
        self.settle(Dispatcher(self.desk), "t0001")
        self.attachment_refused([second], "same name", parent="t0001")

    def test_retry_attachment_limits_include_inherited_files(self):
        paths = [self.tmp / f"file-{i}.txt" for i in range(21)]
        for path in paths:
            path.write_text("x")
        args = [word for path in paths[:20] for word in ("--attach", str(path))]
        self.hansa("add", "Add hello.txt", *args)
        self.settle(Dispatcher(self.desk), "t0001")
        self.attachment_refused(paths[20:], "more than 20 files", parent="t0001")

    def test_retry_attachment_size_limit_includes_inherited_bytes(self):
        first, extra = self.tmp / "first.bin", self.tmp / "extra.bin"
        for path, mb in ((first, 20), (extra, 1)):
            with path.open("wb") as f:
                f.truncate(mb * 1024 * 1024)
        self.hansa("add", "Add hello.txt", "--attach", str(first))
        self.settle(Dispatcher(self.desk), "t0001")
        self.attachment_refused([extra], "more than 20 MB in all", parent="t0001")

    def test_attachment_paths_are_full_when_switching_desk_accounts(self):
        path = "a screenshot.png"
        got = account.switch_args(["add", "Read it", "--attach", path, "--attach=fix.patch"], self.desk.root)
        self.assertIn("--attach=" + os.path.abspath(path), got)
        self.assertIn("--attach=" + os.path.abspath("fix.patch"), got)

    def test_show_lists_attachment_names_and_sizes(self):
        files, args = self.attachment_files()
        self.hansa("add", "Read attachments", *args)
        shown = self.hansa("show", "t0001")
        for name, data in files.items():
            self.assertIn(f"attachment: {name} ({len(data)} bytes)", shown)

    def test_no_attachments_adds_no_folder_or_worker_line(self):
        self.hansa("add", "Add hello.txt")
        got = self.attachment_run("t0001")
        self.assertEqual((got["lines"], got["files"], got["attach_exists"]), ([], {}, False))
