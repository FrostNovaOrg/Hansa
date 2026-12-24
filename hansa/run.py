"""Workers: keep the queue moving, one Claude Code run per task. The server's
round (Dispatcher) is here; starting a run is hansa/run_workers.py's, and
recording what came back hansa/run_results.py's. This module also offers the
other hansa/run_*.py modules' names to existing callers.

A worker is `claude -p` in the lane's git worktree, on a branch of its own
(task/<id>). The prompt goes in on stdin; the JSON result lands in
.hansa/runs/<id>/run.json, and hansa publishes it into tasks/<id>/ without keys when the
worker ends (hansa/run_results.py). Nothing in these modules needs the worker to know about hansa.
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

from . import account, after, build, gaps, installed, installed_text, pictures, project_files, session_vars, without_session
from .desk import (DENY_AT, HANSA_IDENTITY, HOME_STARTS, LANE_MAX_TURNS, LANE_TIMEOUT_MIN, DeskRecordError, event_log_lock, event_record, desk_paths_problem, pattern_path_problem, run_homes, no_read_parts, stop_text, other_envs, Desk, account_home, claude_home, connected_providers, key_name, provider_entry, home_secrets, identity_problem,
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
    landing_problem, merge_hold_problem, merge_landing_problem, record_batch_landing, land_merge_batch,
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
    safety_stopped, run_output_hidden, model_error, unusable_reason, network_reason, disk_short, waiting_looks,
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
from .run_results import (
    interrupted_restart, BLOCKED_DIR, BLOCKED_ERROR, BLOCKED_REPORT, BLOCKED_TODO, blocked_folder,
    _set_aside, _set_aside_pictures, _save_changes, RUN_GIT_FILES, RUN_GIT_FOLDERS, MOVED_ONLY,
    _made_by_run, _refs_made, _head_back, _quiet_left_running_events, _tries_of, _clear_run_git,
    block, blocked_write_status, repair_blocked_files, open_blocked_todo, blocked_todo, blocked_held, blocked_outcome,
    blocked_next, blocked_line, finish, run_numbers, keep_lost_run,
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


def _task_stamp(st) -> tuple:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _copy_record(value):
    """Only JSON objects and arrays need fresh copies, even deep inside a record."""
    out = value.copy()
    for key, item in (value.items() if isinstance(value, dict) else enumerate(value)):
        if isinstance(item, (dict, list)):
            out[key] = _copy_record(item)
    return out


class Dispatcher:
    """Starts queued tasks while lanes are free, and finishes the ones that ended: it decides when; starting a
    worker is hansa/run_workers.py's (start), and finishing one hansa/run_results.py's (finish)."""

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
        self.task_records = {}  # folder name -> (path, stamp, private record): each task's last good record
        self.told_broken = {}  # broken task record -> what its event said is held (tell_broken)

    def _round_task(self, previous: dict, name: str) -> dict | None:
        """The task's record, with a private copy kept: reused only for files past the same-tick write window, and
        else for what a record that breaks held (broken_holds). None when it is gone."""
        saved = previous.get(name)
        try:
            if saved is not None:
                path, stamp, record = saved
                if _task_stamp(path.stat()) == stamp:
                    self.task_records[name] = saved
                    return _copy_record(record)
            path = self.desk.tasks_dir / name / "meta.json"
            with path.open(encoding="utf-8") as f:
                # A writer may replace the path while it is open. Stamp the file we actually read.
                cutoff = time.time_ns() - 2_000_000_000
                st = os.fstat(f.fileno())
                record = json.load(f)
        except FileNotFoundError:
            return None
        except json.JSONDecodeError:
            record = None
        if not isinstance(record, dict):
            if saved is not None:
                self.task_records[name] = saved
            raise DeskRecordError(path)
        settled = max(st.st_mtime_ns, st.st_ctime_ns) <= cutoff
        self.task_records[name] = path, _task_stamp(st) if settled else None, _copy_record(record)
        return record

    def tasks(self) -> list:
        """Scan once a round and again after local writes. Locked decisions always read the disk."""
        if self.desk._held:
            self.read = (self.desk.writes, self.desk.tasks())
        elif self.read is None or self.read[0] != self.desk.writes:
            # Rebuild on every scan so removed folders and failed reads leave no record behind.
            previous, self.task_records = self.task_records, {}
            read = functools.partial(self._round_task, previous)
            self.read = (self.desk.writes, self.desk.tasks(read_record=read))
        return self.read[1]

    def broken_holds(self) -> tuple:
        """For the broken task records: the last good copies of those that hold a lane, and the ids of those that may
        hold any. A copy of a task that holds none is believed unless this server has started the task since."""
        holding, unknown = [], []
        for tid in self.tasks().broken:
            copy = self.task_records[tid][2] if tid in self.task_records else None
            if copy is not None and lane_occupied(copy):
                holding.append(copy)
            elif copy is None or tid in self.procs or tid in self.merge_procs:
                unknown.append(tid)
        return holding, unknown

    def tell_broken(self) -> None:
        """One event for each broken task record, and another when what it holds back changes."""
        holding, unknown = self.broken_holds()
        lanes = {m["id"]: occupied_lane(m) for m in holding}
        now_held = {tid: "all" if tid in unknown else lanes.get(tid, "") and f"lane {lanes[tid]}"
                    for tid in self.tasks().broken}
        for tid, held in now_held.items():
            if self.told_broken.get(tid) != held:
                self.desk.event("task_record_broken", task=tid, held=held)
        self.told_broken = now_held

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
                        or not sid or sid in self.sandbox_seen or m.get("cancel") or run_output_hidden(self.desk, m):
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
        m = self.desk.meta(tid)
        if m.get("phase") == "checking":
            finish_check(self.desk, tid)
            return
        if m.get("phase") != "blocking":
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
        server started, or finish the one it left finished. Starting and finishing a check is
        hansa/run_checks.py's (start_check, finish_check)."""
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
        under the floor). Starting, finishing and landing a merge check is hansa/run_checks.py's."""
        desk = self.desk
        recover_merge_batches(desk, self.tasks())
        for tid, proc in list(self.merge_procs.items()):
            with serve_step():
                if tid not in self.tasks().broken and has_ended(proc):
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
        holding = [*tasks, *self.broken_holds()[0]]
        busy = busy_lanes(desk, holding)
        free = s["concurrency"] - slots_taken(holding)
        # one merge check at a time per repository and base branch, in the order the merges were asked: one
        # that ran beside another would be checked on a base that the other's merge then moves
        held = {merge_target(s, m.get("lane")) for m in holding if merge_check_running(m)}
        # and none, nor a merge, where a release runs: it sends out the commit the principal saw (one that runs
        # from a fixed checkout of that commit holds nothing)
        releasing = {r.get("repo") for r in releases(desk) if holds_repo(r)}
        for m in sorted((m for m in tasks if m["state"] == "merging"), key=merge_order):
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
        free space under the floor). Starting and finishing a try is hansa/run_checks.py's (start_try, finish_try)."""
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
                if t.get("phase") != "queued" or not starting or ln in map(occupied_lane, self.broken_holds()[0]):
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
        The last start is kept with provider state so restarting serve does not shorten the interval.
        The check itself is hansa/run_providers.py's (check_provider)."""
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
        running = [m for m in tasks if m["state"] == "running" and m.get("pid")
                   and m.get("phase") not in ("starting", "blocking")]
        table = process_table() if running else {}
        for m in running:
            with serve_step():
                record_run(self.desk, m, table)

    def repair_block(self, m: dict) -> None:
        """Finish cleanup or repair a blocked record. If its write keeps failing, report it once per outage."""
        tid = m["id"]
        try:
            if m.get("phase") == "blocking":
                block(self.desk, tid, m.get("exit"))
            else:
                repair_blocked_files(self.desk, m)
        except OSError:
            blocked_write_status(self.desk, tid, "blocked_repair_failed", "hansa could not finish the block's repairs yet")
        else:
            blocked_write_status(self.desk, tid, "blocked_repair_failed")

    def tick(self) -> None:
        errors = []
        token = SERVE_ERRORS.set(errors)
        try:
            self._tick()
            with serve_step():  # recover interrupted note writes from the round's last task snapshot
                gaps.settle_queued(self.desk, self.read[1])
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
        for m in self.tasks():
            if m["state"] != "blocked" and m.get("ended_as") != "blocked":
                continue
            with serve_step():
                self.repair_block(m)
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
        with serve_step():
            self.tell_broken()
        # an unreadable list of desks holds new runs too, and so does a broken task record that may hold any lane
        low = bool(low or memory_low or desks_list_problem() or self.broken_holds()[1])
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
                if tid not in self.tasks().broken and has_ended(proc):  # a broken record's end waits for its repair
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
                if m.get("phase") == "blocking":  # its worker ended, even if an older record still names a pid
                    self.repair_block(m)
                elif m.get("phase") == "starting":  # an earlier server stopped while it prepared this task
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
                if self.broken_holds()[1]:  # one never read here: it may be this task's verification or retry
                    continue
                if verification_due(m):
                    self.verify_after(m["id"])
                if m["state"] == "queued" and any(dep["held"] and [dep["task"], dep["latest"]]
                        not in (m.get("after_notified") or []) for dep in after.pending(m, self.tasks())):
                    after.announce(desk, m["id"])
        for m in self.tasks():
            with serve_step():
                if m["state"] != "running" or m.get("phase") == "blocking":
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
            releases(desk, s, self.release_procs, starting=not low, pending=self.pending_stops,
                     tasks=lambda: [*self.tasks(), *self.broken_holds()[0]],
                     watch_procs=self.release_watch_procs, seen=seen)
        with serve_step():
            self.merge_checks(s, starting=not low)
        with serve_step():
            beat(desk)  # what came before can take long: stopping a worker waits for its group, finishing sweeps
        with serve_step():  # what the status line of the coordinator's session shows (plugin.summary)
            from . import plugin
            plugin.write_summary(desk, s, self.tasks(), seen[1] if seen and seen[0] == desk.writes else None)
        holding, unknown = self.broken_holds()  # again: a record may have broken since the round began
        if desk.paused() or low or unknown:  # disk or memory under its floor: existing work goes on
            return
        tasks = [*self.tasks(), *holding]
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
