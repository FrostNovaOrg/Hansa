"""Decide worker outcomes, keep interrupted runs and set blocked work aside."""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import pictures, without_session
from .desk import (
    LANE_MAX_TURNS, LANE_TIMEOUT_MIN, event_log_lock, event_record, Desk, provider_entry, now,
    message_fallback, read_json, task_message, write_bytes, write_json, write_text,
)
from .run_processes import oom_result, oom_text, KILLED_EXITS, _args, proc_cwd, process_table, sweep
from .run_providers import (
    CREDIT_LOW, TRIES, LIMIT_RETURNS, credit_plan_text, rest_provider, provider_rest_news, model_text,
    attempt_used_try, tries_used, adapter_of, worker_adapter, run_diagnostic, safety_stopped,
    unusable_reason, network_reason, provider_unchanged,
)
from .run_records import (
    verdict_of_answer, config_home, notes_of, last_call, background_left, report_after_notices,
    publish, own_session, forked_before, continued_usage, run_usage, add_usage, usage_from_record,
    denial_of, refusal_reasons, read_detail,
)
from .run_sandbox import SETUP_FAILED, hold, remove_sandbox_tmp
from .run_workers import (
    CEILING, STOPPED_NOTE, LATE_NOTE, conversation_lost, RESUME_ARGV, WRAP_UP_MIN, CEILING_NOTES,
)
from .run_worktrees import (
    NO_SUBMODULES, worktree_git_settings, GIT_ID, OID, git_settings, identity_env, GitFileChanged,
    GitFolderChanged, _plain_text, check_head, own_git_folder, check_branch_ref, _ref_now,
    check_no_operation, check_git_file, git_file_changed, wgit, SandboxPathChanged, gitlinks,
    repos_inside, refuse_repos_inside, clear_repos_inside, PROJECT_FILES_MANIFEST, PROJECT_FILES_DONE,
    note_project_files, commit_work, keys_in_change, markers_in_change, keep_aside, clean_worktree,
    keep_work, git_first_line, GIT_AT_START,
)


def interrupted_restart(desk: Desk, wt: Path, meta: dict, fields: dict) -> dict:
    """When a run is cut off by a dropped connection, the provider's limit, a lost login or the system, and hansa
    queues it again (and when a try that went on in such a run's conversation could not: conversation_lost):
    1. The run's own work is the commits from where it started (run_start) to its head. A run started
       by an older hansa, with no run_start, counts from its start_from, else from its base.
    2. Carry on from its head when that work is not empty, holds no key and no conflict markers,
       and the run did not begin with an update's conflicts to settle.
    3. Otherwise, if that run was itself carried on, the next run carries on from where that run
       started: the earlier run's head, checked when that run ended. Record why the newest work
       was not carried.
    4. Otherwise, the next run starts as before this change, recording why: an ordinary task from
       its base; a follow-up from start_from, with its --update merge and that update's note again.

    A run began with an update's conflicts to settle when its preparation merged the base in and
    left conflicts (update_conflicts not empty). Such a run is never carried on, whatever git left
    in the files: a modify/delete, rename or binary conflict leaves no markers.
    Verifications and other stops keep their existing retry behavior.
    """
    run_start = meta.get("run_start") or {}
    start = run_start.get("commit") or meta.get("start_from") or meta["base"]
    head = fields.get("head")
    work = fields if head else {}
    if head and start != meta["base"]:
        work = {"commits": int(wgit(desk, wt, "rev-list", "--count", f"{start}..{head}") or 0),
                "leaked": keys_in_change(desk, wt, start, head),
                "markers": markers_in_change(wt, start, head)}
    reasons = []
    if not head or not work.get("commits"):
        reasons.append("the interrupted run left no commits")
    if work.get("leaked"):
        reasons.append("the interrupted run's commits hold a key")
    if work.get("markers"):
        reasons.append("the interrupted run's commits hold conflict markers")
    if meta.get("update_conflicts") and not work.get("markers"):
        reasons.append("the interrupted run began with an update's conflicts to settle")
    if not reasons:
        return {"commit": head, "source": "earlier run's commit", "why": ""}
    if run_start.get("source") == "earlier run's commit":
        return {"commit": start, "source": "earlier run's commit", "why": "; ".join(reasons)}
    return {"commit": meta.get("start_from") or meta["base"],
            "source": "earlier task's commit" if meta.get("start_from") else "base", "why": "; ".join(reasons)}


# A run the provider's safety check stopped (safety_stopped) ends blocked: for a person, never routed around. Nothing
# is tried again, and neither its output nor the reason for the stop reaches the coordinator's session: what it wrote
# goes to .hansa/blocked/<id>/ (BLOCKED_DIR), where only hansa reads, and hansa opens a to-do for the principal.
BLOCKED_DIR = "blocked"
BLOCKED_ERROR = ("stopped by its provider's safety check; hansa tried nothing else, set the run's output aside and "
                 "opened a to-do for the principal")
BLOCKED_REPORT = ("Stopped by the provider's safety check.\n"
                  "hansa tried nothing else and set this run's output aside, where the coordinator's session does not "
                  "read.\nA to-do is open for the principal, who decides what happens to this task.\n")
BLOCKED_TODO = {"en": "{what}: its provider's safety check stopped it. hansa tried nothing else and set its output "
                      "aside in .hansa/blocked/{id}/. Tell the coordinator what to do with the task.",
                "zh": "{what}：服务商的安全检查停止了它。工作台没有再做别的尝试，把它的输出放在了 .hansa/blocked/{id}/。"
                      "请告诉协调者如何处理这个任务。"}


def blocked_folder(desk: Desk, tid: str) -> Path:
    return desk.state_dir / BLOCKED_DIR / tid


def _file_error(exc: OSError) -> str:
    return os.strerror(exc.errno) if exc.errno else "filesystem error"


def _set_aside(desk: Desk, src: Path, dst, label: str, record_problem) -> None:
    """Move src (a file or a folder) to dst. When it cannot be moved there (dst None: there is no folder for it), or
    the copy a move to another disk makes would take the desk under its floor, it is removed instead; what happened
    is recorded before the original is removed. Only hansa's label for the file goes on the record."""
    if not os.path.lexists(src):
        return
    why = ""
    try:
        if dst is None:
            why = "hansa has no folder to set it aside in"
            raise OSError(errno.ENOENT, why)
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.rename(src, dst)
            return
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
        size = sum(f.stat().st_size for f in ([src] if src.is_file() else src.rglob("*")) if f.is_file()) \
            if not src.is_symlink() else 0
        if pictures.under_floor(desk, size):
            why = "the desk's disk is under its floor of free space"
            raise OSError(errno.ENOSPC, why)
        shutil.move(str(src), str(dst))
    except OSError as e:
        record_problem(f"{label} could not be set aside ({why or _file_error(e)}), so hansa removes it instead")
        try:
            if src.is_dir() and not src.is_symlink():
                shutil.rmtree(src)
            else:
                src.unlink()
        except OSError:
            record_problem(f"{label} could not be removed either")


def _set_aside_pictures(desk: Desk, tmp: str, folder, problems: list) -> None:
    """A blocked run's pictures: those of its pictures folder that pass the checks every run's pictures pass
    (pictures.gather: at most pictures.MOST, each a PNG, JPEG or WebP file of at most pictures.LIMIT bytes, holding no
    key) written to folder/pictures, mode 0600 (pictures.store). What was left out, and pictures that could not be
    kept (no folder, the desk under its floor, a failed write), go in problems, in hansa's words. Nothing else of the
    folder is kept: remove_sandbox_tmp removes it with the temporary folder, and keeps none of it with the task."""
    try:
        found, left = pictures.gather(desk, tmp)
    except Exception:  # noqa: BLE001 - a folder hansa could not go through: none of it kept
        problems.append("its pictures folder could not be gone through, so hansa kept none of it")
        return
    if found:
        n = f"{len(found)} picture{'' if len(found) == 1 else 's'}"
        try:
            if folder is None:
                problems.append(f"its {n} could not be kept: hansa has no folder to set them aside in")
            elif pictures.under_floor(desk, sum(len(x[1]) for x in found)):
                problems.append(f"its {n} were not kept: the desk's disk is under its floor of free space")
            else:
                pictures.store(desk, "", found, 0, dest=folder / pictures.KEPT)
        except Exception as e:  # noqa: BLE001 - the run is blocked all the same
            problems.append(f"its {n} could not be kept ({_file_error(e) if isinstance(e, OSError) else type(e).__name__})")
    if left:
        problems.append("pictures left out: " + ", ".join(
            f"{why}: {left[why]} file{'' if left[why] == 1 else 's'}" for why in pictures.REASONS if why in left))


def _save_changes(desk: Desk, wt: Path, start: str, out: Path) -> None:
    """Write what the worktree holds against commit `start` (the run's own commits and what it left, new files too)
    to `out` as a patch git apply takes (--binary), with an index of its own and no ref, stash or commit made."""
    with tempfile.TemporaryDirectory(prefix="hansa-index-") as t:
        env = {"GIT_INDEX_FILE": os.path.join(t, "index")}
        wgit(desk, wt, "read-tree", start, env=env)
        inside = repos_inside(desk, wt, gitlinks(desk, wt, start))  # left out: git would look into them
        new = [f for f in wgit(desk, wt, "ls-files", "--others", "--exclude-standard", "-z", env=env).split("\0") if f
               and not any(f.rstrip("/") == p or f.startswith(p + "/") for p in inside)]
        for i in range(0, len(new), 200):  # intent-to-add only: git stores none of their content
            wgit(desk, wt, "add", "--intent-to-add", "--", *(f":(literal){f}" for f in new[i:i + 200]), env=env)
        check_git_file(desk, wt)
        e = {**without_session(os.environ), **GIT_ID, **env, "LC_ALL": "C"}
        with open(out, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            r = subprocess.run(["git", "-c", "core.quotePath=false", *worktree_git_settings(), "diff", "--binary",
                                "--no-ext-diff", "--no-textconv", NO_SUBMODULES, start], cwd=str(wt), env=e, stdout=f,
                               stderr=subprocess.PIPE, text=False)
        if r.returncode:
            raise RuntimeError(f"git diff failed: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")


# What git keeps in a worktree's own folder that can name or hold what a run made (a commit, its message): removed at
# a blocked end (_clear_run_git), with the folders a merge, rebase, cherry-pick, revert or bisect leaves half done
RUN_GIT_FILES = ("ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "MERGE_MODE", "MERGE_MSG", "MERGE_AUTOSTASH",
                 "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "AUTO_MERGE", "COMMIT_EDITMSG", "SQUASH_MSG",
                 "TAG_EDITMSG", "NOTES_EDITMSG", "NOTES_MERGE_PARTIAL", "NOTES_MERGE_REF", "BISECT_LOG", "BISECT_START",
                 "BISECT_EXPECTED_REV", "BISECT_ANCESTORS_OK", "BISECT_NAMES", "BISECT_TERMS", "BISECT_RUN",
                 "BISECT_HEAD")
RUN_GIT_FOLDERS = ("rebase-merge", "rebase-apply", "sequencer", "NOTES_MERGE_WORKTREE", "refs/bisect", "logs/refs/bisect")


# A line of the HEAD log that moves HEAD to a commit already there (a checkout, a reset, a fast-forward, the start or
# end of a rebase, a pull) rather than to one made here
MOVED_ONLY = re.compile(rb"(?i)^(?:checkout:|reset:|pull|[^:\t]*\((?:start|finish|abort)\)|.*fast-forward)")


def _made_by_run(desk: Desk, wt: Path, origin: str, keep: str, at_start) -> set:
    """The commits the stopped run made in its worktree (a commit, merge, cherry-pick, revert or rebase's pick, on
    any branch or none): those the worktree's HEAD log names since its start (note_git_at_start) and that neither
    `origin` nor the base holds. Empty without a record of its start, or when the log is shorter than it was then."""
    if not isinstance(at_start, dict) or not isinstance(at_start.get("head_log"), int):
        return set()
    try:
        data = (own_git_folder(desk, wt) / "logs" / "HEAD").read_bytes()
    except OSError:
        return set()
    if at_start["head_log"] > len(data):
        return set()
    found = []
    for line in data[at_start["head_log"]:].splitlines():
        head, _, said = line.partition(b"\t")
        parts = head.split(b" ", 2)
        if len(parts) > 1 and OID.fullmatch(parts[1].decode("ascii", "replace")) and not MOVED_ONLY.match(said):
            found.append(parts[1].decode())
    found = list(dict.fromkeys(found))
    if not found:
        return set()
    held = [origin]
    try:
        held.append(wgit(desk, wt, "rev-parse", "-q", "--verify", f"{keep}^{{commit}}"))
    except GitFileChanged:
        raise
    except RuntimeError:  # no base branch here: origin alone
        pass
    made = set()
    for i in range(0, len(found), 100):
        made |= set(found[i:i + 100]) & set(wgit(desk, wt, "rev-list", *found[i:i + 100], "--not", *held).split())
    return made


def _refs_made(desk: Desk, wt: Path, tid: str, keep: str, at_start, made: set) -> list:
    """The refs the stopped run made or moved (the refs now against those at its start, note_git_at_start) that hold a
    commit it made (_made_by_run): not the task's own branches, the base or the stash, which are cleared as they were.
    A ref it made on a commit already there holds nothing of the run, and stays: another lane may have made it."""
    if not made or not isinstance(at_start, dict) or not isinstance(at_start.get("refs"), dict):
        return []
    skip = {*_tries_of(desk, wt, tid), keep, "refs/stash"}
    changed = []
    for line in wgit(desk, wt, "for-each-ref", "--format=%(objectname) %(refname)").splitlines():
        sha, _, name = line.partition(" ")
        if name not in skip and at_start["refs"].get(name) != sha:
            changed.append(name)
    if not changed:
        return []
    listed, holding = sorted(made), set()
    for i in range(0, len(listed), 100):
        holding |= set(wgit(desk, wt, "for-each-ref", "--format=%(refname)",
                            *(f"--contains={c}" for c in listed[i:i + 100])).split())
    return [r for r in changed if r in holding]


def _head_back(desk: Desk, wt: Path, branch: str) -> bool:
    """A stopped run that left HEAD off its branch (a rebase or bisect half done, a detached HEAD, another branch):
    what git keeps of the rebase, bisect, merge, cherry-pick or revert under way removed (RUN_GIT_FILES and
    RUN_GIT_FOLDERS), and HEAD naming `branch` again; the worktree's files stay as they are, for the patch. False when
    HEAD names the branch already, or holds neither a commit id nor a branch (check_head then says so)."""
    folder = own_git_folder(desk, wt)
    text, _ = _plain_text(folder / "HEAD")
    if text is None or text == f"ref: refs/heads/{branch}" or not (
            OID.fullmatch(text) or re.fullmatch(r"ref: refs/heads/[^\s\0]+", text)):
        return False
    for name in RUN_GIT_FILES:
        (folder / name).unlink(missing_ok=True)
    for name in RUN_GIT_FOLDERS:
        shutil.rmtree(folder / name, ignore_errors=True)
    wgit(desk, wt, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    return True


def quiet_process_event(e: dict) -> dict:
    """What can be shown of a blocked run's background work, even while its log rewrite is pending."""
    if e.get("event") not in ("task_resumed", "left_running_stopped"):
        return e
    key = "left" if e["event"] == "task_resumed" else "processes"
    values = e.get(key)
    if not values:
        return e
    if not isinstance(values, list):
        return {**e, key: []}
    kept = []
    if key == "processes":
        for process in values:
            pid = str(process).partition(" ")[0]
            if re.fullmatch(r"[0-9]+", pid):
                kept.append(pid)
    return e if kept == values else {**e, key: kept, "count": len(values)}


def _quiet_left_running_events(desk: Desk, tid: str) -> None:
    """Remove commands and descriptions from this task's stop and resume events under the log lock.
    Pad each replacement to its original length so that no reader's place in the log moves."""
    try:
        log = open(desk.events_path, "r+b")
    except FileNotFoundError:
        return
    with log as fh, event_log_lock(desk.events_path, fh):
        found, at = [], 0
        for line in iter(fh.readline, b""):
            if (b'"left_running_stopped"' in line or b'"task_resumed"' in line) and tid.encode() in line:
                found.append((at, line.rstrip(b"\n")))
            at += len(line)
        for at, line in found:
            e = event_record(line)
            if not e or e.get("task") != tid or (quiet := quiet_process_event(e)) is e:
                continue
            basic = {k: e[k] for k in ("ts", "event", "task") if k in e}
            key = "left" if e["event"] == "task_resumed" else "processes"
            for new in (quiet, {**basic, key: [], "count": quiet.get("count", 0)}, basic):
                data = json.dumps(new, ensure_ascii=False, separators=(",", ":")).encode()
                if len(data) <= len(line):
                    fh.seek(at)
                    fh.write(data + b" " * (len(line) - len(data)))
                    break
        fh.flush()


def _event_repair_pending(desk: Desk, tid: str) -> bool:
    try:
        _quiet_left_running_events(desk, tid)
    except OSError:
        return True
    return False


def _blocked_files(desk: Desk, tid: str, *, report: bool, events_pending: bool, set_aside_note: str) -> dict:
    """Write the fixed report if requested. Keep each unfinished write and the original set-aside note."""
    pending, notes = {}, []
    if events_pending:
        pending["events"] = True
        notes.append("the event log still holds the stopped processes' command lines")
    if report:
        path = desk.tasks_dir / tid / "result.md"
        try:
            write_text(path, BLOCKED_REPORT, follow_symlinks=False)
        except OSError:
            pending["report"] = True
            notes.append("hansa could not write result.md yet")
            try:
                path.unlink(missing_ok=True)  # the earlier try's rendered report may still be there
            except OSError:
                notes.append("hansa could not remove the previous report yet")
    if set_aside_note:
        notes.append(set_aside_note)
        if pending:
            pending["set_aside_note"] = set_aside_note
    return {"pending": pending, **({"note": "; ".join(notes)[:600]} if notes else {})}


def blocked_write_status(desk: Desk, tid: str, event: str, error: str = "") -> None:
    """Report a blocked write failure once while it persists. A successful write clears its warning."""
    key = (tid, event)
    if not error:
        desk.blocked_write_errors.discard(key)
    elif key not in desk.blocked_write_errors:
        try:
            desk.event(event, task=tid, error=error)
        except OSError:
            return  # report it on a later attempt when the log can be written
        desk.blocked_write_errors.add(key)


def repair_blocked_files(desk: Desk, m: dict) -> None:
    """Retry pending writes, also checking older blocks which recorded neither kind of failure."""
    b, tid = m.get("blocked") or {}, m["id"]
    pending = b.get("pending")
    # Older blocks checked only process-stop events. A later try may have cleared resumed from the task.
    checked_events = m.get("process_events_checked")
    if pending == {} and checked_events:
        return
    report = m.get("phase") != "blocking" if pending is None else pending.get("report")
    note = pending.get("set_aside_note", "") if pending else b.get("note", "")
    check_events = not checked_events or (pending or {}).get("events")
    events_pending = check_events and _event_repair_pending(desk, tid)
    files = _blocked_files(desk, tid, report=report, events_pending=events_pending, set_aside_note=note)
    if checked_events and files == {k: b[k] for k in ("pending", "note") if k in b}:
        return

    def repaired(x):
        blocked = dict(x.get("blocked") or {})
        blocked.pop("pending", None)
        blocked.pop("note", None)
        return {"blocked": {**blocked, **files}, "process_events_checked": True}

    desk.change(tid, repaired)


def _tries_of(desk: Desk, wt: Path, tid: str) -> list:
    """The task's own branches: task/<id> and those prepare kept its earlier tries under (task/<id>-try...)."""
    out = wgit(desk, wt, "for-each-ref", "--format=%(refname)", f"refs/heads/task/{tid}", f"refs/heads/task/{tid}-try*")
    return [r for r in out.splitlines() if r == f"refs/heads/task/{tid}" or r.startswith(f"refs/heads/task/{tid}-try")]


def _maintenance_command(argv) -> bool:
    if not argv:
        return False
    writers = ("maintenance", "gc", "repack", "update-server-info")
    program = os.path.basename(argv[0])
    if program != "git":
        return program.startswith("git-") and program[4:] in writers
    words = iter(argv[1:])
    for word in words:
        if word in ("-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"):
            next(words, None)
        elif not word.startswith("-"):
            return word in writers
    return False


def _maintenance_may_be_running(common: Path) -> bool:
    table = process_table()
    if not table:  # the process list could not be read
        return True
    for pid in table:
        try:
            argv = _args(pid)
            if not argv or not argv[0]:
                return True
            if not _maintenance_command(argv):
                continue
            cwd = proc_cwd(pid, try_lsof=False)
            if not cwd:  # may just have exited; look again without waiting for lsof
                return True
            root = Path(cwd)
            if root == common or root.parent == common / "worktrees":
                return True
            gitdir = (root / ".git").resolve()
            line, problem = _plain_text(gitdir)
            if problem.startswith("cannot be read"):
                return True
            if line and line.startswith("gitdir:"):
                gitdir = (root / line[len("gitdir:"):].strip()).resolve()
            if gitdir == common or gitdir.parent == common / "worktrees":
                return True
        except (OSError, RuntimeError, ValueError):
            return True
    return False


def _refresh_server_info(desk: Desk, wt: Path, common: Path) -> list:
    """A host-side merge can leave a repack in another worktree, outside the blocked run's sweep.
    Git's auto-maintenance need not hold maintenance.lock or gc.pid while it writes info/refs.
    Another lane's update-server-info may also be publishing refs it read before ours were removed."""
    problems = []
    deadline = time.monotonic() + 5
    while _maintenance_may_be_running(common):
        if time.monotonic() >= deadline:
            problems.append("hansa could not confirm git maintenance had finished. If info/refs exists after maintenance, "
                            "run git update-server-info")
            break
        time.sleep(0.1)
    # A repack may have published info/refs for the first time, even if maintenance is still running.
    try:
        if (common / "info" / "refs").is_file():
            wgit(desk, wt, "update-server-info")
    except (RuntimeError, OSError):
        problems.append("hansa could not refresh info/refs with git update-server-info")
    return problems


def _clear_run_git(desk: Desk, wt: Path, tid: str, origin: str, keep: str, made=frozenset()) -> list:
    """After a blocked end: leave nothing in the lane's repository that names or holds what the task's runs made since
    `origin` (where its first try began), and the commits `made` (_made_by_run: off its branches too): the worktree
    detached and clean at origin; task/<id> and its earlier tries' branches, and any other ref holding those commits,
    removed (but `keep`, the lane's base, and the stash, which
    other lanes share: then a line says so);
    the stash entries made on those branches dropped; notes on those commits removed, the notes ref's history with
    them; the files and folders git keeps of a commit, merge or rebase in the worktree's folder (RUN_GIT_FILES)
    removed; the worktree's HEAD reflog without a line naming those commits. Objects no ref names stay in the store
    until git's own clean-up: other lanes write to it at the same time. Refresh an existing info/refs from the
    remaining refs, even if cleanup stopped partway. Return lines saying what could not be done."""
    folder = own_git_folder(desk, wt)
    common = folder.resolve().parent.parent
    problems = []
    try:
        _clear_run_refs_and_files(desk, wt, tid, origin, keep, made, folder, problems)
    except (RuntimeError, OSError):
        problems.append("git cleanup stopped early. hansa still checked for an existing info/refs to refresh. "
                        "The lane's next task clears leftover worktree files only. Check for remaining refs and notes.")
    problems.extend(_refresh_server_info(desk, wt, common))
    return problems


def _clear_run_refs_and_files(desk: Desk, wt: Path, tid: str, origin: str, keep: str, made,
                              folder: Path, problems: list) -> None:
    tries = _tries_of(desk, wt, tid)
    own = set(wgit(desk, wt, "rev-list", "HEAD", *tries, "--not", origin).split()) | set(made)
    # the stash entries made on the task's branches, newest first so that the numbers below stay right
    entries = wgit(desk, wt, "log", "-g", "--format=%gd%x00%gs", "refs/stash").splitlines() \
        if wgit(desk, wt, "for-each-ref", "refs/stash") else []
    on = re.compile(rf"^(?:WIP on|On) task/{re.escape(tid)}(?:-try[0-9-]*)?: ")
    for entry in reversed([e.split("\0", 1) for e in entries]):
        if len(entry) == 2 and on.match(entry[1]):
            own |= set(wgit(desk, wt, "rev-list", entry[0].replace("refs/stash", "stash"), "--not", origin).split())
            wgit(desk, wt, "stash", "drop", "-q", entry[0].replace("refs/stash", "stash"))
    wgit(desk, wt, "checkout", "-q", "-f", "--detach", origin)
    clear_repos_inside(desk, wt, origin)
    wgit(desk, wt, "clean", "-fdq")
    for ref in tries:
        wgit(desk, wt, "update-ref", "-d", ref)
    if own:  # any other ref the runs made, or moved onto their commits
        holding = set()
        listed = sorted(own)
        for i in range(0, len(listed), 100):
            holding |= set(wgit(desk, wt, "for-each-ref", "--format=%(refname)",
                                *(f"--contains={c}" for c in listed[i:i + 100])).split())
        for ref in sorted(holding):
            if ref in (keep, "refs/stash"):  # the base, or a stash entry not made on the task's branches
                problems.append(f"{ref} holds a commit of the stopped run; hansa left it as it is")
            else:
                wgit(desk, wt, "update-ref", "-d", ref)
        for ref in wgit(desk, wt, "for-each-ref", "--format=%(refname)", "refs/notes").split():
            noted = [c for c in listed if subprocess.run(
                ["git", *git_settings(wt), "notes", f"--ref={ref}", "list", c], cwd=str(wt),
                capture_output=True).returncode == 0]
            if not noted:
                continue
            wgit(desk, wt, "notes", f"--ref={ref}", "remove", "--ignore-missing", *noted)
            tree = wgit(desk, wt, "rev-parse", f"{ref}^{{tree}}")
            if wgit(desk, wt, "ls-tree", tree):  # its other notes stay, without the history that held these
                wgit(desk, wt, "update-ref", ref, wgit(desk, wt, "commit-tree", tree, "-m", "Notes"))
            else:
                wgit(desk, wt, "update-ref", "-d", ref)
    for name in RUN_GIT_FILES:
        (folder / name).unlink(missing_ok=True)
    for name in RUN_GIT_FOLDERS:
        shutil.rmtree(folder / name, ignore_errors=True)
    log = folder / "logs" / "HEAD"
    if own and log.is_file():
        lines = log.read_bytes().splitlines(keepends=True)
        kept = [x for x in lines if not set(x.split(b" ", 2)[:2]) & {c.encode() for c in own}]
        if kept != lines:
            log.write_bytes(b"".join(kept))


def _save_blocked_patches(desk: Desk, wt: Path, tid: str, branch: str, keep: str, start: str, origin: str,
                          at_start, made: set, folder) -> list:
    """Keep the run's changes before clearing its worktree, including commits it left on other refs."""
    off = _head_back(desk, wt, branch)
    check_head(desk, wt, branch)
    if folder is None:
        return []
    problems = []
    patches = [("changes.patch", start, None)] + [
        (f"earlier-{r.rsplit('/', 1)[-1]}.patch", origin, r) for r in _tries_of(desk, wt, tid)
        if r != f"refs/heads/task/{tid}"] + ([("earlier-tries.patch", origin, start)] if origin != start else [])
    if off and f"refs/heads/{branch}" in _tries_of(desk, wt, tid):  # its commits HEAD was not on
        patches.append(("branch.patch", start, f"refs/heads/{branch}"))
    patches += [(f"other-ref-{i}.patch", origin, r) for i, r in
                enumerate(_refs_made(desk, wt, tid, keep, at_start, made), 1)]
    for name, since, upto in patches:
        try:
            if upto is None:
                _save_changes(desk, wt, since, folder / name)
            else:
                write_bytes(folder / name, wgit(desk, wt, "diff", "--binary", "--no-ext-diff",
                                                "--no-textconv", since, upto).encode() + b"\n")
                os.chmod(folder / name, 0o600)
        except (RuntimeError, OSError):  # git's words may quote the run's: hansa's own only
            (folder / name).unlink(missing_ok=True)
            label = "an earlier try's patch" if name.startswith(f"earlier-{tid}-try") else name
            problems.append(f"{label} could not be kept, so hansa removed what it held")
    return problems


def block(desk: Desk, tid: str, returncode) -> dict:
    """End a task's or a verification's run that its provider's safety check stopped (safety_stopped), as blocked:
    its processes stopped; what it wrote, its changes (as a patch) and its conversation record set aside in
    .hansa/blocked/<id>/; its worktree back to where the run began; no try, no other provider, no rest; hansa's
    own words only on the record; a to-do for the principal (open_blocked_todo). Whatever cannot be set aside is
    removed, and the run is blocked all the same."""
    meta = desk.meta(tid)
    if meta.get("phase") == "blocking":
        repair_blocked_files(desk, meta)
        return finish_block(desk, desk.meta(tid))
    events_pending = _event_repair_pending(desk, tid)
    sweep(desk, tid, quiet=True)
    folder = blocked_folder(desk, tid)
    raw = desk.state_dir / "runs" / tid
    problems = []
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(folder.parent, 0o700)
    except OSError as e:
        problems.append(f"the blocked folder could not be made ({_file_error(e)}); what the run wrote was removed")
        folder = None

    # what it left running, then its own folders: the pictures before the temporary folder goes (remove_sandbox_tmp)
    left = desk.meta(tid).get("left_running") or []  # what was stopped, as recorded before the stop: its own words
    if left and folder is not None:
        try:
            write_json(folder / "left-running.json", left)
        except OSError as e:
            problems.append(f"left-running.json could not be written ({_file_error(e)}); hansa removed it")
    p = provider_entry(desk.settings(), meta.get("provider") or "")
    home = config_home(desk, meta["provider"], p) if p else None
    run = read_json(raw / "run.json", {}) or {}
    publish(desk, tid, "setup.log")  # the lane's setup's, from before the provider was asked
    # its usage, for hansa cost, read before its record goes
    sid = own_session(desk, meta)
    try:
        wu, resumed = meta.get("wrap_up") or {}, meta.get("resumed") or {}
        before = forked_before(meta)
        if wu or resumed:
            part = wu or resumed
            usage = add_usage(part.get("usage") or {}, continued_usage(
                desk, tid, run, add_usage(before, part.get("usage") or {}), home, sid, part.get("rows", 0)))
        else:
            usage = run_usage(desk, tid, meta, run, home, sid)
    except Exception:  # noqa: BLE001 - its usage is detail; the run is blocked all the same
        usage = {}
    # Keep the original refusal in place until the desk can remember the decision without it.
    # The running task holds its lane until its worktree and private files have been cleared.
    resumed = {k: v for k, v in (meta.get("resumed") or {}).items() if k != "left"}
    files = _blocked_files(desk, tid, report=False, events_pending=events_pending,
                           set_aside_note=desk.redact("; ".join(problems))[:600])
    meta = desk.update(tid, phase="blocking", pid=None, pid_start="", exit=returncode, usage=usage,
                       left_running=[], left_running_count=len(left), head="", commits=0, files=[], stat="",
                       resumed=resumed or None, process_events_checked=True,
                       blocked={"reason": "safety", "action": "human_review", "provider": meta.get("provider", ""),
                                "model": meta.get("model_asked", ""), "at": now(), "todo": None,
                                "folder": folder is not None, **files},
                       **({"verdict": ""} if meta.get("kind") == "verify" else {}))
    return finish_block(desk, meta)


def finish_block(desk: Desk, meta: dict) -> dict:
    """Finish a prepared block, without remaking snapshots from a worktree or conversation already cleared."""
    tid = meta["id"]
    b = dict(meta["blocked"])
    folder = blocked_folder(desk, tid) if b.pop("folder") else None
    b.pop("events", None)  # a block prepared before stop and resume events were quieted at the start
    pending = b.pop("pending")
    note = b.pop("note", "")
    set_aside_note = pending.get("set_aside_note", "") if pending else note
    events_pending = pending.get("events", False)
    raw = desk.state_dir / "runs" / tid

    def record_problem(problem: str) -> None:
        nonlocal set_aside_note
        if problem not in set_aside_note:
            set_aside_note = desk.redact("; ".join(filter(None, [set_aside_note, problem])))[:600]
            files = _blocked_files(desk, tid, report=False, events_pending=events_pending, set_aside_note=set_aside_note)
            desk.change(tid, lambda x: {"blocked": {**x["blocked"], **files}})

    def aside(src, name: str) -> None:
        label = "a conversation record" if name.startswith("conversation/") else Path(src).name
        _set_aside(desk, Path(src), folder / name if folder is not None else None, label, record_problem)

    p = provider_entry(desk.settings(), meta.get("provider") or "")
    home = config_home(desk, meta["provider"], p) if p else None
    run = read_json(raw / "run.json", {}) or {}
    # the conversation record of each session the run used, so that nothing can resume or fork it
    if home is not None:
        for s in dict.fromkeys(x for x in (meta.get("session_id"), meta.get("launch"), run.get("session_id"))
                               if isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", x)):
            for f in [*home.glob(f"projects/*/{s}.jsonl"), *home.glob(f"projects/*/{s}")]:
                aside(f, f"conversation/{f.parent.name}/{f.name}")
            aside(home / "progress" / f"{s}.json", f"conversation/progress-{s}.json")  # the Codex adapter's
    # its changes, and its earlier tries' (restarted): kept as patches; then nothing of them left in git
    wt = Path(meta["worktree"]) if meta.get("worktree") else None
    start = (meta.get("run_start") or {}).get("commit") or meta.get("start_from") or meta.get("base") or ""
    first = next((a["run_start"] for a in meta.get("attempts") or [] if isinstance(a, dict)
                  and isinstance(a.get("run_start"), dict)), None) or meta.get("run_start") or {}
    origin = first.get("commit") or start
    if wt is not None and start:
        problems = []
        try:
            lane = desk.settings()["lanes"].get(meta.get("lane"), {})
            check_git_file(desk, wt, lane.get("repo"))
            branch, keep = meta.get("branch") or f"task/{tid}", f"refs/heads/{lane.get('base') or 'main'}"
            at_start = read_json(raw / GIT_AT_START, None)
            made = _made_by_run(desk, wt, origin, keep, at_start)  # before HEAD moves
            if not b.get("patches_ready"):
                problems = _save_blocked_patches(desk, wt, tid, branch, keep, start, origin, at_start, made, folder)
        except (RuntimeError, OSError):  # git's words, and a changed git file's, may quote the run's: hansa's own only
            record_problem("its worktree could not be cleared; the lane's next task removes what is left there")
        else:
            for problem in problems:
                record_problem(problem)
            if not b.get("patches_ready"):
                # Once the worktree is cleared, remaking these patches would overwrite the run's changes.
                desk.change(tid, lambda x: {"blocked": {**x["blocked"], "patches_ready": True}})
            try:
                problems = _clear_run_git(desk, wt, tid, origin, keep, made)
            except (RuntimeError, OSError):
                problems = ["hansa could not clear the worktree or finish refreshing info/refs. "
                            "Check the worktree, its refs and info/refs."]
            for problem in problems:
                record_problem(problem)
    b.pop("patches_ready", None)
    (raw / "setup.log.done").unlink(missing_ok=True)
    (raw / RESUME_ARGV).unlink(missing_ok=True)
    if meta.get("worker_tmp"):  # its pictures that pass, copied; the rest goes with the temporary folder
        problems = []
        _set_aside_pictures(desk, meta["worker_tmp"], folder, problems)
        for problem in problems:
            record_problem(problem)
    remove_sandbox_tmp(desk, tid, take_pictures=False)
    for name in ("run.json", "run.err", CEILING_NOTES, "first-message.md"):
        aside(raw / name, name)
    for name in ("run.json", "run.err"):  # an earlier try's, published: this run went on from it
        aside(desk.tasks_dir / tid / name, f"earlier-{name}")
    files = _blocked_files(desk, tid, report=True, events_pending=events_pending, set_aside_note=set_aside_note)
    meta = desk.update(tid, state="blocked", phase="", error=BLOCKED_ERROR, finished=now(),
                       pid=None, pid_start="", session_id=meta.get("session_id", ""), blocked={**b, **files})
    if meta.get("kind") == "verify" and meta.get("parent"):  # the task it verifies keeps its state, with no verdict
        desk.change(meta["parent"], lambda x: {"verification_blocked": tid} if x.get("verify") == tid else None)
    desk.event("task_finished", task=tid, state="blocked", provider=meta.get("provider"), error=BLOCKED_ERROR,
               reason="safety", action="human_review")
    if files.get("note"):
        desk.event("blocked_set_aside", task=tid, note=files["note"])
    open_blocked_todo(desk, tid)
    return desk.meta(tid)


def open_blocked_todo(desk: Desk, tid: str) -> None:
    """Open the principal's to-do for a blocked task or verification, once (through Desk.add_ask, as hansa ask does):
    in the alerts' language, naming it and where its output is, tied to its goal, holding. One that cannot be opened
    now is opened at a later round of hansa serve (Dispatcher._tick)."""
    m = desk.meta(tid)
    b = m.get("blocked") or {}
    if m.get("state") != "blocked" or b.get("todo"):
        return
    try:
        was = next((a["id"] for a in desk.asks() if a.get("task") == tid), None)  # opened, but not recorded here
        if was is None:
            lang = "zh" if desk.settings().get("alert_language") == "zh" else "en"
            title = " ".join(str(m.get("title") or "").split())[:120]
            if m.get("kind") == "verify":
                parent = desk.meta(m["parent"]) if m.get("parent") else {}
                ptitle = " ".join(str(parent.get("title") or "").split())[:120]
                what = (f"验证 {tid}（任务 {m.get('parent')}：{ptitle}）" if lang == "zh" else
                        f"verification {tid} of task {m.get('parent')} ({ptitle})")
            else:
                what = f"任务 {tid}（{title}）" if lang == "zh" else f"task {tid} ({title})"
            goal = m.get("goal") or ""
            if goal:
                from .goals import goal as find_goal
                try:
                    find_goal(desk, goal, open_only=True)
                except SystemExit:
                    goal = ""
            was = desk.add_ask(BLOCKED_TODO[lang].format(what=what, id=tid), by="hansa", holds=True, goal=goal,
                               task=tid)
        desk.change(tid, lambda x: {"blocked": {**(x.get("blocked") or {}), "todo": was}})
    except (Exception, SystemExit) as e:  # noqa: BLE001 - opened at a later round
        reason = _file_error(e) if isinstance(e, OSError) else type(e).__name__
        blocked_write_status(desk, tid, "blocked_todo_not_opened", f"hansa could not open or record the to-do ({reason})")
    else:
        blocked_write_status(desk, tid, "blocked_todo_not_opened")


def blocked_todo(desk: Desk, m: dict) -> dict:
    """The to-do hansa opened for a blocked task or verification (open_blocked_todo); {} while none is opened."""
    n = (m.get("blocked") or {}).get("todo")
    return next((a for a in desk.asks() if a.get("id") == n), {}) if n else {}


def blocked_held(desk: Desk, m: dict) -> bool:
    """Whether a task or verification a safety check stopped (block) is held for the principal: its to-do is open,
    or none could be opened yet. Only the coordinator's hansa ask --close ends that: hansa never closes it."""
    return bool(m.get("blocked")) and not blocked_todo(desk, m).get("closed")


def blocked_outcome(desk: Desk, m: dict) -> str:
    """What the principal decided, as the coordinator recorded it when it closed the to-do; '' while it is open."""
    a = blocked_todo(desk, m)
    return " ".join(str(a.get("reason") or a.get("answer") or "none recorded").split()) if a.get("closed") else ""


def blocked_next(desk: Desk, m: dict) -> str:
    """What to do with a blocked task or verification now: tell the principal while it is held, then what they
    decided (hansa retry or close; for a verification, verify its task again or close it)."""
    tid, todo = m["id"], (m.get("blocked") or {}).get("todo")
    if blocked_held(desk, m):
        return (f"tell the principal about to-do #{todo}, then close it with what they say: hansa ask --close {todo} "
                "\"<outcome>\"" if todo else "tell the principal; hansa opens a to-do for them at its next round")
    if m.get("state") != "blocked" or m.get("closed"):
        return ""
    if m.get("kind") == "verify":
        return f"hansa verify {m.get('parent')} · hansa close {tid}"
    return f"hansa retry {tid} \"...\" · hansa close {tid}"


def blocked_line(desk: Desk, m: dict) -> str:
    """A blocked task or verification in one line, for the post to the coordinator's session and hansa wait: hansa's
    own words, the to-do, what to do; nothing of the run."""
    tid, todo = m["id"], (m.get("blocked") or {}).get("todo")
    who = f"{tid}, the verification of {m.get('parent')}," if m.get("kind") == "verify" else tid
    head = f"{who} blocked: its provider's safety check stopped it"
    if not todo or blocked_held(desk, m):
        return head + (f" · to-do #{todo} is open for the principal: tell them" if todo else
                       " · a to-do for the principal opens at hansa serve's next round: tell them") \
            + " · do not retry it or look for its output"
    closed = f" · closed: {m['closed']}" if m.get("closed") else ""
    nxt = blocked_next(desk, m)
    return (head + f" · to-do #{todo} closed: {blocked_outcome(desk, m)}" + closed
            + (f" · next: {nxt}" if nxt else ""))


def finish(desk: Desk, tid: str, returncode) -> dict:
    meta = desk.meta(tid)
    if meta.get("phase") == "blocking" or safety_stopped(read_json(desk.state_dir / "runs" / tid / "run.json", {}) or {}):
        return block(desk, tid, returncode)  # before anything else reads the result
    memory = oom_result(meta.get("oom_start"))
    d = desk.tasks_dir / tid
    done = desk.state_dir / "runs" / tid / "setup.log.done"
    # what clearing the project settings after the lane's setup did (with_setup); when it failed, the worker never
    # started either
    cleared = read_json(desk.state_dir / "runs" / tid / PROJECT_FILES_DONE, {}) if meta.get("setup_ran") else {}
    cleared = cleared if isinstance(cleared, dict) else {}
    for name in (PROJECT_FILES_DONE, PROJECT_FILES_MANIFEST):
        (desk.state_dir / "runs" / tid / name).unlink(missing_ok=True)
    note_project_files(desk, tid, cleared)
    unready = str(cleared.get("error") or "")
    set_up = (not meta.get("setup_ran") or done.exists()) and not unready  # else the worker never started: nothing is its work
    began = None  # when Claude Code started, as near as hansa knows: the lane's setup's end, else the first message
    for f in (done, desk.state_dir / "runs" / tid / "first-message.md"):
        try:
            began = f.stat().st_mtime
            break
        except OSError:
            continue
    done.unlink(missing_ok=True)
    (done.parent / RESUME_ARGV).unlink(missing_ok=True)
    kept_notes = done.parent / CEILING_NOTES  # wrap_up's: the report of a run stopped at the ceiling, before it
    stopped_report = kept_notes.read_text(encoding="utf-8", errors="replace") if kept_notes.is_file() else None
    kept_notes.unlink(missing_ok=True)
    remove_sandbox_tmp(desk, tid)
    publish(desk, tid, "run.json", "run.err", "setup.log")
    run = read_json(d / "run.json", {}) or {}
    wu = meta.get("wrap_up") or {}  # continued after a ceiling to write its report (wrap_up)
    # what it wrote then is its report only when that continuation ended well, in its time, with text
    wrote = bool(wu) and not wu.get("late") and not run.get("is_error") and run.get("subtype") == "success" \
        and bool(str(run.get("result") or "").strip())
    # killed by the system once the lane's setup had finished, before the worker wrote its result; hansa's own stops
    # (a changed .git file, cancel, sandbox_failed, timed_out) keep their branches, which come first.
    # Then the kill, before its stderr is read for the provider's quota, key or login (unusable_reason)
    killed = not run and set_up and returncode in KILLED_EXITS
    try:
        with (d / "run.err").open("rb") as f:
            # UTF-8 can use four bytes per character. Leave room for a character at the seek boundary.
            limit = 4 * 3001
            f.seek(max(0, os.fstat(f.fileno()).st_size - limit))
            err = f.read(limit).decode("utf-8", errors="replace")[-3000:]
    except FileNotFoundError:
        err = ""
    setup = SETUP_FAILED.search(err)  # then the worker never started: nothing here is the provider's doing
    result = (run.get("result") or "") if wrote or not wu else ""  # a failed continuation's words are no report
    report = result
    stopped = meta.get("timed_out") or run.get("subtype") == "error_max_turns" or bool(wu)
    p = provider_entry(desk.settings(), meta.get("provider"))
    home = config_home(desk, meta["provider"], p) if p else None
    resumed = meta.get("resumed") or {}
    sid = own_session(desk, meta)  # of a follow-up that went on in its parent's conversation: its own rows only
    before = forked_before(meta)  # and the parent's tokens its answers count in
    if wu:  # the stopped part's (with a resume's first run), as wrap_up read it, and the continuation's own
        usage = add_usage(wu.get("usage") or {}, continued_usage(desk, tid, run, add_usage(before, wu.get("usage") or {}),
                                                                 home, sid, wu.get("rows", 0)))
    elif resumed:  # the first run's, before hansa resumed it, and the resumed run's own
        usage = add_usage(resumed.get("usage") or {}, continued_usage(
            desk, tid, run, add_usage(before, resumed.get("usage") or {}), home, sid, resumed.get("rows", 0)))
    else:
        usage = run_usage(desk, tid, meta, run, home if p else None, sid)
    late = read_detail(desk, tid, "report after notices", None, report_after_notices,
                       config_home(desk, meta["provider"], p), sid) \
        if p and not stopped else None
    if late:
        report = late[0] + "".join(LATE_NOTE + x for x in late[1])
    if stopped and not result.strip() and wu and stopped_report is not None:
        report = stopped_report  # the continuation gave no report: the one the stop left, as wrap_up read it
    elif stopped and not result.strip() and p and not meta.get("adapter_run", bool(worker_adapter(p))):
        notes = read_detail(desk, tid, "notes", "", notes_of, config_home(desk, meta["provider"], p), sid)
        report = STOPPED_NOTE + notes if notes else ""
        if meta.get("timed_out"):  # what it was doing when the time ran out: a long command, say
            call = read_detail(desk, tid, "last call", "", last_call, config_home(desk, meta["provider"], p), sid, now())
            report += ("\n\n" if report else "") + call if call else ""
    report = desk.redact(report)
    denied = run.get("permission_denials") or []
    reasons = read_detail(desk, tid, "refusal reasons", {}, refusal_reasons, config_home(desk, meta["provider"], p),
                          sid) if p and denied else {}
    write_text(d / "result.md", report + ("\n" if report else ""))
    fields = {"finished": now(), "exit": returncode, "pid": None, **memory,
              "session_id": run.get("session_id") or meta.get("session_id", ""),
              "turns": run.get("num_turns"), "subtype": run.get("subtype", ""),
              "usage": usage, "denials": [desk.redact(denial_of(x)) for x in denied],
              "denial_reasons": [desk.redact(reasons.get(x.get("tool_use_id"), "") if isinstance(x, dict) else "")
                                 for x in denied],
              "background_left": [desk.redact(x) for x in read_detail(
                  desk, tid, "background work left", [], background_left, config_home(desk, meta["provider"], p),
                  sid, wu.get("rows", 0) if wrote else resumed.get("rows", 0))] if p else []}
    if wu:  # the stopped part left no count of its turns, so the run's are not known, as for any run stopped so
        fields.update(turns=None, wrap_up={**wu, "wrote": wrote})
    elif resumed.get("turns") and isinstance(fields["turns"], int):
        fields["turns"] += resumed["turns"]
    if meta.get("kind") == "verify":
        fields["verdict"] = verdict_of_answer(run, result, late)
    sweep(desk, tid)  # nothing the run left running may write in the worktree or its branch while hansa commits
    wt = Path(meta["worktree"]) if meta.get("worktree") else None
    changed = ""  # what the principal is told when the worktree's .git was changed: then the task fails
    not_committed = ""  # git's first line when hansa could not record a task's work: then it fails too
    recorded = False
    restart = None
    try:
        if wt is None:
            raise RuntimeError("the task never got a worktree")
        check_git_file(desk, wt, desk.settings()["lanes"].get(meta.get("lane"), {}).get("repo"))
        branch = meta.get("branch") or f"task/{tid}"
        check_head(desk, wt, branch)  # what hansa commits or stashes on is the task's
        head = check_branch_ref(desk, wt, branch)  # and that branch's ref leads nowhere else
        # A run may hold only the merge hansa made (retry --update).
        merged = check_no_operation(
            desk, wt, meta.get("base", "") if meta.get("update") and meta.get("update_conflicts") else "")
        if set_up and not setup:  # before git scans the worktree; against the run's start: a commit of its own
            # cannot bring a submodule in either
            refuse_repos_inside(desk, wt, ((meta.get("run_start") or {}).get("commit") or head, merged))
        if wgit(desk, wt, "status", "--porcelain", NO_SUBMODULES) and set_up and not setup:  # a setup's leftovers are nobody's work
            if meta.get("kind") == "verify":  # its scratch changes are evidence, not work: kept aside
                ref = f"refs/hansa/scratch/{tid}"
                try:
                    keep_aside(desk, wt, head, ref, f"hansa: {tid} scratch changes")
                except GitFileChanged:
                    raise
                except RuntimeError as e:  # the verdict stands; they stay in the worktree for the next task to set aside
                    fields["scratch_error"] = desk.redact(str(e))[:600]
                else:
                    fields["scratch_ref"] = ref
                    try:  # only clean after the snapshot has a ref; else the next task does (ready_worktree)
                        clean_worktree(desk, wt, head)
                    except GitFileChanged:
                        raise
                    except RuntimeError:
                        pass
            else:
                ln = desk.settings()["lanes"].get(meta.get("lane"))
                head = commit_work(desk, wt, task_message(ln, meta.get("lane") or "", tid, meta.get("title") or ""),
                                   branch, [merged] if merged else [], identity_env(ln))
                fields["commit_message_note"] = message_fallback(ln, meta.get("lane") or "", "commit_message") or None
        # the task's work is the commit read or made here, by its id: the branch is never read again through a
        # link (a leftover the sweep could not find may still write there), and from now on hansa verifies,
        # merges, continues from and shows exactly this commit (branch_holds)
        fields.update(head=head, commits=int(wgit(desk, wt, "rev-list", "--count", f"{meta['base']}..{head}") or 0),
                      files=[f for f in wgit(desk, wt, "diff", "--name-only", "-z", meta["base"], head).split("\0") if f],
                      stat=wgit(desk, wt, "diff", "--shortstat", meta["base"], head))
        check_git_file(desk, wt)  # keys_in_change runs git there too
        fields["leaked"] = keys_in_change(desk, wt, meta["base"], head)  # it would travel with the merge
        if fields["leaked"]:
            desk.event("key_in_change", task=tid, providers=fields["leaked"])
        fields["markers"] = markers_in_change(wt, meta["base"], head)  # a conflict left unsettled
        if fields["markers"]:
            desk.event("conflict_markers_in_change", task=tid, files=sorted(fields["markers"]))
        restart = interrupted_restart(desk, wt, meta, fields)
        recorded = True  # the work is recorded: a ref changed now fails the task, which keeps it
        common = own_git_folder(desk, wt).resolve().parent.parent
        now_at, what = _ref_now(common, branch)
        if now_at != head:
            raise GitFolderChanged(wt, common / "refs" / "heads" / branch,
                                   f"changed after hansa committed: it {what or 'now holds ' + now_at}, not {head}, "
                                   f"the task's work, which is kept: the ref is put back to it", head, aside=True)
    except SandboxPathChanged as e:
        changed = str(e)  # full path list
        fields.update(head="", commits=0, files=[], stat="")
        restart = None
    except GitFileChanged as e:
        changed = git_file_changed(desk, tid, e)
        if not recorded:
            fields.update(head="", commits=0, files=[], stat="")
    except (RuntimeError, KeyError, OSError) as e:
        fields.update(head="", commits=0, files=[], stat="", git_error=desk.redact(getattr(e, "said", str(e)))[:600])
        restart = None
        if meta.get("kind") != "verify":  # the work is not recorded: the task fails, and its files are kept aside
            not_committed = git_first_line(e) or type(e).__name__
            if wt is not None and set_up and not setup:
                fields.update(keep_work(desk, wt, tid))

    attempts = list(meta.get("attempts", []))
    if setup:
        fields["setup_exit"] = int(setup.group(1))
    subscription = (provider_entry(desk.settings(), meta.get("provider")) or {}).get("kind") == "subscription"
    codex = bool(adapter_of(p))
    # what the continuation after the ceiling met (a limit, a dropped connection) rests no provider and
    # queues nothing again: the task ends as one stopped at the ceiling
    kind, why = ("", "") if meta.get("cancel") or setup or unready or changed or killed or wu else \
        unusable_reason(run, err, subscription, codex=codex)
    # a report written before the connection went is the worker's finished work: that run ends as it did
    net = "" if kind or late or wu else network_reason(run, err)
    pname, stamp = meta.get("provider"), meta.get("provider_stamp")

    def rest(**details):
        with desk.lock():
            s = desk.settings()
            if provider_unchanged(desk, s, pname, stamp):
                return rest_provider(desk, s, pname, kind, why, **details)
        return None

    if not kind and not net and run and not run.get("is_error"):
        # A real answer consumes the early-check guard; a later, unrelated limit can be probed.
        with desk.lock():
            st = desk.provider_state().get(pname, {})
            if (st.get("quota_probe_ok", 0) > st.get("quota_probe_used", 0)
                    and provider_unchanged(desk, desk.settings(), pname, stamp)):
                desk.set_provider_state(pname, quota_probe_used=time.time())
    if changed:
        state, error = "failed", changed
    elif meta.get("cancel"):
        state, error = "cancelled", "cancelled"
    elif meta.get("sandbox_failed"):  # stopped by sandbox_watch: held, without using a try
        state, error = "queued", f"the sandbox could not start: {meta['sandbox_failed']}"
    elif setup:
        state, error = "failed", (f"the lane's setup command failed (exit {setup.group(1)}), so the worker never "
                                  f"started; hansa show {tid} has the setup's last lines")
    elif unready:  # the project settings left after the setup could not be cleared: the run did not start
        state, error = "failed", f"could not start: {unready}"
    elif meta.get("timed_out") or wu:  # at a ceiling, continued after it or not: the one wrap_up named, if it ran
        lane = desk.settings()["lanes"].get(meta.get("lane"), {})
        limit = (f"{wu['limit_turns']} turns" if wu.get("limit_turns")
                 else f"{wu.get('limit_min') or lane.get('timeout_min', LANE_TIMEOUT_MIN)} minutes")
        if wrote and meta.get("kind") == "verify" and fields.get("verdict"):
            state, error = "done", ""  # a verification ends with the verdict it wrote after the stop (wrap_up)
        elif wrote:  # never checked or merged as if it had finished: it failed, with its report
            state, error = "failed", f"stopped at the ceiling of {limit}; its report was written after the stop: {CEILING}"
        elif wu.get("late"):
            state, error = "failed", (f"stopped at the ceiling of {limit}, and its report was not written in the "
                                      f"{WRAP_UP_MIN} minutes given after the stop either: {CEILING}")
        else:
            state, error = "failed", f"stopped at the ceiling of {limit}: {CEILING}"
    elif run.get("subtype") == "error_max_turns":
        turns = meta.get("max_turns") or desk.settings()["lanes"].get(meta.get("lane"), {}).get("max_turns", LANE_MAX_TURNS)
        state, error = "failed", f"stopped at the ceiling of {turns} turns: {CEILING}"
    elif kind == "model":
        model = meta.get("model_asked") or (p or {}).get("model", "")
        # Only subscription providers use the task's --model; other kinds keep their own model.
        requested = subscription and bool(meta.get("model"))
        why = (f"the provider does not know model {model}; this task requested it with --model; "
               "choose another model for the task") if requested else model_text(model, kind=(p or {}).get("kind", ""))
        attempts.append({"provider": meta["provider"], "at": now(), "error": why, "kind": "model"})
        if requested:
            state, error = "failed", f"{meta['provider']}: {why}"
        else:
            rest(model=model)
            state = "queued" if tries_used(attempts) < TRIES else "failed"
            error = f"{meta['provider']}: {why}; " + (
                "queued again without using a try; it starts when a provider of its lane is ready"
                if state == "queued" else f"gave up after {TRIES} tries")
    elif kind in ("credit", "quota"):
        plan = kind == "credit" and why != CREDIT_LOW
        until = rest(text=f"{run_diagnostic(run)}\n{err}", plan=plan)
        if plan:
            why = "provider message " + credit_plan_text(desk.redact(why))
        counted = kind != "credit" and sum(a.get("kind") == "limit" for a in attempts) >= LIMIT_RETURNS
        attempts.append({"provider": meta["provider"], "at": now(), "error": why,
                         "kind": "credit" if kind == "credit" else "limit", "counted": counted,
                         "rest_until": round(until) if until is not None else None})
        state = "queued" if tries_used(attempts) < TRIES else "failed"
        error = f"{meta['provider']}: {why}; " + (
            f"gave up after {TRIES} tries" if state == "failed" else
            f"queued again; this one used a try, since the task had already gone back {LIMIT_RETURNS} times for a "
            "provider's limit" if counted else
            "queued again without using a try; it starts again when a provider of its lane is ready")
    elif kind == "login":  # not the task's doing, and the provider rests until a check answers: no try used
        rest()
        attempts.append({"provider": meta["provider"], "at": now(), "error": why, "kind": "login"})
        state = "queued" if tries_used(attempts) < TRIES else "failed"
        error = f"{meta['provider']}: {why}; " + (
            "queued again without using a try; it starts when a provider of its lane is ready"
            if state == "queued" else f"gave up after {TRIES} tries")
    elif kind:
        rest()
        attempts.append({"provider": meta["provider"], "at": now(), "error": why})
        state = "queued" if tries_used(attempts) < TRIES else "failed"
        error = f"{meta['provider']}: {why}; " + (
            "queued again for the lane's next provider" if state == "queued" else f"gave up after {TRIES} tries")
    elif net:
        with desk.lock():  # mark and count together: later finishes in this outage use no try
            current = provider_unchanged(desk, desk.settings(), pname, stamp)
            st = desk.provider_state().get(pname, {})
            counted = not st.get("unreachable_since")
            if counted and current:
                desk.set_provider_state(pname, unreachable_since=now(), unreachable_reason=desk.redact(net), probe_at=0)
        again = counted and any(a.get("kind") == "network" and attempt_used_try(a) for a in attempts)
        attempts.append({"provider": meta["provider"], "at": now(), "error": net, "kind": "network", "counted": counted})
        state = "failed" if again else "queued"
        retry = (f"hansa verify {meta['parent']}" if meta.get("kind") == "verify" and meta.get("parent")
                 else f'hansa retry {tid} "try again"')
        queued = "queued again" if counted else "queued again without using a try"
        if current:
            queued += "; waits until the provider answers a check" if counted else "; the provider is still unreachable"
        error = f"{meta['provider']}: {net}; " + (
            queued if state == "queued" else
            "the connection to the provider failed twice, so hansa stopped trying. This is the machine's or the "
            f"provider's problem, not the task's: when the connection is back, {retry}")
    elif killed:  # queued again once, as after a dropped connection, without using a try; each cause counts its own
        before = [a for a in attempts if a.get("kind") == "killed"]
        how = f"killed by the system (exit {returncode})"
        state = "failed" if before else "queued"
        retry = (f"hansa verify {meta['parent']}" if meta.get("kind") == "verify" and meta.get("parent")
                 else f"hansa retry {tid}")
        error = f"{how}; queued again once, without using a try" if state == "queued" else (
            f"killed by the system twice (exit {before[0].get('exit')}, then exit {returncode}), with no word from "
            f"the {'verifier' if meta.get('kind') == 'verify' else 'worker'}: the machine may be short of memory, "
            f"so fewer runs at once may help (hansa concurrency). Next: {retry}")
        if state == "failed":
            counts = [f"run {i}: {oom_text(a)}" for i, a in enumerate([before[0], memory], 1) if oom_text(a)]
            if counts:
                error += "; " + "; ".join(counts)
        attempts.append({"provider": meta["provider"], "at": now(), "kind": "killed", "exit": returncode,
                         "error": error if state == "queued" else how, **memory})
        if isinstance(resumed.get("turns"), int) and not isinstance(fields["turns"], int):  # its first process's
            fields["turns"] = resumed["turns"]  # turns are known, even 0; its killed continuation's own are not
            attempts[-1]["turns_unknown_after_resume"] = True
        if meta.get("kind") == "verify":  # a killed run gives no verdict, whatever its record said before the kill
            fields["verdict"] = ""
    elif lost := (set_up and not setup and not any(a.get("kind") == "conversation" for a in attempts)
                                and conversation_lost(desk, meta, run, err, home if p else None, sid, began)):
        # queued again once, in a new conversation (continuation), without using a try
        attempts.append({"provider": meta["provider"], "at": now(), "error": desk.redact(lost),
                         "kind": "conversation"})
        state, error = "queued", f"{lost}; queued again once, in a new conversation, without using a try"
    elif run.get("is_error") or run.get("subtype") not in ("success", None) or not run:
        state = "failed"
        lines = (run_diagnostic(run) or result or err).strip().splitlines()
        subtype = run.get("subtype") or "error"  # Claude Code says "success" of a run that ended on an error
        error = (f"{'error' if subtype == 'success' else subtype}: "
                 f"{lines[-1][:200] if lines else f'no output (exit {returncode})'}")
    elif not_committed:
        state, error = "failed", f"hansa could not commit the work: {not_committed}"
    else:
        state, error = "done", ""
    lane = desk.settings()["lanes"].get(meta.get("lane"), {})

    def decide(now_meta):
        final, message = ("cancelled", "cancelled") if now_meta.get("cancel") and not changed else (state, error)
        checking = (final == "done" and bool(lane.get("check")) and bool(fields.get("commits"))
                    and meta.get("kind") != "verify")  # a verification is never merged, so never checked
        tries, kept = attempts, {}
        if len(attempts) > len(meta.get("attempts", [])):
            tries = [*attempts[:-1], {**attempts[-1], "run_start": meta.get("run_start")}]
        if final == "queued" and len(attempts) > len(meta.get("attempts", [])):
            # queued for another try: this run's numbers go with its attempt record, and the task's own fields are
            # left for the next run, so each try counts once (cost.task_runs). What this try's resume recorded
            # (resumed) is keyed to its session, and its usage is in this run's: a new try starts without it
            tries = [*attempts[:-1], {**attempts[-1], **run_numbers(meta, fields)}]
            kept = {"usage": {}, "turns": None}
        again = {"resumed": None, "wrap_up": None, "restart": None} if final == "queued" else {}
        if (final == "queued" and len(attempts) > len(meta.get("attempts", []))
                and meta.get("kind") != "verify"
                and (kind in ("quota", "credit", "login") or net or attempts[-1].get("kind") == "killed"
                     # a try that went on in its last try's conversation and could not: from where that one started
                     or (attempts[-1].get("kind") == "conversation"
                         and (meta.get("conversation") or {}).get("again")))):
            again["restart"] = restart or interrupted_restart(desk, wt, meta, fields)
        if final == "queued" and meta.get("sandbox_failed"):  # its numbers still count (cost), as a run of the task
            kept = {"usage": {}, "turns": None, "earlier_runs": [*(now_meta.get("earlier_runs") or []), {
                "provider": meta.get("provider", ""), "at": now(), **run_numbers(meta, fields),
                "why": f"stopped: the sandbox could not start ({meta['sandbox_failed']}); the task was held"}]}
        if meta.get("kind") == "verify" and final != "queued" and fields.get("verdict") == "holds, with notes" \
                and "verification_notes" not in now_meta:
            from .gaps import collect
            kept["verification_notes"] = collect(desk, now_meta, report, fields["finished"])
        return {"state": "running" if checking else final, "phase": "checking" if checking else "",
                "error": desk.redact(message), "attempts": tries, "pid_start": "", **fields, **kept, **again}
    meta = desk.change(tid, decide)
    if kind != "credit" and (kind or (not net and meta["state"] != "queued")):
        with desk.lock():
            s = desk.settings()
            if provider_unchanged(desk, s, pname, stamp):
                if kind:
                    # Announce after the returning task releases its lane, so all waiting tasks are included.
                    provider_rest_news(desk, s, pname)
                elif (desk.provider_state().get(pname) or {}).get("rest_notice_reason"):
                    desk.set_provider_state(pname, rest_notice_reason="")
    if meta["state"] == "queued" and meta.get("sandbox_failed"):
        hold(desk, tid, meta.get("lane") or "", meta["error"], "",
             {"verify": "verifier"}.get(meta.get("kind"), "worker"))
        meta = desk.meta(tid)
    desk.event("task_finished", task=tid, state="checking" if meta.get("phase") == "checking" else meta["state"],
               provider=meta.get("provider"), error=meta["error"])
    if meta.get("phase") != "checking":  # else after its check, which carries the same id
        sweep(desk, tid)
        meta = desk.meta(tid)
    return meta


def run_numbers(meta: dict, fields: dict) -> dict:
    """What one run of a task used, as kept on its attempt record when the task is queued for another try."""
    return {"usage": fields.get("usage") or {}, "turns": fields.get("turns"), "session_id": fields.get("session_id", ""),
            "launch": meta.get("launch", ""), "ran_from": meta.get("started"), "ended": fields.get("finished") or now(),
            "model": meta.get("model_asked", ""), "effort": meta.get("effort_used", ""),
            "effort_from": meta.get("effort_from", ""), "run_start": meta.get("run_start"),
            "lane": meta.get("lane", ""),  # the lane it ran on (restarted)
            **({"oom_kills": fields["oom_kills"]} if fields.get("oom_kills") else {})}


def keep_lost_run(desk: Desk, m: dict) -> dict:
    """For a task an earlier server started that goes back to the queue: the numbers of the run it may have started
    meanwhile, from its session record, to keep in earlier_runs; {} when there is none, or it is already kept.
    Kept by launch, as each start of a task has its own; of a session resumed (resumed), the part before the resume
    is in resumed's numbers and only the part after it is read from the record."""
    sid, launch = m.get("session_id") or "", m.get("launch") or ""
    if not sid or launch != sid:
        return {}
    if any(x.get("launch", x.get("session_id")) == launch  # records made before launch was kept: their session
           for x in [*(m.get("attempts") or []), *(m.get("earlier_runs") or [])] if isinstance(x, dict)):
        return {}
    p = provider_entry(desk.settings(), m.get("provider") or "")
    resumed = m.get("resumed") or {}
    usage = read_detail(desk, m["id"], "usage", {}, lambda: usage_from_record(
        config_home(desk, m["provider"], p), own_session(desk, m), resumed.get("rows", 0))) if p else {}
    if resumed.get("usage"):
        usage = add_usage(resumed["usage"], usage)
    if not usage:
        return {}
    return {"earlier_runs": [*(m.get("earlier_runs") or []), {
        "provider": m.get("provider", ""), "at": now(), "usage": usage, "turns": resumed.get("turns"),
        "session_id": sid, "launch": launch,
        "ran_from": m.get("started"), "ended": now(), "model": m.get("model_asked", ""),
        "why": "hansa serve stopped while it started this run; the task went back to the queue"}]}
