"""Start, continue, resume and wrap up workers and verifiers."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from . import after, pictures, project_files
from .desk import (
    HOME_STARTS, LANE_MAX_TURNS, LANE_TIMEOUT_MIN, Desk, account_home, provider_entry,
    argv_rules_problem, now, read_json, work_lane_problem, write_json, write_text,
)
from .run_checks import merge_minutes, bash_minutes, bash_default_minutes, bash_limits, own_merge_check
from .run_processes import oom_begin, with_oom_score, sweep, proc_start, recording_start
from .run_providers import (
    NO_MODEL_SWITCH, NO_SHARED_CHECKLIST_ENV, provider_program, adapter_of, worker_adapter,
    adapter_label, provider_env, isolated, safety_stopped, provider_stamp,
)
from .run_records import (
    config_home, notes_of, last_call, _rows, background_left, FORKED_ROWS, own_session, forked_before,
    continued_usage, run_usage, add_usage, usage_from_record, read_detail,
)
from .run_sandbox import (
    SETUP_SCRIPT, UPDATE_SCRIPT, VERIFY_ALLOW, WORKER_ALLOW, WORKER_DENIED_TOOLS, GIT_DENY,
    SrtCannotRun, sandbox_guard, rule, no_read_rules, write_list, lane_env, in_sandbox, env_file,
    no_read, session_private, desk_read_rules, desk_fence_rules, lane_read_denials, worker_file_rules,
    other_desks_hidden, sandbox_settings, in_srt, remove_sandbox_tmp, make_worker_tmp, tmp_mark,
    commands_tmp, lane_allow, worker_tool_args, worker_hooks,
)
from .run_worktrees import (
    LaneCannotStart, git_folders_kept, no_hooks, full_paths, GitFileChanged, expected_git_line,
    check_git_file, git_file_changed, wgit, PROJECT_FILES_MANIFEST, PROJECT_FILES_DONE,
    clear_project_files, prepare,
)
from .states import UNFINISHED

PROTOCOL = """You are a worker on task {tid} in lane {lane}. You work only in this directory,
on branch task/{tid}, which was made for this task.
- Do not commit: when you end, hansa commits everything you changed here. To look at your
  work, git status, git diff, git log and git show are allowed.
- hansa does not commit a change to a path with a folder named `.claude`, `.codex` or `.agents` at
  any depth (a file or link with one of those names too), so do not change such paths; if the task
  needs one changed, say so in the report: the principal changes them outside a task.
- On Linux the sandbox puts empty files where the paths it protects under .claude/ are missing, so
  while you work git status may list untracked files there that you did not make. Leave them: do not delete
  them or report them as a change. The sandbox removes them and hansa never commits them.
- Do not push, do not switch branches, do not touch other directories.
- You work in a sandbox; inside it any command runs. Your temporary folder, {tmp}, is yours
  alone for this run and is removed when it ends: put scratch files there, not in this directory.
  Write its path out in full in commands, not as $TMPDIR: Claude Code cannot see what a variable
  stands for, and refuses a command whose paths it cannot place.
- To try a line taken from a build or other script (one that holds rm, say), write it to a script
  file in your temporary folder and run that with sh: `sh {tmp}/probe.sh`, not `bash -c "..."`.
  Claude Code refuses a shell -c it cannot check, such as one that runs rm; a script file runs.
- If a command you need is refused, say which one and why you need it in your report;
  do not look for a way around the refusal.
- `git stash` is refused, `git stash list` too, and one refused part refuses the whole command
  line. To see a file as it was before your changes: `git show HEAD:path`.
- A later command cannot stop a background process an earlier one started (kill is refused):
  stop background work within the command that started it, or wait for it there.
- Before changing a message, a name or a behaviour, search the tests for it and run the ones
  that mention it.
- In tests you write: wait for the thing itself (a file, a line, a state), not a fixed few seconds,
  and give any time limit seconds of room; check what the code does and the words that matter,
  not whole sentences; skip a test the sandbox cannot run (one that binds a local port, say) with
  the reason in the skip, rather than leave it failing or delete it.
{long}- Before you report a change done, use it as its user would, as far as the sandbox allows and
  without paid calls to a model or another outside service (run the command, call the code), and
  say in the report what you saw; if you could not, say why.
- When you change what a page or a command shows, say in the report what it showed before and
  what it shows now, for the case you changed.
- For visible changes (page, screen, printed document, chart, command output), save pictures in `HANSA_PICTURES_DIR`.
  Use PNG, JPEG or WebP, up to 8 per run and 2 MiB each. Name each for what it shows.
  Where applicable, save one at desktop width, one at phone width and one per language.
  Keep keys, tokens, passwords and people's private data out of every picture.
  The principal checks them on the page without reading code. Changes nobody sees need no pictures.
- When the task says to leave something as it is, or not to do something yet, leave it, even where
  a change looks better, and name it in the report.
- End with a report. Before you write it, read the task's text once more and go through what it
  asks, one thing at a time. Say first what you left out, did only in part or did another way
  than asked, and why, a step you did not take out of caution too; if there is nothing of the
  kind, say so. Then what you changed, and how you checked it. Be plain and brief, but leave
  nothing of the first part out to keep it short.
  The report's last line is `Changelog: ` and one sentence on the change for the project's users,
  or `Changelog: none` when they would not notice it. A follow-up writes that line for the
  whole change as it stands on its branch, not only for this round.
  The report's numbers come from this run, not from earlier text.
  Stop or wait for any background work you started before you write the report: your last message
  is taken as your report.
- When the task itself is wrong: if you find, once you have looked, that building what it says
  would be building the wrong thing (it says something about the code that is not so, two of its
  demands cannot both hold, or it would lose data or break what works), do not build that part,
  and do not put an idea of your own in its place. Do the parts that do not depend on it, and
  give the matter one line of your report, near the top, that can be understood by itself:
  `Question: `, what you found, and what you propose. Nobody answers while you run; the task
  comes back with the answer. A small doubt is no question: take the reading that serves the
  task's purpose, and say in the report which one you took.
- Nobody will wake you later: wait for your own work before you report.
"""


VERIFY_PROTOCOL = """You are a worker in lane {lane}, checking another worker's finished task. You are
on branch task/{tid}, a copy of that task's branch made for this check; nothing here is merged.
- Change files as your checks need (undo code, add a throwaway test), but do not commit; hansa sets
  your changes aside when you end. For undoing, `git checkout <commit> -- <path>` and
  `git restore` are allowed here.
- On Linux the sandbox puts empty files where the paths it protects under .claude/ are missing, so
  while you work git status may list untracked files there that nobody made. Leave them: do not delete
  them or report them as a change. The sandbox removes them and hansa never commits them.
- Do not push, do not switch branches, do not touch other directories.
- You work in a sandbox; inside it any command runs. Your temporary folder, {tmp}, is yours
  alone for this run and is removed when it ends: put scratch files there, not in this directory.
  Write its path out in full in commands, not as $TMPDIR: Claude Code cannot see what a variable
  stands for, and refuses a command whose paths it cannot place.
- To try a line taken from a build or other script (one that holds rm, say), write it to a script
  file in your temporary folder and run that with sh: `sh {tmp}/probe.sh`, not `bash -c "..."`.
  Claude Code refuses a shell -c it cannot check, such as one that runs rm; a script file runs.
- If a command you need is refused, say which one and why in your report; do not look for a way around it.
- `git stash` is refused, `git stash list` too, and one refused part refuses the whole command
  line. To see a file as it was before your changes: `git show HEAD:path` (before the task's, the
  base commit the task names: `git show <base>:path`).
- A later command cannot stop a background process an earlier one started (kill is refused):
  stop background work within the command that started it, or wait for it there.
- For visible changes, take your own pictures of what you saw and save them in `HANSA_PICTURES_DIR`.
  Use PNG, JPEG or WebP, up to 8 per run and 2 MiB each. Keep private data and credentials out.
- After the notes, before the verdict line, give `Not looked at:` its own line after a blank line or a heading for a short list.
  In plain words, say what you did not see or try that someone might assume you did (width, language, browser,
  state, page opened from outside). If there is nothing to list, write `Not looked at: nothing I know of`.
{long}- Stop or wait for any background work you started before you write your report: your last
  message is taken as your report.
- Nobody will wake you later or answer questions: wait for your own work before you report.
"""

LONG_RUNS = """- Run a long build or test suite in the foreground, in one Bash call with a timeout long enough
  for it: give the Bash tool's timeout, in milliseconds, up to {bash_ms} ({bash_min} minutes, the most
  one call may run here). A call that gives none stops after {default_min} minutes. The lane's check
  may run {check_min} minutes, so a command near that is long. Never start one in the background and
  end your turn while it runs: when your turn ends, your run ends, and what it was waiting for is lost.
"""

VERIFY_TASK = """Find out, by running things, whether task {id} does what it asked. Its change is
`git diff {base}..{head}`, already on this branch. Do not fix anything.

1. Before you run anything, list what the task asked for, from its own text and, for a follow-up,
   this round's note, not from the worker's report. Find each in the change: done, done in part, not done, or
   done another way. Then read the report, and name what it leaves out or calls done that is not.
2. Then run.
   - If the change adds or changes tests: undo the code part of the change (keep the tests) and
     run only the tests it adds or changes, selected by name (one test, a class, or a name pattern,
     as the project's test runner allows), not their whole file or suite. Also undo each part the task
     asks for, in turn, run only the tests that concern that part, selected the same way, and name
     each part no test fails without. Then put the code back. Each defect the task names needs a
     test that fails with the code undone; one that still passes does not test the change. A test
     the task asks for to cover behaviour that already worked (coverage) may pass either way:
     judge it on whether it tests what its name says.
   - Run what the task is about the way a user or caller would meet it.
   - Try the edge cases you can think of: empty or missing values, data or settings left from
     before the change, errors, other languages.
   - Run the project's whole check at most once, at the end, and only if you need to.
3. Read the code only to decide what to run and to explain what you saw.
4. For text or documentation, compare what it says with the code it describes.
"""

UPDATE_NOTE = """
Before you started, hansa merged {base} as it is now into this branch, which holds the earlier task's
work. The merge conflicts in these files, which now hold git's conflict markers (<<<<<<< this branch,
======= then {base}, >>>>>>> end): {files}. Settle each conflict by editing the file so it keeps what
both sides need, and remove every marker. Do not run git merge or commit: when you end, hansa's commit
completes the merge. Then do what the task says.
"""
UPDATE_CLEAN_NOTE = """
Before you started, hansa merged {base} as it is now into this branch, which holds the earlier task's
work; it merged without conflicts.
"""
# A lane's setup or check command up to this long (the page takes up to 1000 characters) is in a worker's
# instructions whole; a longer one (saved some other way) is whole in a
# file in the run's folder, which the instructions name (around_note)
COMMAND_SHOWN = 4000
# A lane's turn and time limits are a circuit breaker, set high: a worker that reaches one
# was given a task too big or unclear, or got stuck. Its notes show where it went.
CEILING = "the task was probably too big or unclear, or the worker got stuck"
STOPPED_NOTE = "(Stopped at the ceiling before it wrote its report. Its notes along the way, to see what went wrong:)\n\n"
LATE_NOTE = "\n\n(Written after that, when a background notice came in:)\n\n"


def resumed_worker_argv(raw: Path, wt=None) -> list:
    """Keep the saved sandbox, file fences and lane grants, applying today's built-in tool policy."""
    argv = json.loads((raw / RESUME_ARGV).read_text(encoding="utf-8"))
    deny, allow = argv.index("--disallowedTools"), argv.index("--allowedTools")
    start = argv.index("--tools") if "--tools" in argv else deny
    # Earlier hansa denied Monitor, and Agent (Task), wholesale. Only their forms worker_hooks lets through are
    # available now.
    fences = [r for r in argv[deny + 1:allow] if r not in ("Monitor", "Agent", "Task") and r not in WORKER_DENIED_TOOLS]
    argv[start:] = worker_tool_args(fences, argv[allow + 1:])
    at = argv.index("--settings") + 1
    argv[at] = json.dumps({**json.loads(argv[at]), **NO_MODEL_SWITCH, "hooks": worker_hooks(wt)})
    argv[argv.index("--session-id")] = "--resume"
    return argv


def with_setup(desk: Desk, tid: str, argv: list, lane: dict, pname: str, p: dict, wt: Path) -> list:
    """The worker command, preceded by the lane's setup command when it has one (see SETUP_SCRIPT), and after that
    by hansa's clearing of the project settings the setup may have left (project_files, run on its own: outside the
    sandbox, Python isolated from the worktree and the environment), which then execs the worker."""
    if not lane.get("setup"):
        return argv
    raw = desk.raw_dir(tid)
    (raw / "setup.log.done").unlink(missing_ok=True)  # an earlier try's mark says nothing about this one
    (raw / PROJECT_FILES_DONE).unlink(missing_ok=True)
    srt, settings, tmp, own = in_srt(desk, tid, "setup", lane, pname, p, wt)
    line = expected_git_line(desk, wt) or "(unknown, so no git runs here)"
    clear = [sys.executable, "-I", str(Path(project_files.__file__).resolve()), str(raw / PROJECT_FILES_MANIFEST),
             str(raw / PROJECT_FILES_DONE), str(wt), "--"]
    return ["/bin/sh", "-c", SETUP_SCRIPT, "hansa-setup", in_sandbox(desk, lane, lane["setup"]), str(raw / "setup.log"), str(raw / "run.err"),
            line, tmp, srt, settings, own, no_hooks(), *clear, *argv]


def cancelled_before_start(desk: Desk, tid: str) -> bool:
    """A task cancelled while hansa prepared it ends there, and its worker never starts."""
    m = desk.change(tid, lambda x: {"state": "cancelled", "phase": "", "error": "cancelled before it started",
                                    "finished": now()} if x.get("cancel") else None)
    if m:
        desk.event("task_finished", task=tid, state="cancelled", provider=m.get("provider"), error=m["error"])
    return bool(m)


def not_started(desk: Desk, tid: str, e: Exception) -> None:
    """Record why a task could not start; one cancelled meanwhile stays cancelled."""
    machine = isinstance(e, SrtCannotRun)  # the lane's setup could not run: not the task's doing
    why = desk.redact(f"could not start: the lane's setup could not run: {e}" if machine else f"could not start: {e}")[:600]
    desk.change(tid, lambda m: None if m["state"] not in UNFINISHED else
                {"state": "cancelled", "phase": "", "error": "cancelled before it started", "finished": now()}
                if m.get("cancel") else {"state": "failed", "phase": "", "error": why, "finished": now(),
                                         "machine_problem": machine})
    remove_sandbox_tmp(desk, tid)
    desk.event("task_not_started", task=tid, error=why)
    desk.failed_starts.pop(("task", tid, desk.meta(tid).get("launch")), None)


def total_time_note(lane: dict, meta: dict, turns: int, adapter: dict | None) -> str:
    """The run's limits, claim time and what happens at a stop, for its launch instructions."""
    verifying = meta.get("kind") == "verify"
    began = time.strftime("%H:%M", time.localtime(meta["started"]))
    included = "lane setup" if verifying else "lane setup and the check after you end"
    report = "your verdict and report" if verifying else "your report"
    verdict = ", and a verdict on what you reached is worth more than none" if verifying else ""
    clock = (f"- This run may take {lane.get('timeout_min', LANE_TIMEOUT_MIN)} minutes in all, counted from {began} "
             f"(this machine's local time, shown by `date`), including {included}.\n")
    if adapter:
        return (clock + f"  hansa stops the run at a ceiling of {turns} (counting {adapter.get('turn_unit', 'turns')}) "
                "or when time is up, and keeps only what you have written in your messages as the report "
                "because it cannot continue the run.\n"
                f"  Write down what you find as you go, a few lines at a time, and write {report} "
                f"well before either limit{verdict}.\n")
    return (clock + f"  Your ceiling is {turns} (counted in Claude Code turns).\n"
            f"  hansa stops the run at either limit and gives you one short chance to write {report}{verdict}.\n")


def around_note(desk: Desk, lane: dict, meta: dict, lane_name: str = "", tmp: str = "") -> str:
    """What hansa runs around a task or verification worker, for its instructions: the lane's setup and
    check as hansa runs them, and its merge check when that runs another command (the lane's env is set for the
    worker's commands too), keys hidden, each whole. One longer than COMMAND_SHOWN is written whole to a file in
    the run's folder `tmp` (make_worker_tmp), which the worker may read, and named. A verifier
    is told how the task's own run of the check ended only on the task's own lane, named by lane_name."""
    def shown(command: str, name: str) -> str:
        text = desk.redact(command)
        if len(text) <= COMMAND_SHOWN or not tmp:
            return f"`{text}`"
        f = Path(tmp) / f"lane-{name}-command.txt"
        write_text(f, text + "\n")
        return (f"`{text[:200]} ...` (the command is {len(text)} characters long; it is whole in "
                f"{f}, which you may read)")
    out = []
    if lane.get("setup"):
        out.append(f"- Before you started, hansa ran the lane's setup in this worktree: {shown(lane['setup'], 'setup')}")
    if not lane.get("check"):
        out.append("- This lane has no check command: hansa runs nothing here after you end.")
    elif meta.get("kind") == "verify":
        parent = read_json(desk.tasks_dir / meta.get("parent", "-") / "meta.json") or {}
        ran = parent.get("check") or {}
        if parent.get("lane") != lane_name or ran.get("command") != lane["check"]:
            ran = {}  # another lane's run (its env, its sandbox), or an older check: not this command's result
        went = (" hansa could not run it for the task itself." if ran.get("could_not_run") else
                f" The task's own run of it {'passed' if ran['ok'] else 'failed'}."
                if ran.get("ok") in (True, False) else "")
        out.append("- hansa judges a task here by the lane's check, run in its worktree in this sandbox: "
                   f"{shown(lane['check'], 'check')}{went} You may run the same command yourself.")
    else:
        out.append("- After you end, hansa runs the lane's check here, in the same sandbox, and judges the "
                   f"task by it: {shown(lane['check'], 'check')}")
        out.append("- So run yourself only the tests related to your change, not the whole check.")
    if own_merge_check(lane):
        out.append("- Before it merges a task, not after the task ends, hansa runs the lane's merge check on the task "
                   "merged with the base branch, in this worktree and the same sandbox; a merge check that fails "
                   f"merges nothing: {shown(lane['merge_check'], 'merge-check')}")
    return "".join(x + "\n" for x in out)


# A follow-up (hansa retry) goes on in its parent's conversation when it can (continuation decides, in one place):
# its start forks the parent's session (claude -p --resume P --fork-session --session-id NEW), with its instructions
# rendered for the new task (--system-prompt-snapshot off), and its first message (CONTINUED_NOTE, then its task
# text) says what changed since that conversation stopped. A repeated verification of the same task goes on in the
# earlier verification's conversation the same way (CONTINUED_VERIFY_NOTE); never a verification in a worker's, nor
# a follow-up in a verifier's. Claude Code's auto memory stays off for every run (provider_env, isolated).
CONTINUED_NOTE = """You go on here, in a new task, from your earlier conversation (task {parent}).
- The new task is {tid}, on branch {branch}. {left}; the worktree, {wt}, is on that
  branch now{at}.
- Other tasks may have used this worktree in between: files git does not track (build outputs, ignored files)
  may be gone or different.
- Your temporary folder is a new, empty one: {tmp}. The old one is gone, and nothing you had running is running.
- Your instructions are now this new task's, its time limit and when it started included.
- Look before you rely on what you remember: `git status`, `git log`.
{update}
The new task follows.

"""
# A repeated verification of the same task (hansa verify ID again) goes on in the earlier verification's
# conversation, the same way: its first message is this, then what the coordinator asked it to look at, or GO_ON
CONTINUED_VERIFY_NOTE = """You go on here, in a new verification, from your earlier conversation (verification {earlier}).
- The new verification is {tid}. What you verify is the same: task {task}, at commit {commit}.
- The worktree, {wt}, is clean again at that commit. {kept}
- Other tasks may have used this worktree in between: files git does not track (build outputs, ignored files)
  may be gone or different.
- Your temporary folder is a new, empty one: {tmp}. The old one is gone, and nothing you had running is running.
- Your instructions are now this new verification's, its time limit and when it started included.
- Look before you rely on what you remember: `git status`.

"""
VERIFY_KEPT = {"ref": "What you had changed there for your checks is not in it: hansa keeps it under {ref}, which "
                      "git can show (`git show {ref}`, `git diff {commit} {ref}`).",
               "error": "What you had changed there for your checks is not in it: hansa could not keep it under a "
                        "ref of its own, so it went to git's stash when the worktree was next used.",
               "none": "hansa keeps nothing you had changed there: you left no changes, or they were removed since."}
# A try hansa starts again by itself after its last try was cut off (restarted) goes on in that try's conversation
# the same way: its first message is this, and a verification's the same with RESTART_VERIFY_WORK
RESTART_NOTE = """You go on here, in a new try of this same {what} ({tid}), from your conversation in its last try.
- Your last try ended because {ended}.
- The call you were in the middle of did not finish: what it was doing may be half done, and its result is lost.
{work}- Other tasks may have used this worktree in between: files git does not track (build outputs, ignored files)
  may be gone or different.
- Your temporary folder is a new, empty one: {tmp}. The old one is gone, and nothing you had running is running.
- Your instructions are now this try's, its time limit and when it started included.
- Look before you rely on what you remember: {look}.
{update}
"""
RESTART_WORK = "- {left}; the worktree, {wt}, is on branch {branch} at {head} now.\n"
RESTART_VERIFY_WORK = ("- What you verify is the same: task {task}, at commit {commit}. The worktree, {wt}, is clean "
                       "again at that commit. {kept}\n")
RESTART_KEPT_AGAIN = " What you leave changed when this try ends takes its place there."
RESTART_GO_ON = "Go on with the task where you stopped, and end with your report, as your instructions say.\n"
VERIFY_LOOK = ("The coordinator asks you to look in particular at: {note}\n"
               "End with your verdict on the whole change, in the form your instructions give.\n")
VERIFY_GO_ON = ("Go on where you stopped, with what you had not reached, and end with your verdict on the whole "
                "change, in the form your instructions give.\n")


def restart_note(desk: Desk, meta: dict, going_on: dict, wt, head: str, commit: str, tmp: str, update: str) -> str:
    """The first message of a try that goes on in its last try's conversation (restarted): why that try ended,
    where its work is now (a worker's: committed and carried on, or nothing left; a verification's: its worktree
    clean at the task's commit again, and where its scratch changes went), its new temporary folder."""
    tid = meta["id"]
    if meta.get("kind") == "verify":
        kept = VERIFY_KEPT["ref" if meta.get("scratch_ref") else "error" if meta.get("scratch_error") else "none"]
        kept = kept.format(ref=meta.get("scratch_ref") or "", commit=commit[:12]) + (
            RESTART_KEPT_AGAIN if meta.get("scratch_ref") else "")
        work = RESTART_VERIFY_WORK.format(task=meta.get("parent") or "", commit=commit[:12], wt=wt, kept=kept)
        what, look, go_on = "verification", "`git status`", VERIFY_GO_ON
    else:
        began = going_on.pop("nothing_left", None)
        carried = going_on.pop("commit", "")
        left = (f"hansa committed what you had left as commit {carried[:12]}" if began is None else
                "You had left nothing to commit" + (", so the branch starts where your last try's started"
                                                    if began == head else ""))
        work = RESTART_WORK.format(left=left, wt=wt, branch=f"task/{tid}", head=head[:12])
        what, look, go_on = "task", "`git status`, `git log`", RESTART_GO_ON
    return RESTART_NOTE.format(what=what, tid=tid, ended=going_on.get("ended") or "it was cut off", work=work,
                               tmp=tmp, look=look, update=update.strip() + "\n" if update else "") + go_on


def earlier_verifications(desk: Desk, meta: dict) -> list:
    """The verifications of the same task as this one (its parent) that hansa started before it, newest first: the
    only conversations a verification may go on in (continuation). Never a worker's, nor another task's."""
    try:
        own = int(str(meta.get("id") or "")[1:])
    except ValueError:
        return []
    out = [m for m in desk.tasks() if m.get("kind") == "verify" and m.get("parent") == meta["parent"]
           and str(m.get("id") or "")[1:].isdigit() and int(m["id"][1:]) < own and m.get("session_id")
           and m.get("state") != "blocked"]  # a blocked run's conversation is never gone on in (block)
    return sorted(out, key=lambda m: int(m["id"][1:]), reverse=True)


def continuation(desk: Desk, meta: dict, lane_name: str, pname: str, p: dict, model: str):
    """Whether this start of a task goes on in an earlier conversation, the one place that decides it: a follow-up
    (hansa retry) in that of the task it follows up, a verification in that of the latest earlier verification of
    the same task that it can go on from. {"from": that task's id, "session": its session id} when it does,
    {"new": why not, in plain words} when it starts a new conversation, None for a task that is no follow-up and a
    verification of a task never verified before. It goes on only on its first run, on the earlier one's lane,
    with the provider and model of the earlier one's last run, when that run left a record and the installed Claude
    Code has the switches it needs (lacks_switches); a follow-up only from the base the parent's work is on. An
    earlier one that itself went on is no reason against: its own (forked) session is forked again. A verification
    never goes on in a worker's conversation, nor a follow-up in a verifier's. A later try that hansa starts again by
    itself (the task has attempts) goes on, or not, in its own last try's conversation instead (restarted)."""
    if meta.get("attempts") or meta.get("earlier_runs"):  # hansa starts it again by itself (restarted)
        lost = [a for a in meta.get("attempts") or [] if isinstance(a, dict) and a.get("kind") == "conversation"]
        if lost:  # once: this start is not a continued one, so it cannot end so again (conversation_lost)
            return {"new": lost[-1].get("error") or "Claude Code could not go on in an earlier conversation"}
        return restarted(desk, meta, lane_name, pname, p, model)
    if not meta.get("parent"):
        return None
    verifying = meta.get("kind") == "verify"
    what = "verification" if verifying else "task"
    if verifying:  # of the same task only: a follow-up's verification is of a new task id, so it starts anew
        earlier = earlier_verifications(desk, meta)
        if not earlier:
            return None
    else:
        earlier = [read_json(desk.tasks_dir / meta["parent"] / "meta.json", {}) or {}]
    if earlier[0].get("state") == "blocked":  # never gone on in, nor forked (block)
        return {"new": f"the earlier {what} is blocked: its provider's safety check stopped it"}
    if not verifying and earlier[0].get("kind") == "verify":
        return {"new": "the earlier task is a verification, whose conversation a worker never continues"}
    if not verifying and meta.get("fresh"):
        return {"new": "it starts over from the base branch (--fresh), so the earlier conversation's work is not on its branch"}
    if not verifying and not meta.get("start_from"):
        return {"new": "it starts from the base branch, not from the earlier task's commit"}

    def why_not(e: dict) -> str:
        sid = e.get("session_id") or ""
        last = "" if verifying else "'s last run"
        if e.get("lane") != lane_name:
            return f"it runs on lane {lane_name}, not on {e.get('lane') or '(none)'}, where the earlier {what} ran"
        if e.get("provider") != pname:
            return f"it runs on {pname}, not on {e.get('provider') or '(none)'}, which the earlier {what}{last} used"
        if (e.get("model_asked") or "") != model:
            return (f"it runs model {model}, not {e.get('model_asked') or '(unknown)'}, which the earlier "
                    f"{what}{last} used")
        if adapter_of(p):
            return f"the earlier {what} ran on the {adapter_label(p)}, which leaves no conversation to go on from"
        if not (sid and any(config_home(desk, pname, p).glob(f"projects/*/{sid}.jsonl"))):
            return f"the earlier {what}'s conversation record is not on this machine (Claude Code removes old ones)"
        return ""
    reasons = [why_not(e) for e in earlier]
    if all(reasons):  # of several earlier verifications, the newest one's says why
        why = reasons[0] if len(earlier) == 1 else f"{reasons[0]} ({earlier[0]['id']}, the latest)"
        return {"new": why}
    if lacks := lacks_switches(provider_program(p)):
        return {"new": lacks}
    parent = earlier[reasons.index("")]  # the latest one it can go on from
    psid, own = parent.get("session_id") or "", parent.get("conversation") or {}
    # Claude Code's answers count the whole conversation in (FORK_FACTS 2): of a parent that itself went on
    # from its own parent's, the part before it too, so a chain's third task counts only its own part
    before = parent.get("usage") or {}
    if own.get("from") and own.get("own") == psid:
        before = add_usage(own.get("before") or {}, before)
    if verifying:
        return {"from": parent["id"], "session": psid, "before": before}
    began = (parent.get("run_start") or {}).get("commit")  # where its last run started: then nothing was left
    nothing = parent.get("head") == began if began else parent.get("commits") == 0
    return {"from": meta["parent"], "session": psid, "before": before, **({"nothing_left": True} if nothing else {})}


# Why a try hansa starts again by itself went on from its last try's conversation: the kinds of attempt record that
# cut a run off (finish), in plain words for the try's first message (RESTART_NOTE) and hansa show
CUT_OFF = {"network": "the connection to the provider dropped",
           "killed": "the system stopped it (exit {exit})",
           "limit": "the provider reached a usage limit and had to rest",
           "credit": "the provider's credit ran out and it had to rest",
           "login": "the provider's login was lost and it had to rest until it was back"}


def restarted(desk: Desk, meta: dict, lane_name: str, pname: str, p: dict, model: str) -> dict:
    """For continuation: whether a try hansa starts again by itself (the task has attempts, or earlier_runs) goes on
    in its last try's conversation. It does when that try was cut off (CUT_OFF: a dropped connection, a kill by the
    system, a usage limit, a lost login), on this lane, provider and model, not on the Codex adapter, left a record
    with a model's reply in its own part, and, of a worker, its work is what this try starts from (interrupted_restart:
    carried on, or nothing left to carry). {"from": the task's own id, "session": that try's, "again": its kind,
    ...} when it does, {"new": why not} when not."""
    last = next((a for a in reversed(meta.get("attempts") or []) if isinstance(a, dict)), {})
    launch = meta.get("launch") or ""
    stopped = [r for r in meta.get("earlier_runs") or []
               if isinstance(r, dict) and launch and r.get("launch") == launch]
    if stopped:  # its last run went back to the queue without an attempt record (sandbox_failed, keep_lost_run)
        return {"new": f"its last run did not end on its own: {stopped[-1].get('why') or 'hansa stopped it'}"}
    if not last:
        return {"new": "hansa does not know how its last run ended"}
    if last.get("kind") not in CUT_OFF:
        return {"new": f"its last try was not cut off: {last.get('error') or 'it ended on an error'}"[:300]}
    sid = last.get("launch") or last.get("session_id") or ""
    if not sid:
        return {"new": "its last try left no conversation record on this machine"}
    if (last.get("lane") or "") != lane_name:
        return {"new": f"it runs on lane {lane_name}, not on {last.get('lane') or '(not recorded)'}, "
                       "where its last try ran"}
    if last.get("provider") != pname:
        return {"new": f"it runs on {pname}, not on {last.get('provider') or '(none)'}, which its last try used"}
    if (last.get("model") or "") != model:
        return {"new": f"it runs model {model}, not {last.get('model') or '(unknown)'}, which its last try used"}
    if adapter_of(p):
        return {"new": f"its last try ran on the {adapter_label(p)}, which leaves no conversation to go on from"}
    home = config_home(desk, pname, p)
    if not any(home.glob(f"projects/*/{sid}.jsonl")):
        return {"new": "its last try left no conversation record on this machine"}
    # its own part: of a try that itself went on from an earlier conversation, the rows it copied are not its own
    if not any(d.get("type") == "assistant" and (d.get("message") or {}).get("model") not in (None, "<synthetic>")
               for d in _rows(home, own_session(desk, {**meta, "session_id": sid})) or []):
        return {"new": "its last try never reached the model, so its conversation holds nothing to go on from"}
    going = {"from": meta["id"], "session": sid, "again": last["kind"],
             "ended": CUT_OFF[last["kind"]].format(exit=last.get("exit"))}
    if meta.get("kind") != "verify":  # a verification's worktree is cleaned back to its task's commit each time
        restart = meta.get("restart") or {}
        carried = restart.get("source") == "earlier run's commit"
        if carried and not restart.get("why"):
            going["commit"] = restart.get("commit") or ""
        elif restart.get("why") == "the interrupted run left no commits":
            going["nothing_left"] = (last.get("run_start") or {}).get("commit") or ""
        else:
            why = restart.get("why") or "hansa did not carry it on"
            return {"new": f"its last try's work is not what this try starts from ({why}), so that conversation "
                           "would mislead it"}
    if lacks := lacks_switches(provider_program(p)):
        return {"new": lacks}
    # Claude Code's answers count the whole conversation in (FORK_FACTS 2): the last try's own part, and of a try
    # that itself went on from an earlier conversation, the part before it too
    c = meta.get("conversation") or {}
    before = last.get("usage") or {}
    if c.get("from") and c.get("own") == sid:
        before = add_usage(c.get("before") or {}, before)
    return {**going, "before": before}


# The switches a continued start needs (start). Read from the help text, not judged by the version: the help names
# each switch itself, while the version that brought each in is not known here (FORK_FACTS stand on 2.1.325)
CONTINUE_SWITCHES = ("--resume", "--fork-session", "--session-id", "--system-prompt-snapshot")
_HELP_SEEN: dict = {}  # program file -> its help text, read once per server start (and again once it is replaced)


def lacks_switches(program: str) -> str:
    """Why the installed Claude Code cannot start a continued run, in plain words; '' when its help text lists every
    switch the start needs (CONTINUE_SWITCHES). A help text that cannot be read counts as lacking them."""
    try:
        st = os.stat(program)
        key = (program, os.path.realpath(program), st.st_mtime_ns, st.st_size)
    except OSError as e:
        return f"Claude Code ({program}) could not be looked at ({e.strerror or e})"
    if key not in _HELP_SEEN:
        try:
            said = subprocess.run([program, "--help"], capture_output=True, text=True, errors="replace",
                                  stdin=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:  # not kept: read again at the next follow-up
            return f"the help text of Claude Code ({program}) could not be read ({type(e).__name__})"
        if said.returncode != 0:
            return f"the help text of Claude Code ({program}) could not be read (exit {said.returncode})"
        _HELP_SEEN[key] = said.stdout + said.stderr
    missing = [x for x in CONTINUE_SWITCHES if not re.search(r"(?<![\w-])" + re.escape(x) + r"(?![\w-])", _HELP_SEEN[key])]
    return (f"the installed Claude Code ({program}) does not list {', '.join(missing)} in its help text, which going "
            f"on in the earlier conversation needs (an older version, say)") if missing else ""


LOST_SEC = 120  # a continued start that ends sooner, with no reply, may be one Claude Code could not go on with


def conversation_lost(desk: Desk, meta: dict, run: dict, err: str, home, sid, began) -> str:
    """Why a continued start (continuation) ended because Claude Code could not go on in that
    conversation (it found no such conversation, or the conversation is too long to go on); '' when it did not end
    so. Told by what such an end looks like, not by Claude Code's wording: the start carried --resume, ended on an
    error within LOST_SEC seconds, and its own part of the record holds no model's reply (a reply Claude Code makes
    up for an error names the model "<synthetic>"). finish asks only once nothing else explained the end: a
    usage limit, a lost login, a refused key or a dropped connection is handled as for any run."""
    c = meta.get("conversation") or {}
    if not (c.get("from") and c.get("own") == meta.get("session_id")) or meta.get("resumed") or meta.get("wrap_up"):
        return ""
    if run and not run.get("is_error") and run.get("subtype") in ("success", None):
        return ""
    took = run.get("duration_ms") / 1000 if isinstance(run.get("duration_ms"), (int, float)) else \
        time.time() - began if began else None
    if took is None or took > LOST_SEC or home is None:
        return ""
    rows = _rows(home, sid)
    if any(d.get("type") == "assistant" and (d.get("message") or {}).get("model") not in (None, "<synthetic>")
           for d in rows or []):
        return ""
    lines = (str(run.get("result") or "") or err).strip().splitlines()
    what = ("verification" if meta.get("kind") == "verify" else "task") + f" {c['from']}" + (
        "'s last try" if c.get("again") else "")  # a try hansa started again by itself (restarted)
    return (f"Claude Code could not go on in the conversation of {what}: the start that went on in it "
            f"ended after {max(0, round(took))} seconds with no reply"
            + (f" ({lines[-1][:160]})" if lines else ""))


@git_folders_kept
def start(desk: Desk, tid: str, lane_name: str, pname: str):
    """Claim a queued task and start its worker. None when the task was no longer queued, or was
    cancelled while hansa prepared it."""
    if tid in getattr(desk, "_bench_removing", ()):
        return None  # Finish the earlier run's folder cleanup before reusing the task.
    try:  # what the machine or the lane lacks holds the task, before anything of it is changed (start_hold)
        provider_program(provider_entry(desk.settings(), pname))
    except RuntimeError as e:
        raise LaneCannotStart(str(e), "claude") from None
    repo = (desk.settings()["lanes"].get(lane_name) or {}).get("repo") or ""
    if repo and not os.path.isdir(repo):
        raise LaneCannotStart(f"its repository folder {repo} is gone (moved or removed)", "repo")
    with desk.lock():  # lane roles may have changed since dispatch chose it
        queued = desk.meta(tid)
        if queued.get("after") and (not after.lane_matches(desk.settings(), queued, lane_name)
                                    or after.pending(queued, desk.tasks())):
            return None
        if work_lane_problem(desk.settings(), lane_name,
                             verifying=queued.get("kind") == "verify" and bool(queued.get("lane"))):
            return None
        meta = desk.transition(tid, ("queued",), state="running", phase="starting", lane=lane_name, provider=pname,
                               started=now(), finished=None, pid=None, pid_start="", error="", timed_out=False,
                               cancel=False, held=None, sandbox_failed=None)
    if not meta:
        return None
    no_read(desk)  # before anything is prepared: an entry that cannot be applied fails the run (not_started)
    s = desk.settings()
    lane, p = s["lanes"][lane_name], provider_entry(s, pname)
    wt, base = prepare(desk, lane_name, lane, meta)
    meta = desk.meta(tid)
    model = (meta.get("model") if p["kind"] == "subscription" else "") or p["model"]  # other providers: their own
    effort = meta.get("effort") or p.get("effort", "")
    effort_from = "task" if meta.get("effort") else "provider" if effort else ""  # views.effort_text says it
    brief = desk.lanes_dir / lane_name / "brief.md"
    verifying = meta.get("kind") == "verify"
    adapter = worker_adapter(p)
    turns = meta.get("max_turns") or lane.get("max_turns", LANE_MAX_TURNS)
    tmp = make_worker_tmp(desk, tid)  # removed by not_started too, should the start fail on the way
    long = LONG_RUNS.format(bash_ms=60000 * bash_minutes(lane), bash_min=bash_minutes(lane),
                            default_min=bash_default_minutes(lane), check_min=merge_minutes(lane))
    system = (VERIFY_PROTOCOL if verifying else PROTOCOL).format(tid=tid, lane=lane_name, tmp=commands_tmp(tmp),
                                                                 long=total_time_note(lane, meta, turns, adapter) + long)
    system += around_note(desk, lane, meta, lane_name, tmp)
    if getattr(desk, "_bench", None) and not getattr(desk, "_bench_off", False) and s["bench"]["enabled"]:
        system += BENCH_NOTE
    if meta.get("attachments"):
        folder = str(Path(tmp) / "attach")
        names = ", ".join(json.dumps(a["name"], ensure_ascii=False) for a in meta["attachments"])
        system += (f"Attachments: {json.dumps(folder, ensure_ascii=False)}; files: {names}. "
                   "Write this folder's path out in full, not as $TMPDIR.\n")
    carrying = (meta.get("run_start") or {}).get("source") == "earlier run's commit"
    if carrying:
        system += ("\nYou carry on an interrupted run of this same task, from that run's commits "
                   f"({meta['run_start']['commit'][:12]}).\n")
    if brief.is_file() and brief.read_text(encoding="utf-8").strip():
        system += "\nStanding instructions for this lane:\n" + brief.read_text(encoding="utf-8")
    sid = str(uuid.uuid4())  # known up front, so a worker stopped before its report still has a record
    argv = [provider_program(p), "-p", "--output-format", "json", "--session-id", sid, "--permission-mode", "acceptEdits",
            "--max-turns", str(turns),
            "--model", model, "--append-system-prompt", system]
    if effort:
        argv += ["--effort", effort]
    conflicts = desk.meta(tid).get("update_conflicts") if meta.get("update") and not carrying else None
    update = ""
    if conflicts is not None:
        note = UPDATE_NOTE if conflicts else UPDATE_CLEAN_NOTE
        update = note.format(base=lane.get("base") or "main", files=", ".join(conflicts))
        argv[argv.index("--append-system-prompt") + 1] += update
    going_on = continuation(desk, meta, lane_name, pname, p, model)
    first = None  # the first message of a run that goes on in an earlier conversation (a follow-up's: then its task text)
    if going_on and going_on.get("from"):
        # Every read of its record leaves out the rows listed here (own_session): a follow-up that went on without
        # the list would count the parent's tokens, replies and notes as its own, so it starts anew instead.
        home = config_home(desk, pname, p)
        try:
            write_json(desk.tasks_dir / tid / FORKED_ROWS,
                       [d["uuid"] for d in _rows(home, going_on["session"]) or [] if isinstance(d.get("uuid"), str)])
        except OSError as e:
            going_on = {"new": f"hansa could not save which rows of the conversation record are the earlier "
                               f"task's ({e.strerror or e}), without which it would count them as its own"}
    if going_on and going_on.get("from"):
        # this task's instructions, not those the parent's conversation began with (FORK_FACTS 3); kept for a
        # resume of its own session (resume, wrap_up) too
        argv[argv.index("--append-system-prompt") + 2:argv.index("--append-system-prompt") + 2] = [
            "--system-prompt-snapshot", "off"]
        head = wgit(desk, wt, "rev-parse", "HEAD")
        commit = meta.get("start_from") or head
        if going_on.get("again"):  # hansa starts it again by itself, after its last try was cut off (restarted)
            first = restart_note(desk, meta, going_on, wt, head, commit, commands_tmp(tmp), update)
        elif verifying:  # its worktree was cleaned back to the task's commit; its scratch changes are under a ref
            was = read_json(desk.tasks_dir / going_on["from"] / "meta.json", {}) or {}
            kept = VERIFY_KEPT["ref" if was.get("scratch_ref") else "error" if was.get("scratch_error") else "none"]
            note = meta.get("verify_note") or ""
            first = CONTINUED_VERIFY_NOTE.format(
                earlier=going_on["from"], tid=tid, task=meta["parent"], commit=commit[:12], wt=wt,
                kept=kept.format(ref=was.get("scratch_ref") or "", commit=commit[:12]), tmp=commands_tmp(tmp)) + (
                VERIFY_LOOK.format(note=note) if note else VERIFY_GO_ON)
        else:
            left = (f"Your earlier task left nothing to commit, so the branch starts at {commit[:12]}, where it started"
                    if going_on.pop("nothing_left", False) else f"hansa committed what you had left as commit {commit[:12]}")
            first = CONTINUED_NOTE.format(
                parent=going_on["from"], tid=tid, branch=f"task/{tid}", left=left, wt=wt, tmp=commands_tmp(tmp),
                at="" if head == commit else f", at {head[:12]}, with the base merged in",
                update=update.strip() + "\n" if update else "") + (
                desk.tasks_dir / tid / "task.md").read_text(encoding="utf-8", errors="replace")
        going_on["own"] = sid
    try:
        check_git_file(desk, wt)  # sandbox_settings asks git in the worktree
    except GitFileChanged as e:
        raise RuntimeError(git_file_changed(desk, tid, e)) from None
    read_denials = lane_read_denials(desk, pname, p)
    box = sandbox_settings(desk, lane, pname, p, wt, tmp, read_denials=read_denials)
    sandbox_guard(desk, lane_name, "verifier" if verifying else "worker", box["sandbox"], wt)  # else held (hold)
    argv += isolated(wt, {**box, "hooks": worker_hooks()})
    left = write_list(desk, lane)[1]  # what the sandbox (the setup's and the check's too) was not given
    desk.update(tid, write_left_out=left)
    for line in left:
        desk.event("write_left_out", task=tid, lane=lane_name, why=line)
    env_left = lane_env(desk, lane)[1]  # what the worker, the setup and the check were not given
    desk.update(tid, env_left_out=env_left)
    for line in env_left:
        desk.event("env_left_out", task=tid, lane=lane_name, why=line)
    kept, not_kept = no_read(desk)  # record what the sandbox and Read left out of the principal's list
    desk.update(tid, no_read_left_out=not_kept)
    for line in not_kept:
        desk.event("no_read_left_out", task=tid, lane=lane_name, why=line)
    d, raw = desk.tasks_dir / tid, desk.raw_dir(tid)  # the raw runs folder already exists when Read rules are made
    if adapter:
        # The adapter consumes the sandbox settings. Preserve its launch arguments independently of Claude's rules.
        reads = [*desk_read_rules(desk), *desk_fence_rules(desk, wt, tmp), *no_read_rules(kept),
                 *no_read_rules(session_private(desk)), *no_read_rules(other_desks_hidden(desk)),
                 *no_read_rules(Path(account_home()) / f for f in HOME_STARTS[0][1])]
    else:
        reads = worker_file_rules(desk, read_denials, wt, tmp, config_home(desk, pname, p))
    argv += worker_tool_args(
        [*reads, *[r for r in GIT_DENY if not (verifying and r in VERIFY_ALLOW)]],
        [*lane_allow(desk, lane, wt), *WORKER_ALLOW, *[rule(t, x) for x in full_paths([tmp]) for t in ("Read", "Edit")],
         *(VERIFY_ALLOW if verifying else [])])
    unsplit = argv_rules_problem(argv)
    if unsplit:  # a deny rule Claude Code would split leaves its folder open: no worker starts with one
        raise RuntimeError(f"hansa started no {'verifier' if verifying else 'worker'}: {unsplit}")
    with desk.lock():  # pair the launch's stamp with the key read for its environment
        stamp = provider_stamp(desk, pname, p)
        provider_variables = provider_env(desk, pname, p)
    env = worker_env(desk, tid, lane_name, lane, pname, p, tmp, wt, provider_variables=provider_variables)
    # No key in it: keys are in env only; a resume reuses this command.
    write_text(raw / RESUME_ARGV, json.dumps(argv))
    if first is not None:  # forked from the parent's session; a resume of its own (above) goes on in its own
        at = argv.index("--session-id")
        argv = [*argv[:at], "--resume", going_on["session"], "--fork-session", *argv[at:]]
        # a follow-up's first carries its task text; a verification's is the one its earlier conversation
        # began with, so its first has only what changed and the note
        write_text(raw / "first-message.md", first)
    if conflicts:  # merged again after the setup, with the markers left in (UPDATE_SCRIPT)
        argv = ["/bin/sh", "-c", UPDATE_SCRIPT, "hansa-update", base,
                expected_git_line(desk, wt) or "(unknown, so no git runs here)", str(raw / "run.err"), no_hooks(), *argv]
    # the project settings it loads are its start commit's: here, and again after the lane's setup (with_setup)
    clear_project_files(desk, wt, tid, (desk.meta(tid).get("run_start") or {}).get("commit") or "HEAD")
    at = argv.index("--settings") + 1  # the agent definitions it will read are those now there
    argv[at] = json.dumps({**json.loads(argv[at]), "hooks": worker_hooks(wt)})
    command = with_setup(desk, tid, argv, lane, pname, p, wt)
    with desk.lock():  # a cancel lands before this (the worker never starts) or after it (it is stopped)
        if cancelled_before_start(desk, tid):
            remove_sandbox_tmp(desk, tid)
            return None
        # the session id is on the worker's command line: a server that stops right after starting it
        # can still find it when it comes back
        # The adapter flag describes this launch even if the provider's settings change later.
        desk.change(tid, lambda x: {"launch": sid, "session_id": sid, "base": base, "branch": f"task/{tid}",
                                   "provider_stamp": stamp, "adapter_run": bool(adapter),
                                   "worktree": str(wt), "setup_ran": bool(lane.get("setup")), "resumed": None, "wrap_up": None,
                                   "check_retry": None, "conversation": going_on, **oom_begin(x)})
        with open(raw / "first-message.md" if first is not None else d / "task.md", "rb") as stdin, \
                open(raw / "run.json", "wb") as out, \
                open(raw / "run.err", "wb") as err:
            proc = subprocess.Popen(with_oom_score(command, str(wt), env), cwd=str(wt), env=env, stdin=stdin, stdout=out,
                                    stderr=err, start_new_session=True)
        with recording_start(desk, ("task", tid, sid), proc.pid, proc):
            desk.update(tid, phase="", model_asked=model, effort_used=effort, effort_from=effort_from, pid=proc.pid,
                        pid_start=proc_start(proc.pid))
    desk.event("task_started", task=tid, lane=lane_name, provider=pname, model=model)
    return proc


def worker_env(desk: Desk, tid: str, lane_name: str, lane: dict, pname: str, p: dict, tmp: str, wt=None,
               bench_ok: bool = True, *, provider_variables: dict | None = None) -> dict:
    """The environment of a task or verification worker's Claude Code, for its start and its continuations
    (resume, wrap_up; the one after the ceiling is given no bench: it starts nothing)."""
    bench = None if getattr(desk, "_bench_off", False) or not bench_ok else getattr(desk, "_bench", None)
    extra = bench.register(tid, lane, tmp, wt) if bench and desk.settings()["bench"]["enabled"] else {}
    if provider_variables is None:
        provider_variables = provider_env(desk, pname, p)
    return {**provider_variables, **env_file(desk, tid, lane), **bash_limits(lane), **extra,
            **(NO_SHARED_CHECKLIST_ENV if not adapter_of(p) else {}), "HANSA_TASK": tid,
            "HANSA_RUN": tmp_mark(desk, tid, tmp), pictures.ENV: pictures.folder(tmp), "CLAUDE_CODE_TMPDIR": tmp, "TMPDIR": tmp,  # the server's TMPDIR is not the run's (make_worker_tmp)
            "GIT_AUTHOR_NAME": f"hansa worker {lane_name}", "GIT_AUTHOR_EMAIL": "hansa@localhost",
            "GIT_COMMITTER_NAME": f"hansa worker {lane_name}", "GIT_COMMITTER_EMAIL": "hansa@localhost"}


# hansa continues a worker's own session (claude -p --resume) in two cases only, each at most once:
# 1. It ended its turn while background work it started still ran (background_left): resumed with RESUME_NOTE,
#    so the run is not lost: hansa stopped that work with the worker, so it runs it again in the foreground and
#    then reports. Only once (meta "resumed"): a second time it ends as it is, and the task says what was left
#    running. Its time limit still counts from the task's start.
# 2. Claude Code was stopped at a ceiling: the lane's time ceiling (timed_out), or its ceiling of turns (its answer's subtype
#    error_max_turns). Continued with WRAP_UP_NOTE, for a few minutes and turns, only to write its report from what
#    it already has (wrap_up, meta "wrap_up", whose "limit_turns" says it was the turn ceiling). The task still
#    fails (a verification with a verdict in that report ends with it): a run that did not finish is not checked
#    or merged as if it had. Only once (meta "wrap_up"), whichever ceiling; not after a cancel or any other stop.
# These are the only times: a run resumed in the first case that then reaches a ceiling is continued once more,
# in the second; nothing else continues a run. The worker's own command line, without the lane's setup around it,
# is kept in the run's raw folder (RESUME_ARGV) for both.
RESUME_ARGV = "worker-argv.json"
RESUME_NOTE = """Your turn ended while work you started in the background was still running: {left}.
You have {remaining} whole minutes left under this run's original time limit.
hansa stopped it when your turn ended. Run what you still need of it again in the foreground, in one
Bash call with a long enough timeout (the Bash tool's timeout, in milliseconds, up to {bash_ms}: {bash_min}
minutes), and wait for it to finish. Then
write your report, as your instructions say. This is the only time hansa resumes you to go on with the work;
should the run reach its time limit, hansa continues it once more, only to have its report written.
"""
WRAP_UP_MIN = 10  # the continuation after a ceiling (wrap_up): its minutes, counted from its start,
WRAP_UP_TURNS = 10  # and its turns (--max-turns on a resuming call counts from that call: RESUME_FACTS 4, tests)
CEILING_NOTES = "ceiling-notes.md"  # the stopped run's notes report, read before the continuation adds to its record
WRAP_UP_NOTE = """hansa stopped this run because it reached {cause}. Whatever you were
running has been stopped. You have {minutes} minutes now, and hansa will not ask again: start nothing long,
and do not go on with the work. If a file is left half-edited, say which.
{what}"""
WRAP_UP_WORKER = """Write your report now, from what you already know: what is done and in the worktree, what you
checked and how it came out, and what is not done or not checked. End it as your instructions say.
"""
WRAP_UP_VERIFIER = """Write your report now, from what you already know: what you ran and what happened, and what
you did not reach. Then end with the verdict line, in the form your instructions give: holds only if
everything the task asks had been checked and only this report was missing; does not hold if you found a
defect; otherwise unsure.
"""


def resume(desk: Desk, tid: str):
    """Resume a task or verification worker whose run ended well while background work it started was still
    running, once (see RESUME_ARGV): its new process, or None when it is not resumed."""
    meta = desk.meta(tid)
    if meta.get("resumed") or meta.get("cancel") or meta.get("timed_out") or meta.get("wrap_up"):
        return None
    s = desk.settings()
    lane_name, pname = meta.get("lane") or "", meta.get("provider") or ""
    lane, p = s["lanes"].get(lane_name), provider_entry(s, pname)
    raw = desk.state_dir / "runs" / tid
    run = read_json(raw / "run.json", {}) or {}
    if safety_stopped(run):  # blocked (finish): never resumed
        return None
    sid, tmp = own_session(desk, meta), meta.get("worker_tmp") or ""
    if not (lane and p and sid and tmp and os.path.isdir(tmp) and (raw / RESUME_ARGV).is_file()) \
            or run.get("is_error") or run.get("subtype") != "success":
        return None
    home = config_home(desk, pname, p)
    left = read_detail(desk, tid, "background work left", [], background_left, home, sid)
    if not left or not meta.get("worktree"):
        return None
    wt = Path(meta["worktree"])
    try:
        check_git_file(desk, wt)
        argv = resumed_worker_argv(raw, wt)
    except (GitFileChanged, OSError, ValueError):  # finish says what happened
        return None
    sweep(desk, tid)  # what the first run left out of its process group: it is run again, not met halfway
    remaining = max(0, int((meta["started"] + 60 * lane.get("timeout_min", LANE_TIMEOUT_MIN) - now()) // 60))
    note = RESUME_NOTE.format(left="; ".join(left), bash_ms=60000 * bash_minutes(lane), bash_min=bash_minutes(lane),
                              remaining=remaining)
    with desk.lock():  # pair the resumed run's stamp with the key read for its environment, as start does
        stamp = provider_stamp(desk, pname, p)
        provider_variables = provider_env(desk, pname, p)
    env = worker_env(desk, tid, lane_name, lane, pname, p, tmp, wt, provider_variables=provider_variables)
    with desk.lock():  # a cancel or another end lands before this (no resume, its logs as they are) or after it
        now_meta = desk.meta(tid)
        if now_meta.get("cancel") or now_meta.get("resumed") or now_meta.get("timed_out") or now_meta.get("wrap_up") \
                or now_meta.get("state") != "running" or now_meta.get("session_id") != sid:
            return None
        desk.update(tid, resumed={"at": now(), "left": [desk.redact(x) for x in left],
                                  "rows": len(_rows(home, sid) or []),
                                  "usage": run_usage(desk, tid, meta, run, home, sid),
                                  "turns": run.get("num_turns")}, provider_stamp=stamp)
        with tempfile.TemporaryFile() as stdin, open(raw / "run.json", "wb") as out, open(raw / "run.err", "ab") as err:
            stdin.write(note.encode("utf-8"))
            stdin.seek(0)
            proc = subprocess.Popen(with_oom_score(argv, str(wt), env), cwd=str(wt), env=env, stdin=stdin, stdout=out, stderr=err,
                                    start_new_session=True)
        with recording_start(desk, None, proc.pid, proc):
            desk.update(tid, pid=proc.pid, pid_start=proc_start(proc.pid))
    desk.event("task_resumed", task=tid, lane=lane_name, provider=pname, left=[desk.redact(x) for x in left])
    return proc


def wrap_up(desk: Desk, tid: str):
    """Continue a task or verification worker stopped at a ceiling once, in its own session, only to write its
    report (see RESUME_ARGV): the lane's time ceiling (timed_out; it wins when the run met both), or its ceiling of
    turns (its answer's subtype error_max_turns). Its new process, or None when it is not continued (then it ends
    with what it already wrote). Claude Code only, once (meta "wrap_up"), whichever ceiling."""
    meta = desk.meta(tid)
    raw = desk.state_dir / "runs" / tid
    run = read_json(raw / "run.json", {}) or {}  # the stopped run's answer, before the continuation's replaces it
    if safety_stopped(run):  # blocked (finish): never continued
        return None
    at_turns = not meta.get("timed_out") and run.get("subtype") == "error_max_turns"
    if not (meta.get("timed_out") or at_turns) or meta.get("wrap_up") or meta.get("cancel") \
            or meta.get("state") != "running" or meta.get("phase") in ("starting", "checking"):
        return None
    s = desk.settings()
    lane_name, pname = meta.get("lane") or "", meta.get("provider") or ""
    lane, p = s["lanes"].get(lane_name), provider_entry(s, pname)
    if meta.get("adapter_run", bool(worker_adapter(p))):
        return None  # the adapter cannot resume; finish uses the stopped run's answer
    sid, tmp = own_session(desk, meta), meta.get("worker_tmp") or ""
    if not (lane and p and sid and tmp and os.path.isdir(tmp) and (raw / RESUME_ARGV).is_file()
            and meta.get("worktree")) or (meta.get("setup_ran") and not (raw / "setup.log.done").exists()):
        return None  # no command line, folder or session to continue; or the lane's setup was what ran out of time
    wt = Path(meta["worktree"])
    try:
        check_git_file(desk, wt)
        argv = resumed_worker_argv(raw, wt)
        turns = int(argv[argv.index("--max-turns") + 1])  # the ceiling of turns the run had
        argv[argv.index("--max-turns") + 1] = str(WRAP_UP_TURNS)  # counted from this call (RESUME_FACTS 4)
    except (GitFileChanged, OSError, ValueError, IndexError):  # finish says what happened
        return None
    home = config_home(desk, pname, p)
    resumed = meta.get("resumed") or {}
    # The report a run stopped at the ceiling had (finish), from its answer and the record as the stop left them:
    # should the continuation give none, the task ends with this, not with what the continuation added. Its answer's
    # text, else its notes, with its last call after them at the time ceiling.
    said = str(run.get("result") or "")
    notes = "" if said.strip() else read_detail(desk, tid, "notes", "", notes_of, home, sid)
    kept = said if said.strip() else STOPPED_NOTE + notes if notes else ""
    call = "" if said.strip() or at_turns else read_detail(desk, tid, "last call", "", last_call, home, sid, now())
    kept += ("\n\n" if kept else "") + call if call else ""
    write_text(raw / CEILING_NOTES, kept)
    sweep(desk, tid)  # what the stopped run left running ends now, as at a run's end
    limit = lane.get("timeout_min", LANE_TIMEOUT_MIN)
    note = WRAP_UP_NOTE.format(cause=f"its limit of {turns} turns" if at_turns else f"its time limit of {limit} minutes",
                               minutes=WRAP_UP_MIN,
                               what=WRAP_UP_VERIFIER if meta.get("kind") == "verify" else WRAP_UP_WORKER)
    # the stopped part's tokens, as finish reads a stopped run's: with the run before a resume, if there was one.
    # At the time ceiling from its record (Claude Code leaves no answer); at the turn ceiling as finish read them
    # before there was a continuation: its answer's, else its record's
    before = forked_before(meta)
    if at_turns and resumed:
        stopped = add_usage(resumed.get("usage") or {}, continued_usage(
            desk, tid, run, add_usage(before, resumed.get("usage") or {}), home, sid, resumed.get("rows", 0)))
    elif at_turns:
        stopped = run_usage(desk, tid, meta, run, home, sid)
    else:
        stopped = read_detail(desk, tid, "usage", {}, usage_from_record, home, sid, resumed.get("rows", 0))
        if resumed:
            stopped = add_usage(resumed.get("usage") or {}, stopped)
    with desk.lock():  # pair the continuation's stamp with the key read for its environment, as start does
        stamp = provider_stamp(desk, pname, p)
        provider_variables = provider_env(desk, pname, p)
    env = worker_env(desk, tid, lane_name, lane, pname, p, tmp, wt, bench_ok=False, provider_variables=provider_variables)
    with desk.lock():  # a cancel or another end lands before this (ended as at the ceiling) or after it (cancelled)
        now_meta = desk.meta(tid)
        if now_meta.get("cancel") or now_meta.get("wrap_up") or not (now_meta.get("timed_out") or at_turns) \
                or now_meta.get("state") != "running" or now_meta.get("session_id") != sid:
            return None
        desk.update(tid, wrap_up={"at": now(), "limit_min": None if at_turns else limit,
                                  **({"limit_turns": turns} if at_turns else {}),
                                  "rows": len(_rows(home, sid) or []),
                                  "usage": stopped, "late": False, "wrote": False}, provider_stamp=stamp)
        with tempfile.TemporaryFile() as stdin, open(raw / "run.json", "wb") as out, open(raw / "run.err", "ab") as err:
            stdin.write(note.encode("utf-8"))
            stdin.seek(0)
            proc = subprocess.Popen(with_oom_score(argv, str(wt), env), cwd=str(wt), env=env, stdin=stdin, stdout=out,
                                    stderr=err, start_new_session=True)
        with recording_start(desk, None, proc.pid, proc):
            desk.update(tid, pid=proc.pid, pid_start=proc_start(proc.pid))
    desk.event("task_wrap_up", task=tid, lane=lane_name, provider=pname,
               **({"limit_turns": turns} if at_turns else {"limit_min": limit}))
    return proc


BENCH_NOTE = """
Use the enabled bench for Linux server, browser or terminal checks. Write one script
that starts everything, waits for readiness, exercises it and saves evidence in /out.
Run `hansa bench run --script FILE --timeout 300`. Wait without editing source;
copying happens when admitted. Each hand-in starts fresh with only its own loopback.
Downloads and host dependencies are unavailable. Read the result, exit status and
truncation notices. Artifacts appear automatically under broker-chosen names in
HANSA_BENCH_DIR. Edit source on the Mac and report Linux-specific limits. Guest
state is deleted after every run. The command prints a request ID; wait for its
ID.reply in HANSA_BENCH_DIR, then read the report it names there.
Copy a screenshot the bench returns into `HANSA_PICTURES_DIR` to keep it with the task.
"""
