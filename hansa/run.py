"""Workers: start one Claude Code run per task, record what came back, and
keep the queue moving.

A worker is `claude -p` in the lane's git worktree, on a branch of its own
(task/<id>). The prompt goes in on stdin; the JSON result lands in
.hansa/runs/<id>/run.json, and hansa publishes it into tasks/<id>/ without keys when the
worker ends. Nothing here needs the worker to know about hansa.
"""
from __future__ import annotations

import atexit
import contextlib
import contextvars
import errno
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import account, after, build, installed, installed_text, pictures, project_files, session_vars, without_session
from .desk import (DENY_AT, HANSA_IDENTITY, HOME_STARTS, LANE_MAX_TURNS, LANE_TIMEOUT_MIN, event_log_lock, event_record, desk_paths_problem, pattern_path_problem, run_homes, no_read_parts, stop_text, other_envs, Desk, account_home, claude_home, connected_providers, key_name, provider_entry, home_secrets, identity_problem,
                   DEFAULT_COOL_MINUTES, LANE_MERGE_BATCH,
                   refused_rule, argv_rules_problem, path_rule_problem, pattern_chars, kept_from_workers, desks_file, desks_list_problem, other_desks, holding_desks_parts, path_spellings, deny_split, lane_repos, _above, now, merge_message, message_fallback, parse_identity, claude_bin,
                   WRITE_FILE, copy_file, read_json, release_files_by_lane, release_files_in, resolved, task_message, update_message, work_lane_problem, write_bytes, write_json, write_text, write_problems, old_codex_provider)
from .desk import _one_look, adapter_kind, lane_env as checked_env
from .rests import REST_KINDS, rest_kind
from .run_checks import (
    start_check, check_not_started, verification_due, verification_takes_over, is_verification_refusal,
    record_verification_refusal, finish_check, check_killed, check_retry_reason, exit_text,
    killed_twice, MERGE_FILES, MERGE_MOVES, base_moved, task_base_problem, merge_command,
    merge_recheck_steps, merge_minutes, BASH_MARGIN_MIN, bash_minutes, BASH_DEFAULT_MIN,
    bash_default_minutes, bash_limits, own_merge_check, merge_needs_check, lane_wait_text, merge_target,
    merge_lane, merge_check_lane, merge_order, merge_check_ahead, close_verification,
    standing_verification, files_changed, release_files_touched, TEXT_SUFFIXES, TEXT_NAMES, text_only,
    earlier_verdict, earlier_not_held, unverified_note, RETHINK, rounds_of, _latest_verdict,
    rounds_line, rethink_text, merge_result_lane, end_merge_check, split_merge_batch, plain_merge,
    start_merge_check, merge_not_started, finish_merge_check, record_merged, LANDING_CHECKS,
    landing_problem, merge_landing_problem, record_batch_landing, land_merge_batch,
    recover_merge_batches, land_merge, TRY_STEPS, try_file, read_try, write_try, tried_lanes,
    busy_lanes, slots_taken, lane_holder, end_try, start_try, try_not_started, finish_try, try_log,
    keep_try_log,
)
from .run_processes import (
    OOM_SCRIPT, OOM_VMSTAT, oom_kill, oom_result, oom_begin, oom_text, oom_lines, with_oom_score,
    KILLED_EXITS, _CTL_KERN, _KERN_PROC, _KERN_PROCARGS2, _KERN_PROC_ALL, _KERN_PROC_PID,
    _KERN_PROC_PGRP, _KINFO_PROC_SIZE, _SZOMB, _MAC_STATES, _ON_MAC, _sysctl, _mac_procs, _mac_proc,
    _mac_start, _mac_state, _mac_group_running, _mac_parse_args, _mac_procargs, _PROC_PIDLISTFDS,
    _PROC_PIDFDSOCKETINFO, _PROX_FDTYPE_SOCKET, _SOCKET_FDINFO_SIZE, _SOCKINFO_TCP, _TCPS_LISTEN,
    _loopback_address, mac_loopback_listeners, CannotLook, LOOK_TRIES, LOOK_LIMIT, _may_lead,
    _mac_pids_with_arg, pids_with_arg, leader, _names_folder, task_processes, _KP_PPID, _KP_TDEV,
    _PROC_PIDVNODEPATHINFO, _VNODEPATHINFO_SIZE, _stat_fields, process_table, record_descendants,
    working_in, stop_recorded, SWEEP_GRACE, group_members, stop_group, run_recorded, record_run,
    _args, proc_args, proc_cwd, sweep, proc_start, alive, same_start, _state, has_ended,
    group_running, stop, recording_start, retry_start_failure, SERVE_ERRORS, serve_step, save_stopped,
    run_running, ROUND_QUIET, STUCK_AFTER, server_holder, lock_held, _exists, _server_clock, beat,
    pulse, last_round, _last_round, _server_elapsed, server_state, server_up, quiet_text, not_looking,
    server_text,
)
from .run_providers import (
    CREDIT, QUOTA, CREDIT_LOW, QUOTA_STATUS, AUTH, AUTH_STATUS, LOGIN, NO_MODEL, HTTP_STATUS,
    LOST_LOGIN, NETWORK, OVERLOADED_STATUS, PROBE_MINUTES, MODEL_VARS, NO_MODEL_SWITCH,
    NO_MODEL_SWITCH_ENV, NO_SHARED_CHECKLIST_ENV, PROVIDER_VARS, KEY_REST_MINUTES, TRIES,
    LIMIT_RETURNS, REST_CAP, MONTHS, _ZONE, RESET_UNIX, RESET_AFTER, RESET_IN, RESET_ISO, RESET_DAY,
    RESET_CLOCK, SAFETY_STOPS, SAFETY_NOTICE, SAFETY_400, _zone, _hour, reset_time, _reset_time,
    credit_plan_text, provider_credit_notice, rest_provider, login_rest, adapter_login_hint,
    clear_login_rests, provider_rest_news, credit_text, MODEL_CHANGES, model_change_text, model_text,
    rest_text, quota_probe_reason, quota_probe_text, providers_waited_for, attempt_used_try,
    tries_used, task_providers, unreachable_text, CODEX_ADAPTER, codex_login, provider_login_remedy,
    provider_login_problem, codex_problem, ANTIGRAVITY_ADAPTER, ANTIGRAVITY_SYSTEMS,
    ANTIGRAVITY_MAC_ONLY, antigravity_login, antigravity_problem, provider_program, adapter_of,
    worker_adapter, adapter_label, adapter_problem, provider_problem, codex_read_policy, codex_env,
    antigravity_read_policy, antigravity_env, ADAPTERS, provider_env, isolated, run_diagnostic,
    safety_stopped, model_error, unusable_reason, network_reason, disk_short, waiting_looks,
    WAITING_CODES, WAITING_LANE_CODES, WAITING_PROVIDER_CODES, waiting_detail, waiting_reason,
    key_stamp, provider_stamp, provider_unchanged, CHECK_PROVIDER_TIMEOUT, check_provider,
)
from .run_records import (
    VERDICTS, HOLDING_VERDICTS, DEFINITE_VERDICTS, UNHELD_VERDICTS, VERIFY_END, VERDICT, CODEX_WARNED,
    verdict_of, verdict_of_parts, verdict_of_answer, config_home, ForkedSession, _own, _record, notes_of,
    last_call, _rows, _strings, BASH_ID, AGENT_ID, NOTICE, NOTICE_ID, NOTICE_STATUS, ENDED, background_left,
    report_after_notices, progress_of, OUTPUT_MARGIN, OUTPUT_OMISSION, _OUTPUT_OMISSION_BYTES, TASK_LOG_SLACK,
    margin_said, read_bounded, read_task_log, MKTEMP_REFUSED, MAVEN_407, PROXY_AUTH, MAVEN_WORDS, NOT_MAVEN,
    MKTEMP_HINT, MKTEMP_OUTSIDE_HINT, MAVEN_407_HINT, maven_407, output_hints, cut_redacted, publish,
    FORKED_ROWS, own_session, forked_before, holds_usage, less_usage, continued_usage, run_usage, add_usage,
    usage_of, usage_from_record, DENIAL_KEPT, denial_of, refusal_reasons, read_detail, TRY_KEEP,
)
from .run_sandbox import (
    SRT_OUTPUT, KEY_VARS, SCRIPT_GIT, SETUP_FAILED, SETUP_SCRIPT, UPDATE_SCRIPT, CHECK_SCRIPT,
    MERGE_RECHECK_SCRIPT, TRY_SCRIPT, BASE_ENV, RUN_TMP_VARS, VERIFY_ALLOW, WORKER_ALLOW,
    WORKER_TOOLS, WORKER_DENIED_TOOLS, WORKER_TMP_ROOT, GIT_DENY, NESTED_CLAUDE_SETTINGS, LOCAL_HOSTS,
    START_RETRY, SRT_MISSING, srt_bin, SRT_TRY_SECONDS, SrtCannotRun, srt_record, base_env, try_srt,
    try_srt_at_start, SANDBOX_HELD, SANDBOX_TRIES, SANDBOX_PARTS, LINUX_TRY_NOTE, LINUX_SANDBOX_NOTES,
    GIT_OPEN_TRY, SANDBOX_START_FAILED, _glob, SandboxRefused, sandbox_try_settings, git_needs_open,
    git_needs_kept, git_open_try, _srt_writes, _srt_true, try_sandbox, sandbox_guard, SANDBOX_GROUPS,
    START_NEXT, repo_gone_text, repo_way_out, sandbox_held, start_held_text, sandbox_held_text,
    sandbox_clear, _hold_lane, hold, start_hold, start_cause_holds, sandbox_retry, _result_text,
    _bash_says, sandbox_start_failure, srt_when, srt_needed, srt_problem, rule, no_read_rules,
    is_local, write_list, lane_env, sandbox_env, JAVA_PRELUDE, RUN_TMP_DIR, RUN_TMP_LINK,
    LINUX_PRELUDE, sandbox_prelude, with_prelude, in_sandbox, env_file, no_read, desk_private,
    SESSION_FILES, session_private, paths_problem, desk_read_rules, _entries, _all_but,
    read_paths_around, desk_fence_rules, worker_home_denials, worker_read_denials, lane_read_denials,
    worker_file_rules, other_desks_hidden, RUN_TMP_PATTERN, run_tmp_patterns, is_run_tmp, desk_fence,
    lane_sandbox, sandbox_settings, project_write_deny, srt_settings, run_tmp, in_srt,
    remove_sandbox_tmp, make_worker_tmp, run_mark, tmp_mark, commands_tmp, lane_allow,
    worker_tool_args, worker_hooks, bench_revoke,
)
from .run_workers import (
    PROTOCOL, VERIFY_PROTOCOL, LONG_RUNS, VERIFY_TASK, UPDATE_NOTE, UPDATE_CLEAN_NOTE, COMMAND_SHOWN,
    CEILING, STOPPED_NOTE, LATE_NOTE, resumed_worker_argv, with_setup, cancelled_before_start,
    not_started, total_time_note, around_note, CONTINUED_NOTE, CONTINUED_VERIFY_NOTE, VERIFY_KEPT,
    RESTART_NOTE, RESTART_WORK, RESTART_VERIFY_WORK, RESTART_KEPT_AGAIN, RESTART_GO_ON, VERIFY_LOOK,
    VERIFY_GO_ON, restart_note, earlier_verifications, continuation, CUT_OFF, restarted,
    CONTINUE_SWITCHES, _HELP_SEEN, lacks_switches, LOST_SEC, conversation_lost, start, worker_env,
    RESUME_ARGV, RESUME_NOTE, WRAP_UP_MIN, WRAP_UP_TURNS, CEILING_NOTES, WRAP_UP_NOTE, WRAP_UP_WORKER,
    WRAP_UP_VERIFIER, resume, wrap_up, BENCH_NOTE,
)
from .run_worktrees import (
    NO_SUBMODULES, checkout_git_settings, worktree_git_settings, GIT_ID, GIT_COMMON_DENY, GIT_OPS,
    GIT_OWN_DENY, GIT_DENY_DIRS, GIT_MERGE_LEFT, OID, NAME_CHARS, CLASS_MAX, SANDBOX_PLACEHOLDERS,
    SANDBOX_PROTECTED_PATHS, PROJECT_SETTINGS_NAMES, LaneCannotStart, _GIT_FOLDERS, git_folders_kept,
    _NO_HOOKS, NO_HOOKS_PREFIX, TMP_SWEEP_AGE, no_hooks, _remove_no_hooks, sweep_tmp, _names,
    GIT_REVIEW_CONFIG, GIT_REVIEW_NO_PROGRAMS, GIT_REVIEW_DIFF, is_linked, git_settings, git,
    repo_identity, lane_identity, identity_env, full_paths, git_write_deny, git_folders, _git_folders_key,
    _git_folder_deny, _git_open, _git_others, others_than, name_classes, _git_patterns,
    make_git_write_deny, GitFileChanged, GitFolderChanged, _plain_text, check_git_folder,
    worktree_config_on, check_git_settings, check_head, own_git_folder, check_branch_ref, _packed,
    _ref_now, branch_holds, _last_logged, check_no_operation, check_main_checkout, _known_git_files,
    _remember_git_file, git_admin_dirs, _read_git_file, expected_git_line, check_git_file,
    git_file_changed, wgit, sandbox_leftovers, SandboxPathChanged, sandbox_protected, RepositoryInside,
    _HFS_IGNORED, _nfc, gitlinks, index_gitlinks, repos_inside, _changed_gitlinks, refuse_repos_inside,
    clear_repos_inside, PROJECT_FILES_MANIFEST, PROJECT_FILES_DONE, project_held, clear_project_files,
    note_project_files, add_all, stage_work, files_differ, clear_index_flags, stage_tree, commit_work,
    words_in_merge, words_text, keys_in_change, MARKER_LINE, markers_in_change, MARKERS_ON_PURPOSE,
    markers_text, ready_worktree, last_task_in, snapshot_tree, keep_aside, kept_under, clean_worktree,
    keep_work, git_first_line, merge_in_progress, conflicted_files, CONFLICT_FILE_BYTES, conflict_places,
    conflict_advice, update_branch, prepare, GIT_AT_START, note_git_at_start,
)
from .srt_output import protected
from .states import UNFINISHED, lane_occupied, merge_check_running, occupied_lane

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


def _set_aside(desk: Desk, src: Path, dst, problems: list) -> None:
    """Move src (a file or a folder) to dst. When it cannot be moved there (dst None: there is no folder for it), or
    the copy a move to another disk makes would take the desk under its floor, it is removed instead; what happened
    goes in problems, in one line each."""
    if not os.path.lexists(src):
        return
    try:
        if dst is None:
            raise OSError(errno.ENOENT, "hansa has no folder to set it aside in")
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
            raise OSError(errno.ENOSPC, "the desk's disk is under its floor of free space")
        shutil.move(str(src), str(dst))
    except OSError as e:
        problems.append(f"{src.name} could not be set aside ({e.strerror or e}), so hansa removed it")
        try:
            if src.is_dir() and not src.is_symlink():
                shutil.rmtree(src)
            else:
                src.unlink()
        except OSError as e2:
            problems.append(f"{src.name} could not be removed either ({e2.strerror or e2})")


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
            problems.append(f"its {n} could not be kept ({getattr(e, 'strerror', None) or type(e).__name__})")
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


def _quiet_left_running_events(desk: Desk, tid: str) -> None:
    """The task's left_running_stopped events written with command lines (sweep, at a ceiling before the stop): each
    rewritten in place, under the log's lock (append_event), to its process ids and their count, padded with spaces
    to its own length so that no reader's place in the log moves."""
    try:
        fh = open(desk.events_path, "r+b")
    except OSError:
        return
    with fh, event_log_lock(desk.events_path, fh):
        found, at = [], 0
        for line in iter(fh.readline, b""):
            if b'"left_running_stopped"' in line and tid.encode() in line:
                found.append((at, line.rstrip(b"\n")))
            at += len(line)
        for at, line in found:
            e = event_record(line)
            if not e or e.get("event") != "left_running_stopped" or e.get("task") != tid \
                    or not isinstance(e.get("processes"), list):
                continue
            pids = [str(p).split(" ", 1)[0] for p in e["processes"]]
            if pids == e["processes"]:
                continue
            for new in ({**e, "processes": pids, "count": len(pids)}, {**e, "processes": [], "count": len(pids)},
                        {"ts": e.get("ts"), "event": e["event"], "task": tid}):
                data = json.dumps(new, ensure_ascii=False).encode()
                if len(data) <= len(line):
                    fh.seek(at)
                    fh.write(data + b" " * (len(line) - len(data)))
                    break
        fh.flush()


def _tries_of(desk: Desk, wt: Path, tid: str) -> list:
    """The task's own branches: task/<id> and those prepare kept its earlier tries under (task/<id>-try...)."""
    out = wgit(desk, wt, "for-each-ref", "--format=%(refname)", f"refs/heads/task/{tid}", f"refs/heads/task/{tid}-try*")
    return [r for r in out.splitlines() if r == f"refs/heads/task/{tid}" or r.startswith(f"refs/heads/task/{tid}-try")]


def _clear_run_git(desk: Desk, wt: Path, tid: str, origin: str, keep: str, made=frozenset()) -> list:
    """After a blocked end: leave nothing in the lane's repository that names or holds what the task's runs made since
    `origin` (where its first try began), and the commits `made` (_made_by_run: off its branches too): the worktree
    detached and clean at origin; task/<id> and its earlier tries' branches, and any other ref holding those commits,
    removed (but `keep`, the lane's base, and the stash, which
    other lanes share: then a line says so);
    the stash entries made on those branches dropped; notes on those commits removed, the notes ref's history with
    them; the files and folders git keeps of a commit, merge or rebase in the worktree's folder (RUN_GIT_FILES)
    removed; the worktree's HEAD reflog without a line naming those commits. Objects no ref names stay in the store
    until git's own clean-up: other lanes write to it at the same time. Lines saying what could not be done."""
    problems = []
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
    folder = own_git_folder(desk, wt)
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
    return problems


def block(desk: Desk, tid: str, returncode) -> dict:
    """End a task's or a verification's run that its provider's safety check stopped (safety_stopped), as blocked:
    its processes stopped; what it wrote, its changes (as a patch) and its conversation record set aside in
    .hansa/blocked/<id>/; its worktree back to where the run began; no try, no other provider, no rest; hansa's
    own words only on the record; a to-do for the principal (open_blocked_todo). Whatever cannot be set aside is
    removed, and the run is blocked all the same."""
    meta = desk.meta(tid)
    folder = blocked_folder(desk, tid)
    raw = desk.state_dir / "runs" / tid
    problems = []
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(folder.parent, 0o700)
    except OSError as e:
        problems.append(f"the folder {folder} could not be made ({e.strerror or e}); what the run wrote was removed")
        folder = None

    def aside(src, name: str) -> None:
        _set_aside(desk, Path(src), folder / name if folder is not None else None, problems)
    # what it left running, then its own folders: the pictures before the temporary folder goes (remove_sandbox_tmp)
    sweep(desk, tid, quiet=True)
    left = desk.meta(tid).get("left_running") or []  # what was stopped, as recorded before the stop: its own words
    if any(isinstance(x, dict) and x.get("command") for x in left):  # and in the log then (a ceiling's sweep)
        _quiet_left_running_events(desk, tid)
    at_start = read_json(raw / GIT_AT_START, None)  # before remove_sandbox_tmp removes it
    if left and folder is not None:
        try:
            write_json(folder / "left-running.json", left)
        except OSError as e:
            problems.append(f"left-running.json could not be written ({e.strerror or e}); hansa removed it")
    if meta.get("worker_tmp"):  # its pictures that pass, copied; the rest goes with the temporary folder
        _set_aside_pictures(desk, meta["worker_tmp"], folder, problems)
    p = provider_entry(desk.settings(), meta.get("provider") or "")
    home = config_home(desk, meta["provider"], p) if p else None
    run = read_json(raw / "run.json", {}) or {}
    for name in ("run.json", "run.err", CEILING_NOTES, "first-message.md"):
        aside(raw / name, name)
    for name in ("run.json", "run.err"):  # an earlier try's, published: this run went on from it
        aside(desk.tasks_dir / tid / name, f"earlier-{name}")
    (raw / "setup.log.done").unlink(missing_ok=True)
    (raw / RESUME_ARGV).unlink(missing_ok=True)
    remove_sandbox_tmp(desk, tid, take_pictures=False)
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
    first = next((a.get("run_start") for a in meta.get("attempts") or [] if isinstance(a, dict)
                  and isinstance(a.get("run_start"), dict)), None) or meta.get("run_start") or {}
    origin = first.get("commit") or start
    if wt is not None and start:
        try:
            lane = desk.settings()["lanes"].get(meta.get("lane"), {})
            check_git_file(desk, wt, lane.get("repo"))
            branch, keep = meta.get("branch") or f"task/{tid}", f"refs/heads/{lane.get('base') or 'main'}"
            made = _made_by_run(desk, wt, origin, keep, at_start)  # before HEAD moves
            off = _head_back(desk, wt, branch)
            check_head(desk, wt, branch)
            if folder is not None:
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
                        problems.append(f"{name} could not be kept, so hansa removed what it held")
            problems += _clear_run_git(desk, wt, tid, origin, keep, made)
        except (RuntimeError, OSError):  # git's words, and a changed git file's, may quote the run's: hansa's own only
            problems.append("its worktree could not be cleared; the lane's next task removes what is left there")
    note = "; ".join(problems)
    fields = {"state": "blocked", "phase": "", "error": BLOCKED_ERROR, "finished": now(), "exit": returncode,
              "pid": None, "pid_start": "", "usage": usage, "session_id": meta.get("session_id", ""),
              "head": "", "commits": 0, "files": [], "stat": "", "left_running": [], "left_running_count": len(left),
              "resumed": {k: v for k, v in (meta.get("resumed") or {}).items() if k != "left"} or None,
              "blocked": {"reason": "safety", "action": "human_review", "provider": meta.get("provider", ""),
                          "model": meta.get("model_asked", ""), "at": now(), "todo": None,
                          **({"note": desk.redact(note)[:600]} if note else {})},
              **({"verdict": ""} if meta.get("kind") == "verify" else {})}
    try:
        write_text(desk.tasks_dir / tid / "result.md", BLOCKED_REPORT)
    except OSError:
        pass
    meta = desk.change(tid, lambda x: fields)
    if meta.get("kind") == "verify" and meta.get("parent"):  # the task it verifies keeps its state, with no verdict
        desk.change(meta["parent"], lambda x: {"verification_blocked": tid} if x.get("verify") == tid else None)
    desk.event("task_finished", task=tid, state="blocked", provider=meta.get("provider"), error=BLOCKED_ERROR,
               reason="safety", action="human_review")
    if note:
        desk.event("blocked_set_aside", task=tid, note=desk.redact(note)[:600])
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
        desk.event("blocked_todo_not_opened", task=tid, error=desk.redact(f"{type(e).__name__}: {e}")[:300])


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
    if blocked_held(desk, m):
        return head + (f" · to-do #{todo} is open for the principal: tell them" if todo else
                       " · a to-do for the principal opens at hansa serve's next round: tell them") \
            + " · do not retry it or look for its output"
    closed = f" · closed: {m['closed']}" if m.get("closed") else ""
    nxt = blocked_next(desk, m)
    return (head + f" · to-do #{todo} closed: {blocked_outcome(desk, m)}" + closed
            + (f" · next: {nxt}" if nxt else ""))


def finish(desk: Desk, tid: str, returncode) -> dict:
    if safety_stopped(read_json(desk.state_dir / "runs" / tid / "run.json", {}) or {}):
        return block(desk, tid, returncode)  # before anything else reads the result
    meta = desk.meta(tid)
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


END_RECOVERY_BYTES = 1 << 20




class WorkerBench:
    """Poll outside serve and join guest teardown before releasing each worker.
    Keep these barriers while the bench can deliver files into a worker's folder.
    """
    def __init__(self, desk):
        from .bench.broker import Broker
        from .bench.manage import managed_vm
        self.desk, self.broker = desk, Broker(desk, managed_vm(desk, desk.state_dir / "bench"))
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.revoke_pool = ThreadPoolExecutor(max_workers=1)
        self.workers, self.revoking, self.pending = {}, {}, None
        desk._bench_removing = set()

    def register(self, tid, lane, tmp, wt):
        from .bench.channel import Channel
        if tid not in self.workers:
            self.revoke(tid, wait=True)
            folder = Path(commands_tmp(tmp))
            folder.mkdir(mode=0o700, exist_ok=True)
            m = self.desk.meta(tid)
            worker = Channel(folder, tmp_mark(self.desk, tid, tmp), wt, self.broker.epoch)
            deadline = time.monotonic() + max(0, m["started"] + 60 * lane.get("timeout_min", LANE_TIMEOUT_MIN) - time.time())
            self.workers[tid] = (worker, deadline)
        worker = self.workers[tid][0]
        return {"HANSA_BENCH_DIR": str(worker.directories[0][0]), "HANSA_BENCH_EPOCH": worker.epoch}

    def poll(self, enabled, held):
        for tid in list(self.desk._bench_removing):
            remove_sandbox_tmp(self.desk, tid)
        if self.pending and not self.pending.done():
            return
        previous, self.pending = self.pending, None
        if previous:
            previous.result()  # serve records failures; never hide a broken supervisor.
        self.pending = self.pool.submit(self.broker.poll, dict(self.workers.values()), enabled=enabled, held=held)

    def revoke(self, tid, wait=False):
        if tid in self.workers:
            worker, _ = self.workers[tid]
            if self.broker.revoke(worker, wait=False):
                worker.close()
            else:
                def end():
                    self.broker.revoke(worker)
                    worker.close()
                self.revoking[tid] = self.revoke_pool.submit(end)
            del self.workers[tid]
        future = self.revoking.get(tid)
        if future and not wait and not future.done():
            return False
        if future:
            future.result()
            del self.revoking[tid]
        return True

    def close(self):
        try:
            for tid in list(self.workers) + list(self.revoking):
                self.revoke(tid, wait=True)
            for tid in list(self.desk._bench_removing):
                remove_sandbox_tmp(self.desk, tid)
            self.pool.submit(self.broker.poll, {}, enabled=False).result()
        finally:
            self.revoke_pool.shutdown(wait=True)
            self.pool.shutdown(wait=True)


class Dispatcher:
    """Starts queued tasks while lanes are free, and finishes the ones that ended."""

    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.procs = {}
        self.merge_procs = {}  # merge checks this server started
        self.try_procs = {}  # tries (hansa lane try) this server started, by lane
        self.release_procs = {}  # releases (hansa release) this server started, by id
        self.release_watch_procs = {}  # CI watches, outside the repository's merge and release queue
        self.pending_stops = {}  # stop marks whose writes failed, by kind/id and launch
        self.resting = None  # the providers resting at the last round; None before the first
        self.probes = {}  # at most one background check per provider
        self.held = {}  # (lane, group) whose runs' sandbox could not start: the desk's settings then (sandbox_waits)
        self.sandbox_seen = set()  # runs (by session) with a Bash call that succeeded: nothing more to look for
        self.retried = False  # whether the held lanes' sandbox was tried again as this server started (sandbox_retry)
        self.ends_recovered = False  # saved task ends whose event an earlier server did not get to write
        try:
            self.ends_before = desk.events_path.stat().st_size  # before this startup appends its own events
        except FileNotFoundError:
            self.ends_before = 0
        self.swept = 0.0  # when it last swept hansa's leftover empty folders in the temporary folder (sweep_tmp)
        self.trimmed = 0.0  # when this server last trimmed what old tasks kept (disk.trim)
        self.look_error = None  # the error of its look of free space while that fails as a whole (disk.look_failed)
        self.memory_error = None  # a failed available-memory reading, recorded once per change
        self.bench_error = None  # the latest failed bench poll, reported once per change
        self.read = None  # (desk.writes, the tasks) as this round last read them; None at the start of a round

    def tasks(self) -> list:
        """The desk's tasks, read once a round and again only after this process changed one (Desk.writes): a
        change writes what it read again under the lock (Desk.change), so a list read earlier in the round cannot
        make it wrong."""
        if self.read is None or self.read[0] != self.desk.writes:
            self.read = (self.desk.writes, self.desk.tasks())
        return self.read[1]

    def recover_ends(self) -> None:
        """Repair the save/event gap once at startup, using the log's pre-startup time. Read a byte-bounded
        tail, including later appends on a retry: repaired events keep their saved times, so an old timestamp
        cannot end the scan. The saved time also keeps alerts and the page from dating an end to its repair.
        This repair can go when saving an end and appending its event become one durable operation."""
        desk = self.desk
        latest, refusals, newest = {}, set(), 0
        try:
            source = open(desk.events_path, "rb")
        except FileNotFoundError:
            source = None
        if source:
            with source:
                end = source.seek(0, os.SEEK_END)
                pos = max(0, self.ends_before - END_RECOVERY_BYTES)
                source.seek(pos)
                lines = source.read(end - pos).split(b"\n")
                if pos:
                    pos += len(lines.pop(0)) + 1  # the first line may start outside the tail
                for line in lines:
                    pos += len(line) + 1
                    e = event_record(line)
                    if not e or not isinstance(e.get("ts"), (int, float)) or not math.isfinite(e["ts"]):
                        continue
                    if pos <= self.ends_before:
                        newest = max(newest, e["ts"])
                    if e.get("event") == "task_finished" and e.get("state") in ("queued", "checking"):
                        continue  # a run handed to another try or its check has not ended the task
                    if is_verification_refusal(e):
                        refusals.add(e.get("task"))
                    key = (e.get("task"), e.get("event"))
                    latest[key] = max(latest.get(key, 0), e["ts"])

        oldest = newest - 3600

        def missing(m, kind, at, **fields):
            if at is None or at < oldest:
                return
            kinds = ("task_finished", "task_checked", "task_not_started") \
                if kind in ("task_finished", "task_checked", "task_not_started") else (kind,)
            if kind == "task_finished" and m["state"] == "cancelled":
                kinds += ("task_cancel",)  # a queued cancel already recorded this end without task_finished
            recorded = max(latest.get((m["id"], k), -1) for k in kinds)
            # Older merges saved an unrounded clock value; their events used millisecond precision.
            # Keep accepting those until no such saved end is in the recovery window.
            if recorded < (round(at, 3) if kind == "task_merged" else at):
                desk.event(kind, ts=at, task=m["id"], **fields)

        for m in self.tasks():
            if m["state"] in ("done", "failed", "cancelled", "blocked"):
                check = m.get("check") or {}
                if check:
                    missing(m, "task_checked", m.get("finished"),
                            **{k: check.get(k) for k in ("ok", "exit", "note")},
                            **({"could_not_run": True} if check.get("could_not_run") else {}))
                elif (m.get("error") or "").startswith("could not start:"):
                    missing(m, "task_not_started", m.get("finished"), error=m["error"])
                else:
                    missing(m, "task_finished", m.get("finished"), state=m["state"],
                            provider=m.get("provider"), error=m.get("error", ""))
            if m["state"] == "done" and m.get("verify_after_error") and m["id"] not in refusals:
                at = m.get("verify_after_error_at", m.get("finished"))
                if at is not None and at >= oldest:
                    record_verification_refusal(desk, m, at)
            result = m.get("merge_check_result") or {}
            if m["state"] == "done" and not m.get("merge_check") and result:
                missing(m, "merge_check_ended", result.get("at"), ok=False, note=result.get("note", "cancelled"),
                        **({"waited": True} if result.get("waited") else {}),
                        **({"command": result["command"]} if result.get("command") else {}))
            elif m["state"] == "merged" and result:
                missing(m, "task_merged", m.get("merged"), into=m.get("merge_base"), merge_checked=True,
                        onto=result.get("onto", ""),
                        **({"command": result["command"]} if result.get("command") else {}),
                        **({"members": result["batch"], "check_task": result.get("output_task")}
                           if result.get("batch") else {}))
        self.ends_recovered = True

    def sandbox_waits(self, ln: str, s: dict) -> bool:
        """Whether a lane's tasks wait for their sandbox: held by this server (hold)
        with the settings as they are. Changed settings, or a restart, try it again: the task starts once a try
        passes."""
        return self.held.get((ln, "work")) == json.dumps(s, sort_keys=True, default=str)

    def start_waits(self, ln: str, s: dict, waits: dict) -> bool:
        """Whether a lane's tasks wait for what kept one of them from starting (start_hold): the cause as it is now
        (start_cause_holds), looked at once a round for each lane (`waits`). A cause gone clears the hold, and the
        lane's tasks start, no try used."""
        if ln not in waits:
            h = sandbox_held(self.desk).get(ln, {}).get("start")
            waits[ln] = bool(h) and start_cause_holds(s, ln, h)
            if h and not waits[ln]:
                sandbox_clear(self.desk, ln, "start")
        return waits[ln]

    def hold(self, tid: str, ln: str, s: dict, e: SandboxRefused) -> None:
        hold(self.desk, tid, ln, str(e), e.part, e.kind)
        self.held[(ln, "work")] = json.dumps(s, sort_keys=True, default=str)

    def sandbox_watch(self, s: dict) -> None:
        """Stop a run whose session record says its sandbox could not start before any of its Bash calls succeeded
        (sandbox_start_failure): Claude Code's own copy of the sandbox can refuse what srt's try let through. Its
        task is held when it ends (finish), without using a try."""
        for m in self.tasks():
            with serve_step():
                sid = m.get("session_id") or ""
                if m["state"] != "running" or m.get("phase") or not m.get("pid") or m.get("sandbox_failed") \
                        or not sid or sid in self.sandbox_seen or m.get("cancel"):
                    continue
                p = provider_entry(s, m.get("provider") or "")
                if not p:
                    continue
                line, settled = sandbox_start_failure(config_home(self.desk, m["provider"], p), own_session(self.desk, m))
                if settled:
                    self.sandbox_seen.add(sid)
                if not line:
                    continue
                self.desk.update(m["id"], sandbox_failed=self.desk.redact(line))
                self.held[(m.get("lane"), "work")] = json.dumps(s, sort_keys=True, default=str)
                self.desk.event("sandbox_failed", task=m["id"], lane=m.get("lane"), line=self.desk.redact(line))
                stop(m.get("pid"), m.get("pid_start", ""), self.procs.get(m["id"]))

    def ended(self, tid: str, returncode) -> None:
        save_stopped(self.pending_stops, ("task", tid), self.desk.meta(tid),
                     lambda fields: self.desk.update(tid, **fields))
        if self.desk.meta(tid).get("phase") == "checking":
            finish_check(self.desk, tid)
        else:
            proc = None
            for go_on, failed in ((resume, "resume_failed"), (wrap_up, "wrap_up_failed")):
                try:
                    proc = go_on(self.desk, tid)
                except Exception as e:  # noqa: BLE001 - the run ends as it did, and the event log says why
                    self.desk.event(failed, task=tid, error=self.desk.redact(f"{type(e).__name__}: {e}")[:300])
                if proc:
                    break
            if proc:
                self.procs[tid] = proc
                return
            finish(self.desk, tid, returncode)

    def look(self, tid: str, launch: str, launched, since, what: str):
        """The process an earlier server started with this launch word, made at the time `launched`:
        (pid or None, None) when hansa could look; (None, since) when it could not, with since the time
        it first could not, which the caller keeps. Each time it could not is in the event log."""
        try:
            return leader(pids_with_arg(launch, launched)), None
        except CannotLook as e:
            since = since or now()
            self.desk.event("process_lookup_failed", task=tid, looking_for=what, error=str(e),
                            seconds=round(time.time() - since))
            return None, since

    def gave_up(self, since) -> str:
        """Once hansa has not been able to look for LOOK_LIMIT seconds: why the task ends; '' before."""
        if time.time() - since < LOOK_LIMIT:
            return ""
        return (f"hansa could not read the process list for {LOOK_LIMIT // 60} minutes, so it could not tell "
                "whether what an earlier server started still runs; it was not started a second time")

    def recover(self, m: dict) -> None:
        """A task an earlier server claimed but did not record as started: a worker it did start
        is taken over; otherwise the task goes back to the queue, or ends there if cancelled. While
        hansa cannot look for that worker, the task stays as it is, and fails after LOOK_LIMIT; its
        lane then waits until its process is known to be gone (lanes_waiting)."""
        key = ("task", m["id"], m.get("launch"))
        if retry_start_failure(self.desk, key, lambda e: not_started(self.desk, m["id"], e)):
            return
        found, since = self.look(m["id"], m.get("launch", ""), m.get("started"), m.get("lookup_failing_since"),
                                  "worker")
        if since:
            why = self.gave_up(since)
            if why:
                at = now()
                fields = {"state": "failed", "phase": "", "error": why, "finished": at,
                          "lookup_failing_since": None, "lane_wait_since": at}
            else:
                fields = {"lookup_failing_since": since}
            if self.desk.change(m["id"], lambda x: None if x["state"] != "running" or x.get("phase") != "starting"
                                else fields) and why:
                remove_sandbox_tmp(self.desk, m["id"])
            return
        if found:
            try:
                with recording_start(self.desk, key, found):
                    self.desk.update(m["id"], phase="", pid=found, pid_start=proc_start(found), lookup_failing_since=None)
            except Exception as e:
                not_started(self.desk, m["id"], e)
            return
        lost = keep_lost_run(self.desk, m)  # read before the lock: a session record can be long
        if self.desk.change(m["id"], lambda x: None if x["state"] != "running" or x.get("phase") != "starting" else
                            {"state": "cancelled", "phase": "", "error": "cancelled before it started",
                             "finished": now(), **lost} if x.get("cancel") else
                            {"state": "queued", "phase": "", "pid": None, "pid_start": "",
                             "lookup_failing_since": None, **lost}):
            remove_sandbox_tmp(self.desk, m["id"])  # what it made for a worker that never started

    def lanes_waiting(self) -> None:
        """A task that failed while hansa could not look for its worker keeps its lane: free it once a
        look that works finds no process of that run (the empty list says the word is on no process)."""
        for m in self.tasks():
            with serve_step():
                if not m.get("lane_wait_since"):
                    continue
                try:
                    found = leader(pids_with_arg(m.get("launch", ""), m.get("started")))
                except CannotLook:
                    continue  # still no look that works: the lane waits
                if found is not None:
                    continue  # the worker's process is there still: not known to be gone
                self.desk.change(m["id"], lambda x: {"lane_wait_since": None} if x.get("lane_wait_since") else None)

    def check(self, m: dict, s: dict) -> None:
        """Run the lane's check on a task whose worker is done: or take over the one an earlier
        server started, or finish the one it left finished."""
        desk, tid = self.desk, m["id"]
        ended = {"worktree": m.get("worktree"), "started": m.get("check_started")}
        key = ("check", tid, m.get("launch"))
        if retry_start_failure(desk, key, lambda e: check_not_started(desk, tid, e)):
            return
        found, since = self.look(tid, m.get("launch", ""), m.get("check_started"), m.get("lookup_failing_since"),
                                "check")
        if since:  # not run a second time beside one that may still run: looked for again next tick
            why = self.gave_up(since)
            desk.change(tid, lambda x: None if x["state"] != "running" or x.get("phase") != "checking" or x.get("pid")
                        else {"lookup_failing_since": since} if not why else
                        {"state": "failed", "phase": "", "error": why, "lookup_failing_since": None})
            return
        if m.get("lookup_failing_since"):
            desk.update(tid, lookup_failing_since=None)
        if found:
            try:
                with recording_start(desk, key, found):
                    desk.update(tid, pid=found, pid_start=proc_start(found))
            except Exception as e:
                check_not_started(desk, tid, e)
            return
        if ((desk.state_dir / "runs" / tid / "check.exit").exists()
                and not (m.get("check_retry") and m.get("check_started") is None)):
            finish_check(desk, tid)
            return
        lane = s["lanes"].get(m.get("lane"), {})
        try:
            proc = start_check(desk, tid, m["lane"], lane) if lane.get("check") else None
        except SrtCannotRun as e:  # the machine's problem: the task is not judged on a check that never ran
            said = desk.redact(str(e))[:600]
            check = {"command": lane.get("check", ""), "ok": None, "could_not_run": True, "exit": None,
                     "note": f"could not run: {said}", "seconds": 0, "tail": []}
            remove_sandbox_tmp(desk, tid)
            publish(desk, tid, "check.log")
            desk.change(tid, lambda x: {"state": "cancelled", "phase": "", "pid": None, "pid_start": "", "error": "cancelled",
                                        "finished": now()} if x.get("cancel") else
                        {"state": "done", "phase": "", "pid": None, "pid_start": "", "check": check})
            desk.event("task_checked", task=tid, ok=None, exit=None, note=check["note"], could_not_run=True)
            sweep(desk, tid, run=ended)
            return
        except Exception as e:  # noqa: BLE001 - say: the check cannot run, so the task fails
            check_not_started(desk, tid, e)
            return
        if proc:
            self.procs[tid] = proc
            return
        publish(desk, tid, "check.log")  # cancelled first, or the principal removed the check meanwhile
        desk.change(tid, lambda x: {"state": "cancelled", "phase": "", "error": "cancelled", "finished": now()}
                    if x.get("cancel") else {"state": "done", "phase": ""})
        sweep(desk, tid, run=ended)

    def merge_checks(self, s: dict, starting: bool = True) -> None:
        """Finish merge checks that ended, stop those cancelled or over the lane's time, take over or finish
        those an earlier server left, and start queued ones on free lanes (also while dispatch is paused:
        they use no provider; neither they nor a merge without a check while starting is False, with free space
        under the floor)."""
        desk = self.desk
        recover_merge_batches(desk, self.tasks())
        for tid, proc in list(self.merge_procs.items()):
            with serve_step():
                if has_ended(proc):
                    stop(proc.pid, "", proc)
                    if desk.meta(tid)["state"] != "merging":
                        del self.merge_procs[tid]
                        continue
                    mc = self.desk.meta(tid).get("merge_check") or {}
                    save_stopped(self.pending_stops, ("merge", tid), mc,
                                 lambda fields: desk.update(tid, merge_check={**mc, **fields}))
                    finish_merge_check(desk, tid)
                    del self.merge_procs[tid]
        for m in self.tasks():
            with serve_step():
                mc = m.get("merge_check") or {}
                if m["state"] != "merging" or m["id"] in self.merge_procs or mc.get("phase") not in ("starting", "running"):
                    continue
                key = ("merge", m["id"], mc.get("launch"))
                if retry_start_failure(desk, key, lambda e: merge_not_started(desk, m["id"], e)):
                    continue
                found, since = self.look(m["id"], mc.get("launch", ""), mc.get("started"),
                                         mc.get("lookup_failing_since"), "merge check")
                if since and mc.get("phase") == "starting":  # not started a second time: looked for again next tick
                    why = self.gave_up(since)
                    if why:
                        end_merge_check(desk, m["id"], {"ok": False, "at": now(), "note": why})
                    else:
                        desk.change(m["id"], lambda x: {"merge_check": {**x["merge_check"], "lookup_failing_since": since}}
                                    if x["state"] == "merging" and (x.get("merge_check") or {}).get("phase") == "starting"
                                    else None)
                    continue
                if found and mc.get("phase") == "starting":  # an earlier server stopped right after starting it
                    try:
                        with recording_start(desk, key, found):
                            desk.update(m["id"], merge_check={**mc, "phase": "running", "pid": found, "pid_start": proc_start(found),
                                                              "lookup_failing_since": None})
                    except Exception as e:
                        merge_not_started(desk, m["id"], e)
                elif not found and not alive(mc.get("pid"), mc.get("pid_start", "")):
                    if mc.get("members") and mc.get("phase") == "starting":
                        split_merge_batch(desk, m["id"], {"ok": False, "note": "the server could not finish the batch"})
                    elif mc.get("phase") == "starting":  # it never started: once more from the start
                        desk.change(m["id"], lambda x: {"merge_check": {**x["merge_check"], "phase": "queued",
                                                                        "lookup_failing_since": None}}
                                    if x["state"] == "merging" else None)
                    else:
                        save_stopped(self.pending_stops, ("merge", m["id"]), mc,
                                     lambda fields: desk.update(m["id"], merge_check={**mc, **fields}))
                        finish_merge_check(desk, m["id"])
        for m in self.tasks():
            with serve_step():
                mc = m.get("merge_check") or {}
                if m["state"] != "merging" or mc.get("phase") != "running":
                    continue
                limit = 60 * merge_minutes(s["lanes"].get(occupied_lane(m), {}))
                if not mc.get("cancel") and time.time() - (mc.get("started") or time.time()) > limit:
                    proc = self.merge_procs.get(m["id"])
                    if not run_running(mc, proc):
                        continue
                    try:
                        save_stopped(self.pending_stops, ("merge", m["id"]), mc,
                                     lambda fields: desk.update(m["id"], merge_check={**mc, **fields}), {"timed_out": True})
                    finally:
                        stop(mc.get("pid"), mc.get("pid_start", ""), proc)
                elif (mc.get("cancel") or mc.get("batch_cancel")) and run_running(mc, self.merge_procs.get(m["id"])):
                    stop(mc.get("pid"), mc.get("pid_start", ""), self.merge_procs.get(m["id"]))
        if not starting:
            return
        from .release import holds_repo, releases
        tasks = self.tasks()
        busy = busy_lanes(desk, tasks)
        free = s["concurrency"] - slots_taken(tasks)
        # one merge check at a time per repository and base branch, in the order the merges were asked: one
        # that ran beside another would be checked on a base that the other's merge then moves
        held = {merge_target(s, m.get("lane")) for m in tasks if merge_check_running(m)}
        # and none, nor a merge, where a release runs: it sends out the commit the principal saw (one that runs
        # from a fixed checkout of that commit holds nothing)
        releasing = {r.get("repo") for r in releases(desk) if holds_repo(r)}
        for m in sorted(tasks, key=merge_order):
            with serve_step():
                m = desk.meta(m["id"])  # an earlier start may have taken this task into its batch
                if m["state"] != "merging" or (m.get("merge_check") or {}).get("phase") != "queued":
                    continue
                ln = m.get("lane")
                if ln not in s["lanes"]:
                    end_merge_check(desk, m["id"], {"ok": False, "at": now(), "note": f"lane {ln} is no longer in settings"})
                    continue
                at = merge_target(s, ln)
                if at in held or at[0] in releasing:
                    continue
                if (m.get("merge_check") or {}).get("plain"):  # its turn: it needs neither the lane nor a slot
                    try:
                        if plain_merge(desk, m["id"], s["lanes"][ln]) != "check":
                            continue
                    except Exception as e:  # noqa: BLE001 - say: nothing is merged, and the task says why
                        end_merge_check(desk, m["id"], {"ok": False, "at": now(),
                                                        "note": desk.redact(f"the merge could not be made: {e}")[:600]})
                        continue
                    m = desk.meta(m["id"])  # a merge check now, first in line
                ln = merge_check_lane(s, m)
                if ln in busy or free <= 0:
                    held.add(at)  # first in line: the ones after it wait for it
                    continue
                try:
                    proc = start_merge_check(desk, m["id"], ln, s["lanes"][ln])
                except SrtCannotRun as e:  # the machine's problem: nothing is merged, and nothing ran
                    remove_sandbox_tmp(desk, m["id"])
                    end_merge_check(desk, m["id"], {"ok": False, "at": now(), "could_not_run": True,
                                                    "command": merge_command(s["lanes"][ln]), "tail": [],
                                                    "note": desk.redact(f"could not run: {e}")[:600]})
                    continue
                except Exception as e:  # noqa: BLE001 - say: nothing is merged, and the task says why
                    merge_not_started(desk, m["id"], e)
                    continue
                if proc:
                    self.merge_procs[m["id"]] = proc
                    busy.add(ln)
                    held.add(at)
                    free -= 1
                elif (desk.meta(m["id"]).get("merge_check") or {}).get("phase") == "queued":
                    held.add(at)  # merged at once onto a base that had moved: checked again, still first in line

    def tries(self, s: dict, starting: bool = True) -> None:
        """Finish tries that ended, stop those over the lane's time, finish those an earlier server left, and
        start queued ones (also while dispatch is paused: they use no provider; not while starting is False, with
        free space under the floor)."""
        desk = self.desk
        for ln, proc in list(self.try_procs.items()):
            with serve_step():
                if has_ended(proc):
                    stop(proc.pid, "", proc)
                    t = read_try(desk, ln)
                    if t.get("phase") != "running":  # its end was saved before its event failed
                        del self.try_procs[ln]
                        continue
                    save_stopped(self.pending_stops, ("try", ln), t, lambda fields: write_try(desk, ln, {**t, **fields}))
                    finish_try(desk, ln)
                    del self.try_procs[ln]
        d = desk.state_dir / "tries"
        for ln in sorted(f.stem for f in d.glob("*.json")) if d.is_dir() else []:
            with serve_step():
                t = read_try(desk, ln)
                if retry_start_failure(desk, ("try", ln, t.get("launch")), lambda e: try_not_started(desk, ln, e)):
                    continue
                if t.get("phase") == "running" and ln not in self.try_procs:
                    if not alive(t.get("pid"), t.get("pid_start", "")):  # started by an earlier server
                        save_stopped(self.pending_stops, ("try", ln), t, lambda fields: write_try(desk, ln, {**t, **fields}))
                        finish_try(desk, ln)
                        continue
                if t.get("phase") == "running":
                    ln_s = s["lanes"].get(ln, {})
                    limit = merge_minutes(ln_s) if t.get("merge") else ln_s.get("timeout_min", LANE_TIMEOUT_MIN)
                    if t.get("timed_out") or time.time() - (t.get("started") or time.time()) > 60 * limit:
                        proc = self.try_procs.get(ln)
                        if not run_running(t, proc):
                            continue
                        try:
                            if not t.get("timed_out"):
                                save_stopped(self.pending_stops, ("try", ln), t,
                                             lambda fields: write_try(desk, ln, {**t, **fields}), {"timed_out": True})
                        finally:
                            stop(t.get("pid"), t.get("pid_start", ""), proc)
                if t.get("phase") != "queued" or not starting:
                    continue
                if ln not in s["lanes"]:
                    end_try(desk, ln, {"ok": False, "steps": {}, "note": f"lane {ln} is no longer in settings"})
                    continue
                try:
                    proc = start_try(desk, ln, s["lanes"][ln])
                except Exception as e:  # noqa: BLE001 - srt missing, say: the try says why it did not run
                    try_not_started(desk, ln, e)
                    continue
                if proc:
                    self.try_procs[ln] = proc

    def rests(self, s: dict) -> None:
        """A provider whose rest ran out is ready again with no save or check to say so: tell the open requests
        that name it, as those do (desk.ready_news), under the same once-only rule, so a rest that starts is
        looked at too. Also once as the server starts, for rests that ran out while no server ran."""
        st = self.desk.provider_state()
        resting = {n for n in s["providers"] if (st.get(n) or {}).get("cool_until", 0) > time.time()
                   or (st.get(n) or {}).get("credit_since") or (st.get(n) or {}).get("model_since")
                   or (st.get(n) or {}).get("unreachable_since")}
        if resting != self.resting:
            self.desk.ready_news()
        self.resting = resting

    def probe_providers(self, s: dict, *, quota_allowed: bool = True) -> None:
        """Check unreachable providers and long usage rests without holding up a round.
        The last start is kept with provider state so restarting serve does not shorten the interval."""
        waiting = None
        for name in s["providers"]:
            worker = self.probes.get(name)
            if worker and worker.is_alive():
                continue
            with self.desk.lock():
                st = self.desk.provider_state().get(name) or {}
                at = time.time()
                quota = st.get("cool_until", 0) > at
                if st.get("credit_since") or st.get("model_since"):
                    continue
                if quota:
                    if not quota_allowed or self.desk.paused():
                        continue
                    if quota_probe_reason(st, s, at) or at - max(st.get("cool_since", at),
                            st.get("quota_probe_at", 0)) < 60 * s.get("cool_minutes", DEFAULT_COOL_MINUTES):
                        continue
                    if waiting is None:
                        waiting = providers_waited_for(self.desk, s, self.tasks())
                    if not waiting.get(name):
                        continue
                    self.desk.set_provider_state(name, quota_probe_at=at)
                else:
                    if not st.get("unreachable_since") or at - max(st["unreachable_since"],
                            st.get("probe_at", 0)) < 60 * PROBE_MINUTES:
                        continue
                    self.desk.set_provider_state(name, probe_at=at)

            def probe(name=name, quota=quota):
                try:
                    check_provider(self.desk, name, **({"quota_probe": True} if quota else {}))
                except Exception as e:  # noqa: BLE001 - failed writes must not stop future checks or serve
                    with serve_step():
                        self.desk.event("provider_probe_failed", provider=name,
                                        error=self.desk.redact(f"{type(e).__name__}: {e}")[:300])

            worker = threading.Thread(target=probe, name=f"hansa-probe-{name}", daemon=True)
            self.probes[name] = worker
            worker.start()

    def disk(self, s: dict) -> list:
        """The volumes under the floor of free space (disk.look), for which nothing new starts this round; and,
        once a day, the trimming of what old tasks kept (disk.trim). A place that cannot be looked at is left out
        (disk.measure); a look that fails as a whole holds nothing back, and is recorded once, not each round."""
        from . import disk
        if time.time() - self.trimmed >= disk.TRIM_EVERY:
            self.trimmed = time.time()
            try:
                disk.trim(self.desk)
            except Exception as e:  # noqa: BLE001 - keep serving; the error is on record
                self.desk.event("trim_failed", error=self.desk.redact(f"{type(e).__name__}: {e}")[:300])
        try:
            rec = disk.look(self.desk, s)
        except Exception as e:  # noqa: BLE001 - keep serving; the error is on record, once (disk.look_failed)
            error = self.desk.redact(f"{type(e).__name__}: {e}")[:300]
            if error != self.look_error:
                self.look_error = error
                try:
                    disk.look_failed(self.desk, error)
                except Exception:  # noqa: BLE001 - its record cannot be written either
                    pass
            return []
        self.look_error = None
        return rec["low"]

    def memory(self, s: dict) -> bool:
        """The independent memory hold; a failed reading holds nothing back."""
        from . import memory
        try:
            rec = memory.look(self.desk, s)
        except Exception as e:  # noqa: BLE001 - keep serving, as with a failed disk look
            error = self.desk.redact(f"{type(e).__name__}: {e}")[:300]
            if error != self.memory_error:
                self.memory_error = error
                try:
                    memory.look_failed(self.desk, error)
                except Exception:  # noqa: BLE001 - its record cannot be written either
                    pass
            return False
        self.memory_error = None
        return rec["low"]

    def record(self, tasks: list) -> None:
        """Record what each running worker, verifier and check runs below it (record_run), once
        each round: what it starts that leaves every marker sweep finds is still stopped at its end."""
        running = [m for m in tasks if m["state"] == "running" and m.get("pid") and m.get("phase") != "starting"]
        table = process_table() if running else {}
        for m in running:
            with serve_step():
                record_run(self.desk, m, table)

    def tick(self) -> None:
        errors = []
        token = SERVE_ERRORS.set(errors)
        try:
            self._tick()
        finally:
            SERVE_ERRORS.reset(token)
        if errors:
            raise errors[0]

    def _tick(self) -> None:
        desk = self.desk
        self.read = None  # what another process changed since the last round is read again
        s = desk.settings()
        with serve_step():
            desk.state_dir.mkdir(mode=0o700, exist_ok=True)
            beat(desk)
        with serve_step():
            if not self.ends_recovered:
                self.recover_ends()
        for m in self.tasks():  # a blocked run's to-do that could not be opened when it ended (open_blocked_todo)
            with serve_step():
                if m["state"] == "blocked" and not (m.get("blocked") or {}).get("todo"):
                    open_blocked_todo(desk, m["id"])
        with serve_step():
            self.rests(s)
        with serve_step():
            if not self.retried:  # a hold an earlier server made, perhaps on earlier code: tried again, once
                self.retried = True
                for key in sandbox_retry(desk, s):
                    self.held[key] = json.dumps(s, sort_keys=True, default=str)
                beat(desk)
        with serve_step():
            if time.time() - self.swept >= TMP_SWEEP_AGE:
                self.swept = time.time()
                sweep_tmp()
        low = []
        with serve_step():
            low = self.disk(s)
        memory_low = False
        with serve_step():
            memory_low = self.memory(s)
        low = bool(low or memory_low or desks_list_problem())  # an unreadable list of desks holds new runs too
        with serve_step():
            self.probe_providers(s, quota_allowed=not low)
        with serve_step():
            desk._bench_off = True
            try:
                from .bench.manage import acceptance_problem
                problem = acceptance_problem(s["bench"]) if s["bench"]["enabled"] else ""
                enabled = s["bench"]["enabled"] and not problem
                if enabled and not getattr(desk, "_bench", None):
                    desk._bench = WorkerBench(desk)
                if getattr(desk, "_bench", None):
                    desk._bench.poll(enabled, low or desk.paused())
                if problem:
                    raise ValueError(problem)
                desk._bench_off = not enabled
                self.bench_error = None
            except Exception as e:  # the optional bench must not stop recording, reaping or starting work
                reason = desk.redact(f"{type(e).__name__}: {e}")
                if reason != self.bench_error:
                    self.bench_error = reason
                    print(f"hansa serve: bench is off for this round: {reason}", file=sys.stderr, flush=True)
        with serve_step():
            self.record(self.tasks())
        for tid, proc in list(self.procs.items()):
            with serve_step():
                if has_ended(proc):
                    if desk.meta(tid).get("pid") != proc.pid:  # its end was saved before a later write failed
                        del self.procs[tid]
                        continue
                    if not bench_revoke(desk, tid):
                        continue
                    stop(proc.pid, "", proc)  # what it left running in its group (a server, say) ends with it
                    self.ended(tid, proc.returncode)
                    if self.procs.get(tid) is proc:  # a resume replaced it with its own process
                        del self.procs[tid]
                    beat(desk)
        for m in self.tasks():
            with serve_step():
                if m["state"] != "running" or m["id"] in self.procs:
                    continue
                if m.get("phase") == "starting":  # an earlier server stopped while it prepared this task
                    self.recover(m)
                elif m.get("phase") == "checking" and not m.get("pid"):
                    self.check(m, s)
                elif not alive(m.get("pid"), m.get("pid_start", "")):  # started by an earlier server
                    if bench_revoke(desk, m["id"]):
                        self.ended(m["id"], None)
        with serve_step():
            self.lanes_waiting()
        for m in self.tasks():
            with serve_step():
                if verification_due(m):
                    self.verify_after(m["id"])
                if m["state"] == "queued" and any(dep["held"] and [dep["task"], dep["latest"]]
                        not in (m.get("after_notified") or []) for dep in after.pending(m, self.tasks())):
                    after.announce(desk, m["id"])
        for m in self.tasks():
            with serve_step():
                if m["state"] != "running":
                    continue
                limit = 60 * s["lanes"].get(m.get("lane"), {}).get("timeout_min", LANE_TIMEOUT_MIN)
                began = ((m.get("check_started") or time.time()) if m.get("phase") == "checking" and m.get("check_retry")
                         else m.get("started", time.time()))
                wu = m.get("wrap_up") if m.get("phase") != "checking" else None  # writing its report after the ceiling
                over = (time.time() - (wu.get("at") or 0) > 60 * WRAP_UP_MIN) if wu else time.time() - began > limit
                if m.get("cancel") or over:
                    bench_revoke(desk, m["id"])  # cancel the guest while the existing worker stop proceeds.
                    proc = self.procs.get(m["id"])
                    if not run_running(m, proc):
                        continue  # an end whose record failed, or one just before this observation
                    try:
                        if not m.get("cancel"):  # the continuation after the ceiling (wrap_up) has its own few minutes
                            save_stopped(self.pending_stops, ("task", m["id"]), m,
                                         lambda fields: desk.update(m["id"], **fields),
                                         {"wrap_up": {**wu, "late": True}} if wu else {"timed_out": True})
                    finally:
                        stop(m.get("pid"), m.get("pid_start", ""), proc)
        with serve_step():
            self.sandbox_watch(s)
        with serve_step():
            self.tries(s, starting=not low)
        from .release import tick as releases
        seen = []  # the releases as the releases' round last read them: the summary below counts them
        with serve_step():  # before merge checks: a yes waits for none only queued
            releases(desk, s, self.release_procs, starting=not low, tasks=self.tasks, pending=self.pending_stops,
                     watch_procs=self.release_watch_procs, seen=seen)
        with serve_step():
            self.merge_checks(s, starting=not low)
        with serve_step():
            beat(desk)  # what came before can take long: stopping a worker waits for its group, finishing sweeps
        with serve_step():  # what the status line of the coordinator's session shows (plugin.summary)
            from . import plugin
            plugin.write_summary(desk, s, self.tasks(), seen[1] if seen and seen[0] == desk.writes else None)
        if desk.paused() or low:  # disk or memory under its floor: existing work goes on
            return
        tasks = self.tasks()
        free = s["concurrency"] - slots_taken(tasks)
        busy = busy_lanes(desk, tasks)
        waits = {}  # this round's answer of start_waits, by lane
        for m in self.tasks():
            with serve_step():
                if free <= 0:
                    break
                if m["state"] != "queued":
                    continue
                if after.pending(m, self.tasks()):
                    continue
                for ln in ([m["lane"]] if m.get("lane") else sorted(s["lanes"])):
                    if (ln in busy or ln not in s["lanes"] or not after.lane_matches(s, m, ln) or work_lane_problem(s, ln,
                            verifying=m.get("kind") == "verify" and bool(m.get("lane"))) or self.sandbox_waits(ln, s)
                            or self.start_waits(ln, s, waits)):
                        continue
                    order = task_providers(s, ln, m)
                    pname = next((p for p in order if not provider_problem(desk, s, p)), None)
                    if not pname:
                        continue
                    try:
                        proc = start(desk, m["id"], ln, pname)
                    except SandboxRefused as e:  # held, not failed: it starts once a try passes
                        self.hold(m["id"], ln, s, e)
                    except LaneCannotStart as e:  # held, not failed: it starts once the cause is gone
                        # Missing Claude holds the lanes that depend on it; an adapter kind (ADAPTERS) starts its own.
                        shared = sorted(n for n, lane in s["lanes"].items() if not lane.get("merge_lane")
                                        and all(not adapter_of(provider_entry(s, p)) for p in lane.get("providers", []))) \
                            if e.cause == "claude" else ()
                        start_hold(desk, m["id"], ln, e, shared)
                        waits.clear()  # looked at again with what was just held
                    except Exception as e:  # noqa: BLE001 - any failure to start is recorded on the task
                        not_started(desk, m["id"], e)
                    else:
                        if proc:
                            self.procs[m["id"]] = proc
                            busy.add(ln)
                            free -= 1
                    break

    def verify_after(self, tid: str) -> None:
        """Queue once from the current metadata, before the pause gate. Commands share this lock."""
        from .cli import queue_verification  # cli imports run; never import it at module load
        desk = self.desk
        with desk.lock():
            m = desk.meta(tid)
            if not verification_due(m):
                return
            # A server may have stopped after creating the child but before recording the pointer.
            children = [t for t in desk.tasks() if t.get("kind") == "verify" and t.get("parent") == tid]
            if children:
                desk.update(tid, verify=children[-1]["id"])
                return
            try:
                queue_verification(desk, tid, **m["verify_after"], session=m.get("session"))
            except (SystemExit, Exception) as e:  # a refusal ends this request, never the completed task
                # A failed write after creating the child must not queue it twice on the next tick.
                children = [t for t in desk.tasks() if t.get("kind") == "verify" and t.get("parent") == tid]
                if children:
                    desk.update(tid, verify=children[-1]["id"])
                    return
                why = desk.redact(str(e) or type(e).__name__)
                at = now()
                m = desk.update(tid, verify_after_error=why, verify_after_error_at=at)
                record_verification_refusal(desk, m, at)


def record_serve_code(desk: Desk, *, page_bound: bool = False) -> None:
    """Record the running build, with URL prefix support once the bound page's address is recorded."""
    record = {"pid": os.getpid(), "build": build(), "installed": installed()}
    if page_bound:
        record["page_prefix_version"] = 1
    write_json(desk.state_dir / "serve-code", record)


LOCALE_ENV = ("LANG", "LC_ALL")  # the locale variables of BASE_ENV: what of hansa's own locale its runs get


def is_locale_var(k: str) -> bool:
    return k in LOCALE_ENV or k.startswith("LC_")


def record_serve_locale(desk: Desk) -> None:
    """hansa serve, as it starts: the locale its lanes' commands and workers get from it (base_env), which
    hansa explain lane reads from here rather than from the shell it is run in."""
    write_json(desk.state_dir / "serve-locale", {"pid": os.getpid(),
                                                 "env": {k: os.environ[k] for k in LOCALE_ENV if k in os.environ}})


def lane_locale(desk: Desk, lane: dict, st: dict = None) -> str:
    """The locale a lane's setup, check, merge check and workers get, and where it comes from, in a
    line: the lane's env when it sets one, else hansa serve's environment (as it recorded it when it started),
    else, when serve does not run, this shell's (which a serve started here would give them). hansa passes on
    only LANG and LC_ALL of its own; a lane's env may set any LC_ variable, and LC_ALL, when set and not
    empty, wins over the rest (an empty one counts as not set)."""
    own = {k: v for k, v in lane_env(desk, lane)[0].items() if is_locale_var(k)}
    emptied = {k for k, v in own.items() if not v}  # set empty by the lane: as if not set
    own = {k: v for k, v in own.items() if v}
    st = st or server_state(desk)
    if st["state"] != "gone":
        rec = read_json(desk.state_dir / "serve-locale", {})
        if isinstance(rec, dict) and rec.get("pid") == st["pid"] and isinstance(rec.get("env"), dict):
            outer, whose = {k: v for k, v in rec["env"].items() if k in LOCALE_ENV and isinstance(v, str)}, \
                "hansa serve's environment"
        else:
            outer, whose = None, "hansa serve's environment (it did not record it: restart it to see it here)"
    else:
        outer, whose = ({k: os.environ[k] for k in LOCALE_ENV if k in os.environ},
                        "this shell's environment (hansa serve does not run, and nothing runs without it: the"
                        " commands will take the locale of the environment hansa serve is started from, this"
                        " shell's if started here)")
    if "LC_ALL" in own:
        return f"LC_ALL={own['LC_ALL']}, from the lane's env"
    got = {k: v for k, v in (outer or {}).items() if k not in emptied and v}
    got.update(own)
    if "LC_ALL" in got and own:
        got = {"LC_ALL": got["LC_ALL"]}  # it wins over what the lane sets
        own = {}
    said = ", ".join(f"{k}={v}" for k, v in sorted(got.items()))
    if own and outer:
        return (f"{said}: {', '.join(sorted(own))} from the lane's env, "
                f"{', '.join(sorted(k for k in got if k not in own)) or 'nothing'} from {whose}")
    if own:
        return f"{said}, from the lane's env" + ("" if outer is not None else f" (and whatever {whose} adds)")
    if outer is None:
        return f"whatever is in {whose}"
    return f"{said or 'none set (the C locale)'}, from {whose}"


def record_serve_session(desk: Desk) -> list:
    """hansa serve, as it starts: the Claude Code session's variables it was started with (hansa/__init__.py), which
    it takes out of its environment, so nothing it starts gets them; recorded for hansa status and hansa explain
    server. Returns their names: none when it was started from a plain shell."""
    names = session_vars()
    for k in names:
        os.environ.pop(k, None)
    write_json(desk.state_dir / "serve-session", {"pid": os.getpid(), "dropped": names})
    return names


def serve_session_text(names) -> str:
    return (f"hansa serve was started inside a Claude Code session; it took that session's {', '.join(names)} out of "
            "its environment, so nothing it starts gets them. Better start it from a plain shell (a terminal or tmux "
            "of your own, not one Claude Code opened)")


def serve_session(desk: Desk, st: dict = None) -> str:
    """'' unless the hansa serve that runs was started inside a Claude Code session; then that, in a line."""
    st = st or server_state(desk)
    if st["state"] == "gone":
        return ""
    rec = read_json(desk.state_dir / "serve-session", {})
    if not isinstance(rec, dict) or rec.get("pid") != st["pid"] or not isinstance(rec.get("dropped"), list):
        return ""
    names = [k for k in rec["dropped"] if isinstance(k, str)]
    return serve_session_text(names) if names else ""


def serve_code(desk: Desk, st: dict = None) -> str:
    """'' unless hansa serve runs other code than is installed now (installed since, but not restarted); then
    what to do about it, in a line. A server that did not record its code (started on a hansa before this
    record) is told by when it started: before the code now installed was."""
    st = st or server_state(desk)
    if st["state"] == "gone":
        return ""
    now_build, now_at = build(), installed()
    rec = read_json(desk.state_dir / "serve-code", {})
    if isinstance(rec, dict) and rec.get("pid") == st["pid"] and isinstance(rec.get("build"), str):
        at = rec.get("installed") if isinstance(rec.get("installed"), (int, float)) else 0
        if (rec["build"], at) == (now_build, now_at):
            return ""
        runs = f"{rec['build']} ({installed_text(at)})" if at else rec["build"]
        return f"hansa serve runs {runs}, but {now_build} was {installed_text(now_at)}: restart it"
    try:
        start = (desk.state_dir / "serve.lock").stat().st_mtime  # written once, as the server takes the lock
    except OSError:
        return ""
    if not now_at or now_at <= start:
        return ""
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(start))
    return f"hansa serve started {since}, before {now_build} was {installed_text(now_at)}: restart it"
