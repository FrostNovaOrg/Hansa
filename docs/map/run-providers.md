# `hansa/run_providers.py`

## Responsibility

Choose a provider's program and environment, interpret its failures, manage rests and checks, and explain why queued work waits. The [dispatcher](run.md) schedules automatic checks and re-exports the provider names.

## Environments and adapters

- `hansa/run_providers.py::provider_env` builds the environment for a run, a check or the coordinator, using `hansa/run_providers.py::PROVIDER_VARS` and the provider's own key or login. `hansa/run_providers.py::isolated` builds the Claude Code isolation arguments.
- `hansa/run_providers.py::adapter_problem` checks the installation and rechecks the sign-in folder against the server's current `HOME`.
- `hansa/run_providers.py::CODEX_ADAPTER`, `hansa/run_providers.py::ANTIGRAVITY_ADAPTER` and `hansa/run_providers.py::ADAPTERS` connect each kind to its program, installation check, read policy, environment and sign-in command. `hansa/run_providers.py::provider_program` selects the executable. `hansa/run_providers.py::antigravity_problem` checks the host platform and installation. `hansa/run_providers.py::codex_read_policy` and `hansa/run_providers.py::antigravity_read_policy` supply the adapter's read restrictions.

## Failures, rests and availability

- `hansa/run_providers.py::CREDIT` through `hansa/run_providers.py::SAFETY_400` include failure wordings, status sets, environment variables, retry limits and reset patterns. `hansa/run_providers.py::run_diagnostic` through `hansa/run_providers.py::network_reason` read provider errors and safety stops.
- `hansa/run_providers.py::run_output_hidden` tells readers to hide a run's output as soon as the provider records a safety stop and after hansa sets the result aside.
- `hansa/run_providers.py::_zone` and `hansa/run_providers.py::reset_time` read when a limit resets. `hansa/run_providers.py::rest_provider` applies the rest, using `hansa/run_providers.py::KEY_REST_MINUTES` for rejected credentials. `hansa/run_providers.py::provider_credit_notice` and `hansa/run_providers.py::provider_rest_news` supply its notices.
- `hansa/run_providers.py::provider_problem` explains availability. `hansa/run_providers.py::unreachable_text` and `hansa/run_providers.py::quota_probe_text` describe outage and usage-limit checks. `hansa/run_providers.py::key_stamp` through `hansa/run_providers.py::check_provider` cover probes, recording the answer and rejecting stale results.
- `hansa/run_providers.py::disk_short` through `hansa/run_providers.py::waiting_reason` explain queue waits. `hansa/run_providers.py::waiting_detail` returns the codes and values shown by the page's `hansa/ui.html::waitReasons`.

## Dependencies

[Desk](desk.md) supplies settings, keys and provider state. [Rests](records.md) shares rests between desks. [Run records](run-records.md) locates provider config folders. [Run sandbox](run-sandbox.md) and [run worktrees](run-worktrees.md) supply read restrictions and path spellings. Queue explanations use [server liveness](run-processes.md), [lane occupancy](run-checks.md) and [resource holds](resources.md).
