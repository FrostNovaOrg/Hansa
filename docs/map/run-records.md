# `hansa/run_records.py`

## Responsibility

Read a worker's session rows to recover its notes, report, background work, refusals and usage. [Run](run.md) uses these readers for progress and when resuming or finishing a task. It also re-exports their names.

## Where to enter

- `hansa/run_records.py::own_session` uses `hansa/run_records.py::ForkedSession` to exclude rows copied from a parent's session.
- `hansa/run_records.py::background_left` finds unfinished background work. `hansa/run_records.py::report_after_notices` finds the report and subsequent replies.
- `hansa/run_records.py::run_usage` reads the answer's totals or the session record. `hansa/run_records.py::continued_usage` and `hansa/run_records.py::holds_usage` account for the part before a continuation.
- `hansa/run_records.py::refusal_reasons` reads errors from refused tool calls. `hansa/run_records.py::read_detail` records a reader failure in the desk event log and returns the caller's default.

## Data and dependencies

Reads Claude Code's session JSONL and the task's saved list of copied row IDs. Uses [desk](desk.md) for the task directory, JSON reads and events.
