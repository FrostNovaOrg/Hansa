# `hansa/run_processes.py`

## Responsibility

Identify processes across server restarts, stop work a run left behind, record Linux memory kills and report whether the server is answering and finishing rounds. [Run](run.md) re-exports these names.

## Process identity and cleanup

- `hansa/run_processes.py::proc_start` reads the process start used to detect a reused pid. `hansa/run_processes.py::pids_with_arg` finds a launch word and `hansa/run_processes.py::leader` picks its process group leader. Linux reads procfs. On macOS, the kernel queries start at `hansa/run_processes.py::_CTL_KERN`.
- `hansa/run_processes.py::record_run` saves descendants and group starts on the task. `hansa/run_processes.py::task_processes` looks for run markers and folders. `hansa/run_processes.py::group_members` identifies live members of a process group.
- `hansa/run_processes.py::stop` stops a launched group. `hansa/run_processes.py::recording_start` stops the group if its pid cannot be saved. `hansa/run_processes.py::sweep` cleans up leftovers and redacts their arguments before recording them on the task and in the event log.
- `hansa/run_processes.py::with_oom_score` sets a child's OOM score on Linux. `hansa/run_processes.py::oom_begin` and `hansa/run_processes.py::oom_result` compare the system's kill count across a run.

## Server liveness

- `hansa/run_processes.py::beat` records round progress and `hansa/run_processes.py::pulse` records that the server process answers. `hansa/run_processes.py::server_state` reads both records and the lock held by `hansa/cli.py::hold_server_lock`. `hansa/run_processes.py::ROUND_QUIET` and `hansa/run_processes.py::STUCK_AFTER` set the thresholds for a busy or stuck server.
- `hansa/run_processes.py::serve_step` collects write errors and broken task records for a server round in `hansa/run_processes.py::SERVE_ERRORS`.
