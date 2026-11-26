"""The calls that are not a worker run: resume, the provider check, other calls with the switch, and every call
without it (the real claude's)."""
import json
import os
import subprocess

from .agykit import FAKES, WRAPPER, Scratch


class Calls(Scratch):
    def answered(self, argv):
        run, code = self.run_worker(argv=argv)
        self.assertEqual((code, run["subtype"], run["is_error"]), (1, "error_during_execution", True))
        self.assertFalse((self.root / "agy-record.json").exists())
        return run

    def test_resume_is_not_supported(self):
        run = self.answered(["-p", "--output-format", "json", "--resume", self.sid])
        self.assertIn("resume is not supported", run["result"])
        self.assertEqual(run["session_id"], self.sid)

    def test_a_call_without_a_session_id_is_the_check_not_built_yet(self):
        run = self.answered(self.worker_argv(session=False))
        self.assertIn("check", run["result"])
        self.assertIn("not built yet", run["result"])

    def test_another_call_with_the_switch_is_refused(self):
        run = self.answered(["--version"])
        self.assertIn("neither a run nor a provider check", run["result"])

    def test_without_the_switch_the_real_claude_gets_the_call(self):
        record = self.root / "claude-record.json"
        env = {"PATH": os.environ["PATH"], "HANSA_REAL_CLAUDE": str(FAKES / "claude"),
               "FAKE_CLAUDE_RECORD": str(record)}
        argv = ["-p", "--output-format", "json", "--session-id", self.sid]
        p = subprocess.run([str(WRAPPER), *argv], cwd=str(self.root), env=env, capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(record.read_text()), argv)
