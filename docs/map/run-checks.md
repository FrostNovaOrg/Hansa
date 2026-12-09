# `hansa/run_checks.py`

## Responsibility

Run task checks and lane tries, decide which checks and verifications a merge needs, and land queued merges. The [dispatcher](run.md) schedules these operations and re-exports their names. [CLI](cli.md) handles immediate merges.

## Checks and verification

- `hansa/run_checks.py::start_check` through `hansa/run_checks.py::killed_twice` cover task checks, retry after a memory kill and queue-time verification requests. `hansa/run_checks.py::finish_check` publishes the output and records the result.
- `hansa/run_checks.py::MERGE_FILES` through `hansa/run_checks.py::merge_check_ahead` cover command limits, check selection and queue order. `hansa/run_checks.py::merge_needs_check` decides when a merge needs a check. `hansa/run_checks.py::merge_recheck_steps` selects the commands for a recheck.
- `hansa/run_checks.py::close_verification` through `hansa/run_checks.py::rethink_text` cover standing verdicts, release files and earlier attempts. `hansa/run_checks.py::unverified_note` supplies the note saved with a merge.

## Queued merges and tries

- `hansa/run_checks.py::merge_result_lane` through `hansa/run_checks.py::land_merge` cover queued checks, batching and landing. `hansa/run_checks.py::start_merge_check` prepares the merged tree and runs the check. `hansa/run_checks.py::landing_problem` checks the branch, checkout, keys and forbidden words.
- `hansa/run_checks.py::land_merge_batch` journals the checked commits before moving the base. `hansa/run_checks.py::recover_merge_batches` reads the journal after a restart. `hansa/run_checks.py::split_merge_batch` returns members to their places for individual checks.
- Immediate and queued landings use `hansa/run_checks.py::merge_hold_problem` under the desk lock. The same gate runs before a queued check starts and for each batch member before the base moves.
- `hansa/run_checks.py::TRY_STEPS` through `hansa/run_checks.py::keep_try_log` cover lane occupancy, try records and redacted logs. `hansa/run_checks.py::start_try` launches the lane commands. `hansa/run_checks.py::finish_try` restores the checkout and saves each step's result.

## Dependencies

[Run worktrees](run-worktrees.md) supplies the Git guards and change scans. [Run sandbox](run-sandbox.md) builds lane commands and their environments. [Run processes](run-processes.md) records starts, memory kills and cleanup. [Run records](run-records.md) supplies verdicts and bounded, redacted output.

[Task outcomes](../tasks.md)
