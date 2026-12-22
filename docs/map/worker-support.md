# `hansa/worker_agent.py`, `hansa/worker_monitor.py`, `hansa/project_files.py`, `hansa/srt_output.py`, `hansa/pictures.py`, `hansa/attach.py`

## Responsibility

The small pieces used by [run](run.md), [run sandbox](run-sandbox.md), [run workers](run-workers.md) and [run results](run-results.md). `hansa/worker_agent.py` and `hansa/worker_monitor.py` are hooks Claude Code runs inside a worker: only a plain local subagent may start, and a Monitor call must give a non-empty shell command with no fields beyond the command, its description, time limit and persistence. `hansa/project_files.py` puts the project's agent settings (`.claude`, `.codex`, `.agents`, `.mcp.json`, at any depth) back to the start commit's before a run. `hansa/srt_output.py` gives a command inside the sandbox runtime blocking output pipes of its own. `hansa/pictures.py` keeps the pictures a worker or verifier left for the principal. `hansa/attach.py` checks and copies a task's attachments before it is queued. It also checks which files workers may read when the [test bench](bench.md) scans a worktree. [Run sandbox](run-sandbox.md) sets the sandbox lists and worker hooks. The coordinator's helpers' hooks are [helpers](helpers.md)'.

## Where to enter

- `hansa/worker_agent.py::main`, `hansa/worker_agent.py::PLAIN` and `hansa/worker_agent.py::PLAIN_DEFINITION`: the Agent call's allowed fields and an agent definition's allowed keys; `hansa/worker_agent.py::reaching` for the definitions that reach further.
- `hansa/worker_monitor.py::main`: the allowed Monitor call's fields; the command itself is left to Claude Code's permission check and sandbox.
- `hansa/project_files.py::settle` and `hansa/project_files.py::NAMES`: putting the project's settings back; `hansa/run_worktrees.py::clear_project_files` calls it.
- `hansa/srt_output.py::protected`: the wrapper a sandboxed command is started through.
- `hansa/pictures.py::take` and `hansa/pictures.py::ENV`: the pictures folder a run gets, and what is kept.
- `hansa/attach.py::snapshot`: the attachments a task is queued with.

## Data

A task's kept pictures (`tasks/<id>/pictures/` and the record's lists of kept, left out and failed), its attachments under `.hansa/attachments/`, and what `project_files` removed or restored, noted on the task's record.

## Dependencies

The hooks, `project_files` and `srt_output` import nothing of hansa, because each also runs as a program of its own: the hooks under Claude Code, `project_files` under `python3 -I` before a run, `srt_output` inside the sandbox before the lane's environment is applied. Keep them so; `run_worktrees` uses `project_files` to restore settings and `run_sandbox` uses `srt_output` to build commands. `pictures` reaches `disk` inside a function; `attach` imports `desk` and `pictures`, and `run` inside a function. `run` imports `pictures`, `project_files` and `srt_output` at load; `run_results`, `run_sandbox` and `run_workers` import `pictures`, and `run_workers` `project_files`.

## Traps

- A field Claude Code adds to the Agent or Monitor call later is refused until it is added here on purpose; that is the point.
- `project_files` follows no link and runs no git: git keeps what it ignores, and an account's global ignore may hide a settings file.
- A worker's pictures are untrusted: their kinds, names and sizes are checked before a copy is kept.
- The sandbox runtime may make a command's inherited output non-blocking; `srt_output` exists for that and must not change the shared flags.

## Documentation

[Pictures a run keeps](../tasks.md#pictures-a-run-keeps), [What workers and verifiers may touch](../sandbox.md#what-workers-and-verifiers-may-touch), [Task text and options](../tasks.md#task-text-and-options).
