# `hansa/run.py`

## Responsibility

In `hansa serve`: workers, verifiers, sandboxes, checks, tries, queued merges, provider rests and probes. Immediate merges: [CLI](cli.md).

## Data

Task records, redacted logs, raw and blocked runs, worktrees, merge journals, tries, holds, heartbeat and pulse. [Provider records](records.md).

## Dependencies

Local imports avoid cycles with `cli`, `release`, `up`, `plugin` via `up`, `goals` via `release` and `bench.broker` via `snapshot`. Those of `disk`, `memory`, `gaps`, `page_messages` and `worker_agent` never lead back at load.

## Where a change starts

- To change dispatch, restart recovery or queue reasons: `hansa/run.py::Dispatcher._tick`, `hansa/run.py::waiting_detail`
- To change server health or locking: `hansa/run.py::server_state`, `hansa/cli.py::hold_server_lock`
- To change sandbox read, write or network lists: `hansa/run.py::lane_sandbox`, `hansa/views.py::explain_text`
- To change allowed tools, commands, subagents or monitors: `hansa/run.py::worker_tool_args`, `hansa/run.py::worker_hooks`
- To change lane env, temp folders, pictures or attachments: `hansa/run.py::worker_env`, `hansa/run.py::make_worker_tmp`
- To change sandbox probes or held-lane messages: `hansa/run.py::sandbox_guard`, `hansa/run.py::sandbox_held_text`
- To change provider programs, connections or keys at launch: `hansa/run.py::provider_program`, `hansa/run.py::provider_env`
- To change quota resets, credit, login or model rests, or Ping: `hansa/run.py::rest_provider`, `hansa/run.py::check_provider`
- To change automatic provider checks or their advice: `hansa/run.py::Dispatcher.probe_providers`, `hansa/run.py::quota_probe_text`
- To change worker prompts, model, effort, `--max-turns` or `retry --update`: `hansa/run.py::start`, `hansa/run.py::prepare`
- To change results, usage, commits, retries or their conversations: `hansa/run.py::finish`, `hansa/run.py::continuation`
- To change saved logs, key redaction or check hints: `hansa/run.py::publish`, `hansa/run.py::output_hints`
- To change leftover work, what a run left running, resumes or reporting at a ceiling: `hansa/run.py::Dispatcher.ended`, `hansa/run.py::sweep`, `hansa/run.py::wrap_up`
- To change blocked results or to-dos: `hansa/run.py::block`, `hansa/run.py::open_blocked_todo`
- To change lane setup, task checks or their retries: `hansa/run.py::with_setup`, `hansa/run.py::finish_check`
- To change automatic `--verify` or how verdicts are read: `hansa/run.py::Dispatcher.verify_after`, `hansa/run.py::verdict_of_answer`
- To change `--recheck`, `--despite-check` or when to check: `hansa/run.py::merge_needs_check`, `hansa/cli.py::cmd_merge`
- To change merge setup, batching or refusals: `hansa/run.py::start_merge_check`, `hansa/run.py::landing_problem`
- To change `lane try`'s `--at`, `--merge-check` or `--log`: `hansa/run.py::start_try`, `hansa/cli.py::_lane_try`
- To change bench access or hand-in polling: `hansa/run.py::WorkerBench`, `hansa/bench/broker.py::Broker`

## Parts of the file

- `hansa/run.py::SRT_OUTPUT` to `hansa/run.py::PROVIDER_VARS`: output relay, Linux memory kills, provider errors and env.
- `hansa/run.py::NO_SUBMODULES` to `hansa/run.py::TRY_SCRIPT`: Git settings and lane command scripts.
- `hansa/run.py::KEY_REST_MINUTES` to `hansa/run.py::LATE_NOTE`: retry limits, reset and refusal patterns, prompts, verdicts, tools.
- `hansa/run.py::LaneCannotStart` to `hansa/run.py::srt_problem`: sandbox probes and start holds.
- `hansa/run.py::_NO_HOOKS` to `hansa/run.py::no_read_rules`: temp cleanup, Git and Read rules.
- `hansa/run.py::_zone` to `hansa/run.py::unreachable_text`: rests, notices, try counts and provider order.
- `hansa/run.py::CODEX_ADAPTER` to `hansa/run.py::config_home`: programs, login and readiness.
- `hansa/run.py::ForkedSession` to `hansa/run.py::progress_of`: session records, reports and progress.
- `hansa/run.py::codex_read_policy` to `hansa/run.py::resumed_worker_argv`: launch env and isolation.
- `hansa/run.py::full_paths` to `hansa/run.py::commit_work`: Git and project settings guards and commits.
- `hansa/run.py::is_local` to `hansa/run.py::worker_hooks`: sandbox env, lists, temp folders and tools.
- `hansa/run.py::words_in_merge` to `hansa/run.py::markers_text`: forbidden words, keys and conflict markers.
- `hansa/run.py::OUTPUT_MARGIN` to `hansa/run.py::publish`: log bounds, redaction and check hints.
- `hansa/run.py::_CTL_KERN` to `hansa/run.py::sweep`: process lookup and cleanup.
- `hansa/run.py::ready_worktree` to `hansa/run.py::wrap_up`: checkout, conflicts, setup, launch, continuations.
- `hansa/run.py::holds_usage` to `hansa/run.py::interrupted_restart`: usage, error types, work carried into retries.
- `hansa/run.py::BLOCKED_DIR` to `hansa/run.py::blocked_line`: blocked output, event cleanup and review.
- `hansa/run.py::finish` to `hansa/run.py::keep_lost_run`: worker outcomes and lost-run records.
- `hansa/run.py::start_check` to `hansa/run.py::killed_twice`: task checks, retries and verification requests.
- `hansa/run.py::MERGE_FILES` to `hansa/run.py::merge_check_ahead`: check and Bash timeouts, rechecks and merge routing.
- `hansa/run.py::close_verification` to `hansa/run.py::rethink_text`: standing verdicts, release files and retry advice.
- `hansa/run.py::merge_result_lane` to `hansa/run.py::land_merge`: merge checks, batching and landing.
- `hansa/run.py::TRY_STEPS` to `hansa/run.py::keep_try_log`: lane tries, occupancy and logs.
- `hansa/run.py::proc_start` to `hansa/run.py::bench_revoke`: process identity, stop records, bench access.
- `hansa/run.py::Dispatcher` to `hansa/run.py::Dispatcher.verify_after`: dispatch, recovery and release calls.
- `hansa/run.py::ROUND_QUIET` to `hansa/run.py::waiting_reason`: serve health, version, locale and queue reasons.
- `hansa/run.py::key_stamp` to `hansa/run.py::check_provider`: provider checks and stale results.

Page queue text: `hansa/ui.html::waitReasons`. [Sandbox](../sandbox.md), [task outcomes](../tasks.md).
