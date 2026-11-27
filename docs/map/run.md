# `hansa/run.py`

## Responsibility

The work itself, as `hansa serve` drives it: the sandbox a run gets, a worker's start, its result, the lane's check, the merge, lane tries, provider rests and probes, and the server's round that moves the queues. It is not the command line that queues or merges a task ([cli](cli.md)), the release queue ([release](release.md)), nor the words a person reads about a task ([views](views.md)).

## Where to enter

- `hansa/run.py::Dispatcher`: the server's round (`tick`), starts and ends of tasks, checks, merge checks, tries and the bench.
- `hansa/run.py::start` and `hansa/run.py::finish`: one worker run, from claiming a queued task to its recorded result.
- `hansa/run.py::sandbox_settings` and `hansa/run.py::srt_settings`: what a worker, a setup or a check may read, write and reach.
- `hansa/run.py::provider_env`: the environment one run gets from its provider.
- `hansa/run.py::rest_provider` and `hansa/run.py::check_provider`: a provider's rest, and the probe that ends it.
- `hansa/run.py::start_check`, `hansa/run.py::start_merge_check` and `hansa/run.py::land_merge`: the lane's check, the merge check and moving the base.
- `hansa/run.py::block`: a run its provider's safety check stopped.

## Data

What a run leaves under `tasks/<id>/` (through `Desk.change` and `publish`, keys removed), its raw folder under `.hansa/runs/`, the lanes' worktrees, the server's lock, heartbeat and pulse, merge batches, lane tries and the sandbox runtime's record. Provider state goes through [desk](desk.md) and [records](records.md) (`hansa/rests.py`).

## Dependencies

At load it imports only `desk`, `states`, `account`, `after`, `pictures`, `project_files`, `rests`, `srt_output` and the package. `cli`, `release`, `up`, `views`, `notify`, `cost`, `menu`, `web`, `changelog` and the bench's snapshot import `run` at load; others, `desk` among them, import it inside functions. So `run` imports `cli`, `release`, `up`, `plugin`, `goals`, `gaps`, `disk`, `memory`, `page_messages`, `worker_agent` and the bench inside the function that needs them: `cli` imports `run` at load, and the reverse must never happen. Before adding an import at the top of `run.py`, check that the module does not import `run` at load, directly or through another module.

## Traps

- Change a task's record only through `Desk.change` under the desk lock; the event log is append-only.
- A restarted server must recover what an earlier one left: exit codes go to files, and the `recover` steps read them. A new kind of run needs its recovery too.
- The sandbox's lists are security boundaries; a change to them needs a change to [the sandbox page](../sandbox.md) and its tests.
- macOS and Linux differ in process lookup (the kernel's list on macOS, `/proc` on Linux) and in the sandbox runtime; test both through the stand-ins.

## Parts of the file

- `SRT_OUTPUT` to `LATE_NOTE`: worker and verifier protocols, result recognition, command scripts, tool permissions and run limits.
- `LaneCannotStart` to `no_read_rules`: the sandbox probe, start holds, temporary folders, Git configuration and identity.
- `_zone` to `provider_env`: quota resets and provider rests, session progress, and each provider's run environment.
- `isolated` to `commit_work`: the isolated checkout, Git and project configuration checks, staging the permitted changes and the commit.
- `is_local` to `worker_hooks`: lane environments, sandbox rules, temporary folders and the worker's tool hooks.
- `words_in_merge` to `publish`: forbidden words, keys and markers in a change, and bounded, redacted run output.
- `_CTL_KERN` to `sweep`: processes and their descendants on macOS and Linux, and stopping what a run left.
- `ready_worktree` to `wrap_up`: preparing a worktree, conflicts and continuation, starting, resuming or wrapping up a worker.
- `holds_usage` to `keep_lost_run`: usage, failure kinds, a blocked run's output set aside, and finishing or recovering a result.
- `start_check` to `land_merge`: checks, verification, and scheduling, checking, recovering and landing merges, alone or batched.
- `TRY_STEPS` to `Dispatcher`: lane tries, process tracking, bench hand-ins, and the server's round.
- `ROUND_QUIET` to `check_provider`: the server's health and identity records, waiting reasons and provider probes.

## Documentation

[How a task runs](../tasks.md), [Workers and the sandbox](../sandbox.md), [Concepts](../concepts.md), [On a Linux server](../linux-server.md).
