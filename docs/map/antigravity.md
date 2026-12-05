# `contrib/antigravity`, `hansa/coord_antigravity.py`, `hansa/acp_host`, `hansa/auto_approve`, `hansa/project_memory`

## Responsibility

Antigravity support covers two seats:

1. **Workers (`contrib/antigravity`)**: The optional Antigravity worker adapter on macOS (`agy -p` inside `srt` sandbox), shaped as the Codex adapter is. Choosing the adapter and its environment is [run providers](run-providers.md)'s; provider settings and set-up suggestions are [desk](desk.md)'s.
2. **Coordinator (Route 2A ACP Host)**: `hansa/coord_antigravity.py`, `hansa/acp_host`, `hansa/auto_approve`, and vendored `hansa/project_memory` run an `antigravity` provider as the desk's coordinator over `agy acp` using `agentclientprotocol/python-sdk` (Apache-2.0). It has pi-tui, Textual and plain terminal frontends, a `notify.py`-compatible inbox bridge, context lifecycle automation, and isolated `agy acp --process-per-session` helpers (`scout`, `reviewer`, `operator`).

   Auto-approval resolves `PreToolUse` and ACP permission requests with zero blocking prompts. Tier 0's safe Hansa command rules share `up.py`'s allow-list. Tier 1 caches approvals and Tier 2 uses an independent classifier, defaulting to warm `agy acp`. Classifier disablement, unavailability, or HTTP budget exhaustion produces a Tier-0-only fallback. Repeated safety denials produce per-session lockdown and one `hansa ask`. The terminal shows passive notices. `/approval` inspects recent denials, `/approve <id>` authorizes one exact retry for review, and `/autoreview [status|unlock]` reports or resets lockdown. Read-only web status shows the mode, tier counters, and lockdown state.

## Where to enter

- Worker adapter: `contrib/antigravity/shim/hansa_antigravity_shim.py::main`, `call_kind`, `run_agy`, `agy_argv`, `Events`, `run_check`, `srt_settings`, `classify`, `final_error`; `contrib/antigravity/bin/claude-or-agy`; `hansa/run_providers.py::ANTIGRAVITY_ADAPTER` and `hansa/desk.py::antigravity_suggestion`.
- Coordinator desk prep & policy: `hansa/coord_antigravity.py::prepare_antigravity_desk`, `split_card_rules`, `load_policy`, `assert_not_cross_account_root`.
- ACP Host runtime & TUI: `hansa/acp_host/runtime.py::AntigravityCoordinatorHost`, `hansa/acp_host/session_driver.py::ACPProcessDriver`, `hansa/acp_host/inbox_bridge.py::InboxBridge`, `hansa/acp_host/lifecycle.py::ContextLifecycleManager`, `hansa/acp_host/keepalive.py::CacheKeepaliveManager`, `hansa/acp_host/hook_rpc.py::HookRPCServer`, `hansa/acp_host/hook_shim.py`, `hansa/acp_host/ui_bridge.py::UIBridgeServer` & `run_pi_tui` (driving MIT `@earendil-works/pi-tui` in `hansa/acp_host/pi_tui/main.mjs`), `hansa/acp_host/tui.py::launch_tui`.
- Coordinator session resume uses ACP `list_sessions`, `load_session`, and `resume_session` through `ACPProcessDriver`. `AntigravityCoordinatorHost.list_resumable_sessions` limits discovery to this desk's recorded coordinator sessions, and `hansa/up.py::record_antigravity_conversation` records the active conversation for `hansa up`. In pi-tui, `/resume` opens the picker via the UI bridge and replays history from `init` and `session_resumed` events.
- Approval status: `hansa/acp_host/runtime.py::AntigravityCoordinatorHost.status_snapshot`, `hansa/acp_host/tui.py::_handle_slash_command`, `hansa/views.py::antigravity_status`, `hansa/ui.html::buildAntigravityCard`.
- Pseudo-subagent broker: `hansa/acp_host/helper_broker.py::HelperBroker`, `hansa/acp_host/helper_mcp.py`.
- Three-tier Auto-Approval: `hansa/auto_approve/policy.py::evaluate_tier0` & `protected_action` (hansa commands: `classify_hansa_command`, the allow-list shared with `hansa/up.py::ALLOWED_WHOLE`; the active conversation's truncated-output read: `active_output_path_ok`), `hansa/auto_approve/evidence.py::build_review_evidence`, `hansa/auto_approve/classifier.py::classify_approval`, `hansa/auto_approve/backends.py`, `hansa/auto_approve/challenges.py::ChallengeRegistry`, `hansa/auto_approve/audit.py::write_audit_record`, `hansa/auto_approve/service.py::AutoApprovalService`, `hansa/auto_approve/eval_harness.py`.
- Vendored project memory: `hansa/project_memory/project.py`, `store.py`, `trigger.py`, `prompts.py`, `agy_hook.py`, `mcp_server.py`.

## Data

- Worker adapter writes none on the desk.
- Coordinator ACP runtime writes `<desk>/.agents/{rules,memory,hooks.json}` (rules split `<24 KB` for Antigravity's cap), `<desk>/.hansa/antigravity-coordinator.json` (`0600` principal-owned policy), `<desk>/.hansa/antigravity-sessions.json`, `<desk>/.hansa/helper-usage.jsonl`, `<desk>/.hansa/approval-audit.jsonl` (`0600`, `O_NOFOLLOW`), and transient `<desk>/.hansa/coordinator-status.json`.

## Dependencies

- Worker shim imports neither hansa nor the Codex adapter.
- Coordinator ACP runtime treats `agent-client-protocol` and `textual` as optional runtime dependencies (with a stdlib CLI fallback); Claude-only Hansa desks stay zero-dependency.

## Traps

- Worker adapter has been tried on macOS only; on another system hansa reports the provider as unusable (`hansa/run_providers.py::antigravity_problem`).
- Worker adapter resume is unsupported: a `--resume` call gets an error answer.
- A fix in code the worker shim shares with the Codex shim may be needed there too ([Codex adapter](codex.md)).
- Antigravity coordinator refuses to run as `root` on another account's desk because `agy` loads workspace `.agents/hooks.json` without a `--setting-sources user` filter (`assert_not_cross_account_root`).
- Helper `agy acp` processes must carry `PROJECT_MEMORY_MODE=readonly` so `project_memory`'s `Stop` hook never hijacks helper replies.
- Coordinator cost is read from Antigravity `transcript.jsonl`, `helper-usage.jsonl`, and `approval-audit.jsonl` in [records](records.md) (`cost.py`).

## Documentation

[The Antigravity adapter's README](../../contrib/antigravity/README.md), [Antigravity](../antigravity.md), [Antigravity ACP coordinator guide](../antigravity-coordinator.md).
