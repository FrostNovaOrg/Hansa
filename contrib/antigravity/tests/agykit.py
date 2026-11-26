"""What the tests share: hansa imported from its checkout, a scratch worktree with hansa's own sandbox for it,
and a way to call bin/claude-or-agy as hansa calls claude, with the fakes in place of agy, srt and claude."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
WRAPPER = REPO / "bin" / "claude-or-agy"
FAKES = HERE / "fakes"
FIXTURES = HERE / "fixtures"
HANSA_SRC = Path(os.environ.get("HANSA_SRC") or REPO.parent.parent)

sys.path.insert(0, str(HANSA_SRC))
sys.path.insert(0, str(REPO / "shim"))
import hansa.run as hansa_run  # noqa: E402  hansa's own sandbox for a worker, from its checkout
import hansa_antigravity_shim as shim  # noqa: E402

for f in FAKES.iterdir():
    f.chmod(0o755)

MODEL = "gemini-3.8-flash-low"
SYSTEM = "You are a worker on task t1.\nSay \"done\" when done; C:\\path stays."


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(cwd), check=True,
                   capture_output=True)


def wait_for(check, timeout=30.0):
    """check()'s first true value within `timeout` seconds; None when there was none."""
    end = time.time() + timeout
    while time.time() < end:
        got = check()
        if got:
            return got
        time.sleep(0.05)
    return None


class Scratch(unittest.TestCase):
    """A repository with a linked worktree (as hansa's task worktrees are), a worker temporary folder, the
    workers' home, and the --settings hansa would give the worker there."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="agy-adapter-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        repo = self.root / "repo"
        repo.mkdir()
        git("init", "-q", "-b", "main", cwd=repo)
        (repo / "README.md").write_text("# scratch\n")
        git("add", "README.md", cwd=repo)
        git("commit", "-q", "-m", "init", cwd=repo)
        git("worktree", "add", "-q", str(self.root / "wt"), "-b", "task/t1", cwd=repo)
        self.wt = self.root / "wt"
        self.tmp = self.root / "worker-tmp"
        self.home = self.root / "agy-home"
        self.account = self.root / "account"
        self.secret = self.root / "secrets"
        self.cache = self.root / "build-cache"
        for d in (self.tmp, self.secret, self.cache, self.home, self.account):
            d.mkdir()
        self.lane_env = self.root / "lane-env.sh"
        self.lane_env.write_text("export FROM_LANE_ENV='lane value'\n")
        self.box = {"sandbox": {
            "enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"denyRead": hansa_run.full_paths([self.secret, self.home / "inside-box"]),
                           "denyWrite": hansa_run.git_write_deny(self.wt),
                           "allowWrite": hansa_run.full_paths([self.cache])},
            "network": {"allowedDomains": ["pypi.org"], "strictAllowlist": True, "allowLocalBinding": True},
            "credentials": {"envVars": [{"name": v, "mode": "deny"} for v in hansa_run.KEY_VARS]}}}
        self.policy = {"home": str(self.account),
                       "denied": [str(self.root / "principal-denied"), str(self.home / "inside-policy")]}
        self.sid = str(uuid.uuid4())

    def env(self, **extra):
        env = {k: os.environ[k] for k in ("PATH", "LANG", "USER", "LOGNAME", "SHELL") if k in os.environ}
        env.update({
            "HOME": str(self.account), "TERM": "dumb", "ANTHROPIC_BASE_URL": "http://antigravity.invalid",
            "ANTHROPIC_AUTH_TOKEN": "placeholder-key", "CLAUDE_CODE_MAX_RETRIES": "8",
            "CLAUDE_CONFIG_DIR": str(self.root / "claude-home"), "CLAUDE_ENV_FILE": str(self.lane_env),
            "TMPDIR": str(self.tmp), "CLAUDE_CODE_TMPDIR": str(self.tmp), "HANSA_TASK": "t1",
            "HANSA_PICTURES_DIR": str(self.root / "pictures"),
            "GIT_AUTHOR_NAME": "hansa", "GIT_AUTHOR_EMAIL": "hansa@localhost",
            "HANSA_ANTIGRAVITY_RUN": "1", "HANSA_ANTIGRAVITY_BIN": str(FAKES / "agy"),
            "HANSA_ANTIGRAVITY_HOME": str(self.home), "HANSA_ANTIGRAVITY_SRT": str(FAKES / "srt"),
            "HANSA_ANTIGRAVITY_READ_POLICY": json.dumps(self.policy)})
        env.update(extra)
        return env

    def worker_argv(self, max_turns=300, effort="high", box=None, model=MODEL, session=True):
        """A worker's command line as hansa's start builds it (run.py), after the program."""
        argv = ["-p", "--output-format", "json", *(("--session-id", self.sid) if session else ()),
                "--permission-mode", "acceptEdits", "--max-turns", str(max_turns),
                *(("--model", model) if model is not None else ()), "--append-system-prompt", SYSTEM]
        if effort:
            argv += ["--effort", effort]
        argv += hansa_run.isolated(self.wt, self.box if box is None else box)
        argv += ["--disallowedTools", "Bash(git commit:*)", "--allowedTools", "Bash(ls:*)"]
        return argv

    def start(self, fixture="success.jsonl", argv=None, task="Add hello.txt.\n", **extra):
        (self.root / "fake.json").write_text(json.dumps({"fixture": str(FIXTURES / fixture)}))
        task_file = self.root / "task.md"
        task_file.write_text(task)
        with open(task_file, "rb") as stdin:
            return subprocess.Popen([str(WRAPPER), *(argv or self.worker_argv())], cwd=str(self.wt),
                                    env=self.env(**extra), stdin=stdin, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True)

    def run_worker(self, fixture="success.jsonl", argv=None, timeout=60, **extra):
        p = self.start(fixture, argv, **extra)
        out, err = p.communicate(timeout=timeout)
        self.err = err.decode(errors="replace")
        self.assertTrue(out.strip(), f"no answer; stderr: {self.err}")
        return json.loads(out), p.returncode

    def agy_called(self):
        return json.loads((self.root / "agy-record.json").read_text())

    def srt_called(self):
        return json.loads((self.root / "srt-record.json").read_text())

    def progress(self):
        try:
            return json.loads((self.root / "claude-home" / "progress" / f"{self.sid}.json").read_text())
        except (OSError, ValueError):
            return None
