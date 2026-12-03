"""What the tests share: hansa imported from its checkout, a scratch worktree with hansa's own sandbox for it,
and a way to call bin/claude-or-agy as hansa calls claude, with the fakes in place of agy, srt and claude."""
import json
import os
import shutil
import stat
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
from tests.kit import NEED_PROCESSES, skip_in_sandbox  # noqa: E402  the suite's skip where a sandbox refuses

def make_runnable(folder):
    """Set the mode of the fake programs in `folder`: its regular files whose names do not begin with a dot. A
    folder, a link or a dot name there is left alone (Claude Code's sandbox leaves a .claude folder where one of
    its commands ran, and refuses any change to it), and nothing found there makes this raise."""
    try:
        entries = list(Path(folder).iterdir())
    except OSError:
        return
    for f in entries:
        try:
            if not f.name.startswith(".") and stat.S_ISREG(f.lstat().st_mode):
                f.chmod(0o755)
        except OSError:
            pass


make_runnable(FAKES)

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


def alive(pid: int) -> bool:
    table = shim.process_table()
    if table:
        return pid in table
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def processes_refused() -> str:
    """Why the adapter's own look at the process list (shim.process_table) cannot see a process this one starts,
    with its group and session, or "" where it can."""
    child = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        row = shim.process_table().get(child.pid)
    finally:
        child.kill()
        child.wait()
    if not row:
        return "cannot read the process list here (the adapter's look does not see its own child; a sandbox refuses to)"
    if row[2:] != (child.pid, child.pid):
        return f"cannot read the process list here (a child's group and session read as {row[2:]}; a sandbox hides them)"
    return ""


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
        self.fake = {}  # more for fake.json: "usage" and "models", the fixtures of agy's quota command and model list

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
        return {k: v for k, v in env.items() if v is not None}  # None: unset

    def worker_argv(self, max_turns=300, effort="high", box=None, model=MODEL, session=True):
        """A worker's command line as hansa's start builds it (run_workers.py), after the program."""
        argv = ["-p", "--output-format", "json", *(("--session-id", self.sid) if session else ()),
                "--permission-mode", "acceptEdits", "--max-turns", str(max_turns),
                *(("--model", model) if model is not None else ()), "--append-system-prompt", SYSTEM]
        if effort:
            argv += ["--effort", effort]
        argv += hansa_run.isolated(self.wt, self.box if box is None else box)
        argv += ["--disallowedTools", "Bash(git commit:*)", "--allowedTools", "Bash(ls:*)"]
        return argv

    def start(self, fixture="success.jsonl", argv=None, task="Add hello.txt.\n", **extra):
        (self.root / "fake.json").write_text(json.dumps({"fixture": str(FIXTURES / fixture), **self.fake}))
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

    def need_processes(self):
        """Skip, saying why, where the process list cannot be read (fail with HANSA_TESTS_NEED_PROCESSES=1)."""
        why = processes_refused()
        if why:
            skip_in_sandbox(self, why, *NEED_PROCESSES)

    def fixture(self, *events, base="success.jsonl", drop_last=0) -> str:
        """A fixture made here: `base`'s lines but its last `drop_last`, then `events` (dicts)."""
        lines = [x for x in (FIXTURES / base).read_text().splitlines() if x.strip()] if base else []
        lines = lines[:len(lines) - drop_last] + [json.dumps(e) for e in events]
        path = self.root / f"made-{len(list(self.root.glob('made-*')))}.jsonl"
        path.write_text("\n".join(lines) + "\n")
        return str(path)

    def pid_file(self, name, timeout=30.0):
        """The pid a fake's command wrote to `name` beside fake.json."""
        got = wait_for(lambda: (self.root / name).exists() and (self.root / name).read_text().strip(), timeout)
        self.assertTrue(got, f"{name} was not written")
        return int(got)

    def wait_gone(self, pids, seconds=10.0):
        """The pids still running after up to `seconds`; those are then killed."""
        end = time.time() + seconds
        while time.time() < end and any(alive(x) for x in pids):
            time.sleep(0.05)
        left = [x for x in pids if alive(x)]
        for pid in left:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        return left

    def agy_called(self):
        return json.loads((self.root / "agy-record.json").read_text())

    def srt_called(self):
        return json.loads((self.root / "srt-record.json").read_text())

    def calls(self, name):
        """Every call of the fake `name` (agy or srt), in order: agy's argv and stdin, srt's settings and command."""
        try:
            text = (self.root / f"{name}-calls.jsonl").read_text()
        except FileNotFoundError:
            return []
        return [json.loads(x) for x in text.splitlines() if x.strip()]

    def check_argv(self, model=MODEL, effort=""):
        """hansa's provider check's command line (check_provider), after the program; `effort` added for a case
        hansa does not make today."""
        return ["-p", "--output-format", "json", "--max-turns", "1", "--model", model, "--tools", "",
                *(("--effort", effort) if effort else ()), *hansa_run.isolated(self.root / "check")]

    def run_check(self, model=MODEL, effort="", fixture="success.jsonl", **extra):
        """The check as hansa calls it: its own folder, the task "Reply with the single word OK." on stdin, no
        CLAUDE_ENV_FILE. (answer, exit code)."""
        check = self.root / "check"
        check.mkdir(exist_ok=True)
        (self.root / "fake.json").write_text(json.dumps({"fixture": str(FIXTURES / fixture), **self.fake}))
        p = subprocess.run([str(WRAPPER), *self.check_argv(model, effort)], cwd=str(check),
                           env=self.env(CLAUDE_ENV_FILE=None, **extra), input=b"Reply with the single word OK.",
                           capture_output=True, timeout=60)
        self.err = p.stderr.decode(errors="replace")
        self.assertTrue(p.stdout.strip(), f"no answer; stderr: {self.err}")
        return json.loads(p.stdout), p.returncode

    def made(self, name, *events, lines=()):
        """A fixture file of the fake's: `events` (dicts) and `lines` written to stdout as they are."""
        path = self.root / name
        path.write_text("".join(json.dumps(e) + "\n" for e in
                                [*({"fake": "stdout", "text": x} for x in lines), *events]))
        return str(path)

    def progress(self):
        try:
            return json.loads((self.root / "claude-home" / "progress" / f"{self.sid}.json").read_text())
        except (OSError, ValueError):
            return None
