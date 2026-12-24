"""Task checks, lane tries, verification requirements and queued merges."""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import account, gaps
from .desk import (
    BrokenTaskRecord, Desk, LANE_MERGE_BATCH, LANE_TIMEOUT_MIN, merge_hold_message, merge_message, message_fallback, now, provider_entry,
    read_json, release_files_by_lane, release_files_in, write_bytes, write_json,
)
from .run_processes import (
    LOOK_LIMIT, oom_begin, oom_result, proc_start, recording_start, sweep, with_oom_score,
)
from .run_records import (
    DEFINITE_VERDICTS, HOLDING_VERDICTS, TRY_KEEP, cut_redacted, output_hints, publish, read_bounded,
)
from .run_sandbox import (
    CHECK_SCRIPT, MERGE_RECHECK_SCRIPT, SETUP_FAILED, SETUP_SCRIPT, SrtCannotRun, TRY_SCRIPT, base_env,
    in_sandbox, in_srt, remove_sandbox_tmp, run_mark, run_tmp, srt_bin, srt_settings, try_srt,
)
from .run_worktrees import (
    GitFileChanged, branch_holds, check_git_file, clear_repos_inside, conflict_advice, conflict_places,
    conflicted_files, expected_git_line, git, git_file_changed, git_folders_kept, git_settings,
    identity_env, keys_in_change, merge_in_progress, no_hooks, ready_worktree, wgit, words_in_merge,
    words_text,
)
from .states import lane_occupied, occupied_lane


@git_folders_kept
def start_check(desk: Desk, tid: str, lane_name: str, lane: dict):
    """Run the lane's check command in the worktree, in srt with the lane's sandbox, after the worker is
    done; None when the task was cancelled first. The exit code goes to a file, so a restarted server
    can still read it."""
    raw = desk.raw_dir(tid)
    (raw / "check.exit").unlink(missing_ok=True)
    token = f"hansa-check-{tid}-{uuid.uuid4().hex[:8]}"  # on its command line, for a restarted server
    with desk.lock():  # a cancel lands before this (no check) or after it (the check is stopped)
        meta = desk.meta(tid)
        if meta.get("cancel"):
            return None
        wt, pname = Path(meta.get("worktree") or desk.worktrees_dir / lane_name), meta.get("provider", "")
        srt, settings, tmp, own = in_srt(desk, tid, "check", lane, pname, provider_entry(desk.settings(), pname) or {}, wt)
        env = {**base_env(), "HANSA_TASK": tid, "HANSA_RUN": run_mark(desk, tid), "TERM": "dumb", "TMPDIR": tmp,
               "CLAUDE_CODE_TMPDIR": tmp}
        desk.change(tid, lambda x: {"launch": token, "check_started": now(), "check_command": lane["check"],
                                   **oom_begin(x, "check_")})
        with open(raw / "check.log", "wb") as out:
            proc = subprocess.Popen(with_oom_score(["/bin/sh", "-c", CHECK_SCRIPT, token, in_sandbox(desk, lane, lane["check"]), str(raw / "check.exit"), tmp,
                                                   srt, settings, own], str(wt), env), cwd=str(wt), env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        with recording_start(desk, ("check", tid, token), proc.pid, proc):
            desk.update(tid, pid=proc.pid, pid_start=proc_start(proc.pid),
                        **({"check": {**meta["check_retry"], "rerun_started": True}} if meta.get("check_retry") else {}))
    desk.event("check_started", task=tid, lane=lane_name)
    return proc


def check_not_started(desk: Desk, tid: str, e: Exception) -> None:
    m = desk.meta(tid)
    why = desk.redact(f"the lane's check could not run: {e}")[:600]
    remove_sandbox_tmp(desk, tid)
    publish(desk, tid, "check.log")
    desk.change(tid, lambda x: {"state": "failed", "phase": "", "pid": None, "pid_start": "", "error": why})
    desk.event("task_checked", task=tid, ok=False, exit=None, note=why)
    sweep(desk, tid, run={"worktree": m.get("worktree"), "started": m.get("check_started")})
    desk.failed_starts.pop(("check", tid, desk.meta(tid).get("launch")), None)


def verification_due(m: dict) -> bool:
    """A queue-time request ready for serve to handle, including after a restart."""
    chk = m.get("check") or {}
    return bool(m.get("verify_after") and m.get("kind") != "verify" and m.get("state") == "done"
                and m.get("commits") and not m.get("asks") and not m.get("verify") and not m.get("verify_after_error")
                and (not chk or chk.get("ok")) and not chk.get("could_not_run"))


def verification_takes_over(m: dict) -> bool:
    """The requested verification (or a coordinator's action) replaces the task's completion post."""
    return bool(m.get("verify_after") and (verification_due(m) or m.get("verify")
                or m.get("state") in ("merged", "merging", "replaced")
                or m.get("error") == "closed without merging"))


def is_verification_refusal(e: dict) -> bool:
    """Whether this event carries the refusal of a queue-time verification request."""
    return (e.get("event") == "task_finished" and e.get("state") not in ("queued", "checking")
            and bool(e.get("verification_error")))


def record_verification_refusal(desk: Desk, m: dict, at: float) -> None:
    desk.event("task_finished", ts=at, task=m["id"], state="done", verification_error=m["verify_after_error"])


def finish_check(desk: Desk, tid: str) -> dict:
    m = desk.meta(tid)
    ended = {"worktree": m.get("worktree"), "started": m.get("check_started")}
    memory = oom_result(m.get("check_oom_start"))
    raw, d = desk.state_dir / "runs" / tid, desk.tasks_dir / tid
    done = raw / "check.exit" if (raw / "check.exit").exists() else d / "check.exit"
    try:
        code = int(done.read_text().strip())
    except (OSError, ValueError):
        code = None
    remove_sandbox_tmp(desk, tid)
    publish(desk, tid, "check.log")  # what the check printed can hold a key the change holds
    log = (d / "check.log").read_text(encoding="utf-8", errors="replace") if (d / "check.log").exists() else ""
    note = ("stopped on request" if m.get("cancel") else "stopped at the lane's time ceiling"
            if m.get("timed_out") else "" if code is not None else "the check was interrupted")
    changed = ""  # the check's sandbox keeps the worktree's .git file, and hansa makes sure
    if m.get("worktree") and expected_git_line(desk, Path(m["worktree"])):
        try:
            check_git_file(desk, Path(m["worktree"]))
        except GitFileChanged as e:
            changed = git_file_changed(desk, tid, e)
    check = {"command": m.get("check_command", ""), "ok": code == 0 and not note, "exit": code, "note": note,
             **memory, **({"retried": m["check_retry"]} if m.get("check_retry") else {}),
             "seconds": round(now() - (m.get("check_started") or now())), "tail": log.strip().splitlines()[-15:]}
    stopped = m.get("cancel") or m.get("timed_out") or changed
    if check_killed(check, stopped):
        if not check.get("retried"):
            check["note"] = check_retry_reason(check)
            queued = desk.change(tid, lambda x: None if x.get("cancel") or x.get("timed_out") else
                                 {"check_retry": check, "check": check, "pid": None, "pid_start": "", "launch": "",
                                  "check_started": None, "lookup_failing_since": None})
            if queued:
                done.unlink(missing_ok=True)
                sweep(desk, tid, run=ended)
                desk.event("check_killed", task=tid, exit=code, **memory)
                return desk.meta(tid)
            latest = desk.meta(tid)  # a stop arrived while the output was being published
            check["note"] = "stopped on request" if latest.get("cancel") else "stopped at the lane's time ceiling"
        elif check["retried"].get("oom_kills"):
            check["note"] = killed_twice(check["retried"], check)
    m = desk.change(tid, lambda now_meta: {"state": "failed" if changed else "cancelled" if now_meta.get("cancel")
                                           else "done", "phase": "", "pid": None, "pid_start": "", "check": check,
                                           "error": changed or ("cancelled" if now_meta.get("cancel") else "")})
    done.unlink(missing_ok=True)  # the exit remains recoverable until the end is recorded
    desk.event("task_checked", task=tid, ok=check["ok"], exit=code, note=check["note"])
    sweep(desk, tid, run=ended)
    return desk.meta(tid)


def check_killed(result: dict, stopped) -> bool:
    return account.LINUX and not stopped and not result["ok"] and bool(result.get("oom_kills"))


def check_retry_reason(result: dict) -> str:
    n = result.get("oom_kills")
    if not n:  # a retry recorded by an older hansa, before the count was required
        return "its first run failed"
    return (f"it failed while the system's out-of-memory killer killed {n} "
            f"{'process' if n == 1 else 'processes'} on this machine")


def exit_text(result: dict) -> str:
    return "no exit code" if result.get("exit") is None else f"exit {result['exit']}"


def killed_twice(first: dict, last: dict) -> str:
    return (f"failed twice while the out-of-memory killer ran ({first['oom_kills']}, then {last['oom_kills']}): "
            "the machine may be short of memory, so fewer runs at once may help (hansa concurrency)")


# A merge check: `hansa merge` of a task whose base has moved since it was made, on a lane with a check or a
# merge_check, or of any task on a lane whose merge_check differs from its check (merge_needs_check), or
# `hansa merge --recheck` of any task on such a lane (merge_check {recheck: True, by: who asked}). It runs the
# lane's merge_check if it has one, else its check (merge_command), under merge_timeout_min if set, else
# timeout_min (merge_minutes).
# The task is "merging" meanwhile, with merge_check {phase: queued | starting | running, ...}; hansa serve
# runs it when the lane is free, in the lane's worktree, and it ends in "merged", or back in "done" with
# merge_check_result saying why nothing was merged. One check runs at a time per repository and base branch,
# taking consecutive queued tasks up to the execution lane's merge_batch. Followers have phase batched and
# leader naming the task that owns the process and output; members records their order. Unsuccessful batches
# return to their original merge_check.queued positions with alone=True. A merge that
# needs no check, asked while one runs or waits there, joins the same line (merge_check {plain: True}, plain_merge).
# A configured merge_lane on that repository and base takes the checks instead. It is selected at start and
# recorded as merge_check.lane: only that lane is held, and its commands and sandbox run the check, while the
# task lane still supplies the merge message and commit identity.
MERGE_FILES = ("merge-check.log", "merge-setup.log", "merge-check.err")
MERGE_MOVES = 2  # the base moved this often while its merge was being checked: hansa stops trying


def base_moved(repo, tip: str, head: str) -> bool:
    """Whether the base (at tip) has commits the task's branch (at head) does not."""
    r = subprocess.run(["git", *git_settings(repo), "merge-base", "--is-ancestor", tip, head], cwd=str(repo),
                       capture_output=True)
    return r.returncode != 0


def task_base_problem(repo, m: dict, base: str) -> str:
    """Stop an old or rewritten base bringing unrelated history with a task. Fresh retries need no exception."""
    started = m.get("base")
    if not started or not base_moved(repo, started, base):
        return ""
    extra = git("rev-list", "--count", started, "--not", base, cwd=repo)
    return (f"{m['id']} started from {started}, but base {base} does not hold that commit; "
            f"a merge would bring {extra} commit(s) beside the task's own. Nothing was merged, and "
            f"--despite-check does not override this. Start from the current base: hansa retry {m['id']} --fresh \"...\"")


def merge_command(lane: dict) -> str:
    """The command a lane's merge check runs: its merge_check, else its check; '' when it has neither."""
    return lane.get("merge_check") or lane.get("check") or ""


def merge_recheck_steps(m: dict, task_lane: dict, check_lane: dict) -> list:
    """Only a failed/unrunnable task check needs repeating alongside the merge command; identical commands run once."""
    steps = []
    check = m.get("check") or {}
    if check and not check.get("ok") and task_lane.get("check"):
        steps.append({"what": "task check", "command": task_lane["check"]})
    command = merge_command(check_lane)
    if command:
        if steps and steps[0]["command"] == command:
            steps[0]["what"] = "task check and merge check"
        else:
            steps.append({"what": "merge check", "command": command})
    return steps


def merge_minutes(lane: dict) -> int:
    """A lane's merge check's time limit in minutes: its merge_timeout_min, else its timeout_min."""
    return lane.get("merge_timeout_min") or lane.get("timeout_min", LANE_TIMEOUT_MIN)


BASH_MARGIN_MIN = 5  # beyond the check's own limit, for one Bash call that runs the lane's check


def bash_minutes(lane: dict) -> int:
    """How long one Bash call of a task or verification worker may run: as long as the lane's check may
    (merge_minutes) plus BASH_MARGIN_MIN, but never past the worker's own limit, the lane's timeout_min."""
    return min(merge_minutes(lane) + BASH_MARGIN_MIN, lane.get("timeout_min", LANE_TIMEOUT_MIN))


BASH_DEFAULT_MIN = 10  # one Bash call that asks for no timeout: a command that hangs holds it no longer


def bash_default_minutes(lane: dict) -> int:
    """How long one Bash call that asks for no timeout may run: BASH_DEFAULT_MIN, or bash_minutes if less."""
    return min(BASH_DEFAULT_MIN, bash_minutes(lane))


def bash_limits(lane: dict) -> dict:
    """Claude Code's own limits on one Bash call (it stops a call after 2 minutes unless the call asks for more,
    and allows at most 10): a call that asks for a timeout may run bash_minutes, so a long suite runs in one call
    in the foreground instead of moving to the background while the worker ends its turn; one that asks for
    none stops after bash_default_minutes, so a command that hangs does not hold it for the whole limit."""
    return {"BASH_DEFAULT_TIMEOUT_MS": str(60000 * bash_default_minutes(lane)),
            "BASH_MAX_TIMEOUT_MS": str(60000 * bash_minutes(lane))}


def own_merge_check(lane: dict, task_lane: dict | None = None) -> bool:
    """Whether the lane's merge check runs a command other than its check after each task, which the task's
    own tree has therefore never passed."""
    if task_lane is not None:
        return bool(merge_command(lane)) and merge_command(lane) != task_lane.get("check")
    return bool(lane.get("merge_check")) and lane["merge_check"] != lane.get("check")


def merge_needs_check(lane: dict, m: dict, repo, tip: str, check_lane: dict | None = None) -> str:
    """Why merging this task needs a merge check first: "moved" when the base has commits its branch does not
    (the two together were never checked), "own" when the lane's merge check runs its own command, which ran on
    neither; '' when it needs none (no change, or no command to run)."""
    command_lane = lane if check_lane is None else check_lane
    if not merge_command(command_lane) or not m.get("commits"):
        return ""
    if base_moved(repo, tip, m["head"]):
        return "moved"
    return "own" if own_merge_check(command_lane, lane if check_lane is not None else None) else ""


def lane_wait_text(m: dict) -> str:
    """Why a lane waits for a task that failed while hansa could not look for its worker; '' when it does not."""
    return ("its worker's process is not known to be gone (hansa could not look for it for "
            f"{LOOK_LIMIT // 60} minutes)") if m.get("lane_wait_since") else ""


def merge_target(s: dict, lane_name) -> tuple | None:
    """The repository and base branch a lane's merges move; None for a lane not in settings."""
    lane = s["lanes"].get(lane_name)
    if not lane:
        return None
    return str(Path(lane["repo"]).expanduser().resolve()), lane.get("base") or "main"


def merge_lane(s: dict, lane_name):
    """The configured merge lane for a task lane's repository and base, else the task lane itself."""
    at = merge_target(s, lane_name)
    return next((n for n, ln in s["lanes"].items() if ln.get("merge_lane") and at is not None
                 and merge_target(s, n) == at), lane_name)


def merge_check_lane(s: dict, m: dict):
    """Where a merge check runs now, or would start now if queued. Plain merges keep their task lane."""
    mc = m.get("merge_check") or {}
    if mc.get("phase") in ("starting", "running", "batched"):
        return occupied_lane(m)
    return m.get("lane") if mc.get("plain") else merge_lane(s, m.get("lane"))


def merge_order(m: dict) -> tuple:
    """A merge check's place in line: when its merge was asked (kept when it is checked again)."""
    return (m.get("merge_check") or {}).get("queued") or 0, m["id"]


def merge_check_ahead(s: dict, m: dict, tasks: list):
    """The merge check a queued one waits for: one at a time runs per repository and base branch, in the order
    the merges were asked, so each is checked on the base as the one before left it. The one running there, or
    else the one asked earlier that is still queued; None when this one is first."""
    if m["state"] != "merging" or (m.get("merge_check") or {}).get("phase", "queued") != "queued":
        return None
    at = merge_target(s, m.get("lane"))
    if not at:
        return None
    others = [x for x in tasks if x["id"] != m["id"] and x["state"] == "merging" and merge_target(s, x.get("lane")) == at]
    running = [x for x in others if (x.get("merge_check") or {}).get("phase") in ("starting", "running")]
    earlier = sorted((x for x in others if (x.get("merge_check") or {}).get("phase", "queued") == "queued"
                      and merge_order(x) < merge_order(m)), key=merge_order)
    return (running or earlier or [None])[0]


def close_verification(desk: Desk, m: dict, why: str, by=None) -> dict | None:
    """A verification belongs to the task it checks: one still queued or running is stopped with it. One that has
    ended keeps its state and verdict, with why as a plain note (closed), not an error. Skip a verification
    while hansa finishes its safety block. Once blocked, it keeps the principal's to-do. Return the verification
    stopped here, for the retry notice. by: the session whose hansa cancel closed it, which hears nothing of it."""
    if not m.get("verify"):
        return

    with desk.lock():
        v = desk.meta(m["verify"])
        if v.get("phase") == "blocking":
            return None
        if v["state"] == "queued":
            desk.update(v["id"], state="cancelled", error=why, cancel_by=by)
            return v
        if v["state"] == "running":  # hansa serve stops it within seconds
            desk.update(v["id"], cancel=True, cancel_by=by, closed=v.get("closed") or why)
            return v
        if not v.get("closed"):
            desk.update(v["id"], closed=why)
    return None


def standing_verification(desk: Desk, m: dict, records: dict | None = None) -> dict | None:
    """A definite verdict stands until another definite verdict. Unsure and missing verdicts retract nothing.
    Read existing verification records too, so desks queued before this rule keep their standing verdict."""
    vid = m.get("verify")
    if not vid:
        return None
    try:
        latest = records.get(vid) if records is not None else desk.meta(vid)
    except SystemExit:
        return None
    if not latest or latest.get("verdict") in DEFINITE_VERDICTS:
        return latest
    records = records if records is not None else {v["id"]: v for v in desk.tasks()}
    earlier = sorted((v for v in records.values() if v.get("kind") == "verify" and v.get("parent") == m["id"]
                      and int(v["id"][1:]) <= int(vid[1:])), key=lambda v: int(v["id"][1:]), reverse=True)
    unsure = latest if latest.get("verdict") else None
    for v in earlier:
        if v.get("verdict") in DEFINITE_VERDICTS:
            return v
        if not unsure and v.get("verdict"):
            unsure = v
    return unsure or latest


def files_changed(repo, m: dict) -> list:
    """The files a task's change adds, changes or removes: as recorded, and as git reads them (renames as both)."""
    files = list(m.get("files") or [])
    try:
        files += [f for f in git("diff", "--name-only", "--no-renames", "-z", m["base"], m["head"],
                                cwd=repo).split("\0") if f]
    except (RuntimeError, KeyError):
        pass
    return files


def release_files_touched(repo, m: dict, s: dict) -> tuple:
    """(files, lanes): the changed files listed for release by lanes on the task's repository and base."""
    by_lane = release_files_by_lane(s["lanes"], s["lanes"].get(m["lane"]))
    if not by_lane:
        return [], []
    try:
        files = files_changed(repo, m)
    except OSError:  # show and posts can still use the task's record if the repository is gone
        files = m.get("files") or []
    touched = release_files_in(files, [x for patterns in by_lane.values() for x in patterns])
    return touched, [name for name, patterns in by_lane.items() if release_files_in(touched, patterns)]


TEXT_SUFFIXES = (".md", ".markdown", ".txt", ".rst", ".adoc", ".org")
TEXT_NAMES = ("LICENSE", "LICENCE", "README", "CHANGELOG", "NOTICE", "AUTHORS", "COPYING", "CONTRIBUTING")


def text_only(path: str) -> bool:
    """A file of text or documentation, which a verification has nothing to run in: by its kind, wherever it is
    (a .py under docs/ is code)."""
    p = Path(path)
    suffix = p.suffix.lower()
    return suffix in TEXT_SUFFIXES or (not suffix and p.name.upper() in TEXT_NAMES)

def earlier_verdict(desk: Desk, m: dict) -> tuple:
    """Walk back along the attempts the task m retries (parent, its parent, ...), nearest first, to the nearest one
    with a verdict: (the attempts walked, that attempt, its standing verification), or (walked, None, None)."""
    earlier, seen, at = [], {m["id"]}, m
    while at.get("parent") and at["parent"] not in seen and at.get("kind") != "verify":
        try:
            at = desk.meta(at["parent"])
        except SystemExit:
            break
        if at.get("kind") == "verify":
            break
        seen.add(at["id"])
        earlier.append(at)
        pv = standing_verification(desk, at)
        if pv and pv.get("verdict"):
            return earlier, at, pv
    return earlier, None, None


def earlier_not_held(desk: Desk, m: dict) -> tuple | None:
    """For a follow-up with no verification of its own that holds: (the earlier attempt, its verification) when the
    latest verified earlier attempt of this change did not hold, which keeps it from being merged
    (hansa merge ... --despite-check aside); None otherwise."""
    own = standing_verification(desk, m)
    if own and own.get("verdict") in HOLDING_VERDICTS:
        return None
    _, at, pv = earlier_verdict(desk, m)
    return (at, pv) if pv and pv["verdict"] == "does not hold" else None


def unverified_note(desk: Desk, m: dict) -> str:
    """For a merge: that nothing verified a change beyond text and documentation, without the leading 'note: ';
    '' when its verification holds, or it changed only text. It looks back along the whole chain of attempts this
    one retries (parent, its parent, ...) and names the nearest verdict there, whether it held or not: an older
    one that held says nothing of the code after a later one that did not."""
    def verdict(t):
        v = standing_verification(desk, t) if t else None
        return v if v and v.get("verdict") else None

    def found(v):
        return {"does not hold": "found it does not hold",
                "unsure": "could not tell whether it holds"}.get(v["verdict"], f"said: {v['verdict']}")
    code = [f for f in m.get("files") or [] if not text_only(f)]
    own = verdict(m)
    if not code or (own and own["verdict"] in HOLDING_VERDICTS):
        return ""
    what = f"{m['id']} changed {', '.join(code[:3])}" + (f" and {len(code) - 3} more" if len(code) > 3 else "")
    if own:
        return f"{what}, and its verification {own['id']} {found(own)}"
    earlier, at, pv = earlier_verdict(desk, m)
    if pv:
        which = "the earlier task it retries" if len(earlier) == 1 else "an earlier task of this change"
        if pv["verdict"] not in HOLDING_VERDICTS:
            return (f"{what}, and no verification of {m['id']} held; {pv['id']} verified {at['id']}, {which}, "
                    f"and {found(pv)}")
        return (f"{what}, and no verification of {m['id']} held; {pv['id']} verified {at['id']}, {which}, not "
                f"this one: what came after that verification (a conflict settled, code changed) is not the code "
                f"it checked")
    if not earlier:
        return f"nothing verified this change: {what}, and no verification of it holds"
    if len(earlier) == 1:
        return (f"nothing verified this change: {what}, and neither it nor {earlier[0]['id']}, the earlier task "
                f"it retries, has a verification that holds")
    return (f"nothing verified this change: {what}, and neither it nor any earlier task it retries "
            f"({', '.join(x['id'] for x in earlier)}) has a verification that holds")


RETHINK = ("This task has not held {n} times. Before sending it back again, first reread what the task asked "
           "(it may ask for too much or get a fact wrong), then rethink it: make it smaller, ask for less, "
           "or start again from the base.")


def rounds_of(desk: Desk, m: dict) -> list:
    """The rounds of the task m (no verification) is the latest of, oldest first, m last: each follow-up's parent
    is the attempt hansa retry sent back. Only those hansa still has: when the earliest left is itself a follow-up
    (it has a parent), the rounds before it are gone."""
    rounds, seen = [m], {m["id"]}
    while rounds[0].get("parent") and rounds[0]["parent"] not in seen:
        try:
            r = desk.meta(rounds[0]["parent"])
        except SystemExit:
            break
        if r.get("kind") == "verify":
            break
        seen.add(r["id"])
        rounds.insert(0, r)
    return rounds


def _latest_verdict(desk: Desk, m: dict) -> str:
    """The task's standing verdict; '' when it has none, or its verification is gone."""
    return (standing_verification(desk, m) or {}).get("verdict") or ""


def rounds_line(desk: Desk, m: dict) -> str:
    """For hansa show of a follow-up: which round it is, the earlier rounds' ids, oldest first, and how many of
    them their latest verification found do not hold, counting only what hansa still has. '' for a task that is
    no follow-up."""
    if m.get("kind") == "verify" or not m.get("parent"):
        return ""
    rounds = rounds_of(desk, m)
    earlier = rounds[:-1]
    which = (f"round {len(rounds)}" if not rounds[0].get("parent") else
             f"round {len(rounds) + 1} or later (the rounds before {rounds[0]['id']} are gone)")
    n = sum(_latest_verdict(desk, r) == "does not hold" for r in earlier)
    return (f"rounds: this is {which}; earlier rounds, oldest first: "
            f"{', '.join(r['id'] for r in earlier) or 'none left'}; a verification judged {n} of them "
            f"\"does not hold\"")


def rethink_text(desk: Desk, m: dict) -> str:
    """RETHINK, for a follow-up in review (or the verification of one, the latest) whose latest verification
    found it does not hold, when its rounds now have two or more such verdicts; '' otherwise."""
    if m.get("kind") == "verify":
        try:
            parent = desk.meta(m.get("parent") or "-")
        except SystemExit:
            return ""
        return rethink_text(desk, parent) if parent.get("verify") == m["id"] else ""
    if not m.get("parent") or m.get("state") != "done" or _latest_verdict(desk, m) != "does not hold":
        return ""
    n = sum(_latest_verdict(desk, r) == "does not hold" for r in rounds_of(desk, m))
    return RETHINK.format(n=n) if n >= 2 else ""


def merge_result_lane(m: dict, lane_name: str | None) -> dict:
    """Record the execution lane only when it differs from the task's own lane."""
    return {"lane": lane_name} if lane_name and lane_name != m.get("lane") else {}


def end_merge_check(desk: Desk, tid: str, result: dict | None) -> dict | None:
    """Nothing was merged: the task goes back to waiting for review, with the result saying why. A merge that
    needed no check and waited its turn (plain) says so in its result (waited): no check ran for it."""
    meta = desk.meta(tid)
    mc = meta.get("merge_check") or {}
    if len(mc.get("members", [])) > 1:
        return split_merge_batch(desk, mc.get("leader", tid), result)
    plain, check_lane = mc.get("plain"), mc.get("lane")
    if result:
        if mc.get("retried") and not result.get("retried"):
            saved = meta.get("merge_check_result") or {}
            field = "retried" if saved.get("rerun_started") or saved.get("retried") else "previous"
            result = {**result, field: mc["retried"]}
        result = {**result, **merge_result_lane(desk.meta(tid), check_lane)}
    if plain and result:
        result = {**result, "waited": True}
    m = desk.change(tid, lambda x: None if x["state"] != "merging" else
                    {"state": "done", "merge_check": None, "merge_check_result": result})
    if m:
        desk.event("merge_check_ended", task=tid, ok=False, note=(result or {}).get("note", "cancelled"),
                   **({"waited": True} if plain else {}),
                   **({"command": result["command"]} if (result or {}).get("command") else {}))
    return m


def split_merge_batch(desk: Desk, tid: str, result: dict | None) -> dict:
    """Keep every surviving member's place, but check it alone from now on. A cancellation ends only its task."""
    with desk.lock():
        leader = desk.meta(tid)
        mc = leader.get("merge_check") or {}
        for member in mc.get("members", [tid]):
            m = desk.meta(member)
            own = m.get("merge_check") or {}
            if m["state"] != "merging":
                continue
            queued = {k: own[k] for k in ("queued", "recheck", "by") if k in own}
            desk.update(member, merge_check={**queued, "phase": "queued", "moves": 0, "alone": True},
                        merge_check_result={**(result or {}), "batch": mc.get("members", []), "output_task": tid})
            if own.get("cancel"):
                end_merge_check(desk, member, None)
        desk.event("merge_batch_split", task=tid, members=mc.get("members", [tid]),
                   note=(result or {}).get("note", "stopped on request"))
        return desk.meta(tid)


def plain_merge(desk: Desk, tid: str, lane: dict) -> str | None:
    """A merge that needed no check when it was asked, but waited its turn behind a merge check on the same
    repository and base branch (merge_check {plain: True}), now first in line: merged without a check if the
    base has still not moved (or its lane has no check, or it was asked --despite-check). "check" when it now
    needs a merge check (merge_needs_check: the base has moved, or the lane's merge check was set meanwhile):
    it is now a merge check like the others, still first in line; None otherwise (merged, or back for review
    saying why nothing was merged)."""
    with desk.lock():  # a cancel or a key saved meanwhile lands before this or after it
        m = desk.meta(tid)
        mc = m.get("merge_check") or {}
        if m["state"] != "merging" or mc.get("phase") != "queued" or not mc.get("plain"):
            return None
        repo, name = lane["repo"], lane.get("base") or "main"
        tip = git("rev-parse", name, cwd=repo)
        s = desk.settings()
        check_name = merge_lane(s, m["lane"])
        check_lane = lane if check_name == m["lane"] else s["lanes"][check_name]
        unchecked = bool(merge_needs_check(lane, m, repo, tip, check_lane))
        if unchecked and not mc.get("despite"):
            desk.update(tid, merge_check={"phase": "queued", "queued": mc.get("queued"), "moves": 0})
            desk.event("merge_check_queued", task=tid, onto=tip, waited=True, command=merge_command(check_lane))
            return "check"
        why = merge_landing_problem(desk, m, repo, name, tip, m["head"],  # a key saved meanwhile counts too
                                    message=merge_message(lane, m["lane"], tid, m["title"]), lane=lane)
        if why:
            end_merge_check(desk, tid, {"ok": False, "onto": tip, "at": now(), "note": why})
            return None
        try:
            git("merge", "--no-ff", "-m", merge_message(lane, m["lane"], tid, m["title"]), m["head"], cwd=repo,
                env={"HANSA_MERGING": "1", **identity_env(lane)})
        except RuntimeError as e:
            files = conflicted_files(lambda *x: git(*x, cwd=repo))
            places = desk.redact(conflict_places(Path(repo), files)) if files else ""  # read before the abort
            try:
                git("merge", "--abort", cwd=repo)
            except RuntimeError:
                pass
            end_merge_check(desk, tid, {"ok": False, "onto": tip, "at": now(), "files": files,
                                        "note": f"conflicts with {name} as it is now" if files
                                        else desk.redact(f"merging it into {name} failed ({str(e)[:200]})"),
                                        "conflict" if files else "merge_error":
                                            desk.redact(conflict_advice(tid, name, files, places, str(e)))})
            return None
        m = record_merged(desk, tid, m, commit=git("rev-parse", "HEAD", cwd=repo), repo=repo, base=name,
                          message_note=message_fallback(lane, m["lane"], "merge_message"), merge_check=None,
                          merge_check_result=m.get("merge_check_result") if mc.get("despite") else None)
    desk.event("task_merged", ts=m["merged"], task=tid, into=name, waited=True, onto=tip,
               **({"despite_check": True} if mc.get("despite_check") or unchecked else {}),
               **({"merge_not_checked": True} if unchecked else {}))
    return None


def _held_before_merge_check(desk: Desk, tid: str) -> bool:
    if problem := merge_hold_problem(desk, tid, past=True):
        end_merge_check(desk, tid, {"ok": False, "held_before_check": True, "at": now(), "note": problem})
        return True
    return False


@git_folders_kept
def start_merge_check(desk: Desk, tid: str, lane_name: str, lane: dict):
    """Merge a task onto the base's current tip in the lane's worktree, then run the lane's setup (if it has
    one) and merge check command (merge_command) there, in srt, as the check after a task. Returns the process;
    None when it did not start (cancelled meanwhile), or ended at once (a conflict; or no command any more, and
    so merged)."""
    token = f"hansa-merge-{tid}-{uuid.uuid4().hex[:8]}"  # on its command line, for a restarted server
    with desk.lock():  # a cancel lands before this (no check) or after it (the check is stopped)
        m = desk.meta(tid)
        mc = m.get("merge_check") or {}
        if m["state"] != "merging" or mc.get("phase") != "queued":
            return None
        if _held_before_merge_check(desk, tid):
            return None
        s = desk.settings()
        if merge_lane(s, m["lane"]) != lane_name:  # settings changed since this round chose a free lane
            return None
        raw = desk.raw_dir(tid)
        for f in ("merge-check.exit", "merge-step-0.exit", "merge-step-1.exit", "merge-setup.log.done", *MERGE_FILES):
            (raw / f).unlink(missing_ok=True)
        (raw / "merge-check.err").touch()  # publish an empty error over the previous run's setup failure
        task_lane = lane if lane_name == m["lane"] else s["lanes"][m["lane"]]
        if lane_name != m["lane"]:
            lane = s["lanes"][lane_name]
        mc = {**mc, "lane": lane_name}
        desk.update(tid, merge_check=mc)
        repo, name = Path(lane["repo"]), lane.get("base") or "main"
        wt = desk.worktrees_dir / lane_name
        tip = git("rev-parse", name, cwd=repo)
        held = branch_holds(repo, m) or task_base_problem(repo, m, name)
        if held:
            end_merge_check(desk, tid, {"ok": False, "onto": tip, "at": now(), "note": f"{held}; nothing was merged"})
            return None
        ready_worktree(desk, repo, wt, tid, tip)
        try:
            wgit(desk, wt, "checkout", "-q", "--detach", tip)
            wgit(desk, wt, "merge", "--no-ff", "--no-verify", "-m", merge_message(task_lane, m["lane"], tid, m["title"]), m["head"],
                 env=identity_env(task_lane))
        except GitFileChanged as e:
            raise RuntimeError(git_file_changed(desk, tid, e)) from None
        except RuntimeError as e:
            files = conflicted_files(lambda *a: wgit(desk, wt, *a))
            places = desk.redact(conflict_places(wt, files)) if files else ""
            if merge_in_progress(desk, wt):
                wgit(desk, wt, "merge", "--abort")
            end_merge_check(desk, tid, {"ok": False, "onto": tip, "at": now(), "files": files,
                                        "note": f"conflicts with {name} as it is now" if files
                                        else desk.redact(f"merging it into {name} failed ({str(e)[:200]})"),
                                        "conflict" if files else "merge_error":
                                            desk.redact(conflict_advice(tid, name, files, places, str(e)))})
            return None
        commit = wgit(desk, wt, "rev-parse", "HEAD")
        said = message_fallback(task_lane, m["lane"], "merge_message")  # the message this merge commit was given
        command = merge_command(lane)
        steps = merge_recheck_steps(m, task_lane, lane) if mc.get("recheck") else []
        if steps:
            command = steps[0]["command"] if len(steps) == 1 else " && ".join(f"({s['command']})" for s in steps)
        entries = [{"task": tid, "onto": tip, "commit": commit, "message_note": said}]
        repeat_task_check = mc.get("recheck") and m.get("check") and not m["check"].get("ok")
        if command and not mc.get("alone") and not repeat_task_check:
            waiting = sorted((x for x in desk.tasks() if x["state"] == "merging"
                              and merge_target(s, x.get("lane")) == merge_target(s, m["lane"])
                              and merge_order(x) > merge_order(m)), key=merge_order)
            for other in waiting[:lane.get("merge_batch", LANE_MERGE_BATCH) - 1]:
                omc = other.get("merge_check") or {}
                if (omc.get("phase") != "queued" or omc.get("alone") or omc.get("plain")
                        or merge_check_lane(s, other) != lane_name
                        or branch_holds(repo, other) or task_base_problem(repo, other, name)):
                    break
                other_lane = s["lanes"][other["lane"]]
                if omc.get("recheck") and other.get("check") and not other["check"].get("ok"):
                    break  # keep this task's repeated check and its results on its own merged tree
                if _held_before_merge_check(desk, other["id"]):
                    continue
                before = entries[-1]["commit"]
                try:
                    wgit(desk, wt, "merge", "--no-ff", "--no-verify", "-m",
                         merge_message(other_lane, other["lane"], other["id"], other["title"]), other["head"],
                         env=identity_env(other_lane))
                except GitFileChanged:
                    raise
                except RuntimeError:
                    if merge_in_progress(desk, wt):
                        wgit(desk, wt, "merge", "--abort")
                    break  # this task gets the usual conflict report when its own turn comes
                entries.append({"task": other["id"], "onto": before,
                                "commit": wgit(desk, wt, "rev-parse", "HEAD"),
                                "message_note": message_fallback(other_lane, other["lane"], "merge_message")})
        if len(entries) > 1:
            members = [e["task"] for e in entries]
            mc = {**mc, "members": members, "leader": tid, "batch_commits": entries, "phase": "starting"}
            desk.update(tid, merge_check=mc)  # publish membership before anything that can fail to launch
            for member in members[1:]:
                omc = desk.meta(member)["merge_check"]
                desk.update(member, merge_check={**omc, "phase": "batched", "leader": tid,
                                                 "members": members, "lane": lane_name})
            commit = entries[-1]["commit"]
        if not command:  # the check and merge check were taken away meanwhile: nothing to run
            land_merge(desk, tid, {"ok": True, "onto": tip, "commit": commit, "command": "", "note": "",
                                   "at": now(), "seconds": 0, "tail": [], "message_note": said,
                                   **({"previous": mc["retried"]} if mc.get("retried") else {}),
                                   **merge_result_lane(m, lane_name)})
            return None
        pname = m.get("provider", "")
        p = provider_entry(desk.settings(), pname) or {}
        srt, settings, tmp, own = in_srt(desk, tid, "check", lane, pname, p, wt)
        argv = ["/bin/sh", "-c", CHECK_SCRIPT, token, in_sandbox(desk, lane, command), str(raw / "merge-check.exit"), tmp, srt,
                settings, own]
        if len(steps) > 1:
            argv = ["/bin/sh", "-c", MERGE_RECHECK_SCRIPT, token, srt, settings, tmp, own, str(raw / "merge-check.exit")]
            for index, step in enumerate(steps):
                argv.extend([in_sandbox(desk, lane, step["command"]), str(raw / f"merge-step-{index}.exit")])
        if lane.get("setup"):
            ssrt, ssettings, stmp, sown = in_srt(desk, tid, "setup", lane, pname, p, wt)
            argv = ["/bin/sh", "-c", SETUP_SCRIPT, token, in_sandbox(desk, lane, lane["setup"]), str(raw / "merge-setup.log"),
                    str(raw / "merge-check.err"), expected_git_line(desk, wt) or "(unknown, so no git runs here)",
                    stmp, ssrt, ssettings, sown, no_hooks(), *argv]
        env = {**base_env(), "HANSA_TASK": tid, "HANSA_RUN": run_mark(desk, tid), "TERM": "dumb", "TMPDIR": tmp,
               "CLAUDE_CODE_TMPDIR": tmp}
        memory = oom_begin(mc)
        mc = {**mc, "phase": "starting", "launch": token, "onto": tip, "commit": commit, "command": command,
              **({"steps": steps} if steps else {}),
              "own": own_merge_check(lane, task_lane), "message_note": said,
              "setup": lane.get("setup", ""), "started": now(), "worktree": str(wt),
              **memory}
        desk.update(tid, merge_check=mc)
        with open(raw / "merge-check.log", "wb") as out:
            proc = subprocess.Popen(with_oom_score(argv, str(wt), env), cwd=str(wt), env=env, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        with recording_start(desk, ("merge", tid, token), proc.pid, proc):
            desk.update(tid, merge_check={**mc, "phase": "running", "pid": proc.pid, "pid_start": proc_start(proc.pid)},
                        **({"merge_check_result": {**mc["retried"], "rerun_started": True}} if mc.get("retried") else {}))
    desk.event("merge_check_started", task=tid, lane=lane_name, onto=tip, command=command,
               members=mc.get("members", [tid]))
    return proc


def merge_not_started(desk: Desk, tid: str, e: Exception) -> None:
    key = ("merge", tid, (desk.meta(tid).get("merge_check") or {}).get("launch"))
    remove_sandbox_tmp(desk, tid)
    end_merge_check(desk, tid, {"ok": False, "at": now(),
                              "note": desk.redact(f"the merge check could not run: {e}")[:600]})
    desk.failed_starts.pop(key, None)


def finish_merge_check(desk: Desk, tid: str) -> dict | None:
    """After a merge check's process ended: merge, check again, or send the task back for review."""
    m = desk.meta(tid)
    mc = m.get("merge_check") or {}
    if m["state"] != "merging" or mc.get("phase") not in ("starting", "running"):
        return None
    raw, d = desk.state_dir / "runs" / tid, desk.tasks_dir / tid
    memory = oom_result(mc.get("oom_start"))
    try:
        code = int((raw / "merge-check.exit").read_text().strip())
    except (OSError, ValueError):
        code = None
    (raw / "merge-setup.log.done").unlink(missing_ok=True)
    remove_sandbox_tmp(desk, tid)
    publish(desk, tid, *MERGE_FILES)  # what the check printed can hold a key the change holds
    sweep(desk, tid, run=mc)  # the merge check's lane may differ, and the task's lane may now run another task

    def read(name):
        return (d / name).read_text(encoding="utf-8", errors="replace") if (d / name).exists() else ""
    err = read("merge-check.err").strip()
    setup = SETUP_FAILED.search(err)
    note = ("stopped on request" if mc.get("cancel") or mc.get("batch_cancel") else "stopped at the lane's time ceiling" if mc.get("timed_out")
            else f"the lane's setup failed (exit {setup.group(1)}), so the check did not run" if setup
            else "" if code is not None else (err.splitlines()[-1] if err else "the check was interrupted"))
    changed = False
    if mc.get("worktree") and expected_git_line(desk, Path(mc["worktree"])):
        try:
            check_git_file(desk, Path(mc["worktree"]))
        except GitFileChanged as e:
            note = git_file_changed(desk, tid, e)
            changed = True
    result = {"ok": code == 0 and not note, "exit": code, "note": note, "command": mc.get("command", ""),
              **memory,
              **({"retried": mc["retried"]} if mc.get("retried") else {}),
              **merge_result_lane(m, mc.get("lane")),
              **({"own": True} if mc.get("own") else {}),
              "onto": mc.get("onto", ""), "commit": mc.get("commit", ""), "at": now(),
              "seconds": round(now() - (mc.get("started") or now())),
              "tail": read("merge-setup.log" if setup else "merge-check.log").strip().splitlines()[-15:]}
    if mc.get("steps"):
        steps = []
        for index, step in enumerate(mc["steps"]):
            try:
                exit_code = int((raw / f"merge-step-{index}.exit").read_text().strip()) if len(mc["steps"]) > 1 else code
            except (OSError, ValueError):
                exit_code = None
            steps.append({**step, "exit": exit_code, "ok": exit_code == 0})
        result["steps"] = steps
        result["ok"] = result["ok"] and all(step["ok"] for step in steps)
    if len(mc.get("members", [])) > 1:
        result.update(batch=mc["members"], output_task=tid, batch_commits=mc["batch_commits"],
                      checked_commit=mc.get("commit"))
        desk.event("merge_checked", task=tid, ok=result["ok"], exit=code, note=note, command=result["command"],
                   members=mc["members"],
                   **({"steps": result["steps"]} if result.get("steps") else {}),
                   **({"recheck": True, "by": mc.get("by", "")} if mc.get("recheck") else {}))
        if result["ok"]:
            try:
                return land_merge_batch(desk, tid, result)
            finally:
                ended = desk.meta(tid)
                if ended["state"] != "merging" or (ended.get("merge_check") or {}).get("phase") == "queued":
                    (raw / "merge-check.exit").unlink(missing_ok=True)
        (raw / "merge-check.exit").unlink(missing_ok=True)
        return split_merge_batch(desk, tid, result)
    stopped = mc.get("cancel") or mc.get("timed_out") or changed or setup
    if check_killed(result, stopped):
        if not result.get("retried"):
            result["note"] = check_retry_reason(result)
            def retry(x):
                current = x.get("merge_check") or {}
                if x["state"] != "merging" or current.get("cancel") or current.get("timed_out"):
                    return None
                return {"merge_check": {**current, "phase": "queued", "pid": None, "pid_start": "",
                                        "launch": "", "started": None, "retried": result},
                        "merge_check_result": result}
            if desk.change(tid, retry):
                (raw / "merge-check.exit").unlink(missing_ok=True)
                desk.event("merge_check_killed", task=tid, exit=code, **memory)
                return desk.meta(tid)
            mc = desk.meta(tid).get("merge_check") or {}
            result["note"] = "stopped on request" if mc.get("cancel") else "stopped at the lane's time ceiling"
        elif result["retried"].get("oom_kills"):
            result["note"] = killed_twice(result["retried"], result)
    note = result["note"]
    desk.event("merge_checked", task=tid, ok=result["ok"], exit=code, note=note, command=result["command"],
               **({"steps": result["steps"]} if result.get("steps") else {}),
               **({"recheck": True, "by": mc.get("by", "")} if mc.get("recheck") else {}))
    try:
        if mc.get("cancel"):
            return end_merge_check(desk, tid, None)
        if not result["ok"]:
            return end_merge_check(desk, tid, result)
        return land_merge(desk, tid, result)
    finally:
        ended = desk.meta(tid)
        if ended["state"] != "merging" or (ended.get("merge_check") or {}).get("phase") not in ("starting", "running"):
            (raw / "merge-check.exit").unlink(missing_ok=True)


def record_merged(desk: Desk, tid: str, m: dict, *, commit: str, repo, base: str, message_note, **fields) -> dict:
    """Write a single merge on a task's record: merged at commit into base at repo, with the note that nothing
    verified it (read from m, before its verification is closed) and the note on its merge message; fields are
    what the path that merged it adds (merge_check, merge_check_result). Then close its verification. Returns the
    new record. record_batch_landing writes the same fields for each member of a batch on its own, inside the
    batch's lock, where the batch's recovery after a restart reads them."""
    note = unverified_note(desk, m)
    m = desk.update(tid, state="merged", merged=now(), merge_commit=commit,
                    merge_repo=str(Path(repo).expanduser().resolve()), merge_base=base, **fields,
                    unverified=note or None, merge_message_note=message_note or None)
    close_verification(desk, m, f"closed: {tid} was merged")
    gaps.settle_queued(desk)
    return m


LANDING_CHECKS = ("branch", "checkout", "key", "words")


def landing_problem(desk: Desk, m: dict, repo, base: str, onto: str, commit: str, *, checks, message: str = "",
                    lane=None, recorded_leak: bool = False):
    """The landing checks every merge path shares, each written once: runs the named checks in the order given
    and returns the first (code, detail) found, or None. Each caller words the refusal itself.
      branch: ("branch", branch_holds's text), then ("base", task_base_problem's text)
      checkout: ("checkout", the branch the checkout at repo is on when that is not base), then
                ("uncommitted", "") when it has uncommitted changes to tracked files
      key: ("key", the key names) when the change holds a stored key; with recorded_leak the keys on the task's
           record count too (a key removed from the desk since still refuses). Writes leaked when it differs
           from the record.
      words: ("words", the hits) when the merge of commit onto onto holds a forbidden word; message and lane are
             the merge's message and lane, when it is not made yet. Emits merge_forbidden."""
    for check in checks:
        if check not in LANDING_CHECKS:
            raise ValueError(f"no landing check {check}")
        if check == "branch":
            why = branch_holds(repo, m)
            if why:
                return "branch", why
            why = task_base_problem(repo, m, base)
            if why:
                return "base", why
        elif check == "checkout":
            current = git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo)
            if current != base:
                return "checkout", current
            if git("status", "--porcelain", "--untracked-files=no", cwd=repo):
                return "uncommitted", ""
        elif check == "key":
            leaked = keys_in_change(desk, repo, m["base"], m["head"])
            if recorded_leak:
                leaked = leaked or m.get("leaked")  # a key on the record counts even once removed from the desk
            if leaked:
                if leaked != m.get("leaked"):
                    desk.update(m["id"], leaked=leaked)
                return "key", leaked
        elif check == "words":
            words = words_in_merge(desk, repo, onto, commit, message, lane, m["lane"])
            if words:
                desk.event("merge_forbidden", task=m["id"], found=len(words))
                return "words", words
    return None


def merge_hold_problem(desk: Desk, tid: str, *, past: bool = False) -> str:
    reason, commands = desk.merge_hold(tid, warn=lambda line: print(line, file=sys.stderr), past=past)
    return reason if past else merge_hold_message(reason, commands)


def merge_landing_problem(desk: Desk, m: dict, repo, name: str, onto: str, commit: str, *, message: str = "",
                          lane=None) -> str:
    """Each task's own landing checks, against only what its merge adds; "" when it may land. A merge not made
    yet gives its message and lane, so that message and the lane's identity are scanned for forbidden words too;
    a merge already made (commit is the merge commit) gives neither: the range up to it holds them."""
    if held := merge_hold_problem(desk, m["id"], past=True):
        return held
    found = landing_problem(desk, m, repo, name, onto, commit, checks=LANDING_CHECKS, message=message, lane=lane)
    if not found:
        return ""
    code, detail = found
    if code == "checkout":
        detail = f"the checkout at {repo} is on {detail}, not {name}; the principal needs to switch it back"
    elif code == "uncommitted":
        detail = f"the checkout at {repo} has uncommitted changes"
    elif code == "key":
        detail = f"the change holds the key of {', '.join(detail)}"
    elif code == "words":
        detail = words_text(desk, m["id"], detail)
    return f"{detail}; nothing was merged"


def record_batch_landing(desk: Desk, saved: dict, journal: Path) -> dict:
    """The base already holds the checked commit. Finish metadata after an interrupted landing too."""
    result, tid = saved["result"], saved["leader"]
    for entry in result["batch_commits"]:
        member = entry["task"]
        m = desk.meta(member)
        mc = m.get("merge_check") or {}
        if m["state"] == "merged" and m.get("merge_commit") == entry["commit"]:
            continue
        own = {**result, "onto": entry["onto"], "commit": entry["commit"]}
        m = desk.update(member, state="merged", merged=now(), merge_commit=entry["commit"], merge_check=None,
                        merge_repo=saved["repo"], merge_base=saved["base"], merge_check_result=own,
                        unverified=unverified_note(desk, m) or None, merge_message_note=entry["message_note"] or None)
        close_verification(desk, m, f"closed: {member} was merged")
        desk.event("task_merged", ts=m["merged"], task=member, into=saved["base"], merge_checked=True, onto=entry["onto"],
                   command=result["command"], members=result["batch"], check_task=tid,
                   **({"recheck": True, "by": mc.get("by", "")} if mc.get("recheck") else {}))
    journal.unlink(missing_ok=True)
    gaps.settle_queued(desk)
    return desk.meta(tid)


def land_merge_batch(desk: Desk, tid: str, result: dict) -> dict:
    """Check every member before advancing the base once. Journal the passed batch before the git move."""
    with desk.lock():
        s = desk.settings()
        members = result["batch"]
        if any((desk.meta(x).get("merge_check") or {}).get("cancel") for x in members):
            return split_merge_batch(desk, tid, {**result, "ok": False, "note": "stopped on request"})
        lane = s["lanes"].get(desk.meta(tid).get("lane"))
        if not lane:
            return split_merge_batch(desk, tid, {**result, "ok": False, "note": "the task lane was removed"})
        repo, name = lane["repo"], lane.get("base") or "main"
        tip = git("rev-parse", name, cwd=repo)
        if tip != result["onto"]:
            desk.event("merge_check_base_moved", task=tid, onto=result["onto"], now=tip, members=members)
            return split_merge_batch(desk, tid, {**result, "note": "the base moved before landing"})
        failures = {}
        for entry in result["batch_commits"]:
            m = desk.meta(entry["task"])
            if m.get("lane") not in s["lanes"]:
                why = f"lane {m.get('lane')} is no longer in settings; nothing was merged"
            else:
                why = merge_landing_problem(desk, m, repo, name, entry["onto"], entry["commit"])
            if why:
                failures[m["id"]] = {**result, "ok": False, "onto": entry["onto"], "commit": entry["commit"],
                                       "note": f"its merge passed the check, but {why}"}
        if failures:
            split_merge_batch(desk, tid, result)
            for member, failure in failures.items():
                end_merge_check(desk, member, failure)
            return desk.meta(tid)
        saved = {"leader": tid, "repo": str(Path(repo).resolve()), "base": name, "result": result}
        journal = desk.state_dir / "merge-batches" / f"{tid}.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        write_json(journal, saved)
        try:
            git("merge", "--ff-only", "-q", result["commit"], cwd=repo, env={"HANSA_MERGING": "1"})
        except RuntimeError as e:
            journal.unlink(missing_ok=True)
            return split_merge_batch(desk, tid, {**result, "ok": False,
                                               "note": f"moving {name} to the checked merge failed ({str(e)[:200]})"})
        return record_batch_landing(desk, saved, journal)


def recover_merge_batches(desk: Desk, tasks: list) -> None:
    """A durable landing proves exactly which commit passed, including after git moved but metadata did not."""
    with desk.lock():
        for journal in sorted((desk.state_dir / "merge-batches").glob("*.json")):
            saved = read_json(journal)
            result = saved["result"]
            tip = git("rev-parse", saved["base"], cwd=saved["repo"])
            if not base_moved(saved["repo"], result["checked_commit"], tip):
                record_batch_landing(desk, saved, journal)
            else:
                split_merge_batch(desk, saved["leader"], {**result, "note": "the server stopped before landing"})
                journal.unlink(missing_ok=True)
        for m in tasks:
            mc = m.get("merge_check") or {}
            if m["state"] != "merging" or mc.get("phase") != "batched":
                continue
            m = desk.meta(m["id"])  # a journal above may just have finished this member
            mc = m.get("merge_check") or {}
            if m["state"] != "merging" or mc.get("phase") != "batched":
                continue
            try:
                leader = desk.meta(mc["leader"])
            except BrokenTaskRecord:  # its check may still run: the member stays in its batch until that is known
                continue
            lmc = leader.get("merge_check") or {}
            if leader["state"] != "merging" or m["id"] not in lmc.get("members", []):
                desk.update(m["id"], merge_check={"phase": "queued", "queued": mc.get("queued"),
                                                 "alone": True, "moves": 0})
                if mc.get("cancel"):
                    end_merge_check(desk, m["id"], None)


def land_merge(desk: Desk, tid: str, result: dict) -> dict | None:
    """Move the base to exactly the merge commit that passed, and only if the base is still where it was merged
    onto; otherwise check once more on the new tip, and after the base's second move, stop."""
    with desk.lock():  # a merge, a cancel or a key saved meanwhile lands before this or after it
        m = desk.meta(tid)
        mc = m.get("merge_check") or {}
        if m["state"] != "merging":
            return None
        lane = desk.settings()["lanes"].get(m.get("lane"))
        if not lane:
            return end_merge_check(desk, tid, {**result, "ok": False, "note": f"lane {m.get('lane')} is no longer in "
                                                                              "settings; nothing was merged"})
        repo, name = lane["repo"], lane.get("base") or "main"
        tip = git("rev-parse", name, cwd=repo)
        if tip != result["onto"]:
            moves = mc.get("moves", 0) + 1
            desk.event("merge_check_base_moved", task=tid, onto=result["onto"], now=tip, moves=moves)
            if moves >= MERGE_MOVES:
                return end_merge_check(desk, tid, {**result, "ok": False, "note": (
                    f"its merge passed the check twice, but {name} moved each time before hansa could merge it; "
                    f"nothing was merged. Merge it again when {name} is quiet: hansa merge {tid}")})
            desk.update(tid, merge_check={"phase": "queued", "queued": mc.get("queued"), "moves": moves,
                                          **({"alone": True} if mc.get("alone") else {}),
                                          "passed_onto": result["onto"],
                                          **({"retried": result["retried"]} if result.get("retried") else {}),
                                          **({"recheck": True, "by": mc.get("by", "")} if mc.get("recheck") else {})})
            return desk.meta(tid)
        why = merge_landing_problem(desk, m, repo, name, tip, result["commit"])
        if not why:
            try:
                git("merge", "--ff-only", "-q", result["commit"], cwd=repo, env={"HANSA_MERGING": "1"})
            except RuntimeError as e:
                why = f"moving {name} to the checked merge failed ({str(e)[:200]}); nothing was merged"
        if why:
            return end_merge_check(desk, tid, {**result, "ok": False, "note": f"its merge passed the check, but {why}"})
        m = record_merged(desk, tid, m, commit=result["commit"], repo=repo, base=name,
                          message_note=result.get("message_note") or mc.get("message_note"),
                          merge_check=None, merge_check_result=result)
    desk.event("task_merged", ts=m["merged"], task=tid, into=name, merge_checked=True, onto=result["onto"],
               **({"steps": result["steps"]} if result.get("steps") else {}),
               **({"command": result["command"]} if result.get("command") else {}),
               **({"recheck": True, "by": mc.get("by", "")} if mc.get("recheck") else {}))
    return m


# A try: `hansa lane try L` runs the lane's setup and check once, with no worker, to see that they work where
# tasks run; `hansa lane try L --merge-check` runs its setup and merge check command (merge_command) instead,
# under the merge check's time limit (try {merge: True}). hansa serve runs it (with the server's environment), when the lane is free, in the lane's worktree
# detached at the base's tip, and puts the worktree back clean at that tip after. .hansa/tries/<lane>.json holds
# the try: {id, phase: queued | running | done, ...}, and when done its result, which the command waits for.
TRY_STEPS = ("setup", "check", "merge_check")


def try_file(desk: Desk, lane_name: str) -> Path:
    return desk.state_dir / "tries" / f"{lane_name}.json"


def read_try(desk: Desk, lane_name: str) -> dict:
    return read_json(try_file(desk, lane_name), {}) or {}


def write_try(desk: Desk, lane_name: str, t: dict) -> None:
    try_file(desk, lane_name).parent.mkdir(parents=True, exist_ok=True)
    write_json(try_file(desk, lane_name), t)


def tried_lanes(desk: Desk) -> set:
    """Lanes with a try queued or running: no task or merge check starts there meanwhile."""
    d = desk.state_dir / "tries"
    return {f.stem for f in (d.glob("*.json") if d.is_dir() else [])
            if (read_json(f, {}) or {}).get("phase") in ("queued", "running")}


def busy_lanes(desk: Desk, tasks, *, tries: bool | set = True) -> set:
    """Lanes occupied by tasks, plus queued or running tries unless disabled. Accept an existing try snapshot."""
    busy = {occupied_lane(m) for m in tasks if lane_occupied(m)}
    if tries is True:
        tries = tried_lanes(desk)
    if tries:
        busy.update(tries)
    return busy


def slots_taken(tasks) -> int:
    return sum(lane_occupied(m) for m in tasks)


def lane_holder(desk: Desk, lane_name: str):
    """The task holding the lane's worktree now, if any."""
    return next((m for m in desk.tasks() if occupied_lane(m) == lane_name and lane_occupied(m)), None)


def end_try(desk: Desk, lane_name: str, result: dict) -> dict:
    t = {**read_try(desk, lane_name), "phase": "done", "ended": now(), **result}  # at: the commit --at asked for
    for k in ("pid", "pid_start", "tmp", "launch"):
        t.pop(k, None)
    write_try(desk, lane_name, t)
    desk.event("lane_tried", lane=lane_name, ok=t.get("ok", False), note=t.get("note", ""), onto=t.get("onto", ""),
               **{s: {"exit": x.get("exit"), "seconds": x.get("seconds")} for s, x in t.get("steps", {}).items()})
    return t


@git_folders_kept
def start_try(desk: Desk, lane_name: str, lane: dict):
    """Start a queued try of the lane; None when there is none, or it ended at once (the lane is busy)."""
    d = desk.state_dir / "tries" / lane_name
    tid = f"try-{lane_name}"  # where a changed .git file found here is kept (git_file_changed)
    with desk.lock():  # no task starts on the lane meanwhile
        t = read_try(desk, lane_name)
        if t.get("phase") != "queued":
            return None
        holder = lane_holder(desk, lane_name)
        if holder:
            end_try(desk, lane_name, {"ok": False, "busy": holder["id"], "steps": {},
                                      "note": f"lane {lane_name} is busy with {holder['id']}; nothing was run"})
            return None
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        repo, name = Path(lane["repo"]), lane.get("base") or "main"
        wt = desk.worktrees_dir / lane_name
        tip = git("rev-parse", name, cwd=repo)
        if t.get("at") and t["at"] != tip:  # asked with --at: it answers for that commit only
            shutil.rmtree(d, ignore_errors=True)
            end_try(desk, lane_name, {"ok": False, "moved": True, "steps": {}, "onto": tip,
                                      "note": f"{name}'s tip moved from {t['at'][:10]} to {tip[:10]} before the try "
                                              f"started; nothing was run"})
            return None
        ready_worktree(desk, repo, wt, tid, tip)
        try:
            wgit(desk, wt, "checkout", "-q", "--detach", tip)
        except GitFileChanged as e:
            raise RuntimeError(git_file_changed(desk, tid, e)) from None
        s = desk.settings()
        pname = (lane.get("providers") or [""])[0]  # the sandbox of the lane's first provider, as a task's
        p = provider_entry(s, pname) or {}
        token, args, tmps = f"hansa-try-{lane_name}-{uuid.uuid4().hex[:8]}", [], []
        steps = {"setup": lane.get("setup", ""),
                 **({"merge_check": merge_command(lane)} if t.get("merge") else {"check": lane.get("check", "")})}
        try:  # srt first, with the first step's settings (as in_srt): when it cannot run, nothing runs
            for step, command in steps.items():
                if command:
                    tmp, own = run_tmp(desk, step)
                    tmps += dict.fromkeys([tmp, own])
                    write_json(d / f"{step}-sandbox.json", srt_settings(desk, lane, pname, p, wt, tmp, own=own))
                    args += [step, in_sandbox(desk, lane, command), str(d / f"{step}-sandbox.json"), tmp, own]
            srt = try_srt(desk, args[2], args[3], wt) if args else srt_bin()
        except SrtCannotRun as e:
            for x in tmps:
                shutil.rmtree(x, ignore_errors=True)
            shutil.rmtree(d, ignore_errors=True)
            end_try(desk, lane_name, {"ok": False, "could_not_run": True, "steps": {}, "onto": tip,
                                      "note": desk.redact(f"could not run: {e}")[:600]})
            return None
        env = {**base_env(), "TERM": "dumb"}
        memory = oom_begin(t)
        t = {**t, "phase": "running", "launch": token, "onto": tip, "worktree": str(wt), "started": now(), **memory,
             "tmp": tmps, **steps}
        write_try(desk, lane_name, t)
        with open(d / "try.err", "wb") as err:
            proc = subprocess.Popen(with_oom_score(["/bin/sh", "-c", TRY_SCRIPT, token, str(d), srt, *args], str(wt), env), cwd=str(wt), env=env,
                                    stdin=subprocess.DEVNULL, stdout=err, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        with recording_start(desk, ("try", lane_name, token), proc.pid, proc):
            write_try(desk, lane_name, {**t, "pid": proc.pid, "pid_start": proc_start(proc.pid)})
    desk.event("lane_try_started", lane=lane_name, onto=tip)
    return proc


def try_not_started(desk: Desk, lane_name: str, e: Exception) -> None:
    t = read_try(desk, lane_name)
    for x in t.get("tmp", []):
        shutil.rmtree(x, ignore_errors=True)
    end_try(desk, lane_name, {"ok": False, "steps": {}, "note": desk.redact(f"the try could not run: {e}")[:600]})
    desk.failed_starts.pop(("try", lane_name, t.get("launch")), None)


def finish_try(desk: Desk, lane_name: str) -> dict:
    """After a try's process ended: read what each step did, keys removed, and put the worktree back clean at
    the base's tip it ran on."""
    t = read_try(desk, lane_name)
    memory = oom_result(t.get("oom_start"))
    d = desk.state_dir / "tries" / lane_name
    steps, failed, whole = {}, "", []
    for step in TRY_STEPS:
        if not t.get(step):
            continue
        try:
            code, secs = map(int, (d / f"{step}.exit").read_text().split())
        except (OSError, ValueError):
            code = secs = None
        f = d / f"{step}.log"
        log = desk.redact(read_bounded(f, TRY_KEEP // 2, TRY_KEEP // 2)).encode("utf-8", errors="replace").decode(
            "utf-8") if f.exists() else ""  # a byte that is not UTF-8 is one "?"
        ran = code is not None or f.exists()
        tail = log.replace("\r\n", "\n").replace("\r", "\n").strip(" \t\n")
        steps[step] = {"command": t[step], "ran": ran, "exit": code, "seconds": secs,
                       "tail": tail.split("\n")[-15:] if tail else []}
        if ran and code != 0:
            steps[step]["hints"] = output_hints(log)
        if ran:
            whole.append((step, steps[step], log))
        if ran and code != 0 and not failed:
            failed = step
    for x in t.get("tmp", []):
        shutil.rmtree(x, ignore_errors=True)
    note = ("stopped at the lane's time ceiling" if t.get("timed_out") else
            f"the {failed} was interrupted" if failed and steps[failed]["exit"] is None else "")
    wt, clean = Path(t.get("worktree") or desk.worktrees_dir / lane_name), False
    try:
        wgit(desk, wt, "reset", "-q", "--hard", t.get("onto") or "HEAD")
        clear_repos_inside(desk, wt, "HEAD")
        wgit(desk, wt, "clean", "-fdq")
        clean = True
    except GitFileChanged as e:
        note = git_file_changed(desk, f"try-{lane_name}", e)
    except RuntimeError as e:
        note = note or desk.redact(f"the worktree could not be put back clean: {e}")[:300]
    ok = bool(steps) and all(x["exit"] == 0 for x in steps.values()) and not note
    log = keep_try_log(desk, lane_name, t, whole)
    try:
        return end_try(desk, lane_name, {"ok": ok, "steps": steps, "note": note, "clean": clean, **memory,
                                         **({"log": str(log)} if log else {})})
    finally:
        if read_try(desk, lane_name).get("phase") == "done":
            shutil.rmtree(d, ignore_errors=True)


def try_log(desk: Desk, lane_name: str, merge: bool = False) -> Path:
    """Where the whole output of the lane's last try is kept (of its last --merge-check try: merge)."""
    return desk.lanes_dir / lane_name / ("merge-check-try.log" if merge else "try.log")


def keep_try_log(desk: Desk, lane_name: str, t: dict, whole: list):
    """Write each step's output (read_bounded: its first and last TRY_KEEP / 2 bytes, keys removed) in place of
    the last try's; its path, or None when no step ran or it could not be written."""
    if not whole:
        return None
    out = [f"hansa lane try {lane_name}{' --merge-check' if t.get('merge') else ''} at {(t.get('onto') or '')[:12]}, "
           f"started {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t.get('started') or time.time()))}; "
           f"each step's whole output, keys removed\n"]
    for step, x, log in whole:
        how = "interrupted" if x["exit"] is None else f"exit {x['exit']}"
        out.append(f"\n===== {step.replace('_', ' ')}: {x['command']} ({how}"
                   + (f" in {x['seconds']}s" if x["seconds"] is not None else "") + ") =====\n")
        out.append(log if not log or log.endswith("\n") else log + "\n")
    f = try_log(desk, lane_name, bool(t.get("merge")))
    with desk.lock():  # a key saved meanwhile is either known here or scrubbed from it after (Desk.scrub)
        data = desk.redact("".join(out)).encode("utf-8", errors="replace")
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            write_bytes(f, cut_redacted(data, TRY_KEEP * len(whole) + 4096))
        except OSError:
            return None
    return f
