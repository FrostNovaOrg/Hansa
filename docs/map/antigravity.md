# `contrib/antigravity`, `hansa/coord_antigravity.py`, `hansa/acp_host`, `hansa/auto_approve`, `hansa/project_memory`

## Responsibility

The coordinator opens in **pi-tui** on an interactive terminal, with Textual and plain CLI fallbacks. The Python host runs the coordinator over `agy acp` and manages its inbox, context, approvals, and isolated `agy acp --process-per-session` helpers (scout, reviewer, operator).

The macOS worker adapter runs `agy -p` inside `srt`. Adapter selection and environment belong to [run providers](run-providers.md), provider configuration to [desk](desk.md).

## Where to enter

- `hansa/coord_antigravity.py` prepares the desk and loads principal policy. In `hansa/acp_host/`, `runtime.py::AntigravityCoordinatorHost` owns the session, `session_driver.py::ACPProcessDriver` speaks ACP, and `tui.py::launch_tui` selects the terminal frontend. Context rotation and keepalive live in `lifecycle.py` and `keepalive.py`.
- The agent-facing `hook_rpc.py::HookRPCServer` serves `hook_shim.py` with `pre_tool_use` policy decisions and `pre_invocation` mid-turn steering. Its only other event, `helper_call`, dispatches to `helper_broker.py::HelperBroker` and needs a per-launch token only the `helper_mcp.py` proxy gets (`HANSA_HELPER_RPC_TOKEN`).
- Principal input and host events use a separate NDJSON Unix socket. In `ui_bridge.py`, `run_pi_tui` starts `pi_tui/main.mjs` with `--token-file`. The frontend reads its per-launch UI Bridge token from the 0600 file, unlinks it, and authenticates in the first frame. `UIBridgeServer` verifies the peer UID matches the host account and rejects unverifiable peers. A lock admits one authenticated client at a time. The host starts ACP after the frontend connects.
- The bridge runs ordinary slash commands one at a time in bounded background tasks. The socket reader can still dispatch cancel and quit during a long command. Principal commands such as `/approve` reach the host through `tui.py::_handle_slash_command`.
- `inbox_bridge.py::InboxBridge` receives desk notifications. Hook RPC, inbox and UI sockets use the desk’s private `.hansa/` when the path fits. For long paths, `notify.private_socket_dir` finds an owner-verified 0700 directory for a compact name built from the socket kind, desk hash and PID. The limit applies to the whole path in UTF-8 bytes.
- `AntigravityCoordinatorHost.list_resumable_sessions` limits discovery to recorded coordinator sessions for this desk. `ACPProcessDriver` lists, loads and resumes sessions. The pi-tui `/resume` picker replays history from `init` and `session_resumed`. `up.py::record_antigravity_conversation` records the session for `hansa up`.
- `hansa/acp_host/handoff.py::build_session_handoff` reads a bounded tail of the local transcript and adds redacted live desk records. The runtime sends it as an untrusted turn after a failed startup or cross-account resume, or on `/handoff`. The bridge forwards `session_handoff` to pi-tui for a labeled recap.
- `hansa/auto_approve/service.py::AutoApprovalService` handles hooks and ACP permissions. Tier 0 in `policy.py` shares Hansa command rules with `up.py`. Tier 1 caches approvals. Tier 2 uses an independent classifier (warm `agy acp` by default). Classifier or budget fallback leaves Tier 0 available. Repeated denials trigger session lockdown and one `hansa ask`. The terminal shows notices, `/approval`, `/approve <id>` one-retry grants, and `/autoreview`. Web status flows from `status_snapshot` through `views.py::antigravity_status` to `ui.html::buildAntigravityCard`.
- For approval policy changes, start at `evaluate_tier0` and `protected_action` in `policy.py`. `evidence.py::build_review_evidence` supplies `classifier.py::classify_approval`, `challenges.py::ChallengeRegistry` tracks grants, and `audit.py::write_audit_record` records decisions. Exercise policy cases with `eval_harness.py`.
- Hansa's project-memory engine uses `hansa/project_memory/agy_hook.py` and `mcp_server.py`. The worker adapter enters via `contrib/antigravity/bin/claude-or-agy` and `contrib/antigravity/shim/hansa_antigravity_shim.py::main`. See `hansa/run_providers.py::ANTIGRAVITY_ADAPTER` and `hansa/desk.py::antigravity_suggestion` for its wiring.

## Data

The host writes rules (split below 24 KB), memory and `hooks.json` under `<desk>/.agents/`. In `<desk>/.hansa/` it keeps principal policy in `antigravity-coordinator.json` (0600), the registry in `antigravity-sessions.json`, `helper-usage.jsonl`, `approval-audit.jsonl` (0600, `O_NOFOLLOW`), and transient `coordinator-status.json`. The registry identifies external Antigravity transcripts. Coordinator cost combines transcript usage with the helper and approval logs. See [records](records.md).

## Dependencies

- From the checkout, run `uv venv --seed --python 3.13 .venv` and `.venv/bin/pip install -r requirements-antigravity.txt`. All coordinator frontends use the Python ACP SDK. Textual is optional.
- pi-tui needs Node 22.19.0 or newer. Run `npm ci` in `hansa/acp_host/pi_tui/` to install from `package-lock.json`. Leave `HANSA_ANTIGRAVITY_UI` unset for automatic fallback. Set it to `pi-tui` (or `pi`) to require pi-tui, `textual` to prefer Textual, or `plain` for the CLI. `--plain` takes precedence.
- The worker shim imports neither Hansa nor the Codex adapter.

## Traps

- The worker adapter requires macOS and rejects `--resume`. Changes shared with its [Codex counterpart](codex.md) may need to land in both shims.
- `assert_not_cross_account_root` refuses root on another account’s desk because `agy` loads workspace `.agents/hooks.json`.
- Helpers need `PROJECT_MEMORY_MODE=readonly` so the project memory `Stop` hook leaves their replies alone.
- A Tier-0 deny without `Tier0Verdict.challengeable` is the hard floor: `_principal_grant_approval` never lifts it.

## Documentation

[Worker adapter README](../../contrib/antigravity/README.md), [Antigravity](../antigravity.md), [Antigravity ACP coordinator guide](../antigravity-coordinator.md).
