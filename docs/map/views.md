# `hansa/views.py`, `hansa/page_messages.py`

## Responsibility

What the command line and the page show about the work: the data behind `hansa status`, `show`, `explain`, `desks`, the timeline and the task list, as plain data, and the `*_text` helpers that turn it into short lines. `hansa/page_messages.py` turns the English sentences hansa records into codes and values, so the page can word them in Chinese. It reads the desk and, with one exception, never changes it (below); the page's own wording and layout is [page](page.md)'s, and cost figures are [records](records.md)'s (`hansa/cost.py`).

## Where to enter

- `hansa/views.py::status` and `hansa/views.py::status_text`: the desk's status, for the page and for `hansa status`.
- `hansa/views.py::task_page`, `hansa/views.py::show_text` and `hansa/views.py::next_step`: one task, on the page and in `hansa show`, and the step it waits for.
- `hansa/views.py::explain_text`: `hansa explain`, a lane's or a provider's configuration in words.
- `hansa/views.py::timeline` and `hansa/views.py::timeline_data`: the timeline's intervals from events and records.
- `hansa/views.py::failed_check_lines`: the failing tests lifted out of a check's output.
- `hansa/page_messages.py::EXACT`, `hansa/page_messages.py::PATTERNS` and `hansa/page_messages.py::annotate`: the recognised sentences and their codes.

## Data

One write: `hansa/views.py::ready_news`, which `Desk.ready_news` calls when a provider becomes ready, marks the open to-dos told of it in `asks.json` (under the desk lock) and logs `ask_ready` events for the follower. Everything else only reads: the desk's records, the releases, the cost and the account's desk list.

## Dependencies

At load it imports `desk`, `run`, `release`, `notify`, `up`, `alert`, `cost`, `goals`, `plugin`, `disk`, `memory` and others, so none of those may import `views` at load: `alert`, `notify`, `up`, `plugin` and `desk` import it inside functions. It imports `page_messages` inside a function. `hansa/page_messages.py` imports nothing at load and reaches the modules whose sentences it decodes inside functions. Its callers are the command line, the page's server, the menu, the follower and others; `cli`, `menu` and `web` import it at load.

## Traps

- A sentence hansa records and the page shows needs its code in `page_messages`, its Chinese in `serverMessagesZh` in `hansa/ui.html` and a test; decode only whole, known forms, and keep the English as the fallback.
- Keep the views the page polls and the menu reads free of writes: they run on every poll, and the menu must start nothing. `ready_news` is the one view that writes, and only through the desk's lock; a new write belongs in [desk](desk.md) or [run](run.md), not here.
- What a blocked run's task may show is limited (`BLOCKED_FIELDS`); keep new fields out of it unless they are safe there.

## Parts of the file

- `plain` to `failed_check_lines`: the failures in several test runners' and build tools' output.
- `as_closed_now` to `_merge_result_lines`: a task's, a verification's and a merge's progress, waits, interruptions and results.
- `ready_now` to `killed_last`: provider readiness, to-dos, the project's notes, the page's address and the last processes stopped.
- `_TIMELINE_BOUNDARIES` to `timeline`: the timeline's intervals from events and run records.
- `desks` to `status_text`: desk and task status, to-dos and what waits for the principal, and the status report.
- `provider_status_problem` to `run_text`: provider waits, a task's text, reports, check logs, effort and run details.
- `BLOCKED_FIELDS` to `next_step`: what a task may show, its page, `show`'s text and its next step.
- `merge_served_lanes` to `no_read_lines`: lanes and providers explained: tools, check times, release counts and what may not be read.
- `try_text` to `diff_text`: lane tries, costs by run or turn, and diffs.

## Documentation

[Status, work and cost on the web page](../desk.md#status-work-and-cost-on-the-web-page), [The page's Chinese messages](../testing.md#the-pages-chinese-messages), [Task states](../tasks.md#task-states).
