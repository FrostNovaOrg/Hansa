"""Sandbox probes and settings, worker tools and lane-command scripts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from . import account, pictures
from .desk import (
    DENY_AT, HOME_STARTS, WRITE_FILE, Desk, _above, _one_look, account_home, adapter_kind, claude_bin,
    connected_providers, copy_file, deny_split, desk_paths_problem, desks_file, desks_list_problem,
    holding_desks_parts, home_secrets, kept_from_workers, lane_env as checked_env, lane_repos,
    no_read_parts, now, other_desks, other_envs, path_rule_problem, path_spellings, pattern_chars,
    pattern_path_problem, provider_entry, read_json, refused_rule, run_homes, stop_text, write_json,
    write_problems, write_text,
)
from .run_records import _rows, config_home
from .run_worktrees import (
    GIT_AT_START, NO_SUBMODULES, PROJECT_SETTINGS_NAMES, SANDBOX_PLACEHOLDERS, GitFileChanged,
    LaneCannotStart, check_git_file, full_paths, git_file_changed, git_folders, git_folders_kept,
    git_write_deny, make_git_write_deny, worktree_git_settings,
)
from .srt_output import protected
from .states import UNFINISHED

SRT_OUTPUT = shlex.join(protected([]))
KEY_VARS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")  # where a provider's key reaches Claude Code


# The git of SETUP_SCRIPT and UPDATE_SCRIPT in the worktree: hgit, with the settings of hansa's own git there
# (worktree_git_settings) and none of a provider's keys in its environment. Its empty hooks folder is the
# no_hooks() of the hansa that started the script, given to it as $hooks; once that is gone (hansa serve
# restarted while a setup ran), or is not this account's, hooks come from /dev/null, where git finds none.
SCRIPT_GIT = ("""[ -d "$hooks" ] && [ -O "$hooks" ] || hooks=/dev/null
hgit() { env """ + " ".join(f"-u {v}" for v in KEY_VARS) + " git "
              + " ".join(shlex.quote(a) for a in worktree_git_settings(hooks="@HOOKS@")).replace("@HOOKS@", '"$hooks"')
              + """ "$@"; }
""")
SETUP_FAILED = re.compile(r"^hansa: the lane's setup command failed \(exit (\d+)\)$", re.M)
# The lane's setup command runs first in the worker's own process, then the worker replaces it:
# hansa serve never waits on it, and stopping the task stops it too. It never sees a provider's key,
# and runs in srt with the lane's sandbox (see in_srt); its temporary folder is removed when it ends.
# What it changes in the repository (a lock file, say) is set aside, so it is not part of the task;
# Its output goes into a pipe, which cat (outside srt) copies to <log>: on macOS, a sandbox that hides .hansa
# also refuses some of what a command does with its own output file there (python dies at once), not a pipe.
# Its exit code comes back on fd 3, since sh has no pipefail.
# <log>.done says it got that far (a setup stopped midway leaves its changes uncommitted).
# Its git commands run only while the worktree's .git file still holds the line git wrote for it (see
# check_git_file); otherwise the worker does not start, and hansa's finish says what happened.
# sh -c SETUP_SCRIPT hansa-setup <setup> <log> <error file> <.git line> <temporary folder> <srt> <srt settings>
#   <its own temporary folder> <hooks folder> <worker command...> (the two folders of run_tmp, both removed after
#   it; the hooks folder is no_hooks(), see SCRIPT_GIT)
SETUP_SCRIPT = ("""ok() { [ -f .git ] && [ ! -L .git ] && [ "$(cat .git)" = "$line" ]; }
line=$4 hooks=$9
""" + SCRIPT_GIT + """rc=$( { { env """ + " ".join(f"-u {v}" for v in KEY_VARS) + """ TMPDIR="$5" CLAUDE_CODE_TMPDIR="$5" "$6" --settings "$7" -- """ + SRT_OUTPUT + """ /bin/sh -c "$1" </dev/null 2>&1 3>&-
  echo $? >&3; } | cat >"$2"; } 3>&1 )
[ "$rc" = 0 ] || {
  rm -rf "$5" "$8"
  ! ok || [ -z "$(hgit status --porcelain """ + NO_SUBMODULES + """)" ] || hgit stash push --include-untracked -q -m "hansa: what the lane's failed setup changed" >>"$2" 2>&1
  echo "hansa: the lane's setup command failed (exit $rc)" >>"$3"; exit 97; }
ok || {
  echo "hansa: the worktree's .git file was changed during the lane's setup; hansa ran no git there" >>"$3"; exit 96; }
if [ -n "$(hgit status --porcelain """ + NO_SUBMODULES + """)" ]; then
  hgit stash push --include-untracked -q -m "hansa: what the lane's setup changed" >>"$2" 2>&1
  echo "hansa: the setup changed files in the repository; they were set aside (git stash), so they are not part of the task" >>"$2"
fi
rm -rf "$5" "$8"
: > "$2.done"
shift 9; exec "$@"
""")
# A follow-up made with `hansa retry --update` whose merge of the base conflicts: hansa merges the base again
# here, after the lane's setup (which sets aside what it changes, and could not with a merge half done), and
# leaves the conflict markers in the files for the worker. Its git runs only while the worktree's .git file
# still holds the line git wrote for it, and runs as hansa's own git there (SCRIPT_GIT).
# sh -c UPDATE_SCRIPT hansa-update <base commit> <.git line> <error file> <hooks folder> <worker command...>
UPDATE_SCRIPT = ("""hooks=$4
""" + SCRIPT_GIT + """[ -f .git ] && [ ! -L .git ] && [ "$(cat .git)" = "$2" ] || {
  echo "hansa: the worktree's .git file was changed before hansa merged the base in; hansa ran no git there" >>"$3"; exit 96; }
hgit merge --no-ff --no-commit --no-verify "$1" >/dev/null 2>&1
shift 4; exec "$@"
""")
# The lane's check, in srt; its exit code goes to a file, so a restarted server can still read it.
# Its output goes into a pipe, and cat (outside srt) copies it to the log the script writes to (see SETUP_SCRIPT).
# sh -c CHECK_SCRIPT <token> <check> <exit file> <temporary folder> <srt> <srt settings> <its own temporary folder>
CHECK_SCRIPT = WRITE_FILE + '{ "$4" --settings "$5" -- ' + SRT_OUTPUT + ' sh -c "$1" 2>&1; write_file "$2" "$?"; } | cat; rm -rf "$3" "$6"'
# A failed task's --recheck must pass its check as well as the merge check. Keep each exit outside srt,
# independently of command output, and stop at the first failure. The sandbox and worktree are the merge lane's.
# sh -c MERGE_RECHECK_SCRIPT <token> <srt> <settings> <tmp> <own tmp> <overall exit> [<command> <step exit>]...
MERGE_RECHECK_SCRIPT = WRITE_FILE + '''srt=$1 settings=$2 tmp=$3 own=$4 result=$5
shift 5
{ while [ "$#" -ge 2 ]; do
    "$srt" --settings "$settings" -- ''' + SRT_OUTPUT + ''' sh -c "$1" 2>&1
    rc=$?
    write_file "$2" "$rc"
    shift 2
    [ "$rc" = 0 ] || break
  done
  write_file "$result" "$rc"
} | cat
rm -rf "$tmp" "$own"
'''
# `hansa lane try`: the lane's setup, then its check, each in srt as for a task; the first that fails ends it.
# Each writes <folder>/<name>.log (through a pipe, see SETUP_SCRIPT) and <folder>/<name>.exit: its exit code
# and the seconds it took. Each step's temporary folder is removed after it, or when it does not run.
# sh -c TRY_SCRIPT <token> <folder> <srt> [<name> <command> <srt settings> <temporary folder> <its own>]...
TRY_SCRIPT = (WRITE_FILE + """d=$1 srt=$2
run() {
  t0=$(date +%s)
  rc=$( { { env """ + " ".join(f"-u {v}" for v in KEY_VARS) + """ TMPDIR="$4" CLAUDE_CODE_TMPDIR="$4" "$srt" --settings "$3" -- """ + SRT_OUTPUT + """ /bin/sh -c "$2" </dev/null 2>&1 3>&-
    echo $? >&3; } | cat >"$d/$1.log"; } 3>&1 )
  rm -rf "$4" "$5"
  write_file "$d/$1.exit" "$rc $(( $(date +%s) - t0 ))"
  [ "$rc" = 0 ]
}
shift 2
while [ $# -ge 5 ]; do
  run "$1" "$2" "$3" "$4" "$5" || break
  shift 5
done
while [ $# -ge 5 ]; do rm -rf "$4" "$5"; shift 5; done
""")
BASE_ENV = ("HOME", "PATH", "LANG", "LC_ALL", "USER", "LOGNAME", "SHELL", "TMPDIR")
RUN_TMP_VARS = ("TMPDIR", "CLAUDE_CODE_TMPDIR")  # hansa's for each run (make_worker_tmp, in_srt), not a lane's
VERIFY_ALLOW = ["Bash(git checkout:*)", "Bash(git restore:*)"]
# A task or verification worker may run any command: its sandbox (sandbox_settings) holds what the command
# can reach, and the deny rules, weighed before this, still hold. Without it Claude Code asks about commands
# with ${...} or a heredoc holding braces and quotes, and nobody answers. This is safe only while the sandbox
# never lets a command out (allowUnsandboxedCommands false, no excludedCommands).
WORKER_ALLOW = ["Bash"]
# --tools sets the worker's built-in tool list. --allowedTools only grants permissions and cannot
# keep a new Claude Code tool from sending repository text to another session outside the Bash sandbox.
# Agent (Task before) starts local subagents only: worker_hooks refuses a teammate, a cloud agent and any field
# hansa does not know (worker_agent.py). A subagent gets no tool its worker lacks: the list and denies hold there.
WORKER_TOOLS = ("Bash", "Read", "Glob", "Grep", "Edit", "Write", "NotebookEdit", "TodoWrite",
                "Monitor", "TaskOutput", "BashOutput", "BashOutputTool", "AgentOutput", "AgentOutputTool",
                "TaskStop", "KillShell", "KillBash", "Agent", "Task")
# Keep the known routes closed by name too: Claude Code can supply tools implicitly (GetTask and Yield
# alongside Bash). Skill can fork an agent.
WORKER_DENIED_TOOLS = (
    "ListAgents", "ListPeers", "SendMessage", "SendFile", "FetchInboxMessage", "SubagentHandback",
    "ObserverReport", "Workflow", "RunWorkflow", "TeamCreate", "TeamDelete",
    # In 2.1.329 the four checklist tools use the session ID by default. Settings can select a shared list after
    # provider_env starts clean. Managed settings take precedence over --settings. Workers have TodoWrite instead
    # (NO_SHARED_CHECKLIST_ENV).
    "TaskCreate", "TaskGet", "TaskList", "TaskUpdate",
    "GetTask", "Yield",
    "AskUserQuestion", "ScheduleWakeup", "CronCreate", "CronDelete", "CronList", "RemoteTrigger", "PushNotification",
    "ReadNotifications", "Poll", "SendUserMessage", "Brief", "SendUserFile", "WrapUp",
    "Projects", "SendToProject", "SendToProjectContext", "ClaudeDesign", "DesignSync", "Artifact", "ArtifactCheck",
    "ArtifactData", "ArtifactComments", "AppifactRepl", "PublishPlugin", "SendFeedback", "ReportFindings",
    "OfferChromeSetup", "ShareOnboardingGuide", "ShowOnboardingRolePicker", "ConnectGitHub", "SubscribePR",
    "SuggestBackgroundPR", "AutofixPr", "memory_list", "memory_read", "memory_write",
    "WebBrowser", "Frame", "FrameRead", "enable__mcp__claude-in-chrome", "enable__mcp__remote-devices__Claude_Browser",
    "enable__mcp__remote-devices__computer", "request_computer",
    "self_hosted_runner_get_pool", "self_hosted_runner_list_runners", "self_hosted_runner_list_sessions",
    "self_hosted_runner_list_secrets", "self_hosted_runner_spawn_local", "self_hosted_runner_read_health",
    "self_hosted_runner_read_metrics", "self_hosted_runner_tail_log", "self_hosted_runner_requeue_session",
    "ListMcpResourcesTool", "ListMcpResources", "ReadMcpResourceTool", "ReadMcpResource", "ReadMcpResourceDirTool",
    "ReadMcpResourceDir", "WaitForMcpServers", "RefreshMcpTools", "McpTaskResumePolling", "ListConnectors", "SuggestConnectors",
    "SearchMcpRegistry", "ReadWidgetContext", "SearchPlugins", "SearchSkills", "ListPlugins", "ListSkills",
    "SuggestSkills", "SuggestPluginInstall", "propose_skills", "Skill", "ToolSearch", "LSP", "REPL", "Eval", "Code",
    "SetGoal", "ProposeGoal", "PauseGoal", "GetGoal",
)
WORKER_TMP_ROOT = "/tmp"  # where each worker run's own temporary folder is made (make_worker_tmp)
# Git history is hansa's. Inside the sandbox any command runs without a rule, so a git command
# that changes history or branches is kept out by name. Verifications keep VERIFY_ALLOW's two.
GIT_DENY = [f"Bash(git {c}:*)" for c in ("commit", "push", "merge", "rebase", "reset", "tag", "cherry-pick",
                                         "revert", "am", "stash", "switch", "branch", "checkout", "restore")]
# The standalone Codex adapter mirrors the lane commands' project denies. Its tests compare the rules.
NESTED_CLAUDE_SETTINGS = (".claude/settings.json", ".claude/settings.local.json", ".claude/hooks", ".claude/skills")
LOCAL_HOSTS = ("localhost", "127.0.0.1")


# How often hansa serve tries again to prepare a lane's worktree that git could not prepare (cause "worktree"):
# what git refused is not something hansa can look at without trying
START_RETRY = 60


SRT_MISSING = ("hansa needs srt (Anthropic's sandbox runtime) to run a lane's setup and check commands in a "
               "sandbox, and srt is not on the PATH. Install it with `npm install -g @anthropic-ai/sandbox-runtime@0.0.79` "
               "with Node 22.12.0 or newer on that PATH (the coordinator can do this). "
               "A lane with neither a setup nor a check command needs no srt.")


def srt_bin() -> str:
    """srt, which runs a lane's setup and check in the lane's sandbox; hansa never runs them without it."""
    c = shutil.which("srt")
    if not c:
        raise RuntimeError(SRT_MISSING)
    return c


SRT_TRY_SECONDS = 60


class SrtCannotRun(RuntimeError):
    """hansa could not build the sandbox settings, find srt, or run its probe with those settings."""


def srt_record(desk: Desk) -> dict:
    """What hansa serve last saw of srt: {found, path, ran, said, at}; {} when no server has tried it yet."""
    return read_json(desk.state_dir / "srt.json", {}) or {}


def base_env() -> dict:
    """hansa's own environment, as what it runs outside the sandbox is given it (srt, the scripts around a
    setup or check and their git, Claude Code): never a lane's env, which reaches only what runs in the
    sandbox (in_sandbox, env_file)."""
    return {k: os.environ[k] for k in BASE_ENV if k in os.environ}


def try_srt(desk: Desk, settings_file, tmp: str, cwd) -> str:
    """Run `true` in srt with these settings, as a setup or check would run, and record what happened in the
    desk's state (srt_record). srt is found on hansa's own PATH and run with hansa's environment, never a
    lane's. Returns srt's path; raises SrtCannotRun when it is not there or does not run: srt is a node
    script, so a PATH without node finds srt and still cannot start it. After a relay failure, try plain
    `true` to distinguish srt itself not starting from the relay not running inside the sandbox."""
    env = base_env()
    path = shutil.which("srt")
    rec = {"found": bool(path), "path": path or "", "ran": False, "said": "", "at": now()}
    srt_started = False
    if path:
        for relay in (True, False):
            command = protected(["true"]) if relay else ["true"]
            try:
                r = subprocess.run([path, "--settings", str(settings_file), "--", *command], cwd=str(cwd),
                                   env={**env, "TMPDIR": tmp, "CLAUDE_CODE_TMPDIR": tmp}, stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, errors="replace", timeout=SRT_TRY_SECONDS)
                if r.returncode == 0:
                    srt_started = True
                    rec["ran"] = relay
                    break
                said = " ".join((r.stdout + r.stderr).split())[-500:]
                rec["said"] = f"{said or 'nothing'} (exit {r.returncode})"
            except subprocess.TimeoutExpired:
                rec["said"] = f"no answer in {SRT_TRY_SECONDS} s"
            except OSError as e:
                rec["said"] = str(e)[:300]
    else:
        rec["said"] = SRT_MISSING
    desk.state_dir.mkdir(mode=0o700, exist_ok=True)
    write_json(desk.state_dir / "srt.json", rec)
    if not rec["ran"]:
        if not path:
            raise SrtCannotRun(rec["said"])
        if not srt_started:
            raise SrtCannotRun(f"srt ({path}) could not start with these sandbox settings: {rec['said']}")
        prefix = f"prefix {sys.prefix}" + (f", base prefix {sys.base_prefix}" if sys.base_prefix != sys.prefix else "")
        raise SrtCannotRun(f"srt ({path}) could not run hansa's output relay and true with these sandbox settings: {rec['said']}. "
                           f"Check whether an entry on 'workers may not read' hides the Python hansa runs with "
                           f"({sys.executable}, {prefix}) or hansa's folder ({Path(__file__).resolve().parent}).")
    return path


def try_srt_at_start(desk: Desk) -> dict:
    """hansa serve's try of srt when it starts: `true` in a sandbox that may write only a temporary folder
    (before each setup or check it tries again, with the lane's settings). Returns the record."""
    tmp = tempfile.mkdtemp(prefix="hansa-srt-")
    try:
        f = Path(tmp) / "settings.json"
        write_json(f, {"network": {"allowedDomains": [], "deniedDomains": []},
                       "filesystem": {"allowWrite": full_paths([tmp]), "denyWrite": [],
                                      "denyRead": full_paths([desk.secrets_dir, desk.state_dir])}})
        try_srt(desk, f, tmp, tmp)
    except SrtCannotRun:
        pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return srt_record(desk)


# Before hansa starts a worker or a verifier it tries the run's sandbox: srt with the same
# filesystem and network settings Claude Code is given, on /usr/bin/true, then a write of what git needs open
# there (git_needs_open), since a sandbox that starts may still keep it, as patterns read otherwise than meant
# would (name_classes), and of what it must keep (git_needs_kept), since a pattern may as silently match nothing;
# sandbox_guard. Claude Code carries its
# own copy of the sandbox library, which may differ from the srt installed, so a try that passes is a guard, not
# proof: hansa also watches the run's first Bash calls (sandbox_start_failure). A try that fails holds the task
# (not failed, no try used) and the lane's workers and verifiers: hansa status says why. Kept by a
# fingerprint of the settings in this process alone, so a lane's tasks do not each pay for it; a restart tries
# again, the held lanes' at once (sandbox_retry).
SANDBOX_HELD = "sandbox-held.json"  # in the desk's state: {"lanes": {lane: {group: {why, part, kind, at, task}}},
#                                     "told": [[lane, why]]} (sandbox_held)
# Each work hold keeps its own told pairs too: clearing that hold resets its notices without changing start holds.
SANDBOX_TRIES = {}  # fingerprint of the settings: what the try found (try_sandbox)
# Each part of the settings, tried alone when the whole is refused, to name what the sandbox refuses
SANDBOX_PARTS = (("the exact deny-write paths", lambda fs, net: {"denyWrite": [x for x in fs["denyWrite"] if not _glob(x)]}),
                 ("the deny-write patterns", lambda fs, net: {"denyWrite": [x for x in fs["denyWrite"] if _glob(x)]}),
                 ("the deny-read list", lambda fs, net: {"denyRead": fs["denyRead"], "allowRead": fs["allowRead"]}),
                 ("the write list", lambda fs, net: {"allowWrite": fs["allowWrite"]}),
                 ("the network", lambda fs, net: {"network": net}))
# What a try leaves out on Linux, said once in hansa status and hansa explain server: srt there drops every deny entry
# holding * ? [ and keeps only paths there when a command starts, so new names in git's shared folder are not kept
LINUX_TRY_NOTE = ("on Linux, new names in git's shared folder are left to hansa's checks before it runs git (its "
                  ".git file, the main checkout, no merge or rebase under way, commondir and config.worktree): srt "
                  "there keeps only paths that are there when a command starts, so the sandbox try checks only what "
                  "stays open for git and the paths there it must keep (the shared config, other worktrees' HEAD)")
# What a lane's commands find in the sandbox on Linux, said in hansa explain lane there (docs/linux-server.md).
LINUX_SANDBOX_NOTES = (
    "on Linux, inside the sandbox, what the mount table says (Java's FileStore.isReadOnly, findmnt, df) can call a "
    "writable folder read-only: the worktree, the lane's write list and a worker's temporary folder are writable "
    "binds inside the read-only / (or /tmp) of the same file system, and Java takes the mount of the folder above "
    "them; trust the error of the write itself. The TMPDIR of each of the lane's commands hansa runs in srt (setup, "
    "check, merge check) is a folder of its own on the desk's disk, in .hansa/tmp, which no other run can read "
    "and which hansa removes when the command ends; srt mounts it on its own, so Java reads it as writable, and "
    "findmnt and df name the desk's file system for it",
    "git in the sandbox (in the lane's commands and the workers') does not list the empty "
    "files the sandbox puts at the top of the worktree for what it protects (" + ", ".join(SANDBOX_PLACEHOLDERS)
    + "): its excludes file there adds them, anchored at the top, to the account's own, through a global config "
    "that includes the account's (git 2.32 or later); a tracked file of such a name is still listed, and what hansa "
    "commits does not change. A repository's own core.excludesFile, or one a command sets (git -c, GIT_CONFIG_*), "
    "wins over it, and then they are listed: add them there")
# The name of the script a try runs in srt to write what git needs open and what it must keep (_srt_writes)
GIT_OPEN_TRY = "hansa-git-open-try.sh"
# What a Bash result begins with when the sandbox could not start: macOS's sandbox-exec, Linux's bubblewrap
SANDBOX_START_FAILED = ("sandbox-exec: ", "bwrap: ")


def _glob(x: str) -> bool:
    return any(c in x for c in "*?[")


class SandboxRefused(RuntimeError):
    """srt ran, and refused a run's sandbox settings: the run does not start, and its task is held.
    str(): what the principal is told."""

    def __init__(self, said: str, part: str = "", kind: str = "", why: str = "") -> None:
        self.said, self.part, self.kind = said, part, kind
        super().__init__(why or f"the sandbox could not start: {said}" + (f" (refused: {part})" if part else ""))


def sandbox_try_settings(box: dict, wt: Path, tmp: str) -> dict:
    """srt's settings for a try of the sandbox Claude Code gets (`box`, the "sandbox" of sandbox_settings): its filesystem and network, the worktree and the temporary folder `tmp` written, and, in a
    linked worktree, the common git folder, which Claude Code opens for writing too. `tmp` stands for the run's
    own temporary folder in allowRead (a run's folder is closed to the others, run_tmp_patterns), so the try's
    fingerprint is the same for each run of a lane."""
    fs, net = box["filesystem"], box["network"]
    common, own = git_folders(wt)
    opened = [common] if own.resolve() != common.resolve() else []
    network = {"allowedDomains": list(net.get("allowedDomains", [])), "deniedDomains": []}
    if net.get("allowLocalBinding"):
        network["allowLocalBinding"] = True
    return {"network": network, "filesystem": {"allowWrite": full_paths([wt, tmp, *opened]) + list(fs.get("allowWrite", [])),
                                               "denyRead": list(fs.get("denyRead", [])),
                                               "allowRead": list(dict.fromkeys([*(x for x in fs.get("allowRead", [])
                                                                                  if not is_run_tmp(x)),
                                                                                *full_paths([tmp])])),
                                               "denyWrite": list(fs.get("denyWrite", []))}}


def git_needs_open(wt: Path) -> list:
    """What a run's commands must be able to write in git's folders, for git add and git status: the worktree's
    own index and a new file in its own git folder."""
    common, own = git_folders(wt)
    out = [own / "index", own / ".hansa-try"]
    return out


def git_needs_kept(wt: Path) -> list:
    """What a run's sandbox must keep in git's folders, to see that its deny list keeps it. On macOS, new names
    only a pattern keeps, to see that its patterns match: a new file at the top of the common folder and, next to
    the worktree's own folder under worktrees/, its name with an x after it. On Linux, where srt
    drops every pattern and keeps only paths there when a command starts (LINUX_TRY_NOTE), what is there: the
    shared config and each other worktree's HEAD. None in a main checkout: there the patterns keep nothing."""
    common, own = git_folders(wt)
    if own.resolve() == common.resolve():
        return []
    if account.LINUX:
        try:
            others = sorted(n for n in os.listdir(common / "worktrees") if n != own.name)
        except OSError:
            others = []
        return [x for x in [common / "config", *(common / "worktrees" / n / "HEAD" for n in others)] if x.is_file()]
    out = [common / ".hansa-try-kept", common / "worktrees" / f"{own.name}x"]
    return out


def git_open_try(paths, kept=()) -> str:
    """A shell script writing each of `paths`, then of `kept`, as git would: one that is there opened to append,
    writing nothing; one that is not made and removed again. It prints "refused: <path>" for each of `paths` it
    could not write, and "not kept: <path>" for each of `kept` it could (and removes what it made). It exits 0
    once it has run to its end, whatever it found: another exit is srt's or the sandbox's failure."""
    return ('needs_open() { if [ -e "$1" ]; then ( : >> "$1" ) 2>/dev/null\n'
            '  else ( : > "$1" ) 2>/dev/null && rm -f "$1" 2>/dev/null\n'
            '  fi || echo "refused: $1"; return 0; }\n'
            'needs_kept() { if [ -e "$1" ]; then ( : >> "$1" ) 2>/dev/null && echo "not kept: $1"\n'
            '  elif ( : > "$1" ) 2>/dev/null; then rm -f "$1" 2>/dev/null; echo "not kept: $1"\n'
            '  fi; return 0; }\n'
            + "".join(f"needs_open {shlex.quote(str(x))}\n" for x in paths)
            + "".join(f"needs_kept {shlex.quote(str(x))}\n" for x in kept)
            + "exit 0\n")


def _srt_writes(path: str, settings: dict, tmp: str, cwd, paths, kept=()) -> tuple:
    """srt with these settings writing `paths` and `kept` (git_open_try): (the first of `paths` refused, or "",
    the first of `kept` written, or "", srt's first line when it failed otherwise)."""
    f = Path(tmp) / GIT_OPEN_TRY
    write_text(f, git_open_try(paths, kept))
    ran, said, out = _srt_true(path, settings, tmp, cwd, ["/bin/sh", str(f)])
    lines = out.splitlines()
    refused = [x.removeprefix("refused: ") for x in lines if x.startswith("refused: ")]
    written = [x.removeprefix("not kept: ") for x in lines if x.startswith("not kept: ")]
    return (refused[0] if refused else "", written[0] if written else "", "" if ran or refused or written else said)


def _srt_true(path: str, settings: dict, tmp: str, cwd, argv=("/usr/bin/true",)) -> tuple:
    """srt with these settings on /usr/bin/true (or `argv`): (whether it ran, srt's first line, or why it did not,
    and what the command printed)."""
    f = Path(tmp) / "try-settings.json"
    write_json(f, settings)
    try:
        r = subprocess.run([path, "--settings", str(f), "--", *argv], cwd=str(cwd),
                           env={**base_env(), "TMPDIR": tmp, "CLAUDE_CODE_TMPDIR": tmp}, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors="replace", timeout=SRT_TRY_SECONDS)
    except subprocess.TimeoutExpired:
        return False, f"no answer in {SRT_TRY_SECONDS} s", ""
    except OSError as e:
        return False, str(e)[:300], ""
    if r.returncode == 0:
        return True, "", r.stdout
    lines = [x.strip() for x in (r.stderr + "\n" + r.stdout).splitlines() if x.strip()]
    return False, f"{lines[0][:300] if lines else 'nothing'} (exit {r.returncode})", r.stdout


def try_sandbox(box: dict, wt: Path) -> dict:
    """Try the sandbox `box` (sandbox_try_settings) with srt, once for each fingerprint of its settings in this
    process: {"ok": True}; {"ok": False, "said": srt's first line, "part": what of the settings it refuses, found
    by trying each part alone (SANDBOX_PARTS)}; or {"ok": None, "said": why} when srt is not there or does not run
    even with nothing in its settings: then Claude Code's own sandbox (failIfUnavailable) is all there is. A
    sandbox that starts then writes what git needs open there (git_needs_open) and
    what it must keep (git_needs_kept): one that keeps the first or lets the second through is refused too, with
    "why". This fails closed: a sandbox whose patterns do not keep what they should runs no one."""
    path = shutil.which("srt")
    if not path:
        return {"ok": None, "said": SRT_MISSING}
    tmp = tempfile.mkdtemp(prefix="hansa-try-")
    try:
        full = sandbox_try_settings(box, wt, tmp)
        needs = [str(x) for x in git_needs_open(wt)]
        kept = [str(x) for x in git_needs_kept(wt)]
        if account.LINUX:  # only what an exact entry of the deny list keeps: srt there drops the patterns
            exact = [Path(x).resolve() for x in full["filesystem"]["denyWrite"] if not _glob(x)]
            kept = [x for x in kept if any(e == Path(x).resolve() or e in Path(x).resolve().parents for e in exact)]
        key = hashlib.sha256(json.dumps([path, full, needs, kept], sort_keys=True).replace(tmp, "\0tmp").encode()).hexdigest()
        if key in SANDBOX_TRIES:
            return SANDBOX_TRIES[key]
        ran, said, _ = _srt_true(path, full, tmp, wt)
        bare = {"network": {"allowedDomains": [], "deniedDomains": []},
                "filesystem": {"allowWrite": full_paths([tmp]), "denyRead": [], "denyWrite": []}}
        if ran:
            refused, written, said = _srt_writes(path, full, tmp, wt, needs, kept)
            out = {"ok": True}
            if refused or written or said:
                part = (f"the deny-write patterns keep what git needs open: {refused}" if refused
                        else f"the deny-write patterns do not keep {written}" if written
                        else "the write of what git needs open failed")
                out = {"ok": False, "part": part,
                       "said": said or (f"git cannot write {refused}" if refused else f"a command could write {written}"),
                       "why": f"the sandbox starts, but {part}" + (f": {said}" if said else "")}
        elif not _srt_true(path, bare, tmp, wt)[0]:
            out = {"ok": None, "said": said}  # srt does not run at all: not these settings' doing
        else:
            part = ""
            for name, pick in SANDBOX_PARTS:
                alone = pick(full["filesystem"], full["network"])
                if not any(alone.values()):
                    continue
                fs = {**bare["filesystem"], **{k: v for k, v in alone.items() if k != "network"}}
                if "allowWrite" in alone:
                    fs["allowWrite"] = bare["filesystem"]["allowWrite"] + alone["allowWrite"]
                if not _srt_true(path, {"network": alone.get("network", bare["network"]), "filesystem": fs}, tmp, wt)[0]:
                    part = name
                    break
            out = {"ok": False, "said": said, "part": part or "the settings as a whole (no part alone)"}
        SANDBOX_TRIES[key] = out
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def sandbox_guard(desk: Desk, lane_name: str, kind: str, box: dict, wt: Path) -> None:
    """Try the sandbox a worker or a verifier (`kind`) of this lane is
    about to get (try_sandbox): raise SandboxRefused when srt refuses it. A try that passes clears what an
    earlier one held the lane's runs for."""
    r = try_sandbox(box, wt)
    if r["ok"] is False:
        raise SandboxRefused(r["said"], r["part"], kind, r.get("why", ""))
    if r["ok"]:
        sandbox_clear(desk, lane_name, "work")


SANDBOX_GROUPS = {"work": "its workers and verifiers",
                  "start": "its tasks"}  # held for the machine or the lane, not the sandbox (start_hold)
# What a start held for each cause waits for, and what to do (start_held_text)
START_NEXT = {
    "claude": "its tasks wait, and start by themselves once hansa serve finds it (HANSA_CLAUDE is read as "
              "hansa serve starts: after setting it, restart hansa serve)",
    "repo": "its tasks wait, and start by themselves once the folder is there again",
    "worktree": f"its tasks wait; hansa serve tries again every {START_RETRY} seconds, and they start once git "
                "can prepare it (hansa explain server has git's whole error)"}


def repo_gone_text(lane_name: str, repo: str) -> str:
    """A lane whose repository folder is gone, which it was, and the way out when it was moved or renamed."""
    return (f"its repository folder {repo} is gone (moved or removed); {START_NEXT['repo']}; "
            f"{repo_way_out(lane_name)}")


def repo_way_out(lane_name: str) -> str:
    """In order, as hansa lane remove refuses while the lane has queued tasks or tasks waiting for review, and the
    lane's tasks do not carry over to the lane added again."""
    return (f"if it was moved or renamed: cancel its queued tasks and close those waiting for review (hansa cancel, "
            f"hansa close), then hansa lane remove {lane_name}, then hansa lane add {lane_name} --repo NEW_PATH, "
            f"then queue the tasks again (they do not carry over)")


def sandbox_held(desk: Desk) -> dict:
    """The lanes whose runs' sandbox could not start, as last tried: {lane: {group: {why, part, kind, at, task}}},
    a group as in SANDBOX_GROUPS. A record written before groups ({lane: {why, ...}}) is read by its kind."""
    rec = read_json(desk.state_dir / SANDBOX_HELD, {}) or {}
    lanes = rec.get("lanes") or {} if isinstance(rec, dict) else {}
    out = {}
    for ln, v in lanes.items() if isinstance(lanes, dict) else []:
        if not isinstance(v, dict):
            continue
        groups = {"work": v} if "why" in v else \
            {g: h for g, h in v.items() if g in SANDBOX_GROUPS and isinstance(h, dict)}
        if groups:
            out[ln] = groups
    return out


def start_held_text(h: dict, short: bool = False, lane: str = "") -> str:
    """Why no task starts on a lane held for the machine or the lane (start_hold), and what starts them: in one
    line when short, the reason's first line (git's error may be several). lane: the lane's name, for the way out
    of a repository folder gone (else the entry's own lane, or L)."""
    why = str(h.get("why") or "?")
    if short:
        why = (why.strip().splitlines() or ["?"])[0]
    out = f"{why}; {START_NEXT.get(h.get('cause'), 'its tasks wait')}"
    return out + (f"; {repo_way_out(lane or h.get('lane') or 'L')}" if h.get("cause") == "repo" else "")


def sandbox_held_text(h: dict, zh: bool = False, short: bool = False, lane: str = "", principal: bool = False) -> str:
    """Why a lane's runs are held (an entry of sandbox_held), which of them, and what starts them again, in a
    clause. zh: in Chinese, for the alert, with the diagnostic as it is, quoted. short: the reason's first
    line alone (hansa status), for one held for the machine or the lane (start_held_text), whose lane is `lane`.
    principal: for the principal's alert, which gives its own next step: no commands to run."""
    if h.get("cause"):
        return start_held_text(h, short, lane)
    why = str(h.get("why") or "?")
    if zh:
        kind = {"worker": "工作智能体", "verifier": "核验者", "check": "检查"}.get(h.get("kind"), "运行")
        starts = why.startswith("the sandbox starts, but ")
        problem = "沙箱已启动，但未通过检查" if starts else "沙箱无法启动"
        said = why.removeprefix("the sandbox starts, but ") if starts else why.removeprefix(
            "the sandbox could not start: ")
        return (f"其{kind}的{problem}：「{said}」；这会暂缓其工作智能体和核验者，沙箱试跑通过后会自动恢复"
                + ("（修复后 hansa serve 重新启动或设置改动时会再试）" if principal else
                   "（修复后重启 hansa serve；hansa explain server）"))
    return (f"its {h.get('kind') or 'run'}'s "
            + (why.removeprefix("the ") if why.startswith("the sandbox starts, but ") else
               "sandbox could not start: " + why.removeprefix("the sandbox could not start: "))
            + f"; this holds {SANDBOX_GROUPS['work']}, which start by themselves once a try of the sandbox passes "
            + ("(after a fix, as hansa serve starts again or the settings change)" if principal else
               "(after a fix, restart hansa serve; hansa explain server)"))


def sandbox_clear(desk: Desk, lane_name: str, group: str) -> None:
    """A try of the sandbox of a lane's runs of this group passed: they are no longer held."""
    with desk.lock():
        held = sandbox_held(desk)
        was = group in held.get(lane_name, {})
        if was:
            held[lane_name].pop(group)
            if not held[lane_name]:
                held.pop(lane_name)
            rec = read_json(desk.state_dir / SANDBOX_HELD, {}) or {}
            write_json(desk.state_dir / SANDBOX_HELD, {**(rec if isinstance(rec, dict) else {}), "lanes": held})
    if was:
        desk.event("start_ready" if group == "start" else "sandbox_ready", lane=lane_name, group=group)


def _hold_lane(desk: Desk, lane_name: str, entry: dict, group: str = "work", lanes=()) -> bool:
    """Record a lane's runs of the entry's kind as held (sandbox_held), in its group, and so each of `lanes` too;
    whether the principal's alert (the coordinator, for a start held: start_hold) is to be told, once for each
    lane and reason. A passing sandbox try resets that lane's sandbox notices (sandbox_clear)."""
    names = list(dict.fromkeys([lane_name, *lanes]))
    with desk.lock():
        rec = read_json(desk.state_dir / SANDBOX_HELD, {}) or {}
        rec = rec if isinstance(rec, dict) else {}
        told = [x for x in rec.get("told") or [] if isinstance(x, list)]  # [lane, why]; a reason alone was before lanes
        fresh = []
        held = sandbox_held(desk)
        for n in names:
            prior = held.get(n, {}).get(group)
            # Old active holds inherit the saved notices. A new work hold starts a new stretch;
            # its own notices disappear with it when sandbox_clear removes the work group.
            seen = (prior.get("told", told) if prior else []) if group == "work" else told
            pair = [n, entry["why"]]
            if pair not in seen:
                fresh.append(pair)
            held.setdefault(n, {})[group] = {**entry, "told": [*seen, pair] if pair not in seen else seen} \
                if group == "work" else entry
        desk.state_dir.mkdir(mode=0o700, exist_ok=True)
        write_json(desk.state_dir / SANDBOX_HELD, {"lanes": held, "told": [*told, *(x for x in fresh if x not in told)]})
    return bool(fresh)


def hold(desk: Desk, tid: str, lane_name: str, why: str, part: str = "", kind: str = "") -> None:
    """A run whose sandbox could not start: its task goes back to the queue, held (no try used), and its lane's
    workers and verifiers are recorded as unable to run, for hansa status. The principal's alert is
    told once for each lane and reason until a passing sandbox try clears the hold."""
    why = desk.redact(why)[:600]
    held = {"why": why, "part": part, "kind": kind, "lane": lane_name, "at": now()}
    desk.change(tid, lambda m: None if m["state"] not in UNFINISHED else
                {"state": "cancelled", "phase": "", "error": "cancelled before it started", "finished": now()}
                if m.get("cancel") else
                {"state": "queued", "phase": "", "pid": None, "pid_start": "", "held": held,
                 "error": why, "sandbox_failed": None})
    remove_sandbox_tmp(desk, tid)
    new = _hold_lane(desk, lane_name, {**{k: held[k] for k in ("why", "part", "kind", "at")}, "task": tid})
    desk.event("sandbox_held", task=tid, lane=lane_name, run=kind, why=why, part=part, alert=new)


def start_hold(desk: Desk, tid: str, lane_name: str, e: LaneCannotStart, lanes=()) -> None:
    """A task that could not start for the machine or its lane (LaneCannotStart): as hold, it goes back to the
    queue, no try used, and the lane is held in the group "start" (each of `lanes` too: every lane that takes
    work, when claude is missing), for hansa status, until start_cause_holds says the cause is gone. The
    coordinator is told once for each lane and reason (notify, the event start_held)."""
    why = desk.redact(str(e))[:600]
    held = {"why": why, "part": "", "kind": "", "cause": e.cause, "lane": lane_name, "at": now()}
    desk.change(tid, lambda m: None if m["state"] not in UNFINISHED else
                {"state": "cancelled", "phase": "", "error": "cancelled before it started", "finished": now()}
                if m.get("cancel") else
                {"state": "queued", "phase": "", "pid": None, "pid_start": "", "held": held, "error": why})
    remove_sandbox_tmp(desk, tid)
    names = list(dict.fromkeys([lane_name, *lanes]))
    new = _hold_lane(desk, lane_name, {**{k: held[k] for k in ("why", "cause", "at")}, "task": tid}, "start", names)
    desk.event("start_held", task=tid, lane=lane_name, lanes=names, cause=e.cause, why=why, told=new)


def start_cause_holds(s: dict, lane_name: str, h: dict) -> bool:
    """Whether what kept a lane's task from starting (an entry of the group "start" of sandbox_held) still holds, as
    hansa serve sees it now: claude still not found, the repository folder still not there; for git, until it is
    time to try again (START_RETRY). A lane no longer in settings holds nothing."""
    lane = s["lanes"].get(lane_name)
    if not lane:
        return False
    if h.get("cause") == "claude":
        try:
            claude_bin()
        except RuntimeError:
            return True
        return False
    if h.get("cause") == "repo":
        return not os.path.isdir(lane["repo"])
    at = h.get("at")
    return isinstance(at, (int, float)) and time.time() < at + START_RETRY


@git_folders_kept
def sandbox_retry(desk: Desk, s: dict) -> list:
    """As hansa serve starts: try again the sandbox of each lane's held runs (sandbox_held), a worker's in the
    lane's worktree, so a hold made by earlier code or settings
    does not stay until a task of the lane makes a new try. A try that passes clears the hold; one that fails
    keeps it with the new reason, on the record and on the held tasks. What cannot be tried now (no worktree,
    no srt) is left as it is: a task's start tries it. Returns the (lane, group) still held by a try made here."""
    out = []
    for ln, groups in sandbox_held(desk).items():
        lane = s["lanes"].get(ln)
        for g, h in groups.items() if lane else []:
            if g != "work":  # held for the machine or the lane, not the sandbox: the dispatch looks (start_cause_holds)
                continue
            kind = h.get("kind") or "worker"
            try:
                pname = next((x for x in lane.get("providers", []) if x in s["providers"]), "")
                wt = desk.worktrees_dir / ln
                p = provider_entry(s, pname)
                if not p or not wt.is_dir():
                    continue
                check_git_file(desk, wt)  # the sandbox's settings ask git in the worktree
                box = sandbox_settings(desk, lane, pname, p, wt)["sandbox"]
                r = try_sandbox(box, wt)
            except Exception as e:  # noqa: BLE001 - left held as it is: the next start of a task tries it
                desk.event("sandbox_retry_failed", lane=ln, group=g, error=desk.redact(str(e))[:300])
                continue
            if r["ok"]:
                sandbox_clear(desk, ln, g)
            elif r["ok"] is False:
                e = SandboxRefused(r["said"], r["part"], kind, r.get("why", ""))
                why = desk.redact(str(e))[:600]
                entry = {"why": why, "part": e.part, "kind": kind, "at": now(), "task": h.get("task", "")}
                new = _hold_lane(desk, ln, entry)
                for m in desk.tasks():
                    if m["state"] == "queued" and m.get("held") and (m["held"].get("lane") or m.get("lane")) == ln \
                            and "work" == g:
                        desk.change(m["id"], lambda x: None if x["state"] != "queued" or not x.get("held") else
                                    {"held": {**x["held"], **{k: entry[k] for k in ("why", "part", "at")}},
                                     "error": why})
                desk.event("sandbox_held", task="", lane=ln, run=kind, why=why, part=e.part, alert=new)
                out.append((ln, g))
    return out


def _result_text(content) -> str:
    """The text of a tool result's content: a string, or a list of blocks, each {"type": "text", "text": ...}."""
    if isinstance(content, str):
        return content
    texts = [c.get("text") if isinstance(c, dict) else c for c in content] if isinstance(content, list) else []
    return "\n".join(x for x in texts if isinstance(x, str))


def _bash_says(c: dict, d: dict) -> list:
    """What a Bash call's result said, as texts to look at the start of: its stderr and stdout where the row
    has them, and the result's text (_result_text) without the "Exit code N" line Claude Code puts first."""
    result = d.get("toolUseResult") if isinstance(d.get("toolUseResult"), dict) else {}
    said = _result_text(c.get("content")).lstrip()
    said = re.sub(r"^(Error: )?Exit code \d+\s*\n", "", said).lstrip()
    return [x.lstrip() for x in (result.get("stderr"), result.get("stdout"), said) if isinstance(x, str)]


def sandbox_start_failure(home: Path, sid: str):
    """From a run's session record: (the line, None) when a Bash result says the sandbox could not start
    (SANDBOX_START_FAILED) before any Bash call succeeded; (None, True) once one has succeeded, after which
    there is nothing to look for; (None, False) while neither is in the record yet."""
    calls = set()
    for d in _rows(home, sid) or []:
        content = (d.get("message") or {}).get("content")
        for c in content if isinstance(content, list) else []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("name") == "Bash":
                calls.add(c.get("id"))
            elif c.get("type") == "tool_result" and c.get("tool_use_id") in calls:
                if not c.get("is_error"):
                    return None, True
                for x in _bash_says(c, d):
                    if x.startswith(SANDBOX_START_FAILED):
                        return x.splitlines()[0][:300], None
    return None, False


def srt_when(rec: dict) -> str:
    """When hansa serve tried srt, as month-day hour:minute; '' when the record has no time."""
    return time.strftime("%m-%d %H:%M", time.localtime(rec["at"])) if rec.get("at") else ""


def srt_needed(s: dict) -> bool:
    """Whether some lane has a setup, check or merge check command, which run in srt."""
    return any(ln.get("setup") or ln.get("check") or ln.get("merge_check") for ln in s["lanes"].values())


def srt_problem(desk: Desk, s: dict) -> str:
    """What stops a lane's setup and check from running, as hansa serve last saw srt; before any server has
    tried it, as this process's PATH sees it, and said so. '' when nothing does, or no lane needs srt."""
    if not srt_needed(s):
        return ""
    rec = srt_record(desk)
    if not rec:
        return "" if shutil.which("srt") else (
            "srt MISSING (on the PATH of this command; hansa serve has not tried srt yet, and its PATH may differ): "
            + SRT_MISSING)
    if rec.get("ran"):
        return ""
    when = f", {srt_when(rec)}" if srt_when(rec) else ""
    if not rec.get("found"):
        return f"srt MISSING (as hansa serve saw it{when}): {SRT_MISSING}"
    return (f"srt CANNOT RUN (as hansa serve saw it{when}): it is at {rec.get('path')}, but a sandboxed `true` "
            f"failed: {rec.get('said')}. Setups and checks do not run until this is fixed (hansa explain server)")


def rule(tool: str, path: Path) -> str:
    return f"{tool}(//{str(path).lstrip('/')}/**)"


def no_read_rules(paths) -> list:
    """Rules that deny Claude Code's Read tool each path, a file or a folder with all under it, as given and
    where its link leads."""
    return [r for x in full_paths(paths) for r in (f"Read(//{x.lstrip('/')})", rule("Read", x))]


def is_local(host: str) -> bool:
    return host.lower().split(":")[0] in LOCAL_HOSTS


def write_list(desk: Desk, lane: dict) -> tuple:
    """A lane's write list as a run may be given it: (the folders that pass the fences now, a line for each
    left out). The list is checked on saving, but one saved before a fence was there, or a link pointed
    elsewhere since, would still open what the sandbox keeps closed."""
    good, left = [], []
    given = lane.get("write", [])
    if not isinstance(given, list) or not all(isinstance(x, str) and x.startswith("/") for x in given):
        return [], ["left out of this run: the whole write list: it must be a list of full paths starting with / "
                    "(the write list is changed with hansa lane set)"]
    s = desk.settings()
    kept = kept_from_workers(s, desk.root)[0]
    for x in given:
        said = write_problems([x], lane.get("repo"), desk.root, connected_providers(s), kept, lane.get("env"),
                              other_envs(s["lanes"], lane), lanes=s["lanes"])
        if said:
            left.append(f"left out of this run: {said[0].removeprefix('write cannot include ')} "
                        "(the write list is changed with hansa lane set)")
        else:
            good.append(x)
    return good, left


def lane_env(desk: Desk, lane: dict) -> tuple:
    """A lane's env as a run may be given it: (the variables that pass the checks now, a line for each left
    out). It reaches only what runs in the sandbox (in_sandbox, env_file); the checks are a second line, so
    one saved before a check was there is not passed on."""
    return checked_env(lane.get("env", {}), desk.root)


def sandbox_env(desk: Desk, lane: dict) -> dict:
    """The lane's env as the commands in the sandbox get it: what passes the checks, without the temporary
    folder, which is each run's own."""
    return {k: v for k, v in lane_env(desk, lane)[0].items() if k not in RUN_TMP_VARS}


# What runs in the sandbox before a lane's setup, check and merge check (in_sandbox), and in front of each of a
# worker's Bash commands (env_file), after the lane's env is set: Java and Maven made to work there
# (docs/java-and-maven.md). The sandbox's proxy wants a user and password, which it puts only in HTTPS_PROXY and
# HTTP_PROXY, and Maven reads neither: so a Maven global settings file in $TMPDIR names that proxy, for https and
# http, and MAVEN_ARGS gets `-gs <it>`. Java ignores TMPDIR, and on macOS the sandbox does not let it write its
# own: so JAVA_TOOL_OPTIONS, which every JVM reads, gets -Djava.io.tmpdir. What was there is kept, and nothing is
# added twice. A part that cannot be done (no TMPDIR, no proxy, a path with a space) is skipped, never failing the
# run; it prints nothing, and the password goes only into the file (by printf, a shell builtin, and awk's stdin:
# on no command line). POSIX sh, that bash and zsh read alike; its names start with hansa_ and are unset after it.
JAVA_PRELUDE = r"""hansa_x() { printf '%s' "$1" | LC_ALL=C awk 'BEGIN { RS = "\001"; h = "0123456789abcdef" }
{ s = $0; o = ""
  while ((i = index(s, "%")) > 0) {
    a = index(h, tolower(substr(s, i + 1, 1))); b = index(h, tolower(substr(s, i + 2, 1)))
    if (a && b) { o = o substr(s, 1, i - 1) sprintf("%c", (a - 1) * 16 + b - 1); s = substr(s, i + 3) }
    else { o = o substr(s, 1, i); s = substr(s, i + 1) } }
  s = o s; gsub(/&/, "\\&amp;", s); gsub(/</, "\\&lt;", s); gsub(/>/, "\\&gt;", s)
  gsub(/"/, "\\&quot;", s); gsub(/'\''/, "\\&apos;", s); printf "%s", s }' 2>/dev/null; }
hansa_t=${TMPDIR:-}
case $hansa_t in *[[:space:]]*) hansa_t= ;; esac
[ -z "$hansa_t" ] || [ -d "$hansa_t" ] || hansa_t=
if [ -n "$hansa_t" ]; then
  case " ${JAVA_TOOL_OPTIONS:-} " in
    *" -Djava.io.tmpdir=$hansa_t "*) ;;
    *) JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }-Djava.io.tmpdir=$hansa_t"; export JAVA_TOOL_OPTIONS ;;
  esac
fi
hansa_p=${HTTPS_PROXY:-${HTTP_PROXY:-}}
hansa_r=${hansa_p#*://}
hansa_r=${hansa_r%%/*}
hansa_u= hansa_w= hansa_h= hansa_o=
case $hansa_r in
  *@*) hansa_c=${hansa_r%@*}; hansa_r=${hansa_r##*@}; hansa_u=${hansa_c%%:*}
       case $hansa_c in *:*) hansa_w=${hansa_c#*:} ;; esac ;;
esac
case $hansa_r in
  *:*) hansa_h=${hansa_r%:*}; hansa_o=${hansa_r##*:} ;;
  *) hansa_h=$hansa_r; case $hansa_p in https://*) hansa_o=443 ;; *) hansa_o=80 ;; esac ;;
esac
case $hansa_o in ''|*[!0-9]*) hansa_h= ;; esac
if [ -n "$hansa_t" ] && [ -n "$hansa_p" ] && [ -n "$hansa_h" ]; then
  hansa_f=${hansa_t%/}/hansa-maven-settings.xml
  hansa_h=$(hansa_x "$hansa_h") hansa_u=$(hansa_x "$hansa_u") hansa_w=$(hansa_x "$hansa_w")
  if (umask 077
      { printf '<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">\n  <proxies>\n'
        for hansa_q in https http; do
          printf '    <proxy>\n      <id>hansa-%s</id>\n      <active>true</active>\n      <protocol>%s</protocol>\n' "$hansa_q" "$hansa_q"
          printf '      <host>%s</host>\n      <port>%s</port>\n' "$hansa_h" "$hansa_o"
          [ -z "$hansa_u" ] || printf '      <username>%s</username>\n      <password>%s</password>\n' "$hansa_u" "$hansa_w"
          printf '      <nonProxyHosts>localhost|127.0.0.1</nonProxyHosts>\n    </proxy>\n'
        done
        printf '  </proxies>\n</settings>\n'; } >"$hansa_f") 2>/dev/null; then
    case " ${MAVEN_ARGS:-} " in
      *" -gs $hansa_f "*) ;;
      *) MAVEN_ARGS="${MAVEN_ARGS:+$MAVEN_ARGS }-gs $hansa_f"; export MAVEN_ARGS ;;
    esac
  fi
fi
unset hansa_t hansa_p hansa_r hansa_c hansa_u hansa_w hansa_h hansa_o hansa_f hansa_q; unset -f hansa_x
"""
# Where, on Linux, a setup's, check's or merge check's TMPDIR is: a folder of its own on disk, in the desk's
# .hansa/RUN_TMP_DIR (run_tmp), linked from the run's temporary folder as RUN_TMP_LINK. The run's folder, in the
# system's temporary folder, stays srt's (its sockets want a short path) and the command's CLAUDE_CODE_TMPDIR.
# Java must read TMPDIR as writable: FileStore finds a folder's mount by walking up while the device stays the
# same, so a writable bind of a folder whose parent is the same file system is read-only to it (it takes the
# read-only / or /tmp the bind sits in). Every run's sandbox hides .hansa (desk_private) under an empty tmpfs, and
# srt binds a write-list entry inside a hidden folder back over it, from the folder on disk: so this one is a
# mount of its own, writable in the mount table, whose parent is another device (that tmpfs), and no other run's
# sandbox can read it. It used to be a tmpfs srt mounted in the run's folder: the same answer for Java, but in
# memory, up to half the machine's, which a build's temporary files filled.
RUN_TMP_DIR = "tmp"
RUN_TMP_LINK = "hansa-tmp"
# What runs in the sandbox on Linux before JAVA_PRELUDE (sandbox_prelude). First, the command's TMPDIR moves to
# where the run folder's RUN_TMP_LINK leads when that is a folder it may write (srt bound it); otherwise it stays
# the run's folder. Then git there is given an excludes file in $TMPDIR, hansa-git-excludes-*: the
# excludes git would read with no repository and no command's settings (core.excludesFile from the system's and the
# account's config, else $XDG_CONFIG_HOME/git/ignore or ~/.config/git/ignore), then each of SANDBOX_PLACEHOLDERS
# anchored at the top, so git status there does not list the empty files the sandbox mounts (a build script that
# refuses a tree with untracked files would refuse every one). It is only an ignore: a tracked file of such a name
# is still listed, and git outside the sandbox (what hansa commits, the main checkout) reads none of it. Not the
# repository's info/exclude, which every worktree and the main checkout share, and which is git's own folder, kept
# from workers. Not on macOS, whose sandbox mounts no such files.
# How git is told: with git 2.32 or later, GIT_CONFIG_GLOBAL names hansa-gitconfig-* in $TMPDIR, which includes the
# account's own global config ($GIT_CONFIG_GLOBAL if set, else $XDG_CONFIG_HOME/git/config or ~/.config/git/config,
# then ~/.gitconfig, as git reads them; one there that cannot be read is left out, as git leaves it, since an
# include of it would stop git) and then sets core.excludesFile. So everything there still applies, a
# command's own GIT_CONFIG_COUNT does not remove it, and a repository's own core.excludesFile, or one a lane's env
# or a command sets (git -c, GIT_CONFIG_KEY_n), wins as git means it to: the placeholders show there again. What
# `git config --global` writes there goes to that file, not the account's, and a `--global` read follows no
# include. An older git gets core.excludesFile as GIT_CONFIG_COUNT, GIT_CONFIG_KEY_n and GIT_CONFIG_VALUE_n after
# those set already, which a command setting its own replaces. Commands may run side by side in one TMPDIR, with the
# same $$ (srt gives each a PID namespace of its own), and with other HOME, XDG_CONFIG_HOME or GIT_CONFIG_GLOBAL: so
# each file is written under a mktemp name of its own, then moved to a name ending in a checksum of what it holds
# (hansa_mv). No command reads a file half written or made for other settings; one pair per set of settings stays
# until TMPDIR goes. Nothing is added twice (HANSA_GIT_EXCLUDES, in this TMPDIR), what cannot be done is skipped, and
# nothing is printed; POSIX sh, as JAVA_PRELUDE.
LINUX_PRELUDE = r"""hansa_t=${TMPDIR:-}
if [ -n "$hansa_t" ] && [ -L "${hansa_t%/}/""" + RUN_TMP_LINK + r"""" ]; then
  hansa_t=$(cd -P "${hansa_t%/}/""" + RUN_TMP_LINK + r"""" 2>/dev/null && pwd -P) || hansa_t=
  if [ -n "$hansa_t" ] && [ -d "$hansa_t" ] && [ -w "$hansa_t" ]; then TMPDIR=$hansa_t; export TMPDIR; fi
fi
hansa_t=${TMPDIR:-}
case ${HANSA_GIT_EXCLUDES:-} in "${hansa_t%/}"/hansa-git-excludes-*) hansa_t= ;; esac
hansa_mv() {
  hansa_k=$(cksum <"$1" | tr -cs 0-9 -) && hansa_k=${hansa_k%-} && [ -n "$hansa_k" ] &&
    mv -f -- "$1" "$2-$hansa_k" && printf '%s' "$2-$hansa_k" || { rm -f -- "$1"; return 1; }
}
if [ -n "$hansa_t" ] && [ -d "$hansa_t" ]; then
  hansa_g=$( (unset GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_DIR GIT_WORK_TREE; cd / &&
              git config --includes --path --get core.excludesFile) 2>/dev/null) || hansa_g=
  [ -n "$hansa_g" ] || hansa_g=${XDG_CONFIG_HOME:-${HOME:-}/.config}/git/ignore
  hansa_e=
  hansa_w=$(mktemp "${hansa_t%/}/hansa-part.XXXXXXXX" 2>/dev/null) &&
    { { cat -- "$hansa_g" 2>/dev/null; printf '\n'; printf '/%s\n' """ + " ".join(SANDBOX_PLACEHOLDERS) + r"""; } \
        >"$hansa_w" 2>/dev/null ||
      { rm -f -- "$hansa_w"; false; }; } &&
    hansa_e=$(hansa_mv "$hansa_w" "${hansa_t%/}/hansa-git-excludes" 2>/dev/null) || hansa_e=
  if [ -n "$hansa_e" ]; then
    hansa_v=$(git version 2>/dev/null) || hansa_v=
    hansa_v=${hansa_v#git version }
    hansa_m=${hansa_v%%.*} hansa_v=${hansa_v#*.}
    hansa_v=${hansa_v%%[!0-9]*}
    case $hansa_m in ''|*[!0-9]*) hansa_m=0 ;; esac
    hansa_c=
    if [ "$hansa_m" -gt 2 ] || { [ "$hansa_m" -eq 2 ] && [ "${hansa_v:-0}" -ge 32 ]; }; then
      hansa_w=$(mktemp "${hansa_t%/}/hansa-part.XXXXXXXX" 2>/dev/null) &&
        { (if [ -n "${GIT_CONFIG_GLOBAL:-}" ]; then hansa_x=$GIT_CONFIG_GLOBAL hansa_y=
           elif [ -n "${HOME:-}" ] || [ -n "${XDG_CONFIG_HOME:-}" ]; then
             hansa_x=${XDG_CONFIG_HOME:-$HOME/.config}/git/config hansa_y=${HOME:+$HOME/.gitconfig}
           else hansa_x= hansa_y=; fi
           for hansa_f in "$hansa_x" "$hansa_y"; do
             [ -z "$hansa_f" ] || { [ -e "$hansa_f" ] && [ ! -r "$hansa_f" ]; } ||
               git config -f "$hansa_w" --add include.path "$hansa_f" || exit 1
           done
           git config -f "$hansa_w" core.excludesFile "$hansa_e") 2>/dev/null || { rm -f -- "$hansa_w"; false; }; } &&
        hansa_c=$(hansa_mv "$hansa_w" "${hansa_t%/}/hansa-gitconfig" 2>/dev/null) || hansa_c=
    fi
    if [ -n "$hansa_c" ]; then
      GIT_CONFIG_GLOBAL=$hansa_c HANSA_GIT_EXCLUDES=$hansa_e; export GIT_CONFIG_GLOBAL HANSA_GIT_EXCLUDES
    else
      hansa_n=${GIT_CONFIG_COUNT:-0}
      case $hansa_n in ''|*[!0-9]*) hansa_n=0 ;; esac
      eval "GIT_CONFIG_KEY_$hansa_n=core.excludesFile GIT_CONFIG_VALUE_$hansa_n=\$hansa_e"
      export "GIT_CONFIG_KEY_$hansa_n" "GIT_CONFIG_VALUE_$hansa_n"
      GIT_CONFIG_COUNT=$((hansa_n + 1)) HANSA_GIT_EXCLUDES=$hansa_e; export GIT_CONFIG_COUNT HANSA_GIT_EXCLUDES
    fi
  fi
fi
unset hansa_t hansa_e hansa_g hansa_n hansa_v hansa_m hansa_c hansa_x hansa_y hansa_f hansa_w hansa_k; unset -f hansa_mv
"""


def sandbox_prelude(linux: bool | None = None) -> str:
    """What runs in the sandbox before a lane's commands and in front of each of a worker's Bash commands:
    LINUX_PRELUDE on Linux (`linux`, by default this machine's), then JAVA_PRELUDE."""
    return (LINUX_PRELUDE if (account.LINUX if linux is None else linux) else "") + JAVA_PRELUDE


def with_prelude(command: str) -> str:
    """A command for /bin/sh -c with sandbox_prelude run first, in the same sandbox: the command itself then runs
    in a shell of its own, as it would alone, with what the prelude exported."""
    return sandbox_prelude() + "exec /bin/sh -c " + shlex.quote(command)


def in_sandbox(desk: Desk, lane: dict, command: str) -> str:
    """A lane's command (setup, check) as srt is given it to run with /bin/sh -c: with the lane's env set
    inside the sandbox, by env there (`exec /usr/bin/env K=V ... /bin/sh -c COMMAND`), then sandbox_prelude
    (with_prelude). srt itself, the script around it and the git it runs get hansa's environment, so nothing a
    lane's env names is looked up, loaded or read outside the sandbox."""
    env = sandbox_env(desk, lane)
    if not env:
        return with_prelude(command)
    return ("exec /usr/bin/env " + " ".join(shlex.quote(f"{k}={v}") for k, v in env.items())
            + " /bin/sh -c " + shlex.quote(with_prelude(command)))


def env_file(desk: Desk, tid: str, lane: dict) -> dict:
    """How a worker's Bash commands get the lane's env and sandbox_prelude: {"CLAUDE_ENV_FILE": a file of
    `export K='V'` lines, then the prelude}. Claude Code reads the file itself (it is in the task's raw folder,
    .hansa, which no worker can write or read) and runs its content in front of each Bash command, in the same
    shell, inside its sandbox, where the sandbox's proxy variables and the command's TMPDIR are set. Claude
    Code starts without the lane's env, so its own lookups (git, the sandbox's helpers, its shell, MCP servers)
    use hansa's environment."""
    env = sandbox_env(desk, lane)
    f = desk.raw_dir(tid) / "lane-env.sh"
    write_text(f, "".join(f"export {k}={shlex.quote(v)}\n" for k, v in env.items()) + sandbox_prelude(), mode=0o600)
    return {"CLAUDE_ENV_FILE": str(f)}


def no_read(desk: Desk) -> tuple:
    """What the principal keeps workers from reading (settings, workers_may_not_read), as a run may be given
    it: (the paths that pass the checks now, a line for each left out). The list is checked on saving, but a
    lane's repository, a worktree or a folder on the PATH may have come under one since: that one is left out.
    One that cannot be applied for any other reason (a pattern character in a name, or where a link now leads)
    stops the run: RuntimeError, saying which entry and why (no_read_stop); so does a desk or home folder whose
    path has a pattern character (desk_paths_problem), as the rules for the desk's folders and the logins would
    close other folders; and so does an account's list of desks that is there but cannot be read
    (desks_list_problem), as the other desks on it could not be hidden from the run."""
    moved = desk_paths_problem(desk, run_homes()) or desks_list_problem()
    if moved:  # the deny rules for the desk's own folders and the logins would close other folders
        raise RuntimeError(f"hansa starts no run (worker, verifier, setup or check): {moved}")
    good, said, stops = no_read_parts(desk.settings(), desk.root)
    if stops:
        raise RuntimeError(stop_text(stops))
    return good, [f"left out of this run: {x.removeprefix(DENY_AT)} (the principal changes the list on the web "
                  "page, Settings)" for x in said]


def desk_private(desk: Desk) -> list:
    """What of the desk no worker or verifier may read: its keys and state, and the
    coordinator's notes (notes/) and card (CLAUDE.md), the project's and the principal's working knowledge,
    which a task does not need."""
    from .up import desks_file
    return [desk.secrets_dir, desk.state_dir, desk.notes_dir, desk.root / "CLAUDE.md", desks_file().parent]


SESSION_FILES = (".claude", "CLAUDE.md", "CLAUDE.local.md")  # a coordinator's settings, memory and copy of the card


def session_private(desk: Desk) -> list:
    """What of the folder hansa notify on or notify-launch recorded for the coordinator's session (up.recorded_folders)
    no worker or verifier, setup or check may read: SESSION_FILES there. Built in, as notes/ is. Left out, stopping
    nothing: all of them when the folder is the desk or in it, or a lane's repository or in one; and each the
    principal's list would refuse (deny_split) or that would make a rule Claude Code splits (path_rule_problem)."""
    from .up import recorded_folders
    s = desk.settings()
    lanes = s.get("lanes") if isinstance(s.get("lanes"), dict) else {}
    repos = [r for _, r in lane_repos(s) if r.startswith("/")]
    out = []
    for f in recorded_folders(desk):
        if any(_above(x, f) for x in [str(desk.root), *repos]):
            continue
        given = [os.path.join(f, n) for n in SESSION_FILES]
        out += [x for x in deny_split(given, desk.root, lanes)[0] if not path_rule_problem(x)]
    return out


def paths_problem(desk: Desk, wt) -> str:
    """path_rule_problem for the folders hansa writes rules for when it starts a worker or verifier: the desk's private ones (desk_private), the worktree, what the principal keeps from workers; '' for
    none. One that would split is never dropped: nothing starts until it moves."""
    for x in full_paths([*desk_private(desk), wt, *no_read(desk)[0]]):
        why = path_rule_problem(x)
        if why:
            return why
    return ""


def desk_read_rules(desk: Desk) -> list:
    """desk_private as rules that deny Claude Code's Read tool: each folder with all under it, the card itself."""
    return [rule("Read", d) for d in desk_private(desk)[:3]] + [f"Read(//{str(desk.root / 'CLAUDE.md').lstrip('/')})"]


def _entries(folder) -> set:
    """The names in `folder`; none where it cannot be read."""
    try:
        return {e.name for e in os.scandir(folder)}
    except OSError:
        return set()


def _all_but(folder: str, keep: list, extra=()) -> list:
    """The paths in `folder` (its entries, and the names `extra` there or not) with all under them, but `keep`: an
    entry that holds one of them is gone into, so only what is beside it is given."""
    out = []
    for n in sorted({*_entries(folder), *extra}):
        x = os.path.join(folder, n)
        if any(_above(k, x) for k in keep):
            continue
        out += _all_but(x, keep) if any(_above(x, k) for k in keep) else [x]
    return out


def read_paths_around(paths, keep) -> list:
    """Deny the entries alongside a readable path. Claude Code's file tools cannot allow a child
    of a denied folder, so walk down to that child without denying any of its parents."""
    out = []
    for path in paths:
        inside = [k for k in keep if _above(path, k)]
        if not inside:
            out.append(path)
        elif not any(_above(k, path) for k in inside):
            out.extend(spelling for child in _all_but(path, inside) for spelling in path_spellings(child))
    return out


def desk_fence_rules(desk: Desk, wt: Path, tmp: str, *, keep_open=()) -> list:
    """desk_fence as rules that deny Claude Code's file tools, which srt's denyRead does not hold. A deny rule there
    wins over any allow rule, so none for the whole desk nor for every run's temporary folder: one for each of the
    desk's entries but worktrees/ (those there now and the names hansa makes, cli.DESK_FILES), each lane's worktree
    but the run's own `wt`, and each run's temporary folder there now but its own `tmp`. What holds `wt` or its git
    folders (a lane's repository inside the desk) is gone into, not closed. A desk path whose rule Claude Code would
    split stops the run, as the other rules' do (argv_rules_problem); a temporary folder's is not one hansa made
    (path_rule_problem), and is left out."""
    from .cli import DESK_FILES, desk_spellings
    lanes = desk.settings().get("lanes")
    keep = [str(wt), *map(str, git_folders(wt))]
    trees = str(desk.worktrees_dir)
    inside = [*_all_but(str(desk.root), [*keep, trees], DESK_FILES),
              *_all_but(trees, keep, lanes if isinstance(lanes, dict) else ())]
    root = str(desk.root)
    paths = [d + x[len(root):] for x in inside for d in desk_spellings(desk)]  # a rule matches the path as written
    runs = [os.path.join(r, n) for r in full_paths(dict.fromkeys([WORKER_TMP_ROOT, tempfile.gettempdir()]))
            for n in sorted(_entries(r)) if n.startswith(RUN_TMP_PATTERN[:-1])]
    runs = [x for x in runs if not any(_above(x, k) or _above(k, x) for k in [*keep, *([tmp] if tmp else [])])
            and not path_rule_problem(x)]
    return no_read_rules(read_paths_around(list(dict.fromkeys(paths + runs)), keep_open))


def worker_home_denials() -> list:
    """The built-in home paths kept from workers, without missing shell startup paths."""
    home = Path(account_home())
    # Leave missing shell startup paths out so Linux's sandbox makes no placeholders in the home folder.
    return [home / ".claude", *(home / f for f in home_secrets()
                               if f not in HOME_STARTS[0][1] or os.path.exists(home / f))]


def worker_read_denials(desk: Desk, *, account_codex: bool = True) -> list:
    """The read fence shared by worker sandboxes and file content admission. account_codex=False omits only
    that built-in's source entry, before resolving and deduplicating: the adapter may exempt packages from
    it, but never from a different rule that resolves to the same path."""
    providers = connected_providers(desk.settings())
    homes = [config_home(desk, n, p) for n, p in providers.items()
             if isinstance(p, dict) and isinstance(p.get("config_dir", ""), str)]
    homes += [Path(p[adapter_kind(p)["home_field"]]) for p in providers.values() if adapter_kind(p)]
    home_denials = [x for x in worker_home_denials()
                   if account_codex or str(x) != os.path.join(account_home(), ".codex")]
    return full_paths([*desk_private(desk), *(h for h in homes if h.is_absolute()),
                       *home_denials, *no_read(desk)[0], *session_private(desk),
                       *other_desks_hidden(desk)])


def lane_read_denials(desk: Desk, pname: str, p: dict) -> list:
    """The denied paths shared by a run's sandbox and Claude Code's file tools, before the desk fence."""
    return full_paths([*desk_private(desk), config_home(desk, pname, p), *worker_read_denials(desk)])


@_one_look
def worker_file_rules(desk: Desk, closed: list, wt: Path, tmp: str, home: Path) -> list:
    """Give Claude Code the sandbox's denials, with room for the run's own files.

    Claude Code stores oversized tool results in projects/<project>/<session>/tool-results in its
    config home. Keep projects open for those results and deny fixed paths within it by pattern,
    so the launch arguments stay bounded as Claude Code accumulates history.
    """
    projects = full_paths([home / "projects"])
    keep = [*full_paths([wt, tmp]), *projects]
    folders = [
        *(f"*/{name}" for name in ("memory", "tiny_memory", "bagel", "cloud-snapshots", "connector-downloads",
                                  ".session-aliases")),
        *(f"*/*/{name}" for name in ("subagents", "workflows", "remote-agents", "mcp-tasks")),
    ]
    # Transcripts and their compacted copies, metadata (including temp files), recordings and proposals.
    files = ("*.json", "*/*.jsonl", "*/*.jsonl.*", "*/*.json", "*/*.json.*", "*/*.cast",
             "*/*/*.json*", "*/*/*.cast", "*/*/*.md")
    patterns = [*files, *folders, *(f"{folder}/**" for folder in folders)]
    shell = [Path(account_home()) / f for f in HOME_STARTS[0][1]]
    rules = [*no_read_rules(read_paths_around(closed, keep)), *desk_fence_rules(desk, wt, tmp, keep_open=keep),
             *no_read_rules(shell), *(f"Read(//{path.lstrip('/')}/{pattern})" for path in projects
                                      for pattern in patterns)]
    return list(dict.fromkeys(rules))


def other_desks_hidden(desk: Desk) -> list:
    """The other desks on the account's list (desk.other_desks), each in every spelling, and the list itself:
    hidden from every run, as its own desk is. A desk that holds this one or one of its lanes' repositories (git's
    folders there are the run's) is hidden but for what holds them (holding_desks_parts). Left out: a path with a
    pattern character or that would make a rule Claude Code splits (no run of that desk starts either:
    desk_paths_problem)."""
    repos = [r for _, r in lane_repos(desk.settings()) if r.startswith("/")]
    paths = [x for d in other_desks(desk.root) if not any(_above(d, r) for r in repos) for x in path_spellings(d)]
    return [x for x in full_paths([*paths, *holding_desks_parts(desk.root, repos), desks_file()])
            if not path_rule_problem(x) and not pattern_chars(x)]


RUN_TMP_PATTERN = "hansa-*"  # the name of every run's temporary folder: make_worker_tmp's, run_tmp's, a try's


def run_tmp_patterns() -> list:
    """srt's patterns for every run's temporary folder: RUN_TMP_PATTERN in WORKER_TMP_ROOT (a worker's) and in the
    system's temporary folder (a setup's, check's or try's run folder), each spelling; none in a folder whose path
    srt would read as a pattern itself."""
    roots = full_paths(dict.fromkeys([WORKER_TMP_ROOT, tempfile.gettempdir()]))
    return [os.path.join(r, RUN_TMP_PATTERN) for r in roots if not _glob(r)]


def is_run_tmp(path: str) -> bool:
    """Whether `path` is one of the runs' temporary folders run_tmp_patterns covers."""
    return any(os.path.dirname(path) == os.path.dirname(x) and os.path.basename(path).startswith(RUN_TMP_PATTERN[:-1])
               for x in run_tmp_patterns())


def _under_run_tmp(path: str) -> bool:
    """Whether `path` or any ancestor directory matches run_tmp_patterns (e.g., a desk/repo under /tmp/hansa-*)."""
    cur = Path(path)
    for cand in (cur, *cur.parents):
        if is_run_tmp(str(cand)):
            return True
    return False


def desk_fence(desk: Desk, wt: Path, mine, closed) -> tuple:
    """What keeps a run to its own of the desk and of the runs' temporary folders: (denyRead: the desk in each of
    its spellings (cli.desk_spellings) and every run's temporary folder (run_tmp_patterns); allowRead: the worktree
    `wt`, its git folders where they are in the desk (a lane's repository inside it) or under a path matched by
    run_tmp_patterns (such as a temporary desk under /tmp/hansa-*), and the run's own temporary
    folders `mine`, on Linux a setup's or check's TMPDIR in .hansa among them (run_tmp)). srt's allowRead wins over
    a denyRead it is in, so the worktree and git's folders are re-allowed only outside what stays closed
    (`closed`, the rest of the run's denyRead); `mine` are made for this run alone."""
    from .cli import desk_spellings
    spellings = full_paths(desk_spellings(desk))
    common, own = git_folders(wt)
    git = [x for x in dict.fromkeys([common, own])
           if any(_above(d, str(x)) for d in spellings) or _under_run_tmp(str(x))]
    allow = []
    for x in full_paths([wt, *git]):  # what is in the desk, under each spelling the desk is denied by
        rest = next((x[len(d):] for d in spellings if x == d or x.startswith(d.rstrip("/") + "/")), None)
        allow += [x] if rest is None else [d + rest for d in spellings]
    allow = [x for x in allow if not any(_above(c, x) for c in closed)]
    return spellings + run_tmp_patterns(), list(dict.fromkeys(allow + full_paths([m for m in mine if m])))


def lane_sandbox(desk: Desk, lane: dict, pname: str, p: dict, wt: Path, mine=(), *, read_denials=None) -> tuple:
    """What a lane's sandbox lets through, for its workers (Claude Code's sandbox) and for its setup and
    check (srt): (the hosts it may reach, {"denyRead": the desk's keys, state, notes and card (desk_private), the recorded
    coordinator's folder's Claude Code files (session_private), every provider's Claude
    Code folder (the login and the session records of whoever runs on it) and ~/.claude, whichever provider
    this run uses, the built-in logins and keys, what the principal keeps from workers, and the rest of the
    desk and the other runs' temporary folders (desk_fence), "allowRead": what of those this run reads (its
    worktree, its own temporary folders `mine`), "denyWrite": git's data, "allowWrite": the lane's write
    list}). Each adds the worktree and a temporary folder to what may be written."""
    moved = next((w for x, what in ((wt, "the worktree"), (lane.get("repo"), "the lane's repository")) if x
                  for w in [pattern_path_problem(x, what, "git's data in it")] if w), "")
    if moved:  # git_write_deny's rules there would close another folder
        raise RuntimeError(f"hansa starts no run (worker, verifier, setup or check): {moved}")
    make_git_write_deny(wt)  # before anything starts in the sandbox
    deny = lane_read_denials(desk, pname, p) if read_denials is None else list(read_denials)
    fence, opened = desk_fence(desk, wt, mine, deny)
    deny += [x for x in fence if x not in deny]
    # the write list holds build or test tools' cache folders; denyRead and denyWrite still win within them
    allow = full_paths(write_list(desk, lane)[0])
    return list(lane.get("network", [])), {"denyRead": deny, "allowRead": opened, "denyWrite": git_write_deny(wt),
                                           "allowWrite": allow}


def sandbox_settings(desk: Desk, lane: dict, pname: str, p: dict, wt: Path, tmp: str = "", *, read_denials=None) -> dict:
    """Claude Code's Bash sandbox for a task or verification worker, enforced by the operating system:
    any command, but files changed only in the worktree (and the lane's write list) and never git's
    history, no reading of keys and logins, nor of the desk but the worktree or of other runs' temporary folders
    but its own (`tmp`, make_worker_tmp), no network but the lane's list, and no keys in the environment. It never
    falls back to running unsandboxed."""
    hosts, fs = lane_sandbox(desk, lane, pname, p, wt, [tmp], read_denials=read_denials)
    network = {"allowedDomains": hosts, "strictAllowlist": True}
    if any(is_local(h) for h in hosts):
        # macOS: a worker may bind ports and reach the whole loopback (Seatbelt allows outbound to localhost:*,
        # every service there). Linux ignores it: bubblewrap gives each sandbox a loopback of its own.
        network["allowLocalBinding"] = True
    if not fs["allowWrite"]:
        del fs["allowWrite"]
    return {"sandbox": {
        "enabled": True,
        "failIfUnavailable": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "filesystem": fs,
        "network": network,
        "credentials": {"envVars": [{"name": v, "mode": "deny"} for v in KEY_VARS]},
    }}


def project_write_deny(wt: Path) -> list:
    """Keep a lane command from changing settings a later worker would load, including ignored files.
    Linux srt binds literal paths (including absent top-level names) and drops globs. Find existing nested
    settings on disk there. A new nested name has no bind. Stubbing every name in every ordinary directory
    would prevent a build from removing those directories and still miss directories made during the command."""
    wt = Path(wt)
    names = (*PROJECT_SETTINGS_NAMES, ".mcp.json")
    fixed = list(names)
    if account.LINUX:
        folders = [wt]
        while folders:
            folder = folders.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if entry.name in names:
                            if entry.is_symlink():  # bwrap pins the target, leaving the link itself replaceable
                                raise SrtCannotRun(f"cannot protect project settings link {entry.path} on Linux: "
                                                   "the sandbox binds the link's target")
                            fixed.append(Path(entry.path).relative_to(wt))
                        elif (folder != wt or entry.name != ".git") and entry.is_dir(follow_symlinks=False):
                            folders.append(Path(entry.path))
            except OSError as e:
                raise SrtCannotRun(f"cannot check for project settings in {e.filename}: {e.strerror}") from e

    roots = full_paths([wt])
    paths = full_paths(Path(root) / name for root in roots for name in fixed)
    for path in paths:
        why = pattern_path_problem(path, "the project settings path", "project settings")
        if why:
            raise SrtCannotRun(why)
    return paths + [f"{root}/**/{name}" for root in roots for name in (*names, *NESTED_CLAUDE_SETTINGS)]


def srt_settings(desk: Desk, lane: dict, pname: str, p: dict, wt: Path, tmp: str,
                 own: str = "") -> dict:
    """srt's settings for a lane's setup or check: the sandbox of the lane's workers, writing in the
    worktree, the temporary folder `tmp`, the command's own on disk (`own`, run_tmp) and the lane's write list.
"""
    hosts, fs = lane_sandbox(desk, lane, pname, p, wt, [tmp, own])
    network = {"allowedDomains": hosts, "deniedDomains": []}  # srt refuses settings without deniedDomains
    if any(is_local(h) for h in hosts):
        network["allowLocalBinding"] = True
    mine = [wt, tmp, *([own] if own and own != tmp else [])]
    return {"network": network, "filesystem": {"allowWrite": full_paths(mine) + fs["allowWrite"],
                                               "denyRead": fs["denyRead"], "allowRead": fs["allowRead"],
                                               "denyWrite": [*fs["denyWrite"], *project_write_deny(wt)]}}


def run_tmp(desk: Desk, name: str) -> tuple:
    """The temporary folders of one lane command (`name`: setup, check), each made for it alone (mode 700):
    (the run's folder, in the system's temporary folder, for srt and the command's CLAUDE_CODE_TMPDIR; the folder
    for its TMPDIR). On Linux the second is on disk, in the desk's .hansa/RUN_TMP_DIR, which every run's sandbox
    hides, and the run's folder links to it as RUN_TMP_LINK, which LINUX_PRELUDE follows (see RUN_TMP_DIR); both
    are removed when the command ends. Elsewhere, and where the desk's path holds a space (a TMPDIR many build
    tools break on, and JAVA_PRELUDE leaves alone), both are the run's folder."""
    tmp = tempfile.mkdtemp(prefix=f"hansa-{name}-")
    if not account.LINUX or re.search(r"\s", str(desk.state_dir)):
        return tmp, tmp
    try:
        root = desk.state_dir / RUN_TMP_DIR
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        own = tempfile.mkdtemp(prefix=f"hansa-{name}-", dir=root)
        os.symlink(own, Path(tmp) / RUN_TMP_LINK)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return tmp, own


def in_srt(desk: Desk, tid: str, name: str, lane: dict, pname: str, p: dict, wt: Path) -> tuple:
    """What a lane's setup or check (`name`) runs in: (srt, its settings file in the task's raw folder,
    a temporary folder made for this run, the command's own (run_tmp: on Linux on disk, the TMPDIR LINUX_PRELUDE
    gives it; elsewhere the same folder)). srt ignores the TMPDIR it is given and sets its own from
    CLAUDE_CODE_TMPDIR (else /tmp/claude), so the caller sets both to the run's folder. Whoever runs the command
    removes both after it; finish and finish_check remove what is left behind (sandbox_tmp); both stay on the
    task as run_folders, which outlives the run, so sweep finds what the command left by them. srt is tried first
    with these settings (try_srt): when it cannot run, SrtCannotRun, and nothing runs."""
    try:
        check_git_file(desk, wt)  # lane_sandbox asks git in the worktree
    except GitFileChanged as e:
        raise RuntimeError(git_file_changed(desk, tid, e)) from None
    tmp, own = run_tmp(desk, name)
    f = desk.raw_dir(tid) / f"{name}-sandbox.json"
    desk.change(tid, lambda m: {"sandbox_tmp": [*m.get("sandbox_tmp", []), *dict.fromkeys([tmp, own])],
                                "run_folders": [*(m.get("run_folders") or []), *dict.fromkeys([tmp, own])]})
    try:
        write_json(f, srt_settings(desk, lane, pname, p, wt, tmp, own=own))
        srt = try_srt(desk, f, tmp, wt)
    except SrtCannotRun:
        for x in (tmp, own):
            shutil.rmtree(x, ignore_errors=True)
        raise
    return srt, str(f), tmp, own


def remove_sandbox_tmp(desk: Desk, tid: str, take_pictures: bool = True) -> None:
    """The srt settings of a task's setup and check, once they have ended, the lane's env file, and their temporary folders
    still there (one stopped midway leaves its own), and the worker's own temporary folder (worker_tmp). The run's
    pictures are kept with the task first (pictures.take), unless take_pictures is false or the task is blocked:
    block keeps those of a blocked run (_set_aside_pictures)."""
    if not bench_revoke(desk, tid):
        desk._bench_removing.add(tid)
        return  # Serve retries cleanup after teardown, without waiting under the desk lock.
    for name in ("setup", "check"):
        (desk.state_dir / "runs" / tid / f"{name}-sandbox.json").unlink(missing_ok=True)
    (desk.state_dir / "runs" / tid / "lane-env.sh").unlink(missing_ok=True)  # the ended worker's (env_file)
    (desk.state_dir / "runs" / tid / GIT_AT_START).unlink(missing_ok=True)  # its run's start (note_git_at_start)
    m = desk.meta(tid)
    if m.get("worker_tmp") and take_pictures and m.get("state") != "blocked":  # the pictures the run left for the
        # principal, before its folder goes (hansa/pictures.py)
        pictures.take(desk, tid, m["worker_tmp"], next(
            (i for i, r in enumerate(m.get("worker_tmps") or [], 1) if r.get("path") == m["worker_tmp"]), 0))
    for t in [*m.get("sandbox_tmp", []), *([m["worker_tmp"]] if m.get("worker_tmp") else [])]:
        shutil.rmtree(t, ignore_errors=True)
    gone = {t: not os.path.lexists(t) for t in [m.get("worker_tmp")] if t}
    desk.change(tid, lambda x: {"sandbox_tmp": [], "worker_tmp": "", "worker_tmps": [
        {**r, "removed": gone[r["path"]]} if r.get("path") in gone else r for r in x.get("worker_tmps") or []]})
    if getattr(desk, "_bench_removing", None):
        desk._bench_removing.discard(tid)


def make_worker_tmp(desk: Desk, tid: str) -> str:
    """A temporary folder for one worker run, its alone (mode 700), recorded as the task's worker_tmp so
    remove_sandbox_tmp removes it however the run ends, and in worker_tmps, which outlives the run: each run's
    path, and whether it was removed (hansa show says). Claude Code gets it as CLAUDE_CODE_TMPDIR, makes its
    per-user folder (the TMPDIR of the worker's commands) and its sockets in it; and as TMPDIR, where its own
    sandbox makes its proxy sockets (srt-mux-*.sock, claude-http-*.sock) and, on Linux, the empty folders it
    mounts over paths it hides (claude-empty-*), which it leaves when it ends. So its path is kept short:
    under /tmp, not the server's TMPDIR (a long path under /var/folders on macOS)."""
    tmp = tempfile.mkdtemp(prefix=f"hansa-{tid}-", dir=WORKER_TMP_ROOT)
    mark = run_mark(desk, tid)  # the run's HANSA_RUN, given with its folder (worker_env)
    desk.change(tid, lambda x: {"worker_tmp": tmp, "worker_tmps": [*(x.get("worker_tmps") or []),
                                                                   {"path": tmp, "removed": None, "mark": mark}]})
    # the folder for pictures to show the principal (hansa/pictures.py), in the per-user folder Claude Code would make
    # (commands_tmp), where the worker's commands may write; made now, so that it is there for any provider
    Path(commands_tmp(tmp)).mkdir(mode=0o700, exist_ok=True)
    Path(pictures.folder(tmp)).mkdir(mode=0o700)
    attachments = desk.meta(tid).get("attachments", [])
    if attachments:
        folder = Path(tmp) / "attach"
        folder.mkdir()
        for a in attachments:
            copy_file(desk.attachment_dir(tid) / a["name"], folder / a["name"])
    return tmp


def run_mark(desk: Desk, tid: str) -> str:
    """A marker made for one run, that no other run has (task ids repeat from desk to desk, and one account may
    run several desks): HANSA_RUN=<it> in the environment of what hansa starts for the run, recorded on the task
    (run_marks, which outlives the run), so sweep finds what the run left by it and never another desk's."""
    mark = uuid.uuid4().hex
    desk.change(tid, lambda x: {"run_marks": [*(x.get("run_marks") or []), mark]})
    return mark


def tmp_mark(desk: Desk, tid: str, tmp: str) -> str:
    """The run marker recorded with a worker run's folder (make_worker_tmp)."""
    return next((r.get("mark") or "" for r in desk.meta(tid).get("worker_tmps") or [] if r.get("path") == tmp), "")


def commands_tmp(tmp: str) -> str:
    """The TMPDIR a worker's commands see, given the run's folder (make_worker_tmp) as CLAUDE_CODE_TMPDIR:
    the per-user folder Claude Code makes in it, claude-<uid>, on macOS and Linux alike. Workers are told it
    in full, since Claude Code refuses a command whose paths it cannot place, as one after `cd "$TMPDIR/x"`."""
    return os.path.join(tmp, f"claude-{os.getuid()}")


def lane_allow(desk: Desk, lane: dict, wt: Path) -> list:
    """The worktree's files plus the lane's own commands, for its workers and verifiers alike.
    Git rules a lane still lists from before are left out: hansa does the committing, and read-only git needs
    no rule. So are the other rules saved before they were refused (refused_rule): a bare WebFetch, one that would
    reach Claude Code as several."""
    files = [rule(t, wt) for t in ("Read", "Edit")]  # Edit covers Write
    return files + ["TodoWrite"] + list(dict.fromkeys(r for r in lane.get("allow", []) if not refused_rule(r)))


def worker_tool_args(denied: list, allowed: list) -> list:
    tools = list(WORKER_TOOLS)
    grants = []
    for rule in allowed:
        name = rule.partition("(")[0]
        if name in ("Monitor", "Agent", "Task"):  # command monitors use Bash permissions; never preapprove a WebSocket
            continue  # nor a subagent launch: worker_hooks decides which run
        if name in ("WebFetch", "WebSearch") and not refused_rule(rule):
            if name not in tools:
                tools.append(name)
        elif name not in WORKER_TOOLS:
            continue
        grants.append(rule)
    return ["--tools", ",".join(tools), "--disallowedTools", *denied, *WORKER_DENIED_TOOLS, "--allowedTools", *grants]


def worker_hooks(wt=None) -> dict:
    """The worker's PreToolUse guards. Given its worktree as the run starts, the Agent guard is also told the agent
    types whose definitions Claude Code is about to read reach further than a plain subagent (worker_agent.py)."""
    from . import worker_agent
    found = worker_agent.reaching(str(wt), account=False) if wt else []  # the account's: read by the hook
    reaching = [worker_agent.ANY] if found is None else found  # ANY: one could not be read; every launch is refused

    def guard(script, *args):
        command = shlex.join([sys.executable, "-I", str(Path(__file__).resolve().with_name(script)), *args])
        # A command hook blocks on exit 2. A missing interpreter or script, or one that fails, must block as well.
        return [{"type": "command", "command": f"{command} || exit 2"}]
    return {"PreToolUse": [{"matcher": "^Monitor$", "hooks": guard("worker_monitor.py")},
                           {"matcher": "^Agent$|^Task$", "hooks": guard("worker_agent.py", *reaching)}]}


def bench_revoke(desk, tid, wait=False):
    bench = getattr(desk, "_bench", None)
    return bench.revoke(tid, wait=wait) if bench else True
