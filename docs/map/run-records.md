# `hansa/run_records.py`

## Responsibility

Read worker sessions, live progress, worker questions and verifier verdicts. Publish task output with keys removed and keep both ends of large logs. [Run](run.md) re-exports names for existing callers.

## Where to enter

- `hansa/run_records.py::config_home` locates the provider’s session records. `hansa/run_records.py::progress_of` checks `hansa/run_providers.py::run_output_hidden` before reading reply counts, idle time or the latest note.
- `hansa/run_records.py::own_session` uses `hansa/run_records.py::ForkedSession` to exclude rows copied from a parent's session.
- `hansa/run_records.py::background_left` finds unfinished background work. `hansa/run_records.py::report_after_notices` finds the report and subsequent replies.
- `hansa/run_records.py::run_usage` reads the answer's totals or the session record. `hansa/run_records.py::continued_usage` and `hansa/run_records.py::holds_usage` account for the part before a continuation.
- `hansa/run_records.py::refusal_reasons` reads errors from refused tool calls. `hansa/run_records.py::read_detail` records a reader failure in the desk event log and returns the caller's default.

## Questions and verdicts

- `hansa/run_records.py::report_asks` reads unfenced question lines. `hansa/run_results.py::finish` records `asks` for completed work so `hansa/run_checks.py::verification_due` leaves the question for the coordinator.
- `hansa/run_records.py::VERDICTS` supplies the prompt ending `hansa/run_records.py::VERIFY_END`, the line pattern `hansa/run_records.py::VERDICT` and the groups `hansa/run_records.py::HOLDING_VERDICTS`, `hansa/run_records.py::DEFINITE_VERDICTS` and `hansa/run_records.py::UNHELD_VERDICTS`.
- `hansa/run_records.py::verdict_of_answer` handles a verifier's answer, tool tail and late replies. `hansa/run_records.py::verdict_of_parts` reads the messages in order. `hansa/run_records.py::verdict_of` handles fences, conflicting verdict lines and trailing `hansa/run_records.py::CODEX_WARNED` lines.

## Published output

- `hansa/run_records.py::publish` reads logs outside the desk lock, retries a replaced log, then redacts and writes under the lock.
- `hansa/run_records.py::read_task_log` sets the byte budget from `hansa/run_records.py::TRY_KEEP` and `hansa/run_records.py::TASK_LOG_SLACK`. `hansa/run_records.py::read_bounded` drops `hansa/run_records.py::OUTPUT_MARGIN` when a cut falls inside a line. `hansa/run_records.py::margin_said` explains the cut.
- `hansa/run_records.py::cut_redacted` bounds the result after keys expand into labels. It combines cuts using `hansa/run_records.py::_OUTPUT_OMISSION_BYTES`, the encoded pattern from `hansa/run_records.py::OUTPUT_OMISSION`.
- `hansa/run_records.py::output_hints` checks failed output for `hansa/run_records.py::MKTEMP_REFUSED` and selects `hansa/run_records.py::MKTEMP_HINT` or `hansa/run_records.py::MKTEMP_OUTSIDE_HINT`. For `hansa/run_records.py::MAVEN_407_HINT`, `hansa/run_records.py::maven_407` checks `hansa/run_records.py::MAVEN_407`, `hansa/run_records.py::PROXY_AUTH`, `hansa/run_records.py::MAVEN_WORDS` and `hansa/run_records.py::NOT_MAVEN`.

## Data and dependencies

Reads Claude Code's session JSONL and the task's saved list of copied row IDs. Reads pending output under `.hansa/runs/<id>/` and saves it under `tasks/<id>/`. Uses [desk](desk.md) for paths, locks, redaction, writes and events. Function-local imports supply the fence reader from [gaps](records.md) and the trimmable log names from [disk](resources.md).
