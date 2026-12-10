## `bin`
- `bin/hansa`

## `contrib/antigravity`
- `contrib/antigravity/README.md`
- `contrib/antigravity/bin/claude-or-agy`
- `contrib/antigravity/shim/hansa_antigravity_shim.py`
- `contrib/antigravity/tests/__init__.py`
- `contrib/antigravity/tests/agykit.py`
- `contrib/antigravity/tests/fakes/agy`
- `contrib/antigravity/tests/fakes/claude`
- `contrib/antigravity/tests/fakes/srt`
- `contrib/antigravity/tests/fixtures/deadline.jsonl`
- `contrib/antigravity/tests/fixtures/deadline_no_error.jsonl`
- `contrib/antigravity/tests/fixtures/empty_response.jsonl`
- `contrib/antigravity/tests/fixtures/exit_1_after_success.jsonl`
- `contrib/antigravity/tests/fixtures/not_signed_in.jsonl`
- `contrib/antigravity/tests/fixtures/progress.jsonl`
- `contrib/antigravity/tests/fixtures/status_error_with_response.jsonl`
- `contrib/antigravity/tests/fixtures/success.jsonl`
- `contrib/antigravity/tests/fixtures/thinking_inside.jsonl`
- `contrib/antigravity/tests/fixtures/thinking_outside.jsonl`
- `contrib/antigravity/tests/fixtures/three_messages.jsonl`
- `contrib/antigravity/tests/test_calls.py`
- `contrib/antigravity/tests/test_check.py`
- `contrib/antigravity/tests/test_conversation.py`
- `contrib/antigravity/tests/test_errors.py`
- `contrib/antigravity/tests/test_final_error.py`
- `contrib/antigravity/tests/test_kit.py`
- `contrib/antigravity/tests/test_run.py`
- `contrib/antigravity/tests/test_sandbox.py`
- `contrib/antigravity/tests/test_stop.py`

## `contrib/bench`
- `contrib/bench/edge.nft`
- `contrib/bench/lima.yaml`
- `contrib/bench/provision.sh`
- `contrib/bench/sysctl.conf`

## `contrib/codex`
- `contrib/codex/README.md`
- `contrib/codex/bin/claude-or-codex`
- `contrib/codex/codex.env.example`
- `contrib/codex/dry-run.sh`
- `contrib/codex/shim/hansa_codex_shim.py`
- `contrib/codex/tests/__init__.py`
- `contrib/codex/tests/codexkit.py`
- `contrib/codex/tests/fakes/claude`
- `contrib/codex/tests/fakes/codex`
- `contrib/codex/tests/fakes/srt`
- `contrib/codex/tests/fixtures/all_usage.jsonl`
- `contrib/codex/tests/fixtures/check_ok.jsonl`
- `contrib/codex/tests/fixtures/connection_refused.jsonl`
- `contrib/codex/tests/fixtures/content_filter.jsonl`
- `contrib/codex/tests/fixtures/dropped_stream.jsonl`
- `contrib/codex/tests/fixtures/error_code_other.jsonl`
- `contrib/codex/tests/fixtures/many_items.jsonl`
- `contrib/codex/tests/fixtures/many_items_long.jsonl`
- `contrib/codex/tests/fixtures/model_not_found.jsonl`
- `contrib/codex/tests/fixtures/model_warning.jsonl`
- `contrib/codex/tests/fixtures/not_logged_in.jsonl`
- `contrib/codex/tests/fixtures/out_of_credits.jsonl`
- `contrib/codex/tests/fixtures/plan_upgrade.jsonl`
- `contrib/codex/tests/fixtures/progress.jsonl`
- `contrib/codex/tests/fixtures/progress_blank_line.jsonl`
- `contrib/codex/tests/fixtures/progress_empty_message.jsonl`
- `contrib/codex/tests/fixtures/refresh_token_expired.jsonl`
- `contrib/codex/tests/fixtures/refresh_token_used.jsonl`
- `contrib/codex/tests/fixtures/retries_only.jsonl`
- `contrib/codex/tests/fixtures/retries_then_limit.jsonl`
- `contrib/codex/tests/fixtures/safety_bio.jsonl`
- `contrib/codex/tests/fixtures/safety_code_bio_policy.jsonl`
- `contrib/codex/tests/fixtures/safety_code_invalid_prompt.jsonl`
- `contrib/codex/tests/fixtures/safety_code_misalignment_policy_violation.jsonl`
- `contrib/codex/tests/fixtures/safety_code_retried.jsonl`
- `contrib/codex/tests/fixtures/safety_code_task_complete.jsonl`
- `contrib/codex/tests/fixtures/safety_cyber.jsonl`
- `contrib/codex/tests/fixtures/safety_misalignment.jsonl`
- `contrib/codex/tests/fixtures/safety_rerouted.jsonl`
- `contrib/codex/tests/fixtures/safety_retried.jsonl`
- `contrib/codex/tests/fixtures/safety_usage_policy.jsonl`
- `contrib/codex/tests/fixtures/server_error.jsonl`
- `contrib/codex/tests/fixtures/strict_config.jsonl`
- `contrib/codex/tests/fixtures/success.jsonl`
- `contrib/codex/tests/fixtures/unauthorized.jsonl`
- `contrib/codex/tests/fixtures/unknown_feature.jsonl`
- `contrib/codex/tests/fixtures/usage_limit.jsonl`
- `contrib/codex/tests/fixtures/usage_limit_no_time.jsonl`
- `contrib/codex/tests/fixtures/workspace_routing_discovery_failed.jsonl`
- `contrib/codex/tests/test_ca.py`
- `contrib/codex/tests/test_check.py`
- `contrib/codex/tests/test_codex_forms.py`
- `contrib/codex/tests/test_codex_run.py`
- `contrib/codex/tests/test_command_env.py`
- `contrib/codex/tests/test_dry_run.py`
- `contrib/codex/tests/test_errors.py`
- `contrib/codex/tests/test_home_scope.py`
- `contrib/codex/tests/test_killed.py`
- `contrib/codex/tests/test_kit.py`
- `contrib/codex/tests/test_output.py`
- `contrib/codex/tests/test_packages.py`
- `contrib/codex/tests/test_parallel.py`
- `contrib/codex/tests/test_passthrough.py`
- `contrib/codex/tests/test_processes.py`
- `contrib/codex/tests/test_progress.py`
- `contrib/codex/tests/test_safety.py`
- `contrib/codex/tests/test_sandbox.py`
- `contrib/codex/tests/test_settings.py`
- `contrib/codex/tests/test_stopped.py`
- `contrib/codex/tests/test_switch.py`
- `contrib/codex/tests/test_web.py`
- `contrib/codex/tests/test_zsh.py`

## `contrib/projectmap`
- `contrib/projectmap/README.md`
- `contrib/projectmap/check_map.py`
- `contrib/projectmap/list_files.py`
- `contrib/projectmap/templates/MAP.md`
- `contrib/projectmap/templates/card.md`
- `contrib/projectmap/templates/project-map.json`
- `contrib/projectmap/templates/sentences.md`
- `contrib/projectmap/tests/__init__.py`
- `contrib/projectmap/tests/test_projectmap.py`

## `hansa/__init__.py`
- `hansa/__init__.py`

## `hansa/__main__.py`
- `hansa/__main__.py`

## `hansa/account.py`
- `hansa/account.py`

## `hansa/acp_host`
- `hansa/acp_host/__init__.py`
- `hansa/acp_host/agy_transcript.py`
- `hansa/acp_host/asyncio_compat.py`
- `hansa/acp_host/handoff.py`
- `hansa/acp_host/helper_broker.py`
- `hansa/acp_host/helper_mcp.py`
- `hansa/acp_host/hook_rpc.py`
- `hansa/acp_host/hook_shim.py`
- `hansa/acp_host/inbox_bridge.py`
- `hansa/acp_host/keepalive.py`
- `hansa/acp_host/lifecycle.py`
- `hansa/acp_host/pi_tui/main.mjs`
- `hansa/acp_host/pi_tui/package-lock.json`
- `hansa/acp_host/pi_tui/package.json`
- `hansa/acp_host/runtime.py`
- `hansa/acp_host/session_driver.py`
- `hansa/acp_host/tui.py`
- `hansa/acp_host/ui_bridge.py`

## `hansa/aes.py`
- `hansa/aes.py`

## `hansa/after.py`
- `hansa/after.py`

## `hansa/agents`
- `hansa/agents/operator.md`
- `hansa/agents/reviewer.md`
- `hansa/agents/scout.md`

## `hansa/alert.py`
- `hansa/alert.py`

## `hansa/alert_bark.py`
- `hansa/alert_bark.py`

## `hansa/alert_chat.py`
- `hansa/alert_chat.py`

## `hansa/alert_http.py`
- `hansa/alert_http.py`

## `hansa/alert_phone.py`
- `hansa/alert_phone.py`

## `hansa/alert_push.py`
- `hansa/alert_push.py`

## `hansa/alert_services.py`
- `hansa/alert_services.py`

## `hansa/attach.py`
- `hansa/attach.py`

## `hansa/auto_approve`
- `hansa/auto_approve/__init__.py`
- `hansa/auto_approve/audit.py`
- `hansa/auto_approve/backends.py`
- `hansa/auto_approve/challenges.py`
- `hansa/auto_approve/classifier.py`
- `hansa/auto_approve/eval_harness.py`
- `hansa/auto_approve/evidence.py`
- `hansa/auto_approve/policy.py`
- `hansa/auto_approve/service.py`

## `hansa/bench`
- `hansa/bench/archive.py`
- `hansa/bench/broker.py`
- `hansa/bench/channel.py`
- `hansa/bench/guest.py`
- `hansa/bench/image.py`
- `hansa/bench/manage.py`
- `hansa/bench/probes.py`
- `hansa/bench/selftest.py`
- `hansa/bench/snapshot.py`
- `hansa/bench/vm.py`

## `hansa/card.md`
- `hansa/card.md`

## `hansa/changelog.py`
- `hansa/changelog.py`

## `hansa/cli.py`
- `hansa/cli.py`

## `hansa/coord_antigravity.py`
- `hansa/coord_antigravity.py`

## `hansa/cost.py`
- `hansa/cost.py`

## `hansa/desk.py`
- `hansa/desk.py`

## `hansa/disk.py`
- `hansa/disk.py`

## `hansa/doctor.py`
- `hansa/doctor.py`

## `hansa/example`
- `hansa/example/__init__.py`
- `hansa/example/first-task.md`
- `hansa/example/sample_receipt.py`
- `hansa/example/sample_receipt.txt`
- `hansa/example/sample_test_receipt.py`

## `hansa/gaps.py`
- `hansa/gaps.py`

## `hansa/goals.py`
- `hansa/goals.py`

## `hansa/helper_bash.py`
- `hansa/helper_bash.py`

## `hansa/helper_spawn.py`
- `hansa/helper_spawn.py`

## `hansa/history.py`
- `hansa/history.py`

## `hansa/memory.py`
- `hansa/memory.py`

## `hansa/menu.py`
- `hansa/menu.py`

## `hansa/mod`
- `hansa/mod/hooks/hooks.json`
- `hansa/mod/hooks/register.js`
- `hansa/mod/tests/register.test.ts`

## `hansa/no-signature`
- `hansa/no-signature`

## `hansa/notes.py`
- `hansa/notes.py`

## `hansa/notify.py`
- `hansa/notify.py`

## `hansa/outside.py`
- `hansa/outside.py`

## `hansa/page_messages.py`
- `hansa/page_messages.py`

## `hansa/pictures.py`
- `hansa/pictures.py`

## `hansa/plugin.py`
- `hansa/plugin.py`

## `hansa/price_catalog.py`
- `hansa/price_catalog.py`

## `hansa/project_files.py`
- `hansa/project_files.py`

## `hansa/project_memory`
- `hansa/project_memory/__init__.py`
- `hansa/project_memory/agy_hook.py`
- `hansa/project_memory/mcp_server.py`
- `hansa/project_memory/project.py`
- `hansa/project_memory/prompts.py`
- `hansa/project_memory/store.py`
- `hansa/project_memory/trigger.py`

## `hansa/release.py`
- `hansa/release.py`

## `hansa/rests.py`
- `hansa/rests.py`

## `hansa/run.py`
- `hansa/run.py`

## `hansa/run_checks.py`
- `hansa/run_checks.py`

## `hansa/run_processes.py`
- `hansa/run_processes.py`

## `hansa/run_providers.py`
- `hansa/run_providers.py`

## `hansa/run_records.py`
- `hansa/run_records.py`

## `hansa/run_results.py`
- `hansa/run_results.py`

## `hansa/run_sandbox.py`
- `hansa/run_sandbox.py`

## `hansa/run_workers.py`
- `hansa/run_workers.py`

## `hansa/run_worktrees.py`
- `hansa/run_worktrees.py`

## `hansa/srt_output.py`
- `hansa/srt_output.py`

## `hansa/states.py`
- `hansa/states.py`

## `hansa/ui.html`
- `hansa/ui.html`

## `hansa/up.py`
- `hansa/up.py`

## `hansa/views.py`
- `hansa/views.py`

## `hansa/web.py`
- `hansa/web.py`

## `hansa/worker_agent.py`
- `hansa/worker_agent.py`

## `hansa/worker_monitor.py`
- `hansa/worker_monitor.py`

## `install.sh`
- `install.sh`

## `tests`
- `tests/bench/test_1.py`
- `tests/bench/test_10.py`
- `tests/bench/test_11.py`
- `tests/bench/test_2.py`
- `tests/bench/test_3.py`
- `tests/bench/test_4.py`
- `tests/bench/test_5.py`
- `tests/bench/test_6.py`
- `tests/bench/test_7.py`
- `tests/bench/test_8.py`
- `tests/bench/test_9.py`
- `tests/desk_case.py`
- `tests/fakehome/sitecustomize.py`
- `tests/git_env.py`
- `tests/kit.py`
- `tests/linux_sandbox_probe.sh`
- `tests/pi_tui_render.mjs`
- `tests/pi_tui_resume.mjs`
- `tests/run_parallel.py`
- `tests/test_acp_host.py`
- `tests/test_alerts.py`
- `tests/test_antigravity.py`
- `tests/test_antigravity_adapter.py`
- `tests/test_antigravity_e2e.py`
- `tests/test_antigravity_page.py`
- `tests/test_attachments.py`
- `tests/test_auto_approve.py`
- `tests/test_changelog.py`
- `tests/test_codex.py`
- `tests/test_coord_antigravity.py`
- `tests/test_coord_antigravity_acp.py`
- `tests/test_cost.py`
- `tests/test_docs.py`
- `tests/test_doctor.py`
- `tests/test_forbidden_words.py`
- `tests/test_goals.py`
- `tests/test_hansa.py`
- `tests/test_helper_broker.py`
- `tests/test_install.py`
- `tests/test_keepalive.py`
- `tests/test_lanes.py`
- `tests/test_menu.py`
- `tests/test_merge.py`
- `tests/test_mod.py`
- `tests/test_notes.py`
- `tests/test_notify.py`
- `tests/test_page.py`
- `tests/test_pictures.py`
- `tests/test_price_catalog.py`
- `tests/test_project_memory.py`
- `tests/test_providers.py`
- `tests/test_push_services.py`
- `tests/test_release.py`
- `tests/test_sandbox.py`
- `tests/test_server.py`
- `tests/test_settings_history.py`
- `tests/test_verify.py`
- `tests/test_web_ux.py`
