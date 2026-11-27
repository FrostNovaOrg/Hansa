## `bin`
- `bin/hansa`: 24

## `contrib/antigravity`
- `contrib/antigravity/README.md`: 119
- `contrib/antigravity/bin/claude-or-agy`: 17
- `contrib/antigravity/shim/hansa_antigravity_shim.py`: 1527
- `contrib/antigravity/tests/__init__.py`: 18
- `contrib/antigravity/tests/agykit.py`: 249
- `contrib/antigravity/tests/fakes/agy`: 78
- `contrib/antigravity/tests/fakes/claude`: 8
- `contrib/antigravity/tests/fakes/srt`: 39
- `contrib/antigravity/tests/fixtures/deadline.jsonl`: 3
- `contrib/antigravity/tests/fixtures/deadline_no_error.jsonl`: 5
- `contrib/antigravity/tests/fixtures/empty_response.jsonl`: 4
- `contrib/antigravity/tests/fixtures/exit_1_after_success.jsonl`: 4
- `contrib/antigravity/tests/fixtures/not_signed_in.jsonl`: 2
- `contrib/antigravity/tests/fixtures/progress.jsonl`: 15
- `contrib/antigravity/tests/fixtures/status_error_with_response.jsonl`: 2
- `contrib/antigravity/tests/fixtures/success.jsonl`: 13
- `contrib/antigravity/tests/fixtures/thinking_inside.jsonl`: 2
- `contrib/antigravity/tests/fixtures/thinking_outside.jsonl`: 2
- `contrib/antigravity/tests/fixtures/three_messages.jsonl`: 16
- `contrib/antigravity/tests/test_calls.py`: 36
- `contrib/antigravity/tests/test_check.py`: 184
- `contrib/antigravity/tests/test_conversation.py`: 132
- `contrib/antigravity/tests/test_errors.py`: 314
- `contrib/antigravity/tests/test_final_error.py`: 172
- `contrib/antigravity/tests/test_kit.py`: 59
- `contrib/antigravity/tests/test_run.py`: 239
- `contrib/antigravity/tests/test_sandbox.py`: 200
- `contrib/antigravity/tests/test_stop.py`: 157

## `contrib/bench`
- `contrib/bench/edge.nft`: 17
- `contrib/bench/lima.yaml`: 17
- `contrib/bench/provision.sh`: 98
- `contrib/bench/sysctl.conf`: 2

## `contrib/codex`
- `contrib/codex/README.md`: 299
- `contrib/codex/bin/claude-or-codex`: 17
- `contrib/codex/codex.env.example`: 29
- `contrib/codex/dry-run.sh`: 120
- `contrib/codex/shim/hansa_codex_shim.py`: 1344
- `contrib/codex/tests/__init__.py`: 18
- `contrib/codex/tests/codexkit.py`: 156
- `contrib/codex/tests/fakes/claude`: 16
- `contrib/codex/tests/fakes/codex`: 168
- `contrib/codex/tests/fakes/srt`: 26
- `contrib/codex/tests/fixtures/all_usage.jsonl`: 4
- `contrib/codex/tests/fixtures/check_ok.jsonl`: 4
- `contrib/codex/tests/fixtures/connection_refused.jsonl`: 3
- `contrib/codex/tests/fixtures/content_filter.jsonl`: 4
- `contrib/codex/tests/fixtures/dropped_stream.jsonl`: 7
- `contrib/codex/tests/fixtures/error_code_other.jsonl`: 4
- `contrib/codex/tests/fixtures/many_items.jsonl`: 33
- `contrib/codex/tests/fixtures/many_items_long.jsonl`: 183
- `contrib/codex/tests/fixtures/model_not_found.jsonl`: 5
- `contrib/codex/tests/fixtures/model_warning.jsonl`: 5
- `contrib/codex/tests/fixtures/not_logged_in.jsonl`: 2
- `contrib/codex/tests/fixtures/out_of_credits.jsonl`: 4
- `contrib/codex/tests/fixtures/plan_upgrade.jsonl`: 4
- `contrib/codex/tests/fixtures/progress.jsonl`: 5
- `contrib/codex/tests/fixtures/progress_blank_line.jsonl`: 2
- `contrib/codex/tests/fixtures/progress_empty_message.jsonl`: 4
- `contrib/codex/tests/fixtures/refresh_token_expired.jsonl`: 4
- `contrib/codex/tests/fixtures/refresh_token_used.jsonl`: 4
- `contrib/codex/tests/fixtures/retries_only.jsonl`: 4
- `contrib/codex/tests/fixtures/retries_then_limit.jsonl`: 6
- `contrib/codex/tests/fixtures/safety_bio.jsonl`: 4
- `contrib/codex/tests/fixtures/safety_code_bio_policy.jsonl`: 5
- `contrib/codex/tests/fixtures/safety_code_invalid_prompt.jsonl`: 5
- `contrib/codex/tests/fixtures/safety_code_misalignment_policy_violation.jsonl`: 5
- `contrib/codex/tests/fixtures/safety_code_retried.jsonl`: 6
- `contrib/codex/tests/fixtures/safety_code_task_complete.jsonl`: 5
- `contrib/codex/tests/fixtures/safety_cyber.jsonl`: 5
- `contrib/codex/tests/fixtures/safety_misalignment.jsonl`: 5
- `contrib/codex/tests/fixtures/safety_rerouted.jsonl`: 7
- `contrib/codex/tests/fixtures/safety_retried.jsonl`: 7
- `contrib/codex/tests/fixtures/safety_usage_policy.jsonl`: 5
- `contrib/codex/tests/fixtures/server_error.jsonl`: 3
- `contrib/codex/tests/fixtures/strict_config.jsonl`: 2
- `contrib/codex/tests/fixtures/success.jsonl`: 11
- `contrib/codex/tests/fixtures/unauthorized.jsonl`: 4
- `contrib/codex/tests/fixtures/unknown_feature.jsonl`: 2
- `contrib/codex/tests/fixtures/usage_limit.jsonl`: 4
- `contrib/codex/tests/fixtures/usage_limit_no_time.jsonl`: 3
- `contrib/codex/tests/fixtures/workspace_routing_discovery_failed.jsonl`: 14
- `contrib/codex/tests/test_ca.py`: 66
- `contrib/codex/tests/test_check.py`: 365
- `contrib/codex/tests/test_codex_forms.py`: 271
- `contrib/codex/tests/test_codex_run.py`: 104
- `contrib/codex/tests/test_command_env.py`: 29
- `contrib/codex/tests/test_dry_run.py`: 42
- `contrib/codex/tests/test_errors.py`: 371
- `contrib/codex/tests/test_home_scope.py`: 90
- `contrib/codex/tests/test_killed.py`: 86
- `contrib/codex/tests/test_kit.py`: 59
- `contrib/codex/tests/test_output.py`: 82
- `contrib/codex/tests/test_packages.py`: 238
- `contrib/codex/tests/test_parallel.py`: 153
- `contrib/codex/tests/test_passthrough.py`: 99
- `contrib/codex/tests/test_processes.py`: 100
- `contrib/codex/tests/test_progress.py`: 91
- `contrib/codex/tests/test_safety.py`: 136
- `contrib/codex/tests/test_sandbox.py`: 453
- `contrib/codex/tests/test_settings.py`: 168
- `contrib/codex/tests/test_stopped.py`: 146
- `contrib/codex/tests/test_switch.py`: 84
- `contrib/codex/tests/test_web.py`: 84
- `contrib/codex/tests/test_zsh.py`: 88

## `contrib/projectmap`
- `contrib/projectmap/README.md`: 13
- `contrib/projectmap/check_map.py`: 369
- `contrib/projectmap/list_files.py`: 89
- `contrib/projectmap/templates/MAP.md`: 19
- `contrib/projectmap/templates/card.md`: 27
- `contrib/projectmap/templates/project-map.json`: 7
- `contrib/projectmap/templates/sentences.md`: 15
- `contrib/projectmap/tests/__init__.py`: 10
- `contrib/projectmap/tests/test_projectmap.py`: 290

## `hansa/__init__.py`
- `hansa/__init__.py`: 124

## `hansa/__main__.py`
- `hansa/__main__.py`: 5

## `hansa/account.py`
- `hansa/account.py`: 159

## `hansa/aes.py`
- `hansa/aes.py`: 68

## `hansa/after.py`
- `hansa/after.py`: 122

## `hansa/agents`
- `hansa/agents/operator.md`: 16
- `hansa/agents/reviewer.md`: 26
- `hansa/agents/scout.md`: 26

## `hansa/alert.py`
- `hansa/alert.py`: 1479

## `hansa/alert_bark.py`
- `hansa/alert_bark.py`: 280

## `hansa/alert_chat.py`
- `hansa/alert_chat.py`: 223

## `hansa/alert_http.py`
- `hansa/alert_http.py`: 339

## `hansa/alert_phone.py`
- `hansa/alert_phone.py`: 244

## `hansa/alert_push.py`
- `hansa/alert_push.py`: 555

## `hansa/alert_services.py`
- `hansa/alert_services.py`: 135

## `hansa/attach.py`
- `hansa/attach.py`: 133

## `hansa/bench`
- `hansa/bench/archive.py`: 224
- `hansa/bench/broker.py`: 277
- `hansa/bench/channel.py`: 218
- `hansa/bench/guest.py`: 191
- `hansa/bench/image.py`: 156
- `hansa/bench/manage.py`: 251
- `hansa/bench/probes.py`: 238
- `hansa/bench/selftest.py`: 264
- `hansa/bench/snapshot.py`: 126
- `hansa/bench/vm.py`: 228

## `hansa/card.md`
- `hansa/card.md`: 384

## `hansa/changelog.py`
- `hansa/changelog.py`: 112

## `hansa/cli.py`
- `hansa/cli.py`: 5064

## `hansa/cost.py`
- `hansa/cost.py`: 614

## `hansa/desk.py`
- `hansa/desk.py`: 4669

## `hansa/disk.py`
- `hansa/disk.py`: 493

## `hansa/doctor.py`
- `hansa/doctor.py`: 281

## `hansa/example`
- `hansa/example/__init__.py`: 143
- `hansa/example/first-task.md`: 1
- `hansa/example/sample_receipt.py`: 28
- `hansa/example/sample_receipt.txt`: 3
- `hansa/example/sample_test_receipt.py`: 30

## `hansa/gaps.py`
- `hansa/gaps.py`: 176

## `hansa/goals.py`
- `hansa/goals.py`: 516

## `hansa/helper_bash.py`
- `hansa/helper_bash.py`: 81

## `hansa/helper_spawn.py`
- `hansa/helper_spawn.py`: 24

## `hansa/history.py`
- `hansa/history.py`: 219

## `hansa/memory.py`
- `hansa/memory.py`: 147

## `hansa/menu.py`
- `hansa/menu.py`: 409

## `hansa/mod`
- `hansa/mod/hooks/hooks.json`: 3
- `hansa/mod/hooks/register.js`: 423
- `hansa/mod/tests/register.test.ts`: 1135

## `hansa/no-signature`
- `hansa/no-signature`: 5

## `hansa/notes.py`
- `hansa/notes.py`: 332

## `hansa/notify.py`
- `hansa/notify.py`: 1723

## `hansa/outside.py`
- `hansa/outside.py`: 331

## `hansa/page_messages.py`
- `hansa/page_messages.py`: 255

## `hansa/pictures.py`
- `hansa/pictures.py`: 365

## `hansa/plugin.py`
- `hansa/plugin.py`: 566

## `hansa/project_files.py`
- `hansa/project_files.py`: 209

## `hansa/release.py`
- `hansa/release.py`: 2648

## `hansa/rests.py`
- `hansa/rests.py`: 172

## `hansa/run.py`
- `hansa/run.py`: 9845

## `hansa/srt_output.py`
- `hansa/srt_output.py`: 98

## `hansa/states.py`
- `hansa/states.py`: 66

## `hansa/ui.html`
- `hansa/ui.html`: 4282

## `hansa/up.py`
- `hansa/up.py`: 1973

## `hansa/views.py`
- `hansa/views.py`: 3110

## `hansa/web.py`
- `hansa/web.py`: 517

## `hansa/worker_agent.py`
- `hansa/worker_agent.py`: 157

## `hansa/worker_monitor.py`
- `hansa/worker_monitor.py`: 19

## `install.sh`
- `install.sh`: 116

## `tests`
- `tests/bench/test_1.py`: 294
- `tests/bench/test_10.py`: 206
- `tests/bench/test_11.py`: 480
- `tests/bench/test_2.py`: 200
- `tests/bench/test_3.py`: 204
- `tests/bench/test_4.py`: 179
- `tests/bench/test_5.py`: 238
- `tests/bench/test_6.py`: 274
- `tests/bench/test_7.py`: 573
- `tests/bench/test_8.py`: 623
- `tests/bench/test_9.py`: 514
- `tests/desk_case.py`: 8824
- `tests/fakehome/sitecustomize.py`: 23
- `tests/git_env.py`: 26
- `tests/kit.py`: 1247
- `tests/linux_sandbox_probe.sh`: 42
- `tests/run_parallel.py`: 454
- `tests/test_alerts.py`: 3634
- `tests/test_antigravity.py`: 600
- `tests/test_antigravity_adapter.py`: 327
- `tests/test_antigravity_page.py`: 464
- `tests/test_attachments.py`: 254
- `tests/test_changelog.py`: 339
- `tests/test_codex.py`: 1720
- `tests/test_cost.py`: 1531
- `tests/test_docs.py`: 882
- `tests/test_doctor.py`: 748
- `tests/test_forbidden_words.py`: 3159
- `tests/test_goals.py`: 1138
- `tests/test_hansa.py`: 18571
- `tests/test_install.py`: 450
- `tests/test_lanes.py`: 1755
- `tests/test_menu.py`: 973
- `tests/test_merge.py`: 3684
- `tests/test_mod.py`: 203
- `tests/test_notes.py`: 1258
- `tests/test_notify.py`: 4726
- `tests/test_page.py`: 2882
- `tests/test_pictures.py`: 1134
- `tests/test_providers.py`: 6057
- `tests/test_push_services.py`: 1513
- `tests/test_release.py`: 5782
- `tests/test_sandbox.py`: 4960
- `tests/test_server.py`: 2049
- `tests/test_settings_history.py`: 993
- `tests/test_verify.py`: 3049
