# `hansa/disk.py`, `hansa/memory.py`

## Responsibility

The machine's free space and memory. `hansa/disk.py` measures the free space of each volume hansa and its runs write on, holds new starts while any is under its floor (runs already going finish), and trims what old tasks and releases kept, once a day. `hansa/memory.py` does the same hold for available memory, with a higher mark for resuming. Starting and stopping runs is [run](run.md)'s (with [run workers](run-workers.md)); telling the coordinator is [notify](notify.md)'s, and a low disk also alerts the principal ([alerts](alerts.md)); the coordinator sets the floors through [cli](cli.md).

## Where to enter

- `hansa/disk.py::floor`, `hansa/disk.py::places` and `hansa/disk.py::look`: the floor, the places measured, and one look.
- `hansa/disk.py::held`: the volumes that hold new starts now.
- `hansa/disk.py::trim`: the daily trim.
- `hansa/memory.py::floor`, `hansa/memory.py::look` and `hansa/memory.py::held`.
- `hansa/run.py::Dispatcher`: its `disk` and `memory` steps call these each round.

## Data

`.hansa/disk.json` and `.hansa/memory.json`: the server's last reading. The floors are settings (`disk_floor` and `memory_floor`), set by the coordinator with `hansa disk-floor` and `hansa memory-floor`.

## Dependencies

`disk` imports `desk`, `states` and `account` at load, and `run` and `release` inside functions; `memory` imports `disk` and `desk`. `notify`, `views` and `web` import `disk` at load and `views` imports `memory`; `run`, `run_providers`, `run_records`, `release`, `pictures`, `page_messages`, `plugin` and `cli` reach them inside functions. Both import `run` and `release` only inside functions, if at all.

## Traps

- A failed reading holds nothing back; keep it so, or a broken look stops all work.
- The trim removes only what the docs say it may (merged tasks' passed logs, old ended or done tasks, old ended releases); ended states it takes are pinned by a test against the docs.
- On Linux the commands' own temporary folder is on the desk's volume but measured by name.

## Documentation

[Free space](../desk.md#free-space), [When memory runs out](../linux-server.md#when-memory-runs-out).
