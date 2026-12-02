# `hansa/run.py`

## Responsibility

Dispatch workers and verifiers and record their outcomes. Provider environments, failure diagnostics, rests, probes and waiting reasons belong to [run providers](run-providers.md). The dispatcher schedules [checks, tries and queued merges](run-checks.md). See [run sandbox](run-sandbox.md) for sandbox settings, probes, tools and lane-command scripts, [run records](run-records.md) for progress, verdicts and log publication, [run processes](run-processes.md) for process cleanup and server health, and [run worktrees](run-worktrees.md) for Git guards, commits and change scans.

## Data

Task records, redacted logs, raw and blocked runs, worktrees and holds. [Provider records](records.md).

## Dependencies

Local imports avoid cycles with `cli`, `release`, `goals` via `release` and `bench.broker` via `snapshot`. The dispatcher imports `plugin` locally for the coordinator summary. Resource checks import `disk` and `memory` locally. Outcome handling imports `gaps` locally.

## Where a change starts

- To change dispatch or restart recovery: `hansa/run.py::Dispatcher._tick`
- To change the environment passed at launch: `hansa/run.py::worker_env`
- To change when the dispatcher starts a provider check: `hansa/run.py::Dispatcher.probe_providers`
- Launch prompts, limits, model and effort: `hansa/run.py::start`, `hansa/run.py::total_time_note`
- To change results, usage, commits, retries or their conversations: `hansa/run.py::finish`, `hansa/run.py::continuation`
- Claude Code reports after a ceiling: `hansa/run.py::Dispatcher.ended`, `hansa/run.py::wrap_up`
- To change blocked results or to-dos: `hansa/run.py::block`, `hansa/run.py::open_blocked_todo`
- To change setup before the worker starts: `hansa/run.py::with_setup`
- To change automatic `--verify`: `hansa/run.py::Dispatcher.verify_after`
- To change bench access or hand-in polling: `hansa/run.py::WorkerBench`, `hansa/bench/broker.py::Broker`

## Parts of the file

- `hansa/run.py::PROTOCOL` to `hansa/run.py::LATE_NOTE`: worker and verifier prompts.
- `hansa/run.py::resumed_worker_argv` to `hansa/run.py::wrap_up`: setup, launch, continuations.
- `hansa/run.py::interrupted_restart`: preserve interrupted work for a retry.
- `hansa/run.py::BLOCKED_DIR` to `hansa/run.py::blocked_line`: blocked output, event cleanup and review.
- `hansa/run.py::finish` to `hansa/run.py::keep_lost_run`: worker outcomes and lost-run records.
- `hansa/run.py::END_RECOVERY_BYTES` to `hansa/run.py::WorkerBench`: recovery log bound and bench access.
- `hansa/run.py::Dispatcher` to `hansa/run.py::Dispatcher.verify_after`: dispatch, recovery and release calls.
- `hansa/run.py::record_serve_code` to `hansa/run.py::serve_code`: server version, locale and session records.

[Sandbox](../sandbox.md), [task outcomes](../tasks.md).
