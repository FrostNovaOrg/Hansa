# `hansa/run.py`

## Responsibility

In `hansa serve`: workers, verifiers, checks, tries, queued merges, provider rests and probes. Immediate merges: [CLI](cli.md). See [run sandbox](run-sandbox.md) for sandbox settings, probes, tools and lane-command scripts, [run records](run-records.md) for progress, verdicts and log publication, [run processes](run-processes.md) for process cleanup and server health, and [run worktrees](run-worktrees.md) for Git guards, commits and change scans.

## Data

Task records, redacted logs, raw and blocked runs, worktrees, merge journals, tries and holds. [Provider records](records.md).

## Dependencies

Local imports avoid cycles with `cli`, `release`, `plugin` via `up`, `goals` via `release` and `bench.broker` via `snapshot`. Those of `disk`, `memory`, `gaps` and `page_messages` never lead back at load.

## Where a change starts

- To change dispatch, restart recovery or queue reasons: `hansa/run.py::Dispatcher._tick`, `hansa/run.py::waiting_detail`
- To change the environment passed at launch: `hansa/run.py::worker_env`
- To change provider programs, connections or keys at launch: `hansa/run.py::provider_program`, `hansa/run.py::provider_env`
- To change quota resets, credit, login or model rests, or Ping: `hansa/run.py::rest_provider`, `hansa/run.py::check_provider`
- To change automatic provider checks or their advice: `hansa/run.py::Dispatcher.probe_providers`, `hansa/run.py::quota_probe_text`
- Launch prompts, limits, model and effort: `hansa/run.py::start`, `hansa/run.py::total_time_note`
- To change results, usage, commits, retries or their conversations: `hansa/run.py::finish`, `hansa/run.py::continuation`
- Claude Code reports after a ceiling: `hansa/run.py::Dispatcher.ended`, `hansa/run.py::wrap_up`
- To change blocked results or to-dos: `hansa/run.py::block`, `hansa/run.py::open_blocked_todo`
- To change lane setup, task checks or their retries: `hansa/run.py::with_setup`, `hansa/run.py::finish_check`
- To change automatic `--verify`: `hansa/run.py::Dispatcher.verify_after`
- To change `--recheck`, `--despite-check` or when to check: `hansa/run.py::merge_needs_check`, `hansa/cli.py::cmd_merge`
- To change merge setup, batching or refusals: `hansa/run.py::start_merge_check`, `hansa/run.py::landing_problem`
- To change `lane try`'s `--at`, `--merge-check` or `--log`: `hansa/run.py::start_try`, `hansa/cli.py::_lane_try`
- To change bench access or hand-in polling: `hansa/run.py::WorkerBench`, `hansa/bench/broker.py::Broker`

## Parts of the file

- `hansa/run.py::CREDIT` to `hansa/run.py::PROVIDER_VARS`: provider errors and env.
- `hansa/run.py::KEY_REST_MINUTES` to `hansa/run.py::LATE_NOTE`: retry limits, reset and refusal patterns and prompts.
- `hansa/run.py::_zone` to `hansa/run.py::unreachable_text`: rests, notices, try counts and provider order.
- `hansa/run.py::CODEX_ADAPTER` to `hansa/run.py::provider_problem`: programs, login and readiness.
- `hansa/run.py::codex_read_policy` to `hansa/run.py::resumed_worker_argv`: launch env and isolation.
- `hansa/run.py::with_setup` to `hansa/run.py::wrap_up`: setup, launch, continuations.
- `hansa/run.py::run_diagnostic` to `hansa/run.py::interrupted_restart`: failure diagnostics, retry work.
- `hansa/run.py::BLOCKED_DIR` to `hansa/run.py::blocked_line`: blocked output, event cleanup and review.
- `hansa/run.py::finish` to `hansa/run.py::keep_lost_run`: worker outcomes and lost-run records.
- `hansa/run.py::start_check` to `hansa/run.py::killed_twice`: task checks, retries and verification requests.
- `hansa/run.py::MERGE_FILES` to `hansa/run.py::merge_check_ahead`: check and Bash timeouts, rechecks and merge routing.
- `hansa/run.py::close_verification` to `hansa/run.py::rethink_text`: standing verdicts, release files and retry advice.
- `hansa/run.py::merge_result_lane` to `hansa/run.py::land_merge`: merge checks, batching and landing.
- `hansa/run.py::TRY_STEPS` to `hansa/run.py::keep_try_log`: lane tries, occupancy and logs.
- `hansa/run.py::END_RECOVERY_BYTES` to `hansa/run.py::WorkerBench`: recovery log bound and bench access.
- `hansa/run.py::Dispatcher` to `hansa/run.py::Dispatcher.verify_after`: dispatch, recovery and release calls.
- `hansa/run.py::record_serve_code` to `hansa/run.py::waiting_reason`: server version, locale and queue reasons.
- `hansa/run.py::key_stamp` to `hansa/run.py::check_provider`: provider checks and stale results.

Page queue text: `hansa/ui.html::waitReasons`. [Sandbox](../sandbox.md), [task outcomes](../tasks.md).
