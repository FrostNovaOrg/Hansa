# `hansa/run.py`

## Responsibility

Run the server round, recover interrupted dispatch, manage bench access and record the server's own settings. The dispatcher starts and continues [workers and verifiers](run-workers.md), calls [run results](run-results.md) when they end, schedules [checks, tries and queued merges](run-checks.md) and [provider probes](run-providers.md), and advances releases. This module re-exports the other run modules' names for existing callers.

## Data

The dispatcher tracks processes, pending stops, probes and bench hand-ins across rounds. It reads the desk's task records and event log to recover earlier starts and ends. Server records keep the running code, locale and session environment.

`hansa/run.py::Dispatcher.tasks` calls `hansa/desk.py::Desk.tasks` to scan task folders each round and after local writes. Only the dispatcher keeps records across scans. `hansa/run.py::Dispatcher._round_task` compares the path's metadata with the open file's saved metadata and copies unchanged records for the round. Records written too recently are kept but read again; removed folders leave no entry. A record that is no JSON object keeps its last good copy, from which `hansa/run.py::Dispatcher.broken_holds` tells the lane its run may still hold; without a copy nothing new starts. Reads under the desk lock bypass both the round's list and the saved records.

## Dependencies

Local imports avoid cycles with `cli`, `release` and `bench.broker` via `snapshot`. The dispatcher imports `plugin` locally for the coordinator summary and `disk` and `memory` for resource checks. [Run processes](run-processes.md) supplies process identity, cleanup and server health.

## Where a change starts

- To change dispatch or restart recovery: `hansa/run.py::Dispatcher._tick`
- To change when the dispatcher starts a provider check: `hansa/run.py::Dispatcher.probe_providers`
- After a ceiling, `hansa/run.py::Dispatcher.ended` can call `hansa/run_workers.py::wrap_up`. A prepared safety block goes directly to cleanup, including after a restart. The dispatcher skips its process lookup and lane timeout.
- To change automatic `--verify`: `hansa/run.py::Dispatcher.verify_after`
- To change bench access or hand-in polling: `hansa/run.py::WorkerBench`, `hansa/bench/broker.py::Broker`

## Parts of the file

- `hansa/run.py::END_RECOVERY_BYTES` to `hansa/run.py::WorkerBench`: recovery log bound and bench access.
- `hansa/run.py::_task_stamp` and `hansa/run.py::_copy_record` check file identity and isolate nested task fields.
- `hansa/run.py::Dispatcher` to `hansa/run.py::Dispatcher.verify_after`: dispatch, recovery and release calls.
- `hansa/run.py::record_serve_code` to `hansa/run.py::serve_code`: server version, locale and session records.

[Sandbox](../sandbox.md), [task outcomes](../tasks.md).
