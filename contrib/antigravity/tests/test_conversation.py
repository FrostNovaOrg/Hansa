"""The run's stored conversation is deleted from the workers' home after agy ended, however it ended: a later run's
commands could read every conversation stored there (measured, agy 1.5.14)."""
from .agykit import FIXTURES, Scratch, shim

CID = "8bfc5a1a-0000-4000-8000-000000000001"  # success.jsonl's
OTHER = "0d5c1f2e-1111-4222-8333-444455556666"


class Conversation(Scratch):
    def setUp(self):
        super().setUp()
        self.state = self.home / ".gemini" / "antigravity-cli"
        self.conversations, self.brain = self.state / "conversations", self.state / "brain"

    def store(self, cid):
        """A conversation as agy stores one: its .db with SQLite's side files, and its brain folder."""
        self.conversations.mkdir(parents=True, exist_ok=True)
        files = [self.conversations / f"{cid}{s}" for s in shim.DB_SUFFIXES]
        for f in files:
            f.write_bytes(b"SQLite format 3\0")
        (self.brain / cid / "notes").mkdir(parents=True)
        (self.brain / cid / "notes" / "plan.md").write_text("plan\n")
        return [*files, self.brain / cid]

    def with_id(self, cid, base="success.jsonl"):
        """`base` with every conversation id replaced by `cid`."""
        path = self.root / f"id-{len(list(self.root.glob('id-*')))}.jsonl"
        path.write_text((FIXTURES / base).read_text().replace(CID, cid))
        return str(path)

    def test_a_normal_run_deletes_its_own_and_no_other(self):
        mine, other = self.store(CID), self.store(OTHER)
        run, code = self.run_worker()
        self.assertEqual((code, run["subtype"]), (0, "success"), self.err)
        self.assertEqual([p for p in mine if p.exists() or p.is_symlink()], [])
        self.assertEqual([p for p in other if not p.exists()], [])
        self.assertTrue((self.brain / OTHER / "notes" / "plan.md").is_file())
        self.assertNotIn("could not be deleted", self.err)

    def test_a_failed_run_deletes_its_own_too(self):
        mine = self.store(CID)
        run, code = self.run_worker(self.with_id(CID, "deadline.jsonl"))
        self.assertEqual((code, run["subtype"]), (1, "error_during_execution"))
        self.assertEqual([p for p in mine if p.exists()], [])

    def test_an_id_not_of_the_shape_deletes_nothing(self):
        kept = self.store(OTHER)
        # where conversations/../../x.db and brain/../../x lead, were the id taken as given: <home>/.gemini/
        bait, bait_brain = self.home / ".gemini" / "x.db", self.home / ".gemini" / "x"
        bait.write_text("keep")
        bait_brain.mkdir()
        (bait_brain / "keep.txt").write_text("keep")
        for cid in ("../../x", ""):
            with self.subTest(cid=cid):
                run, code = self.run_worker(self.with_id(cid))
                self.assertEqual((code, run["subtype"]), (0, "success"), self.err)
                self.assertEqual(bait.read_text(), "keep")
                self.assertEqual((bait_brain / "keep.txt").read_text(), "keep")
                self.assertEqual([p for p in kept if not p.exists()], [])
                self.assertEqual(shim.forget_conversation(str(self.home), cid), "")
        for cid in (f"{OTHER}/..", OTHER.upper() + "0", "*", OTHER[:-1] + "g"):
            self.assertEqual(shim.forget_conversation(str(self.home), cid), "")
        self.assertEqual([p for p in kept if not p.exists()], [])

    def test_a_link_at_the_db_name_is_removed_as_a_link(self):
        outside = self.root / "outside.db"
        outside.write_text("not agy's")
        outside_brain = self.root / "outside-brain"
        outside_brain.mkdir()
        (outside_brain / "keep.txt").write_text("keep")
        self.conversations.mkdir(parents=True)
        self.brain.mkdir(parents=True)
        (self.conversations / f"{CID}.db").symlink_to(outside)
        (self.brain / CID).symlink_to(outside_brain)
        run, code = self.run_worker()
        self.assertEqual((code, run["subtype"]), (0, "success"), self.err)
        self.assertFalse((self.conversations / f"{CID}.db").is_symlink())
        self.assertFalse((self.brain / CID).is_symlink())
        self.assertEqual(outside.read_text(), "not agy's")
        self.assertEqual((outside_brain / "keep.txt").read_text(), "keep")

    def test_a_run_that_failed_before_any_event_deletes_nothing(self):
        kept = self.store(CID)
        run, code = self.run_worker("not_signed_in.jsonl")
        self.assertEqual((code, run["subtype"]), (1, "error_during_execution"))
        self.assertIn("Error: authentication required. Run 'agy' to log in, then retry.", run["result"])
        self.assertNotIn("could not be deleted", run["result"])
        self.assertEqual([p for p in kept if not p.exists()], [])

    def test_a_folder_that_is_a_link_is_not_gone_through(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / f"{CID}.db").write_text("keep")
        self.state.mkdir(parents=True)
        self.conversations.symlink_to(elsewhere)
        # a success: the answer is unchanged, the failure is a line of stderr
        run, code = self.run_worker()
        self.assertEqual((code, run["subtype"], run["result"]), (0, "success", "Created [c.txt](c.txt).\n"))
        self.assertIn("could not be deleted", self.err)
        self.assertIn(f"{self.conversations} is a symbolic link", self.err)
        self.assertEqual((elsewhere / f"{CID}.db").read_text(), "keep")
        # an error: one line more in the answer's text
        run, code = self.run_worker(self.with_id(CID, "deadline.jsonl"))
        self.assertEqual((code, run["subtype"]), (1, "error_during_execution"))
        first, _, last = run["result"].rpartition("\n\n")
        self.assertIn("model call timed out", first)
        self.assertTrue(last.startswith("hansa-antigravity-shim: the run's conversation"), last)
        self.assertIn("could not be deleted", last)
        self.assertEqual((elsewhere / f"{CID}.db").read_text(), "keep")

    def link_on_the_way(self, at):
        """A link at `at` (.gemini or .gemini/antigravity-cli) to a folder holding, behind it, a conversation where
        the run's would be. A run refuses to start then (home_link_problem): the deletion is called as a run's end
        calls it."""
        elsewhere = self.root / "elsewhere"
        behind = elsewhere / "antigravity-cli" if at == self.home / ".gemini" else elsewhere
        (behind / "conversations").mkdir(parents=True)
        (behind / "brain" / CID).mkdir(parents=True)
        (behind / "conversations" / f"{CID}.db").write_text("keep")
        (behind / "brain" / CID / "plan.md").write_text("keep")
        at.parent.mkdir(parents=True, exist_ok=True)
        at.symlink_to(elsewhere, target_is_directory=True)
        why = shim.forget_conversation(str(self.home), CID)
        self.assertEqual(why, f"{at} is a symbolic link; it was not followed")
        self.assertEqual((behind / "conversations" / f"{CID}.db").read_text(), "keep")
        self.assertEqual((behind / "brain" / CID / "plan.md").read_text(), "keep")

    def test_a_link_at_gemini_is_not_gone_through(self):
        self.link_on_the_way(self.home / ".gemini")

    def test_a_link_at_antigravity_cli_is_not_gone_through(self):
        self.link_on_the_way(self.home / ".gemini" / "antigravity-cli")
