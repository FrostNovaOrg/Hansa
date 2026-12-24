# `hansa/goals.py`, `hansa/gaps.py`, `hansa/notes.py`, `hansa/cost.py`, `hansa/prices.py`, `hansa/after.py`, `hansa/rests.py`

## Responsibility

The desk's records beside the tasks themselves. `hansa/goals.py`: goals and product decisions, kept as entries that are only ever added (a goal ended, reopened or tied to work, a decision made or replaced), with the tasks, evidence, cost and releases linked to them. `hansa/gaps.py`: known gaps from verifications and from `hansa gaps add "what" "why it can wait"`, and what became of each. `hansa/notes.py`: the coordinator's notes, and archiving a finished section. `hansa/cost.py`: tokens and their worth, from workers' usage and the coordinator's and helpers' transcripts, each run counted once. `hansa/prices.py` stores the account's price table separately from each desk's settings. `hansa/after.py`: a task queued behind other tasks' merges, pinned to their repository and base, waiting without a lane. It also traces retry ancestry for principal to-do holds. `hansa/rests.py`: provider rests shared between the account's desks, by hashed login. Deciding a rest and probing for its end is [run providers](run-providers.md)'s (a new key or a confirmed top-up on the page ends some too, through [desk](desk.md) and [page](page.md)); showing these records is [views](views.md)' and [page](page.md)'s.

## Where to enter

- `hansa/goals.py::add`, `hansa/goals.py::decide` and `hansa/goals.py::show`: goals and decisions.
- `hansa/gaps.py::collect` and `hansa/gaps.py::mark` keep findings and their marks. `hansa/gaps.py::add` saves the note and its initial `later` mark together under the desk lock. `hansa/gaps.py::settle_queued` follows fix tasks through retries and settles marks at merge, close, cancellation and server recovery.
- `hansa/notes.py::archive`: moving a section out of a note.
- `hansa/cost.py::report`, `hansa/cost.py::task_runs`, `hansa/cost.py::scan` and `hansa/cost.py::price_for`: what `hansa cost` and the page's cost add up.
- `hansa/prices.py::read_table` returns usable prices, a file problem and skipped models with reasons. `hansa/prices.py::read` lists just the skipped names or reasons alongside the usable prices and file problem. `hansa/prices.py::change` checks expected prices under the lock before replacing the table. Both reads and writes use `hansa/desk.py::price_problems`.
- `hansa/after.py::validate` and `hansa/after.py::pending`: dependencies at `hansa add`, and what a task still waits for. `hansa/after.py::retry_roots` walks readable parent records for a merge hold.
- `hansa/rests.py::start_rest`, `hansa/rests.py::end_rest` and `hansa/rests.py::record`: a provider's rest, here and account-wide.

## Data

`.hansa/intent/` (goals and decisions), the verification's task record (verification notes), `.hansa/gaps.json` (added notes), `notes/`, the account's provider-rest file outside any desk, and a provider's state in `.hansa/providers.json` (through [desk](desk.md)). `hansa/prices.py::prices_file` locates `prices.json` and its sibling `prices.lock` beside the server's recorded desk list or the current account list. Cost reads both price tables, task usage and Claude Code transcripts.

## Dependencies

`gaps` imports `desk` and uses `after` to follow retries. `notes` and `after` import only `desk` at load (`after` reaches `run` inside a function). `rests` and `prices` import `desk`, and `up` inside a function. `prices` also imports `account`. `goals` imports `cost`, `notify`, `release`, `states` and `desk`. `cost` imports `prices`, `run`, `release`, `notify`, `up` and `account`, so `run` and `release` cannot import `goals` or `cost` at load.

## Traps

- The goals' record is append-only: ending, reopening, tying and replacing are each a new entry, and nothing already written is changed.
- A replacement validates every decision under the desk lock before appending its entry. Replay accepts a single id or a list in `replaces`.
- Cost must not count a run twice: a run's numbers move to its attempt record when the task is queued again. A new source of usage needs the same rule.
- A price change preserves skipped entries unless it names them. A skipped entry has no usable price for the comparison.
- `hansa/cost.py::PriceTables` reads the account once per report. `hansa/cost.py::_lookup` tries exact and undated names in the desk before either in the account. Only a missing desk `prices` key adds built-ins last. `hansa/desk.py::Desk.save_settings` keeps that key absent while prices match the defaults. Cache prices default to multiples of the input price.
- A rest is identified across desks by hashes only; a missing account file must leave the desk's own state working.
- `--after` must never let a task drift to another repository or base.

## Documentation

[Goals and product decisions](../tasks.md#goals-and-product-decisions), [What work costs](../tasks.md#what-work-costs), [Queuing after another task](../tasks.md#queuing-after-another-task), [Dropped connections and usage limits](../tasks.md#dropped-connections-and-usage-limits), [Principles](../principles.md#8-sort-what-verification-finds).
