# `hansa/run_results.py`

## Responsibility

Decide how a worker or verifier ends. The [dispatcher](run.md) calls these functions to record the result, preserve work and usage for a retry, or set a blocked run aside for the principal.

## Where a change starts

- `hansa/run_results.py::finish` reads the report and usage, sweeps the worker's processes, records its Git changes and decides its state, check, provider rest and retry. It collects verification findings and settles cancelled work's queued marks through [gaps](records.md).
- `hansa/run_results.py::interrupted_restart` chooses the commit for a retry. `hansa/run_results.py::run_numbers` records an attempt's figures. `hansa/run_results.py::keep_lost_run` recovers usage for an earlier launch.
- `hansa/run_results.py::block` quiets process-stop and resume events before cleanup and clears the worker PID when it records the stop. `hansa/run_results.py::finish_block` sets the run's output and changes aside, clears the worktree and records the blocked end. `hansa/run_results.py::repair_blocked_files` retries the fixed report and unfinished event rewrites. It also checks older blocked records whose resume events could still hold commands. `hansa/run_results.py::open_blocked_todo` opens the principal's to-do and looks up its goal locally.
- `hansa/run_results.py::_clear_run_git` removes the stopped run's refs and worktree traces, then tries each rewritten notes ref's reflog even if the earlier steps failed. For a blocked worktree with a starting commit, it deletes `info/refs` even if cleanup fails. `finish_block` attempts the deletion if preparation fails before `_clear_run_git` runs. Both require a known common Git folder and record a problem if the folder lookup or deletion fails.
- `hansa/run_results.py::blocked_write_status` remembers which repair and to-do failures this server has reported until the writes succeed.
- `hansa/run_results.py::BLOCKED_DIR` through `hansa/run_results.py::blocked_line` also supply the blocked texts, the hold and its outcome for views and notices.

## Dependencies

[Run records](run-records.md) reads sessions and publishes logs. [Run worktrees](run-worktrees.md) guards Git operations, commits, scans and preserves changes. [Run processes](run-processes.md) handles memory kills and process cleanup. [Run sandbox](run-sandbox.md) removes temporary folders and records holds. [Run providers](run-providers.md) interprets failures, tries and rests. [Run workers](run-workers.md) supplies continuation and ceiling information. The [desk](desk.md) owns task records, events and to-dos.
