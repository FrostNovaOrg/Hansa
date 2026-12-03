# `hansa/run_workers.py`

## Responsibility

Construct the command, environment and instructions for a worker or verifier. The [dispatcher](run.md) calls the launch functions and handles launch failures. [Run results](run-results.md) decides the outcome when the process ends.

## Launch

- `hansa/run_workers.py::start` claims a task, prepares the worktree, builds its settings and hooks, saves its command line and records the process. `hansa/run_workers.py::with_setup` wraps the command when the lane has a setup. `hansa/run_workers.py::worker_env` combines the provider environment with the lane and run settings.
- `hansa/run_workers.py::PROTOCOL` through `hansa/run_workers.py::LATE_NOTE` contain the worker and verifier instructions, update and ceiling texts. `hansa/run_workers.py::total_time_note` gives the limits, `hansa/run_workers.py::around_note` describes the lane commands and `hansa/run_workers.py::BENCH_NOTE` explains the enabled bench.
- `hansa/run_workers.py::cancelled_before_start` and `hansa/run_workers.py::not_started` record cancellation or failure before launch.

## Continued conversations

- `hansa/run_workers.py::continuation` selects a conversation for a follow-up or repeat verification. `hansa/run_workers.py::restarted` checks a cut-off try, `hansa/run_workers.py::lacks_switches` checks the installed program and `hansa/run_workers.py::conversation_lost` recognizes a failed continued start.
- `hansa/run_workers.py::resume` uses `hansa/run_workers.py::resumed_worker_argv` to continue after background work. `hansa/run_workers.py::wrap_up` saves the ceiling notes and gives a stopped Claude Code run a final turn to report.

## Dependencies

[Run providers](run-providers.md) supplies the program, credentials and adapter policy. [Run worktrees](run-worktrees.md) prepares and guards the checkout. [Run sandbox](run-sandbox.md) builds settings, tools, hooks and temporary folders. [Run checks](run-checks.md) supplies command limits, [run records](run-records.md) reads sessions and usage, and [run processes](run-processes.md) records and cleans up processes.
