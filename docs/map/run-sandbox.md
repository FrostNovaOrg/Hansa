# `hansa/run_sandbox.py`

## Responsibility

Build the sandbox for a worker, verifier or lane command. Probe it before starting work and record the reason a lane is held. [Run](run.md) imports the settings, tools and scripts for its launch paths and existing callers.

## Permissions

- `hansa/run_sandbox.py::lane_sandbox` builds the shared filesystem and network lists. `hansa/run_sandbox.py::sandbox_settings` supplies Claude Code and the adapters. `hansa/run_sandbox.py::srt_settings` supplies lane commands. [Run worktrees](run-worktrees.md) builds the Git write denials.
- `hansa/run_sandbox.py::worker_home_denials`, `hansa/run_sandbox.py::worker_read_denials` and `hansa/run_sandbox.py::lane_read_denials` cover the homes in `hansa/desk.py::run_homes`, desk and provider files. `hansa/run_sandbox.py::desk_fence` keeps other runs private. `hansa/run_sandbox.py::rule`, `hansa/run_sandbox.py::no_read_rules` and `hansa/run_sandbox.py::worker_file_rules` build Claude Code's tool rules.
- `hansa/run_sandbox.py::lane_allow` and `hansa/run_sandbox.py::worker_tool_args` build the tool arguments. `hansa/run_sandbox.py::worker_hooks` installs the Agent and Monitor guards from [worker support](worker-support.md). See `hansa/views.py::explain_text` for the lane explanation.

## Probes, temporary folders and commands

- `hansa/run_sandbox.py::START_RETRY` through `hansa/run_sandbox.py::srt_problem` cover the srt probe, sandbox and start holds. `hansa/run_sandbox.py::sandbox_guard` uses `hansa/run_sandbox.py::try_sandbox` and its shared cache `hansa/run_sandbox.py::SANDBOX_TRIES`. `hansa/run_sandbox.py::sandbox_held_text` explains a hold.
- `hansa/run_sandbox.py::is_local` through `hansa/run_sandbox.py::worker_hooks` cover lane settings, command environments and tools. `hansa/run_sandbox.py::base_env` selects the server variables passed to commands. `hansa/run_sandbox.py::sandbox_env` selects lane variables for the sandbox. `hansa/run_sandbox.py::KEY_VARS` names provider credentials.
- `hansa/run_sandbox.py::make_worker_tmp` creates the worker's temporary folder, pictures folder and attachment copies. `hansa/run_sandbox.py::run_tmp` creates lane-command folders. `hansa/run_sandbox.py::remove_sandbox_tmp` checks `hansa/run_sandbox.py::bench_revoke` before cleanup.
- `hansa/run_sandbox.py::SRT_OUTPUT` wraps output for lane commands. `hansa/run_sandbox.py::SCRIPT_GIT` through `hansa/run_sandbox.py::TRY_SCRIPT` build the shell scripts. `hansa/run_sandbox.py::sandbox_prelude` selects the Java and Linux preludes.

## Dependencies

[Run records](run-records.md) supplies session rows and provider config folders. [Run worktrees](run-worktrees.md) supplies Git checks, settings and paths. Lookups of desk spellings in `cli`, the desk list and recorded folders in `hansa/up.py::desks_file` and `hansa/up.py::recorded_folders` and agent definitions in `worker_agent` are local imports.

[Sandbox permissions](../sandbox.md)
