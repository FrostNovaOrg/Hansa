"""What the tests share: the sandbox probes and skips, until, the stand-ins for claude and srt and the helpers
the test modules use. tests/test_hansa.py imports each by name; no test is here."""
import contextlib
import errno
import functools
import io
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

import hansa  # noqa: E402
from hansa import account, cli  # noqa: E402
from hansa.desk import Desk, read_json, write_json  # noqa: E402
from hansa.run import RUN_TMP_DIR  # noqa: E402

# What a lane's command on Linux is given in front of it, by hansa's prelude (run.LINUX_PRELUDE) and by srt: git's
# global config and excludes in the command's TMPDIR, srt's proxy settings for git. A test makes its own repositories
# and runs git in them, and the prelude's tests run the prelude afresh: neither should meet the excludes (which
# leave out .vscode, .gitconfig and the other placeholders' names) or a prelude already applied.
LANE_GIT_ENV = ("GIT_CONFIG_GLOBAL", "HANSA_GIT_EXCLUDES", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_SSH_COMMAND")


def in_lane_sandbox(env=os.environ) -> bool:
    """Whether the suite runs inside hansa's sandbox on Linux, as a lane's check: the prelude ran before it, or
    its TMPDIR is a lane command's own, in a desk's .hansa/tmp (run.run_tmp)."""
    t = Path(env.get("TMPDIR") or "/")
    return bool(env.get("HANSA_GIT_EXCLUDES")) or (t.name.startswith("hansa-") and t.parent.name == RUN_TMP_DIR
                                                   and t.parent.parent.name == ".hansa")


IN_LANE = in_lane_sandbox()  # as the suite started, before setUpModule takes HANSA_GIT_EXCLUDES out


def acp_module_tests(module_name):
    """Use unittest's normal collection if the SDK imports, or report one skip for this module."""
    try:
        import acp  # noqa: F401
    except Exception:  # an incompatible SDK can also fail during import
        pass
    else:
        return None

    def skip_module():
        reason = "ACP SDK is not installed"
        print(f"\n{module_name} skipped: {reason}", file=sys.stderr)
        raise unittest.SkipTest(reason)

    skip_module.__name__ = module_name  # FunctionTestCase uses the function name as the test ID

    def load_tests(loader, tests, pattern):
        if not tests.countTestCases():  # respect unittest -k
            return tests
        return loader.suiteClass([unittest.FunctionTestCase(skip_module)])

    return load_tests


def setUpModule():
    """Run as a lane's check, the tests meet what they meet on GitHub's machines: without the outer prelude's
    variables (LANE_GIT_ENV and an older git's GIT_CONFIG_KEY_n and GIT_CONFIG_VALUE_n), but with its TMPDIR. A
    test of how the prelude treats an account's own GIT_CONFIG_GLOBAL sets its own. The suite's own git settings
    (git_env) are put back once the prelude's are out: they are not the prelude's."""
    if not IN_LANE:
        return
    env = unittest.mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    for k in [k for k in os.environ if k in LANE_GIT_ENV or re.fullmatch(r"GIT_CONFIG_(KEY|VALUE)_[0-9]+", k)]:
        del os.environ[k]
    git_env.apply()


def ports_refused() -> str:
    """Why a local port cannot be bound here, or "" where it can. Only a refusal (EPERM or EACCES, as macOS's
    sandbox gives with no localhost on the lane's network list) counts; any other error is raised, so a port
    test never skips for something else."""
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
    except PermissionError as e:
        return f"cannot bind a local port here ({e}; a sandbox refuses to)"
    finally:
        s.close()
    return ""


def skip_in_sandbox(test, why, need="", must=""):
    """Skip a test for what a sandboxed run cannot give it (a local port, a Unix socket, the real srt), saying
    why. Where the environment variable need is 1 (as on GitHub's machines) it fails instead, saying it must
    (must), so the test cannot quietly stop running. A test that calls it, skip_unless_ports or
    skip_unless_unix_sockets in its own body is one a sandboxed run cannot make: HANSA_TESTS_ONLY_UNSANDBOXED=1
    runs those alone (only_unsandboxed)."""
    if need and os.environ.get(need) == "1":
        test.fail(f"{why}, and {need}=1 says {must}")
    test.skipTest(why)


NEED_SRT = ("HANSA_TESTS_NEED_SRT", "the real sandbox must be tried")


def skip_unless_ports(test):
    """Skip a test that binds a local port where the sandbox refuses to, as tests that make a Unix socket
    skip where one is refused. With HANSA_TESTS_NEED_PORTS=1 (as on CI, where ports work) a refusal fails
    the test instead, so the port tests cannot quietly stop running."""
    why = ports_refused()
    if why:
        skip_in_sandbox(test, why, "HANSA_TESTS_NEED_PORTS", "ports must work")


@functools.lru_cache(maxsize=None)
def unix_sockets_refused() -> str:
    """Why a Unix socket cannot be made here, or "" where it can; probed once. srt on Linux refuses to make one
    at all, macOS's sandbox to bind it. As for ports, only a refusal counts; any other error is raised."""
    d = tempfile.mkdtemp()
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.bind(os.path.join(d, "s"))
        finally:
            s.close()
    except PermissionError as e:
        return f"cannot make a Unix socket here ({e}; a sandbox refuses to)"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return ""


# A test that makes a Unix socket: if unix_sockets_refused() says why, skip_in_sandbox(self, why, *NEED_UNIX_SOCKETS),
# in its own body. With HANSA_TESTS_NEED_UNIX_SOCKETS=1 (as on GitHub's machines, where they work) a refusal fails.
NEED_UNIX_SOCKETS = ("HANSA_TESTS_NEED_UNIX_SOCKETS", "Unix sockets must work")


def skip_unless_unix_sockets(test):
    """Skip a test that makes a Unix socket where the sandbox refuses to (unix_sockets_refused), as
    skip_unless_ports does for ports. With HANSA_TESTS_NEED_UNIX_SOCKETS=1 a refusal fails the test instead.
    Call it in the test's own body, so HANSA_TESTS_ONLY_UNSANDBOXED=1 counts the test as one a sandbox cannot run."""
    why = unix_sockets_refused()
    if why:
        skip_in_sandbox(test, why, *NEED_UNIX_SOCKETS)


from hansa import run as _run  # noqa: E402
_kept_refusal = []  # [(the look that answered, its answer)], or empty: probe afresh


def processes_refused() -> str:
    """Why this process cannot read the process list the way hansa reads it here, or "" where it can.
    It looks, as hansa does (run.pids_with_arg), for a word no process has, through every process of this
    account: macOS's sandbox lets a command read the arguments of only the processes it started itself, and
    a Linux sandbox may hide /proc. Only hansa's own CannotLook counts; any other error is raised.
    hansa's own look is probed once and its answer kept for the rest of the process. A test that patches
    run.pids_with_arg (to raise CannotLook, say) gets that patch's answer only while the same patch is in
    place: once it ends, the next call looks again, so a patch's refusal never stands for the real list.
    processes_refused.cache_clear() drops the kept answer."""
    look = _run.pids_with_arg
    if _kept_refusal and _kept_refusal[0][0] is look:
        return _kept_refusal[0][1]
    try:
        look(f"hansa-tests-no-process-has-this-{os.getpid()}-{time.time_ns()}")
        why = ""
    except _run.CannotLook as e:
        why = f"cannot read the process list here ({e}; a sandbox refuses to)"
    _kept_refusal[:] = [(look, why)]
    return why


processes_refused.cache_clear = _kept_refusal.clear


# A waiting helper whose desk shows hansa failing to look for a task's or a release's process (lookup_failing):
# if processes_refused() says why, skip_in_sandbox(self, why, *NEED_PROCESSES) at once (skip_where_processes_refused),
# rather than wait out its timeout. With HANSA_TESTS_NEED_PROCESSES=1 (as on GitHub's machines, where the list can be read) it fails.
NEED_PROCESSES = ("HANSA_TESTS_NEED_PROCESSES", "the process list must be readable")


def lookup_failing(record) -> bool:
    """Whether a task's or a release's record shows hansa failing to look for its process: its worker's or
    check's (or the release's own) lookup_failing_since, or its merge check's."""
    if not isinstance(record, dict):
        return False
    merge_check = record.get("merge_check")
    return bool(record.get("lookup_failing_since")
                or isinstance(merge_check, dict) and merge_check.get("lookup_failing_since"))


def waited_desks(desk, what) -> list:
    """The desks a waiting helper's function (`what`) waits on, whose tasks and releases it watches for a failing
    lookup: the test's own (`desk`), and any other desk the function names, itself or as its dispatcher's (what
    it closes over)."""
    desks = [desk]
    for cell in getattr(what, "__closure__", None) or ():
        try:
            value = cell.cell_contents
        except ValueError:  # not yet bound
            continue
        for x in (value, getattr(value, "desk", None)):
            if isinstance(x, Desk) and all(x is not y and getattr(y, "root", None) != x.root for y in desks):
                desks.append(x)
    return desks


def skip_where_processes_refused(test, *desks):
    """What each waiting helper asks on every look: when a task or a release of a desk it waits on shows the
    lookup failing (lookup_failing; the one it waits for, or one it waits behind, as a queued task waits for
    its lane) and processes_refused() confirms that this process cannot read the list, skip the test with the
    reason, or fail it where HANSA_TESTS_NEED_PROCESSES=1. Otherwise nothing: a real hang still waits out the
    helper's timeout."""
    from hansa import release
    if any(lookup_failing(x) for desk in desks for x in (*desk.tasks(), *release.releases(desk))):
        why = processes_refused()
        if why:
            skip_in_sandbox(test, why, *NEED_PROCESSES)


# The clock and the pause of until, taken as the module loads: many tests patch the time module's functions for
# hansa (cli.time, run.time), and a helper's waits should neither stall, speed up nor be counted by them.
_MONOTONIC, _SLEEP = time.monotonic, time.sleep


def until(test, what, timeout=120, *, every=0.1, tick=None, desks=(), failure=None):
    """How every waiting helper waits: each look calls tick() (if given), then what(), and returns its first
    truthy value. After a miss it asks skip_where_processes_refused(test, *desks), then pauses `every` seconds.
    Past `timeout` seconds it fails the test with failure() or, without one, with what() said. A new wait in a
    test uses this rather than a loop of its own."""
    end = _MONOTONIC() + timeout
    while _MONOTONIC() < end:
        if tick:
            tick()
        got = what()
        if got:
            return got
        skip_where_processes_refused(test, *desks)
        _SLEEP(every)
    test.fail(failure() if failure else f"not within {timeout} s: {what()!r}")


# A one-time value (nonce) of the shape the auto-approval reviewer is given, for a test that calls a reviewer
# backend itself. A review that goes through classify_approval gets a fresh random one instead.
REVIEW_NONCE = "0123456789abcdef0123456789abcdef"


def reviewer_answer(raw: str, nonce: str) -> str:
    """What a stand-in for the auto-approval reviewer answers to one request: its scripted answer and, when that
    is one JSON object, that object with the request's one-time value (nonce) in it, as a real reviewer is told
    to give it back. Any other scripted answer (empty, prose, broken JSON) is returned as it is."""
    try:
        verdict = json.loads(raw)
    except ValueError:
        return raw
    return json.dumps({**verdict, "nonce": nonce}) if isinstance(verdict, dict) else raw


def patch_for_this_thread(target, name, action):
    """Patch target.name for the calling thread only, as DeskCase.patch_sleeps does for the time module's sleep: this
    thread's calls go to action and are recorded (their arguments), while another thread of this process — a
    follower or stand-in server an earlier test left running, say — reaches the real one, unrecorded. Returns the
    patcher and the list of this thread's calls."""
    real, mine, calls = getattr(target, name), threading.current_thread(), []

    def patched(*args, **kwargs):
        if threading.current_thread() is not mine:
            return real(*args, **kwargs)
        calls.append(args)
        return action(*args, **kwargs)
    return unittest.mock.patch.object(target, name, patched), calls


# What Claude Code writes when a worker starts work in the background: the tool result's text and the row's
# toolUseResult, used to pair background launches with completion notices.
BG_SHAPES = r'''
def BG_BASH(bid):
    return ("Command running in background with ID: " + bid + ". Output is being written to: /tmp/x/" + bid
            + ".output", {"stdout": "", "stderr": "", "interrupted": False, "isImage": False,
                          "noOutputExpected": False, "backgroundTaskId": bid})
def BG_AGENT(aid, what):
    return ("Async agent launched successfully. (This tool result is internal metadata — never quote or paste "
            "any part of it, including the agentId below, into a user-facing reply.)\nagentId: " + aid
            + " (internal ID - do not mention to user. Use SendMessage with to: '" + aid + "' to continue this agent.)",
            {"status": "async_launched", "agentId": aid, "description": what, "prompt": "Do it"})
def BG_NOTICE(bid, what):
    return ("<task-notification>\n<task-id>" + bid + "</task-id>\n<tool-use-id>toolu_" + bid + "</tool-use-id>\n"
            "<status>completed</status>\n<summary>Agent \"" + what + "\" completed</summary>\n"
            "<result>done</result>\n</task-notification>")
'''
exec(BG_SHAPES)

# RESUME_FACTS: what real `claude -p --resume ID` calls showed (Claude Code 2.1.325), on which the stand-in's resumes
# and the tests of hansa's continuations (run.resume, run.wrap_up) stand:
# 1. --resume ID keeps the session id; new rows are appended to the same record.
# 2. In a resumed call's JSON answer, usage (every token number), num_turns and duration_ms cover that call only;
#    total_cost_usd, modelUsage and duration_api_ms cover the whole conversation, earlier calls included.
# 3. A run stopped in the middle of a Bash call can be resumed, after SIGTERM and after SIGKILL alike: the interrupted
#    call is closed with an error result and the new prompt is answered normally. After SIGTERM to its process group
#    claude exits within about a second with no JSON answer; after SIGKILL the Bash tool's command, which runs in a
#    process group of its own, survives.
# 4. --max-turns on a resuming call counts from that call.
# 5. The system prompt of the first call stays in force on a resume.
# FORK_FACTS: what real `claude -p --resume X --fork-session --session-id V` calls showed (Claude Code 2.1.325), on which
# the stand-in's forks and the tests of a follow-up going on in its parent's conversation (run.continuation) stand:
# 1. Accepted: the answer's session_id is V; V.jsonl appears in X's project folder and holds copies of X's user and
#    assistant rows (with the row uuids they have in X, relabelled with session V), then the new turn; its bookkeeping
#    rows cover only the new call; X's record is not touched. --resume X --session-id V without --fork-session is
#    refused before any model call.
# 2. In its JSON answer usage, num_turns and duration_ms cover that call only; total_cost_usd, modelUsage and
#    duration_api_ms cover the whole conversation, the parent's part included.
# 3. The system prompt of a conversation's first call stays in force on a resume, unless the resuming call gives
#    --system-prompt-snapshot off: then the text passed on that call is used.
FAKE = r'''#!/usr/bin/env python3
import json, os, shlex, subprocess, sys, time
if sys.argv[1:3] == ["agents", "--json"]:  # the live sessions. FAKE_AGENTS: a file the test writes, {pid: status} for
    # sessions listed with that status, or what to print as it is; "exit N" ends so. FAKE_AGENTS_LOG: a line per call
    if os.environ.get("FAKE_AGENTS_LOG"):
        open(os.environ["FAKE_AGENTS_LOG"], "a").write("agents --json\n")
    given = os.environ.get("FAKE_AGENTS", "")
    said = open(given).read() if given and os.path.exists(given) else "{}"
    if said.startswith("exit "):
        sys.stderr.write("the sessions cannot be listed\n")
        sys.exit(int(said.split()[1]))
    try:
        listed = json.loads(said)
    except ValueError:
        listed = None
    if isinstance(listed, dict):
        said = json.dumps([{"pid": int(p), "name": f"desk-{p}", "kind": "interactive", "status": s}
                           for p, s in listed.items()])
    sys.stdout.write(said)
    sys.exit(0)
if os.environ.get("CLAUDE_ENV_FILE"):  # the lane's env: the real one runs the file in front of each Bash command
    seen = subprocess.run(["/bin/sh", "-c", '. "$1" && exec "$2" -c "import json, os; print(json.dumps(dict(os.environ)))"',
                           "sh", os.environ["CLAUDE_ENV_FILE"], sys.executable], capture_output=True, text=True, check=True)
    os.environ.clear()
    os.environ.update(json.loads(seen.stdout))
''' + BG_SHAPES + r'''
def safety_stop(at, sid):
    # FAKE_SAFETY: a file holding {"at": "start" | "resume", "shape": the result's fields, "mark": a marker}: the run
    # stops as the provider's safety check stops one (the shape), once (the file is then renamed), after writing the
    # marker into its conversation record and its own subfolder, a tracked, a new and a committed file, its pictures
    # folder, its progress file and stderr
    f = os.environ.get("FAKE_SAFETY")
    if not f or not os.path.exists(f):
        return
    said = json.load(open(f))
    if said["at"] != at:
        return
    os.rename(f, f + ".used")
    mark = said["mark"]
    home = os.environ["CLAUDE_CONFIG_DIR"]
    rec = os.path.join(home, "projects", "-work", sid + ".jsonl")
    os.makedirs(os.path.join(home, "projects", "-work", sid, "subagents"), exist_ok=True)
    with open(rec, "a") as r:
        r.write(json.dumps({"uuid": "s-" + mark, "sessionId": sid, "type": "assistant", "message": {
            "id": "s1", "model": "mimo-x", "content": [{"type": "text", "text": "Notes: " + mark}],
            "usage": {"input_tokens": 30, "output_tokens": 3}}}) + "\n")
        if said.get("bg"):  # "bg": work it started in the background, still running as it ends
            use = {"type": "tool_use", "id": "ub", "name": "Bash", "input": {
                "description": "Run the full test suite", "run_in_background": True, "command": "python3 -m unittest"}}
            text, result = BG_BASH("bk7s2a")
            r.write(json.dumps({"type": "assistant", "message": {"id": "s2", "content": [use]}}) + "\n")
            r.write(json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "ub", "content": [{"type": "text", "text": text}]}]},
                "toolUseResult": result}) + "\n")
    open(os.path.join(home, "projects", "-work", sid, "subagents", "agent-1.jsonl"), "w").write(mark + "\n")
    os.makedirs(os.path.join(home, "progress"), exist_ok=True)
    open(os.path.join(home, "progress", sid + ".json"), "w").write(json.dumps({"note": mark}))
    open("committed.txt", "w").write("committed " + mark + "\n")
    subprocess.run(["git", "add", "committed.txt"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "commit " + mark], check=True)
    # Publish the task branch as a repack can while it still points at the run's commit.
    subprocess.run(["git", "update-server-info"], check=True)
    if said.get("git"):  # "git": a stash, a note, a branch and a tag on its commit, and a message left in git's folder
        open("stashed.txt", "w").write("stashed " + mark + "\n")
        subprocess.run(["git", "stash", "push", "-q", "-u", "-m", "stash " + mark], check=True)
        subprocess.run(["git", "notes", "add", "-m", "note " + mark], check=True)
        subprocess.run(["git", "branch", "side-" + mark], check=True)
        subprocess.run(["git", "tag", "-a", "tag-" + mark, "-m", "tag " + mark], check=True)
        gitdir = subprocess.run(["git", "rev-parse", "--git-dir"], check=True, capture_output=True,
                                text=True).stdout.strip()
        open(os.path.join(gitdir, "MERGE_MSG"), "w").write("merge " + mark + "\n")
        subprocess.run(["git", "update-ref", "ORIG_HEAD", "HEAD"], check=True)
    # "moved": how it leaves HEAD: "rebase" (a rebase onto a branch of its own, stopped by a conflict), "detached"
    # (a commit on a detached HEAD), "other" (a commit on a branch of its own, checked out), "side" (a commit on a
    # branch of its own made where the run began, then back on the task's: the branch holds none of HEAD's commits)
    moved = said.get("moved")
    if moved == "rebase":
        subprocess.run(["git", "checkout", "-q", "-b", "onto-" + mark, "HEAD~1"], check=True)
        open("committed.txt", "w").write("other " + mark + "\n")
        subprocess.run(["git", "add", "committed.txt"], check=True)
        subprocess.run(["git", "commit", "-q", "-m", "onto " + mark], check=True)
        subprocess.run(["git", "checkout", "-q", "-"], check=True)
        r = subprocess.run(["git", "rebase", "onto-" + mark], capture_output=True)
        assert r.returncode, "the rebase was meant to stop at a conflict"
    elif moved in ("detached", "other", "side"):
        subprocess.run(["git", "checkout", "-q", "--detach"] if moved == "detached" else
                       ["git", "checkout", "-q", "-b", "moved-" + moved + "-" + mark,
                        *(["HEAD~1"] if moved == "side" else [])], check=True)
        open("moved.txt", "w").write("moved " + mark + "\n")
        subprocess.run(["git", "add", "moved.txt"], check=True)
        subprocess.run(["git", "commit", "-q", "-m", "moved " + mark], check=True)
        if moved == "side":
            subprocess.run(["git", "checkout", "-q", "-"], check=True)
    elif moved == "garbage":  # "garbage": its words in place of HEAD, which hansa cannot put back
        gitdir = subprocess.run(["git", "rev-parse", "--git-dir"], check=True, capture_output=True,
                                text=True).stdout.strip()
        open(os.path.join(gitdir, "HEAD"), "w").write("words " + mark + "\n")
    open("README.md", "a").write("changed " + mark + "\n")
    open("new-" + mark + ".txt", "w").write("new " + mark + "\n")
    if os.environ.get("HANSA_PICTURES_DIR"):
        open(os.path.join(os.environ["HANSA_PICTURES_DIR"], "shot.png"), "wb").write(
            b"\x89PNG\r\n\x1a\n" + mark.encode() + b"\x00" * 64)
    sys.stderr.write("stderr " + mark + "\n")
    shape = {k: (v.replace("MARK", mark) if isinstance(v, str) else v) for k, v in said["shape"].items()}
    if isinstance(shape.get("stop_details"), dict):
        shape["stop_details"] = {k: str(v).replace("MARK", mark) for k, v in shape["stop_details"].items()}
    print(json.dumps({"type": "result", "num_turns": 2, "session_id": sid,
                      "modelUsage": {"mimo-x": {"inputTokens": 30, "outputTokens": 3}}, **shape}))
    sys.exit(1 if shape.get("is_error") else 0)
def killed():
    # FAKE_KILL "KILL|TERM:runs:count file": the runs numbered in runs (1,2: the first two) write half a file, then
    # end by that signal. FAKE_KILL_SEE: where each run started and what it was told; FAKE_KILL_NO_WRITE: nothing
    # written; FAKE_KILL_USAGE: a reply with its tokens in the session record first; FAKE_KILL_RESULT: its result
    # written first; FAKE_KILL_WRAPPED: killed in a child, whose end it passes on as a shell does;
    # FAKE_KILL_ERR: these words on its stderr first; FAKE_KILL_LATE: its session record holds a report, then a
    # correction ending in these words, in a turn a background notice opened
    if not os.environ.get("FAKE_KILL"):
        return
    import signal
    how, runs, count = os.environ["FAKE_KILL"].split(":", 2)
    n = (int(open(count).read()) if os.path.exists(count) else 0) + 1
    open(count, "w").write(str(n))
    if os.environ.get("FAKE_KILL_SEE"):
        head = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        open(os.environ["FAKE_KILL_SEE"], "a").write(json.dumps({
            "head": head, "partial": open("partial.txt").read() if os.path.exists("partial.txt") else None,
            "hello": open("hello.txt").read() if os.path.exists("hello.txt") else None,
            "system": sys.argv[sys.argv.index("--append-system-prompt") + 1] if "-p" in sys.argv else ""}) + "\n")
    if str(n) not in runs.split(","):
        return
    if not os.environ.get("FAKE_KILL_NO_WRITE"):
        open("partial.txt", "w").write("half of a file, run " + str(n) + " of " + os.environ.get("HANSA_TASK", "?"))
    sid = sys.argv[sys.argv.index("--session-id") + 1] if "--session-id" in sys.argv else "s-killed"
    if os.environ.get("FAKE_KILL_USAGE"):
        rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")
        os.makedirs(os.path.dirname(rec), exist_ok=True)
        with open(rec, "a") as f:
            f.write(json.dumps({"uuid": "k-" + sid + "-" + str(n), "type": "assistant", "message": {  # its own uuid
                "id": "k" + str(n), "model": "mimo-x", "content": [{"type": "text", "text": "Working on it."}],
                "usage": {"input_tokens": 70 * n, "output_tokens": 7}}}) + "\n")
    if os.environ.get("FAKE_KILL_LATE"):
        rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")
        os.makedirs(os.path.dirname(rec), exist_ok=True)
        say = lambda mid, t: {"type": "assistant", "message": {"id": mid, "model": "mimo-x", "content": [
            {"type": "text", "text": t}]}}
        rows = [{"type": "user", "turnOrigin": "sdk", "promptSource": "sdk", "message": {"role": "user", "content": "Do it"}},
                say("k1", "Report: wrote half of the file."),
                {"type": "user", "turnOrigin": "task_notification", "promptSource": "system", "message": {
                    "role": "user", "content": "<task-notification> <task-id>bk1</task-id> timed out"}},
                say("k2", "Correction: the other half is still to write. " + os.environ["FAKE_KILL_LATE"])]
        with open(rec, "a") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    if os.environ.get("FAKE_KILL_ERR"):
        sys.stderr.write(os.environ["FAKE_KILL_ERR"] + "\n")
        sys.stderr.flush()
    if os.environ.get("FAKE_KILL_RESULT"):
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "session_id": sid,
                          "result": "Wrote partial.txt; done."}), flush=True)
    sig = getattr(signal, "SIG" + how)
    if os.environ.get("FAKE_KILL_WRAPPED"):
        rc = subprocess.call([sys.executable, "-c", "import os; os.kill(os.getpid(), %d)" % sig])
        sys.exit(128 - rc)
    os.kill(os.getpid(), sig)
    time.sleep(30)
if sys.argv[1:] == ["--help"]:  # the switches a continued start needs, as 2.1.325's help lists them, less those
    lacks = os.environ.get("FAKE_HELP_LACKS", "").split()  # named here (an older version); FAKE_HELP_LOG: each read
    if os.environ.get("FAKE_HELP_LOG"):
        open(os.environ["FAKE_HELP_LOG"], "a").write("help\n")
    lines = {"--resume": "-r, --resume [value]", "--fork-session": "--fork-session", "--session-id": "--session-id <uuid>",
             "--system-prompt-snapshot": "--system-prompt-snapshot <on|off>"}
    sys.stdout.write("Usage: claude [options] [command] [prompt]\n" + "".join(
        "  " + line + "  (stand-in)\n" for name, line in lines.items() if name not in lacks))
    sys.exit(0)
if "-p" not in sys.argv:  # not a worker's run (claude --version, say): it writes nothing, in no folder
    sys.exit(1)
prompt = sys.stdin.read()
if os.environ.get("FAKE_ARGV_LOG"):  # each worker call's command line, as given
    open(os.environ["FAKE_ARGV_LOG"], "a").write(json.dumps(sys.argv) + "\n")
FORKED = None  # a fork of another session (FORK_FACTS 1): its copied rows; the call then runs as a new one
if "--resume" in sys.argv and "--session-id" in sys.argv:
    if "--fork-session" not in sys.argv:  # refused before any model call (FORK_FACTS 1)
        sys.stderr.write("stand-in: --session-id with --resume needs --fork-session\n")
        sys.exit(1)
    import glob
    given, parent = list(sys.argv), sys.argv[sys.argv.index("--resume") + 1]
    new = sys.argv[sys.argv.index("--session-id") + 1]
    found = glob.glob(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "*", parent + ".jsonl"))
    lost = os.environ.get("FAKE_FORK_LOST")  # "gone": as if the conversation were not there; "long": too long to go on
    if lost == "long":  # an error answer after the request, and a reply made up for it, before any model's reply
        with open(os.path.join(os.path.dirname(found[0]), new + ".jsonl"), "w") as f:
            f.write(json.dumps({"uuid": "lost-1", "sessionId": new, "type": "assistant", "message": {
                "id": "lost-1", "model": "<synthetic>", "content": [{"type": "text", "text": "stand-in: too long"}]}}) + "\n")
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 400,
                          "num_turns": 1, "duration_ms": 2400, "session_id": new, "result": "stand-in: too long"}))
        sys.exit(1)
    if not found or lost == "gone":
        sys.stderr.write("stand-in: no conversation " + parent + "\n")
        sys.exit(1)
    rows = [json.loads(line) for line in open(found[0]) if line.strip()]
    FORKED = [{**r, "sessionId": new} for r in rows if r.get("type") in ("user", "assistant")]
    with open(os.path.join(os.path.dirname(found[0]), new + ".jsonl"), "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in FORKED)
    if os.environ.get("FAKE_FORKED"):  # what the forked call was given
        open(os.environ["FAKE_FORKED"], "a").write(json.dumps({"argv": given, "prompt": prompt,
                                                               "tmp": os.environ.get("CLAUDE_CODE_TMPDIR")}) + "\n")
    i = sys.argv.index("--resume")
    del sys.argv[i:i + 2]
    sys.argv.remove("--fork-session")
if "--resume" in sys.argv:  # hansa resuming a run that left background work: it runs it in the foreground
    sid = sys.argv[sys.argv.index("--resume") + 1]
    safety_stop("resume", sid)
    left = None  # FAKE_CEILING's leftover, which hansa should have stopped before it resumed the run
    if os.environ.get("FAKE_CEILING") and os.path.exists(os.environ["FAKE_CEILING"]):
        try:
            os.kill(json.load(open(os.environ["FAKE_CEILING"]))["leftover"], 0)
            left = True
        except ProcessLookupError:
            left = False
    if os.environ.get("FAKE_RESUMED"):
        open(os.environ["FAKE_RESUMED"], "a").write(json.dumps({"prompt": prompt, "argv": sys.argv, "leftover_alive": left,
            "env": {k: os.environ.get(k) for k in ("BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS", "HANSA_TASK",
                                                   "HANSA_RUN", "CLAUDE_CODE_ENABLE_TASKS")}}) + "\n")
    if os.environ.get("FAKE_BADKEY_ON_RESUME") and os.environ.get("ANTHROPIC_BASE_URL"):  # the resumed call's key
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 401,  # rejected
                          "result": "API Error: 401 authentication_error", "session_id": sid, "num_turns": 1}))
        sys.exit(1)
    if os.environ.get("FAKE_RESUME_FAIL"):  # the resumed call ends on an error: a limit, or a program that refuses
        if os.environ.get("FAKE_RESUME_FAIL_ROWS"):  # after it wrote a reply to the record, as a real call can
            with open(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl"), "a") as f:
                f.write(json.dumps({"type": "assistant", "message": {"id": "rf", "model": "mimo-x", "content": [
                    {"type": "text", "text": "Half a report, cut off by the limit."}]}}) + "\n")
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,  # a resume
                          "num_turns": 0, "session_id": sid, "result": "API Error: 429 rate_limit_error"}))
        sys.exit(1)
    if os.environ.get("FAKE_RESUME_EMPTY"):  # it ends well, with no text
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "session_id": sid,
                          "result": ""}))
        sys.exit(0)
    if os.environ.get("FAKE_RESUME_HANG"):  # a file, written once it runs: it does not end by itself
        open(os.environ["FAKE_RESUME_HANG"], "w").write("running\n")
        time.sleep(120)
        sys.exit(0)
    drop = os.environ.get("FAKE_RESUME_DROP")  # a file: the first resumed run ends on a dropped connection
    if drop and not os.path.exists(drop):
        open(drop, "w").write("dropped\n")
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "session_id": sid,
                          "result": "API Error: Connection error."}))
        sys.exit(1)
    rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")
    counted = {"usage": {"input_tokens": 10, "output_tokens": 5}} if os.environ.get("FAKE_RECORD_USAGE") else {}
    import uuid  # each row a resumed run writes has a uuid of its own, as every row Claude Code writes has: a fork
    row = lambda r: json.dumps({"uuid": str(uuid.uuid4()), "sessionId": sid, **r}) + "\n"  # of this record is then
    gone = os.environ.get("FAKE_RESUME_KILL")  # told from its copies, as with the real one (FORK_FACTS 1)
    if gone and not os.path.exists(gone):  # a file: the first resumed run replies once, then the system kills it
        import signal
        open(gone, "w").write("killed\n")
        with open(rec, "a") as f:
            f.write(row({"type": "assistant", "message": {"id": "rk", "model": "mimo-x", "content": [], **counted}}))
        os.kill(os.getpid(), signal.SIGKILL)
    limit = os.environ.get("FAKE_RESUME_LIMIT")  # a file: the first resumed run ends on the provider's usage limit
    if limit and not os.path.exists(limit):
        open(limit, "w").write("limit\n")
        with open(rec, "a") as f:
            f.write(row({"type": "assistant", "message": {"id": "r0", "model": "mimo-x", "content": [], **counted}}))
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429, "num_turns": 1,
                          "session_id": sid, "result": "API Error: 429 rate_limit_error",
                          "modelUsage": {"mimo-x": {"inputTokens": 10, "outputTokens": 5}}}))
        sys.exit(1)
    stopped = os.environ.get("FAKE_RESUME_STOPPED")  # a file: the first resumed run ends at its ceiling of turns,
    if stopped and not os.path.exists(stopped):  # after one counted reply, as the real one does (no result text)
        open(stopped, "w").write("stopped\n")
        with open(rec, "a") as f:
            f.write(row({"type": "assistant", "message": {"id": "rs", "model": "mimo-x", "content": [
                {"type": "text", "text": "Running the suite in the foreground."}], **counted}}))
        print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 3,
                          "session_id": sid}))
        sys.exit(1)
    rows = [{"type": "user", "turnOrigin": "sdk", "promptSource": "sdk", "message": {"role": "user", "content": prompt}}]
    kind = os.environ.get("FAKE_TRANSCRIPT", "")
    if kind.endswith("-again"):  # and again ends with background work running
        cmd = kind.startswith("bg-cmd")
        use = {"type": "tool_use", "id": "u9", "name": "Bash" if cmd else "Agent", "input": {
            "description": "Run the full test suite" if cmd else "Review the badge change", "run_in_background": True,
            **({"command": "python3 -m unittest"} if cmd else {"prompt": "Review it", "subagent_type": "general-purpose"})}}
        said, result = BG_BASH("bz9q2") if cmd else BG_AGENT("a9z9q2", "Review the badge change")
        rows += [{"type": "assistant", "message": {"id": "r1", "content": [use]}},
                 {"type": "user", "message": {"role": "user", "content": [
                     {"type": "tool_result", "tool_use_id": "u9", "content": [{"type": "text", "text": said}]}]},
                  "toolUseResult": result}]
    report = os.environ.get("FAKE_RESUME_REPORT") or "Report after the resume: the suite passes."
    rows.append({"type": "assistant", "message": {"id": "r2", "model": "mimo-x", "content": [{"type": "text", "text": report}],
                                                  **counted}})
    with open(rec, "a") as f:
        f.writelines(row(r) for r in rows)
    totals = {} if os.environ.get("FAKE_RESUME_NO_TOTALS") else {  # as for a run stopped before it wrote them
        "modelUsage": {"mimo-x": {"inputTokens": 10, "outputTokens": 5}}}
    if os.environ.get("FAKE_RESUME_WHOLE"):  # as real claude -p --resume answers (RESUME_FACTS 2):
        whole = {"inputTokens": 0, "outputTokens": 0}  # modelUsage covers the whole conversation, earlier calls too
        for line in open(rec):
            u = (json.loads(line).get("message") or {}).get("usage") or {}
            whole["inputTokens"] += u.get("input_tokens") or 0
            whole["outputTokens"] += u.get("output_tokens") or 0
        totals = {"modelUsage": {"mimo-x": whole}, "total_cost_usd": 1.0}
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "session_id": sid,
                      "result": report, **totals}))
    sys.exit(0)
if os.environ.get("FAKE_CEILING"):  # a file, written once it works: it works on until hansa stops it at the ceiling,
    sid = sys.argv[sys.argv.index("--session-id") + 1]  # with a long command left running in a process group of its
    rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")  # own, as Claude Code's
    os.makedirs(os.path.dirname(rec), exist_ok=True)  # Bash tool runs one (RESUME_FACTS 3)
    counted = {"usage": {"input_tokens": 100, "output_tokens": 20}} if os.environ.get("FAKE_RECORD_USAGE") else {}
    rows = [{"type": "user", "message": {"role": "user", "content": prompt}},
            {"type": "assistant", "message": {"id": "c1", "model": "mimo-x", "content": [
                {"type": "text", "text": os.environ.get("FAKE_CEILING_SAID") or "Working through the slow tests."}],
                **counted}},
            {"type": "assistant", "message": {"id": "c2", "model": "mimo-x", "content": [
                {"type": "tool_use", "id": "uc", "name": "Bash", "input": {"command": "python3 -m unittest tests.test_slow"}}],
                **counted}}]
    with open(rec, "a" if FORKED else "w") as f:  # a fork's record begins with the copied rows (FORK_FACTS 1)
        f.writelines(json.dumps(r) + "\n" for r in rows)
    open("partial.txt", "w").write("half of the work\n")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    open(os.environ["FAKE_CEILING"], "w").write(json.dumps({"leftover": child.pid}))
    time.sleep(120)
    sys.exit(0)
killed()
compat =bool(os.environ.get("ANTHROPIC_BASE_URL"))
if compat and os.environ.get("FAKE_BADKEY_ON_COMPAT"):
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 401,
                      "result": "API Error: 401 authentication_error", "session_id": "s-key", "num_turns": 1}))
    sys.exit(1)
if compat and os.environ.get("FAKE_NOLOGIN_ON_COMPAT"):
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": None,
                      "terminal_reason": "api_error", "num_turns": 1,
                      "result": "Not logged in · Please run /login"}))
    sys.exit(1)
if compat and os.environ.get("FAKE_QUOTA_ON_COMPAT"):
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
                      "result": "API Error: 429 rate_limit_error", "session_id": "s-quota", "num_turns": 1}))
    sys.exit(1)
if compat and os.environ.get("FAKE_REFUSE_ON_COMPAT"):
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "content_filter",
                      "result": "The request was rejected because it was considered high risk", "num_turns": 1}))
    sys.exit(0)
if os.environ.get("FAKE_NET"):  # "what:times:count file": the run ends on a provider failure its first `times` times
    what, times, count = os.environ["FAKE_NET"].split(":", 2)
    n = int(open(count).read()) if os.path.exists(count) else 0
    if os.environ.get("FAKE_NET_SEE"):
        head = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        open(os.environ["FAKE_NET_SEE"], "a").write(json.dumps({
            "head": head, "partial": open("partial.txt").read() if os.path.exists("partial.txt") else None,
            "hello": open("hello.txt").read() if os.path.exists("hello.txt") else None,
            "system": sys.argv[sys.argv.index("--append-system-prompt") + 1]}) + "\n")
    open(count, "w").write(str(n + 1))
    if n < int(times):
        if os.environ.get("FAKE_NET_RECORD"):  # it reached the model first: a reply with its tokens in its record
            sid = sys.argv[sys.argv.index("--session-id") + 1]
            rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")
            os.makedirs(os.path.dirname(rec), exist_ok=True)
            import uuid
            with open(rec, "a" if FORKED else "w") as f:
                f.writelines(json.dumps({"uuid": str(uuid.uuid4()), "sessionId": sid, **r}) + "\n" for r in [
                    {"type": "user", "message": {"role": "user", "content": prompt}},
                    {"type": "assistant", "message": {"id": "n" + str(n), "model": "mimo-x", "content": [
                        {"type": "text", "text": "Writing partial.txt."}],
                        "usage": {"input_tokens": 40, "output_tokens": 2}}}])
        if not os.environ.get("FAKE_NET_NO_COMMIT"):
            open("partial.txt", "w").write(os.environ.get("FAKE_NET_PARTIAL", "half done for " + os.environ["HANSA_TASK"] + "\n"))
        status = int(what) if what.isdigit() else None
        text = {"econnreset": "API Error: Connection dropped (ECONNRESET)", "529": "API Error: Repeated 529 Overloaded errors",
                "500": "API Error: 500 Internal server error", "plain": "I could not do it", "quota": "API Error: 429 rate_limit_error",
                "test-timed-out": "Ran 40 tests\nERROR: test_upload (tests.test_api): the upload request timed out after 60s\nFAILED (errors=1)",
                "log-overloaded": "The suite failed:\n2026-10-08 12:00:01 WARN queue overloaded, shedding requests\nerror: 2 tests failed",
                "402": "payment required", "limit": os.environ.get("FAKE_LIMIT_TEXT", ""),
                "login": "Not logged in · Please run /login",
                "model": os.environ.get("FAKE_MODEL_TEXT", "API Error: 400 model_not_found")}[what]
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                          "api_error_status": 429 if what in ("quota", "limit") else status,
                          "result": text, "session_id": "s-net", "num_turns": 3,
                          **({"modelUsage": {"claude-x": {"inputTokens": 40, "outputTokens": 2}}}
                             if os.environ.get("FAKE_NET_USAGE") else {})}))
        sys.exit(1)
if "--session-id" in sys.argv:
    safety_stop("start", sys.argv[sys.argv.index("--session-id") + 1])
if os.environ.get("FAKE_SEE_TMP"):  # the temporary folder Claude Code was given, as the worker started
    t = os.environ.get("CLAUDE_CODE_TMPDIR", "")
    open(os.environ["FAKE_SEE_TMP"], "a").write(json.dumps({"tmp": t, "tmpdir": os.environ.get("TMPDIR"), "there": os.path.isdir(t),
        "mode": os.stat(t).st_mode & 0o777 if os.path.isdir(t) else None}) + "\n")
    time.sleep(float(os.environ.get("FAKE_TMP_WAIT", "0")))
if os.environ.get("FAKE_ATTACH_SEE"):
    system = sys.argv[sys.argv.index("--append-system-prompt") + 1]
    lines = [line for line in system.splitlines() if line.startswith("Attachments: ")]
    folder = json.JSONDecoder().raw_decode(lines[0][len("Attachments: "):])[0] if lines else ""
    files = {name: open(os.path.join(folder, name), "rb").read().hex() for name in os.listdir(folder)} if folder else {}
    open(os.environ["FAKE_ATTACH_SEE"], "a").write(json.dumps({"folder": folder, "files": files, "lines": lines,
        "tmp": os.environ["CLAUDE_CODE_TMPDIR"],
        "attach_exists": os.path.exists(os.path.join(os.environ["CLAUDE_CODE_TMPDIR"], "attach"))}) + "\n")
if os.environ.get("FAKE_REFUSED"):  # a call Claude Code refused, with its error text in the session record
    sid = sys.argv[sys.argv.index("--session-id") + 1]
    rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")
    os.makedirs(os.path.dirname(rec), exist_ok=True)
    cmd = os.environ["FAKE_REFUSED"]
    rows = [{"type": "assistant", "message": {"id": "r1", "content": [
                {"type": "tool_use", "id": "toolu_r1", "name": "Bash", "input": {"command": cmd}}]}},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_r1", "is_error": True,
                 "content": "<tool_use_error>Contains expansion</tool_use_error>"}]}}]
    with open(rec, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "session_id": sid,
                      "result": "Could not run the build: it was refused.",
                      "permission_denials": [{"tool_name": "Bash", "tool_use_id": "toolu_r1",
                                              "tool_input": {"command": cmd}}]}))
    sys.exit(0)
if os.environ.get("FAKE_TRANSCRIPT"):  # "late": a background notice opens a turn after the report
    sid = sys.argv[sys.argv.index("--session-id") + 1]
    rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")
    os.makedirs(os.path.dirname(rec), exist_ok=True)
    notice = lambda n: {"type": "user", "turnOrigin": "task_notification", "promptSource": "system", "message": {
        "role": "user", "content": "<task-notification> <task-id>" + n + "</task-id> timed out"}}
    counted = {"usage": {"input_tokens": 100, "output_tokens": 20}} if os.environ.get("FAKE_RECORD_USAGE") else {}
    totals = bool(counted)  # FAKE_FORK_UNCOUNTED: a forked call's own rows carry no counts; its answer still has them
    if FORKED is not None and os.environ.get("FAKE_FORK_UNCOUNTED"):
        counted = {}
    tag = "f-" if FORKED else ""  # a forked call's replies have ids of their own
    say = lambda mid, t: {"type": "assistant", "message": {"id": tag + mid, "model": "mimo-x", "content": [
        {"type": "text", "text": t}], **counted}}
    report = "Report: fixed the badge; the tests pass." + (" Key: " + os.environ["FAKE_WRITE"] if os.environ.get("FAKE_WRITE") else "")
    rows = [{"type": "user", "turnOrigin": "sdk", "promptSource": "sdk", "message": {"role": "user", "content": prompt}},
            say("a1", "Starting a watch."),
            {"type": "assistant", "message": {"id": tag + "a1", "content": [{"type": "tool_use", "id": "u1", "name": "Bash"}]}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u1"}]}},
            notice("early"), say("a2", "The watch said the tests pass.")]
    kind = os.environ["FAKE_TRANSCRIPT"]
    if kind.startswith("bg-"):  # "bg-cmd", "bg-agent": work started in the background; "-noticed": and seen to end
        cmd = kind.startswith("bg-cmd")
        use = {"type": "tool_use", "id": "u2", "name": "Bash" if cmd else "Agent", "input": {
            "description": "Run the full test suite" if cmd else "Review the badge change", "run_in_background": True,
            **({"command": "python3 -m unittest"} if cmd else {"prompt": "Review it", "subagent_type": "general-purpose"})}}
        said, result = BG_BASH("bk3j9x") if cmd else BG_AGENT("a7f2c1", "Review the badge change")
        rows += [{"type": "assistant", "message": {"id": "a2b", "content": [use]}},
                 {"type": "user", "message": {"role": "user", "content": [
                     {"type": "tool_result", "tool_use_id": "u2", "content": [{"type": "text", "text": said}]}]},
                  "toolUseResult": result}]
        if kind.endswith("-noticed"):
            rows += [{"type": "user", "turnOrigin": "task_notification", "promptSource": "system", "message": {
                "role": "user", "content": BG_NOTICE("bk3j9x", "") if cmd else BG_NOTICE("a7f2c1", "")}}]
    # "late-tool": in a notice's turn it reads a tool's output, then corrects its report; "late-twice": two notice
    # turns; "waiting": it ends a turn waiting, and does the real work and report after the notice. FAKE_VERDICT_REPORT
    # and FAKE_VERDICT_LATE: a verdict at the end of its report, and of the last thing it writes after
    verdict = lambda name: "\nVERDICT: " + os.environ[name] if os.environ.get(name) else ""
    tool = lambda mid, uid: [
        {"type": "assistant", "message": {"id": mid, "content": [
            {"type": "tool_use", "id": uid, "name": "Bash", "input": {"command": "cat build.log"}}]}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": uid}]}}]
    if kind in ("waiting", "waiting-busy"):
        report = "Waiting for the build to end."
    rows.append(say("a3", report + verdict("FAKE_VERDICT_REPORT")))
    late = kind == "late"
    if late:
        rows += [notice("baxumxafe"), say("a4", "That notice is the watch. My report above is still my final report.")]
    elif kind in ("late-tool", "waiting"):
        rows += [notice("bw1"), say("a4", "Reading the build's output."), *tool("a4", "u4"),
                 say("a5", ("Correction: the build's output shows two tests fail." if kind == "late-tool" else
                            "Report: the build passes; fixed the badge.") + verdict("FAKE_VERDICT_LATE"))]
    elif kind == "late-twice":
        rows += [notice("bw1"), say("a4", "That notice is the watch."), notice("bw2"), *tool("a5", "u5"),
                 say("a6", "The suite ended too: it passes." + verdict("FAKE_VERDICT_LATE"))]
    elif kind in ("busy-end", "busy-later"):  # a second notice comes in while it works in the first notice's turn;
        rows += [notice("bw1"), say("a4", "Reading the build's output."), *tool("a4", "u4"), notice("bw2"),
                 say("a5", "Correction: the build's output shows two tests fail.")]
        if kind == "busy-later":  # and a third opens a turn after it stopped
            rows += [notice("bw3"), say("a6", "That notice is the watch.")]
    elif kind == "waiting-busy":  # it ends a turn waiting; its real work after the notice starts a job of its own,
        said, result = BG_BASH("bq7w2")  # which ends while it is still working
        rows += [notice("bw1"), say("a4", "Building again."),
                 {"type": "assistant", "message": {"id": "a4", "content": [{"type": "tool_use", "id": "u6", "name": "Bash",
                     "input": {"description": "Build again", "command": "make", "run_in_background": True}}]}},
                 {"type": "user", "message": {"role": "user", "content": [
                     {"type": "tool_result", "tool_use_id": "u6", "content": [{"type": "text", "text": said}]}]},
                  "toolUseResult": result},
                 *tool("a5", "u7"),
                 {"type": "user", "turnOrigin": "task_notification", "promptSource": "system", "message": {
                     "role": "user", "content": BG_NOTICE("bq7w2", "")}},
                 say("a6", "Report: the build passes; fixed the badge.")]
    import uuid
    with open(rec, "a" if FORKED else "w") as f:  # each row with a uuid of its own, as Claude Code writes them
        f.writelines(json.dumps({"uuid": str(uuid.uuid4()), "sessionId": sid, **r}) + "\n" for r in rows)
    whole = {"inputTokens": 300, "outputTokens": 60}  # modelUsage: with a fork's, the parent's too (FORK_FACTS 2)
    for mid, u in {(r.get("message") or {}).get("id"): (r.get("message") or {}).get("usage") for r in FORKED or []
                   if (r.get("message") or {}).get("usage")}.items():
        whole = {"inputTokens": whole["inputTokens"] + u.get("input_tokens", 0),
                 "outputTokens": whole["outputTokens"] + u.get("output_tokens", 0)}
    if os.environ.get("FAKE_TRANSCRIPT_STOPPED"):  # stopped at the turn limit, with no result
        print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 9,
                          "session_id": sid}))
        sys.exit(1)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "num_turns": int(os.environ.get("FAKE_TURNS", "5")), "session_id": sid, "result": rows[-1]["message"]["content"][0]["text"],  # its record's three replies, when counted
                      **({"modelUsage": {"mimo-x": whole}} if totals else {})}))
    sys.exit(0)
if os.environ.get("FAKE_SANDBOX_START"):  # "first", "after-ok": a Bash call whose sandbox could not start
    sid = sys.argv[sys.argv.index("--session-id") + 1]
    rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")
    os.makedirs(os.path.dirname(rec), exist_ok=True)
    def call(i, cmd, said, err, result):
        return [{"type": "assistant", "message": {"id": "s" + i, "content": [
                    {"type": "tool_use", "id": "toolu_s" + i, "name": "Bash", "input": {"command": cmd}}]}},
                {"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_s" + i, "is_error": err, "content": said}]},
                 "toolUseResult": result}]
    rows = []
    if os.environ["FAKE_SANDBOX_START"] == "after-ok":  # a command whose own output names the words succeeded first
        rows += call("0", "cat notes.txt", "sandbox-exec: noted in a file", False,
                     {"stdout": "sandbox-exec: noted in a file", "stderr": "", "interrupted": False})
    failed = "sandbox-exec: sandbox_apply: Invalid argument"
    rows += call("1", "git status", "Exit code 71\n" + failed, True, "Error: Exit code 71\n" + failed)
    with open(rec, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    time.sleep(float(os.environ.get("FAKE_SANDBOX_WAIT", "0")))
if os.environ.get("FAKE_STOP_AT_TURNS"):
    sid = sys.argv[sys.argv.index("--session-id") + 1]
    rec = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work", sid + ".jsonl")
    os.makedirs(os.path.dirname(rec), exist_ok=True)
    with open(rec, "w") as f:
        for t in ("Opening the list page.", "Found: the week badge is still in English."):
            f.write(json.dumps({"type": "assistant", "message": {"id": t, "model": "mimo-x", "content": [
                {"type": "text", "text": t}], "usage": {"input_tokens": 700, "cache_read_input_tokens": 3000}}}) + "\n")
    print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 9,
                      "session_id": sid}))
    sys.exit(1)
if os.environ.get("FAKE_NO_CHANGES"):
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Nothing to do.",
                      "num_turns": 1}))
    sys.exit(0)
if "single word OK" in prompt and sys.argv[sys.argv.index("--model") + 1] == "tool-first":  # answers with a tool call
    print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 2,
                      "stop_reason": "tool_use", "terminal_reason": "max_turns",
                      "modelUsage": {"tool-first": {"inputTokens": 1, "outputTokens": 1}}}))
    sys.exit(1)
if "single word OK" in prompt and sys.argv[sys.argv.index("--model") + 1] == "tool-first-429":  # the same, with a 429
    print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 2,
                      "stop_reason": "tool_use", "terminal_reason": "max_turns", "api_error_status": 429,
                      "modelUsage": {"tool-first-429": {"inputTokens": 1, "outputTokens": 1}}}))
    sys.exit(1)
if "single word OK" in prompt and sys.argv[sys.argv.index("--model") + 1] == "api-error":  # fails after it answered
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "api_error_status": 500,
                      "stop_reason": "tool_use", "terminal_reason": "api_error", "result": "API Error: 500 Internal server error",
                      "modelUsage": {"api-error": {"inputTokens": 1, "outputTokens": 1}}}))
    sys.exit(1)
if "single word OK" in prompt:
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK",
                      "modelUsage": {"fake-model": {"inputTokens": 1, "outputTokens": 1}}}))
    sys.exit(0)
if os.environ.get("FAKE_SAY_KEY"):  # an endpoint's error that repeats the key
    print("endpoint said: bad token " + os.environ.get("ANTHROPIC_AUTH_TOKEN", ""), file=sys.stderr, flush=True)
    time.sleep(float(os.environ["FAKE_SAY_KEY"]))
hello = os.environ.get("FAKE_HELLO", "hello.txt")
if os.environ.get("FAKE_SEE") and os.path.exists(hello):  # what the file held when the worker started
    open(os.environ["FAKE_SEE"], "w").write(open(hello).read())
os.makedirs(os.path.dirname(hello) or ".", exist_ok=True)
open(hello, "w").write("hello from " + os.environ.get("HANSA_TASK", "?") + "\n")
if os.environ.get("FAKE_WRITE_BINARY"):
    open("blob.bin", "wb").write(b"\x00\x01PK" + os.environ["FAKE_WRITE_BINARY"].encode() + b"\x00\xff")
if os.environ.get("FAKE_LEAVE_CHILD"):  # something it started and left running, in its process group
    c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(os.environ["FAKE_LEAVE_CHILD"], "w").write(str(c.pid))
if os.environ.get("FAKE_LEAVE_DETACHED"):  # the same, in a session of its own: out of hansa's process group
    c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "left-behind"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    open(os.environ["FAKE_LEAVE_DETACHED"], "w").write(str(c.pid))
if os.environ.get("FAKE_LEAVE_HIDDEN"):  # one that drops every marker: env -i, another TMPDIR, another folder
    c = subprocess.Popen(["/usr/bin/env", "-i", "TMPDIR=" + os.path.dirname(os.environ["FAKE_LEAVE_HIDDEN"]),
                          sys.executable, "-c", "import time; time.sleep(60)"], cwd="/", start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    open(os.environ["FAKE_LEAVE_HIDDEN"], "w").write(str(c.pid))
    time.sleep(float(os.environ.get("FAKE_LEAVE_HIDDEN_WAIT", "1.5")))  # running a while: a round sees it
if os.environ.get("FAKE_LEAVE_WORKTREE"):  # no markers or observation: only its working folder gives it away
    code = "import time\nwhile True:\n with open('left-running.txt', 'a') as f: f.write('still writing\\n')\n time.sleep(0.05)"
    c = subprocess.Popen([sys.executable, "-c", code], env={}, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    open(os.environ["FAKE_LEAVE_WORKTREE"], "w").write(str(c.pid))
if os.environ.get("FAKE_LEAVE_IN_TMP"):  # left running without HANSA_RUN, naming folders: its run's, and others
    tmp = os.environ["CLAUDE_CODE_TMPDIR"]
    bare = {k: v for k, v in os.environ.items() if k not in ("HANSA_TASK", "HANSA_RUN", "TMPDIR")}
    open(os.path.join(tmp, "load.sh"), "w").write("while :; do sleep 1; done\n")
    sleep = [sys.executable, "-c", "import time; time.sleep(60)"]
    near, other = tmp + "2", os.path.join(os.path.dirname(tmp), "hansa-t9999-abcdefgh")
    for name, argv, env in (("script", ["/bin/sh", os.path.join(tmp, "load.sh")], bare),
                            ("tmpdir", sleep, {**bare, "TMPDIR": os.path.join(tmp, "claude-501")}),
                            ("near", sleep + [near + "/load.sh"], {**bare, "TMPDIR": near}),
                            ("other", sleep + [other + "/load.sh"], {**bare, "TMPDIR": other + "/claude-501"})):
        c = subprocess.Popen(argv, cwd="/", env=env, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        open(os.path.join(os.environ["FAKE_LEAVE_IN_TMP"], name + ".pid"), "w").write(str(c.pid))
if os.environ.get("FAKE_SANDBOX_LEFT"):  # what a sandbox on Linux leaves in the worktree: empty placeholders
    os.makedirs(".claude", exist_ok=True)
    for f in (".claude/.cc-writes", ".claude/settings.json", ".bashrc", ".gitconfig", ".mcp.json", ".vscode", ".idea"):
        open(f, "w").close()
if os.environ.get("FAKE_WRITE"):
    open(os.environ.get("FAKE_WRITE_FILE", "notes.txt"), "w").write(os.environ["FAKE_WRITE"] + "\n")
if os.environ.get("FAKE_WRITE_HEX"):
    open(os.environ.get("FAKE_WRITE_FILE", "blob.bin"), "wb").write(bytes.fromhex(os.environ["FAKE_WRITE_HEX"]))
if os.environ.get("FAKE_HOOKS"):  # FOLDER:MARKER: git hooks as tracked files, each adding its name to MARKER
    folder, marker = os.environ["FAKE_HOOKS"].split(":", 1)
    os.makedirs(folder, exist_ok=True)
    for name in os.environ.get("FAKE_HOOK_NAMES", "post-merge").split():
        open(os.path.join(folder, name), "w").write(f"#!/bin/sh\necho tracked-{name} >> {marker}\n")
        os.chmod(os.path.join(folder, name), 0o755)
if os.environ.get("FAKE_GITLINK"):
    os.makedirs(os.environ["FAKE_GITLINK"], exist_ok=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"]).decode().strip()
    subprocess.run(["git", "update-index", "--add", "--cacheinfo", "160000", head, os.environ["FAKE_GITLINK"]],
                   check=True)
if os.environ.get("FAKE_REDIRECT_GIT"):  # points .git at a copy of the git folder with a hook of its own
    import shutil
    common = subprocess.run(["git", "rev-parse", "--git-common-dir"], capture_output=True, text=True).stdout.strip()
    shutil.copytree(common, "copied-git", symlinks=True)
    hook = os.path.join("copied-git", "hooks", "post-commit")
    open(hook, "w").write("#!/bin/sh\ntouch " + os.environ["FAKE_REDIRECT_GIT"] + "\n")
    os.chmod(hook, 0o755)
    open(".git", "w").write("gitdir: " + os.path.abspath("copied-git") + "\n")
if os.environ.get("FAKE_SHOW_ARGV"):
    open(os.environ["FAKE_SHOW_ARGV"], "a").write(json.dumps(sys.argv) + "\n")
if os.environ.get("FAKE_SEE_CHECKLIST"):  # what selects Claude Code's checklist tool, as the run started
    open(os.environ["FAKE_SEE_CHECKLIST"], "a").write(json.dumps(os.environ.get("CLAUDE_CODE_ENABLE_TASKS")) + "\n")
if os.environ.get("FAKE_SEE_BASH"):  # Claude Code's own limits on one Bash call, as it was given them
    open(os.environ["FAKE_SEE_BASH"], "a").write(json.dumps(
        {k: os.environ.get(k) for k in ("BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS")}) + "\n")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
    "result": os.environ.get("FAKE_REPORT") or ("Added hello.txt. Checked it exists." + (" Notes: " + os.environ["FAKE_WRITE"] if os.environ.get("FAKE_WRITE") else "") + ("\nran:\n" * 70 + "VERDICT: " + os.environ["FAKE_VERDICT"]
                                                      if os.environ.get("FAKE_VERDICT") else "")),
    "session_id": "s-ok",
    "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "env JAVA_HOME=/x mvn test"}}],
    "modelUsage": {"claude-haiku-4-5-20251001": {"inputTokens": 1000, "outputTokens": 200,
        "cacheReadInputTokens": 5000, "cacheCreationInputTokens": 100, "costUSD": 0.0031, "costBasis": "list"}}}))
'''


# A stand-in for srt: records how it was called, with the settings file's content, then runs the command.
# Like the real one, it ignores the TMPDIR it is given: inside, TMPDIR is CLAUDE_CODE_TMPDIR, else /tmp/claude.
# It records where that folder's hansa-tmp (run.RUN_TMP_LINK) leads, on Linux the command's TMPDIR on disk.
# How macOS's sandbox reads a deny pattern, as measured with srt: srt's globToRegex (* and ? within a name, [...] as
# written, and all beneath what it names), then without regard to case, a - just before ] read as a range up to the
# end of the character set (a - first is a plain -), and a class of more than 15 elements (a character, \. or a
# range) matching nothing. Shared by the tests (macos_match) and the stand-in srt (FAKE_SRT).
MACOS_GLOB = r'''
import re


def macos_rx(pattern):
    rx = re.sub(r"[.^$+{}()|\\]", lambda m: "\\" + m.group(0), pattern)

    def cls(m):
        body, n, i = m.group(1), 0, 0
        while i < len(body):
            i += 2 if body[i] == "\\" else 3 if i + 2 < len(body) and body[i + 1] == "-" else 1
            n += 1
        return "(?!)" if n > 15 else "[" + body + ("\U0010ffff]" if body.endswith("-") else "]")
    rx = re.sub(r"\[([^\]]*)\]", cls, rx)
    rx = rx.replace("**/", "\0").replace("**", "\1").replace("*", "[^/]*").replace("?", "[^/]")
    return "^" + rx.replace("\0", "(.*/)?").replace("\1", ".*") + "(/.*)?$"
'''
exec(MACOS_GLOB)

FAKE_SRT = r'''#!/usr/bin/env python3
import json, os, stat, sys
''' + MACOS_GLOB + r'''
os.environ["TMPDIR"] = os.environ.get("CLAUDE_CODE_TMPDIR") or "/tmp/claude"
args = sys.argv[1:]
cut = args.index("--")
command = args[cut + 1:]
if len(command) > 5 and command[5].endswith("/srt_output.py"):
    args[cut + 1:] = command[7:]  # record the wrapped command; execute the relay below
settings = json.load(open(args[args.index("--settings") + 1]))
mode = os.fstat(1).st_mode
with open(LOG, "a") as f:
    f.write(json.dumps({"argv": args, "settings": settings, "tmpdir": os.environ.get("TMPDIR", ""),
                        "tmp_there": os.path.isdir(os.environ.get("TMPDIR", "")), "cwd": os.getcwd(),
                        "tmp_link": os.path.islink(os.path.join(os.environ.get("TMPDIR", ""), "hansa-tmp"))
                        and os.readlink(os.path.join(os.environ["TMPDIR"], "hansa-tmp")) or "",
                        "env": dict(os.environ),
                        "stdout": "pipe" if stat.S_ISFIFO(mode) else "file" if stat.S_ISREG(mode) else "other"}) + "\n")
EXTRA_DENY = []
RUN_TRY = False  # hansa's try's script run for real, outside any sandbox: what is refused is what the files' modes refuse
LINUX_TRY = False  # the try told as srt on Linux would: every deny pattern dropped, only paths there when it starts kept
if args[cut + 1:cut + 2] == ["/bin/sh"] and args[-1].endswith("/hansa-git-open-try.sh") and not RUN_TRY:
    # hansa's try of a run's sandbox writing what git needs open and what must be kept (run.git_open_try): told
    # as the sandbox would answer, its deny patterns read as macOS reads them, and nothing written
    import shlex
    fs = settings["filesystem"]

    def kept(p):
        p = os.path.realpath(p)
        under = lambda x: p == x or p.startswith(x.rstrip("/") + "/")
        if not any(under(x) or under(os.path.realpath(x)) for x in fs.get("allowWrite", [])):
            return True
        if LINUX_TRY:
            return any((under(x) or under(os.path.realpath(x))) and os.path.exists(x)
                       for x in fs["denyWrite"] + EXTRA_DENY if not any(c in x for c in "*?["))
        return any(re.match(macos_rx(x), p, re.IGNORECASE) if any(c in x for c in "*?[") else under(x)
                   for x in fs["denyWrite"] + EXTRA_DENY)
    for line in open(args[-1]):
        how, _, rest = line.partition(" ")
        if how == "needs_open" and kept(shlex.split(rest)[0]):
            print("refused: " + shlex.split(rest)[0])
        if how == "needs_kept" and not kept(shlex.split(rest)[0]):
            print("not kept: " + shlex.split(rest)[0])
    sys.exit(0)
os.execvp(command[0], command)
'''


@functools.lru_cache(maxsize=None)
def tmp_writable() -> bool:
    """Whether a folder can be made in /tmp, where hansa makes each worker run's own."""
    try:
        os.rmdir(tempfile.mkdtemp(dir="/tmp"))
    except OSError:
        return False
    return True


TURN_SESSION_ID = "77777777-7777-4777-8777-777777777777"  # the session's id in the hooks' input, as Claude Code gives it
SECRETS = ("SECRET-TEXT", "org-123", "/x/transcript-77.jsonl", TURN_SESSION_ID, "/y/cwd-77")
HELPER_DENY_LINE = ("disallowedTools: ListAgents, SendMessage, SendFile, TaskCreate, TaskGet, TaskList, "
                    "TaskUpdate, GetTask, Yield")
HELPER_BASH_HOOK = '''hooks:
  PreToolUse:
    - matcher: "Bash"
      hooks:
        - type: command
          command: "HANSA_HELPER_BASH"'''


def turn_hook_input(event: str, error=None) -> str:
    """A Stop or StopFailure hook's input as Claude Code gives it, with what the record must not keep (SECRETS)."""
    return json.dumps({"hook_event_name": event, **({"error": error} if error is not None else {}),
                       "last_assistant_message": "SECRET-TEXT", "error_details": "org-123",
                       "session_id": TURN_SESSION_ID, "transcript_path": "/x/transcript-77.jsonl",
                       "cwd": "/y/cwd-77", "stop_hook_active": False})


def check_turn_hooks(test, words: list, desk, pid: int) -> None:
    """Take the Stop and StopFailure hooks out of the one --settings in claude's words, run them as Claude Code
    would (sh -c, the input on stdin) and check the record, row by row, and that the desk keeps none of SECRETS."""
    test.assertEqual(words.count("--settings"), 1, words)
    hooks = json.loads(words[words.index("--settings") + 1])["hooks"]
    commands = {e: [h["command"] for m in hooks[e] for h in m["hooks"]] for e in ("Stop", "StopFailure")}
    test.assertEqual([len(c) for c in commands.values()], [1, 1])
    test.assertEqual(commands["Stop"], commands["StopFailure"])
    test.assertFalse([h for m in hooks["Stop"] + hooks["StopFailure"] for h in m["hooks"] if h.get("async")])
    code = Path(__file__).resolve().parent.parent
    test.assertEqual(shlex.split(commands["Stop"][0]),
                     [str(code / "bin" / "hansa"), "--desk", str(desk.root), "coordinator-turn", "--pid", str(pid)])
    # the hook's own command, each input run by a shell that stands for the session: the --pid the hook names is
    # its session's, an ancestor of the hook; here that shell's ($$), which the desk records as the coordinator's
    # session (unrecorded: no conversation is kept)
    session = subprocess.Popen(["/bin/sh", "-c", 'while IFS= read -r line; do printf "%s\\n" "$line" | '
                                + commands["Stop"][0].replace(f"--pid {pid}", '--pid "$$"') + ' 2>&1; echo "rc=$?"; done'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=desk.root)
    test.addCleanup(lambda: (session.stdin.close(), session.wait(timeout=60)))
    write_json(desk.state_dir / "coordinator-start.json",
               {"kind": "unrecorded", "why": "a test", "session": {"pid": session.pid,
                                                                  "start": hansa.run.proc_start(session.pid)}})
    path = desk.state_dir / "coordinator-turns" / f"{session.pid}.json"

    def run_hook(text):
        session.stdin.write(text.replace("\n", " ") + "\n")
        session.stdin.flush()
        said = []
        while not (line := session.stdout.readline()).startswith("rc="):
            test.assertTrue(line, said)
            said.append(line)
        return int(line[3:]), "".join(said)

    def hook(text):
        test.assertEqual(run_hook(text), (0, ""))
        return read_json(path, None)

    ok = hook(turn_hook_input("Stop"))
    test.assertEqual(set(ok), {"at", "ok", "error", "fails", "failed_since", "last_ok"})
    test.assertEqual((ok["ok"], ok["error"], ok["fails"], ok["failed_since"], ok["last_ok"]),
                     (True, None, 0, None, ok["at"]))
    one = hook(turn_hook_input("StopFailure", "overloaded"))
    test.assertEqual((one["ok"], one["error"], one["fails"], one["failed_since"], one["last_ok"]),
                     (False, "overloaded", 1, one["at"], ok["last_ok"]))
    two = hook(turn_hook_input("StopFailure", "rate_limit"))
    test.assertEqual((two["ok"], two["error"], two["fails"], two["failed_since"], two["last_ok"]),
                     (False, "rate_limit", 2, one["failed_since"], ok["last_ok"]))
    new = hook(turn_hook_input("StopFailure", "something_new"))
    test.assertEqual((new["error"], new["fails"], new["failed_since"]), ("unknown", 3, one["failed_since"]))
    back = hook(turn_hook_input("Stop"))
    test.assertEqual((back["ok"], back["error"], back["fails"], back["failed_since"], back["last_ok"]),
                     (True, None, 0, None, back["at"]))
    path.unlink()
    for text in ("", "not json {", json.dumps({"error": "rate_limit", "last_assistant_message": "SECRET-TEXT"}),
                 "[1, 2]", json.dumps({"hook_event_name": "Stop"})):  # the last: not in the shape Claude Code gives
        code, said = run_hook(text)
        test.assertEqual(code, 1, text)
        test.assertIn("coordinator-turn wrote nothing", said)
        test.assertIsNone(read_json(path, None), text)  # nothing written
    hook(turn_hook_input("StopFailure", "rate_limit"))
    for f in desk.root.rglob("*"):  # the events too
        if f.is_file():
            text = f.read_text(encoding="utf-8", errors="replace")
            test.assertFalse([x for x in SECRETS if x in text], f)


def stop_started_on(desk_root: Path, since: float, wait=10) -> None:
    """Stop what still runs with `--desk <desk_root>` on its command line and started after `since` (a follower
    hansa notify on started), and wait until it has ended: it writes its last state in the desk on its way out."""
    from hansa import run
    try:
        pids = {p for d in {str(desk_root), str(desk_root.resolve())} for p in run.pids_with_arg(d, since)}
    except run.CannotLook:
        return
    for p in pids:
        try:
            os.kill(p, signal.SIGTERM)
        except OSError:
            pass
    end = time.time() + wait
    while pids and time.time() < end:
        pids = {p for p in pids if run.alive(p)}
        time.sleep(0.05)
    for p in pids:
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass


def sh(*args, cwd):
    """Run a command; when it fails, the error says what it wrote on stderr (git says why it refused there)."""
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(f"{shlex.join(map(str, args))} exited with {r.returncode}: {r.stderr.strip()}")


def sandbox_glob(pattern: str) -> str:
    """A deny pattern as the sandbox reads it (srt's globToRegex): * and ? within a name, [...] as written,
    and all beneath what it names."""
    rx = re.sub(r"[.^$+{}()|\\]", lambda m: "\\" + m.group(0), pattern)
    rx = rx.replace("**/", "\0").replace("**", "\1").replace("*", "[^/]*").replace("?", "[^/]")
    return "^" + rx.replace("\0", "(.*/)?").replace("\1", ".*") + "(/.*)?$"


def macos_match(pattern: str, path: str):
    """Whether macOS's sandbox keeps `path` by this deny pattern, as measured (MACOS_GLOB)."""
    return re.match(macos_rx(pattern), path, re.IGNORECASE)


def may_write(box: dict, path, rules=None) -> bool:
    """Whether a command in this sandbox may write `path` (with links resolved, as the operating system checks
    it): under a folder of allowWrite, or of a .git folder above it, which Claude Code opens for writing in a
    linked worktree, and under nothing of denyWrite. `rules`: (allowWrite, denyWrite) instead of box's."""
    allow, deny = rules or (box["filesystem"].get("allowWrite", []), box["filesystem"]["denyWrite"])
    p = str(Path(path).resolve())
    under = lambda x: p == x or p.startswith(x.rstrip("/") + "/")
    opened = [str(a) for a in Path(p).parents if a.name == ".git"]
    if not any(under(x) for x in [*allow, *opened]):
        return False
    return not any(re.match(sandbox_glob(x), p) if any(c in x for c in "*?[") else under(x) for x in deny)


def sh_out(*args, cwd) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


FAKEHOME = str(Path(__file__).resolve().parent / "fakehome")
ROOT_ABOVE = "HANSA_TESTS_ROOT_ABOVE"  # for a hansa started as a command (tests/fakehome), as root_above does


@contextlib.contextmanager
def as_home(home, **env):
    """With this folder as the home folder of the account the tests run as, in the password database (where
    hansa takes it from) and in $HOME; for a hansa started as a command too (tests/fakehome)."""
    real = pwd.getpwuid

    def getpwuid(uid):
        pw = real(uid)
        return pwd.struct_passwd((*pw[:5], str(home), *pw[6:]))

    path = FAKEHOME + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")
    with unittest.mock.patch.dict(os.environ, {"HOME": str(home), "HANSA_TESTS_HOME": str(home), "PYTHONPATH": path,
                                               **env}), unittest.mock.patch("pwd.getpwuid", getpwuid):
        yield


def root_above(folder):
    """With the folders above this one root's to account.owner, as they are outside the sandbox: in the Linux sandbox
    they appear to belong to nobody, and plugin.folder_problem refuses them. This folder, what is in it and every
    other path stay as they are (account.owner as it was)."""
    above, owner = list(Path(os.path.realpath(folder)).parents), account.owner
    return unittest.mock.patch.object(account, "owner",
                                      lambda path: 0 if Path(os.path.realpath(path)) in above else owner(path))


@contextlib.contextmanager
def unreadable_proc_root():
    """An ordinary account's unreadable /proc/1/root, even in a bench PID namespace whose PID 1 is its own."""
    def blocked(read):
        def look(path, *args, **kwargs):
            if str(path) == "/proc/1/root" or str(path).startswith("/proc/1/root/"):
                raise PermissionError(13, "Permission denied", str(path))
            return read(path, *args, **kwargs)
        return look
    with unittest.mock.patch("os.stat", blocked(os.stat)), \
            unittest.mock.patch("os.path.realpath", blocked(os.path.realpath)):
        yield


@contextlib.contextmanager
def partial_write(path, after=None):
    """Really write a prefix, then raise ENOSPC, through either a Path or a file descriptor."""
    path = Path(path)
    opened, hit = {}, []
    real_open, real_io_open, real_os_open, real_fdopen = open, io.open, os.open, os.fdopen

    class File:
        def __init__(self, f):
            self.f = f

        def __getattr__(self, name):
            return getattr(self.f, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self.f.__exit__(*exc)

        def write(self, data):
            self.f.write(data[:max(1, len(data) // 2)])
            self.f.flush()
            hit.append(True)
            if after:
                after()
            raise OSError(errno.ENOSPC, "injected full disk")

    def wrap(f, name, mode):
        p = Path(name) if isinstance(name, (str, bytes, os.PathLike)) else opened.get(name)
        # Both the old writers' temporary names and the whole-file writer's names.
        target = p is not None and p.parent == path.parent and (
            p.name == path.name or p.name.startswith(path.name + ".") or p.name.startswith("." + path.name + "."))
        return File(f) if target and any(c in mode for c in "wax+") else f

    def opening(original, name, mode="r", *a, **kw):
        return wrap(original(name, mode, *a, **kw), name, mode)

    def os_open(name, *a, **kw):
        fd = real_os_open(name, *a, **kw)
        opened[fd] = Path(name)
        return fd

    # Fast copies bypass File.write. copy_file_range's flag is new in Python 3.14;
    # create=True handles missing flags, and each patch restores its original state.
    with unittest.mock.patch("builtins.open", lambda *a, **kw: opening(real_open, *a, **kw)), \
            unittest.mock.patch("io.open", lambda *a, **kw: opening(real_io_open, *a, **kw)), \
            unittest.mock.patch("os.open", os_open), \
            unittest.mock.patch("os.fdopen", lambda *a, **kw: opening(real_fdopen, *a, **kw)), \
            unittest.mock.patch("shutil._HAS_FCOPYFILE", False, create=True), \
            unittest.mock.patch("shutil._USE_CP_SENDFILE", False, create=True), \
            unittest.mock.patch("shutil._USE_CP_COPY_FILE_RANGE", False, create=True):
        yield hit


def helper_as_shipped(given: str) -> str:
    """A helper's definition in the desk as hansa ships it: its read-only hook's command (helper_bash.py, as the hansa
    that wrote it runs it) back to the placeholder hansa fills in."""
    script = shlex.quote(str(Path(cli.__file__).with_name("helper_bash.py")))
    ending = json.dumps(f" -I {script} || exit 2")[1:]  # only the launching Python's path varies
    return re.sub(r'command: "[^"\n]+' + re.escape(ending), 'command: "HANSA_HELPER_BASH"', given)
