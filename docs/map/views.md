# `hansa/views.py`, `hansa/page_messages.py`

## Responsibility

What commands and the page show. `hansa/views.py` builds page and `desks` data, formats `status`, `show`, `explain` (not `history`: `hansa/history.py::text`), `diff`, `desks`, `ask`, `lane try` and `cost`, and shares helpers with `merge`, `wait` and [notify](notify.md). `hansa/page_messages.py` decodes English to `{code, values, text}` for Chinese and words release failures directly (`hansa/page_messages.py::release_problem_zh`). Layout is [page](page.md)'s, cost [records](records.md)'s, waits [run](run.md)'s (`hansa/run.py::waiting_detail`).

## Where a change starts

- to change `hansa status` or `/api/status`: `hansa/views.py::status`, `hansa/views.py::status_text`
- to change `hansa show` or `/api/task`: `hansa/views.py::show_text`, `hansa/views.py::task_page`
- to change `show` `--check`/`--check-log`/`--merge-check-log`/`--report`: `hansa/views.py::check_output_text`, `hansa/views.py::report_text`
- to change check failures lifted into `show`: `hansa/views.py::failure_spans`, `hansa/views.py::failed_check_lines`
- to change `next:` steps in `show` and posts: `hansa/views.py::next_step`, `hansa/views.py::interruption_next`
- to change merge waits, status or results: `hansa/views.py::merge_check_text`, `hansa/views.py::merge_result_lines`
- to change what a safety-blocked run shows: `hansa/views.py::BLOCKED_FIELDS`, `hansa/views.py::blocked_show_text`
- to change `explain` (`lane`, `provider`, `server`, `notify`, `--all`): `hansa/views.py::explain_text`, `hansa/views.py::no_read_lines`
- to change `diff` (`--stat`, paths, `--new`): `hansa/views.py::diff_text`, `hansa/views.py::blocked_no_commit`
- to change `desks` or menu summaries: `hansa/views.py::desks`, `hansa/views.py::desks_text`
- to change to-dos (`/api/todos`, `ask`): `hansa/views.py::todo_list`, `hansa/views.py::asks_text`
- to change `ask_ready` news: `hansa/views.py::ready_news`
- to change `/api/timeline`: `hansa/views.py::timeline`, `hansa/views.py::timeline_data`
- to change `/api/tasks`: `hansa/views.py::task_list`
- to change `lane try` or `cost` (`--turns`): `hansa/views.py::try_text`, `hansa/views.py::cost_text`
- to change page address or held-port text: `hansa/views.py::page_text`, `hansa/views.py::page_held_text`
- to change Chinese status/task/resource codes: `hansa/page_messages.py::status`, `hansa/page_messages.py::describe`
- to change Chinese provider or release errors: `hansa/page_messages.py::provider`, `hansa/page_messages.py::release_problem_zh`

## Data

`hansa/views.py::ready_news` is the only writer. It updates `told_ready` in `asks.json` under the desk lock via `hansa/desk.py::Desk.ready_news` and logs `ask_ready`. `hansa/views.py::desk_page` shares eligibility rules between `desks` and forwarded reads, using server and page records and `web-token` metadata. Collisions use only paths from `hansa/views.py::listed_desk_ids`. `hansa/views.py::timeline_events` caches starts in `_TIMELINE_BOUNDARIES`.

## Dependencies

At load `hansa/views.py` imports `desk`, `run`, `release`, `notify`, `up`, `alert`, `alert_push`, `cost`, `goals`, `gaps`, `history`, `pictures`, `plugin`, `disk`, `memory`, `states`, `account` and the package (`alert`, `desk`, `notify`, `plugin`, `up` import it in functions; `cli`, `menu`, `web` at load), and `page_messages` in functions. `hansa/page_messages.py` imports no hansa module at load, reaches `alert`, `desk`, `disk`, `memory`, `rests`, `run` in functions, and is imported in functions by `views`, `desk`, `run`, `release`.

## Traps

- Page translations need a code in `hansa/page_messages.py::describe` or `hansa/page_messages.py::message`, Chinese in `hansa/ui.html::serverMessagesZh` and tests; decode whole forms only; release failures are already Chinese.
- Keep polled views write-free. `desks` uses `strict=True` in `alert.desk_name`, `Desk.tasks` and `views.web_address`.
- Keep unsafe fields out of `hansa/views.py::BLOCKED_FIELDS`; `hansa/views.py::blocked_show_text` and `hansa/views.py::blocked_no_commit` guard task output.
- `hansa/views.py::show_text` treats `page_messages is None` as terminal (`hansa/pictures.py::lines`, `\r`). `hansa/views.py::REPORT_CHARS` caps the default preview.

## Parts of `hansa/views.py`

- `hansa/views.py::plain` to `hansa/views.py::failed_check_lines`: display helpers; check failures.
- `hansa/views.py::as_closed_now` to `hansa/views.py::progress_text`: verifications, `hansa/views.py::task_list`, ceiling notes, progress.
- `hansa/views.py::_mins` to `hansa/views.py::_merge_result_lines`: merge waits, check/merge hints/interruptions, merge results.
- `hansa/views.py::ready_now` to `hansa/views.py::ping_text`: readiness, to-do hints/`ask_ready`, `notes/PROJECT.md`, pings.
- `hansa/views.py::web_address` to `hansa/views.py::killed_last`: page port/address, held-port, requeued kills.
- `hansa/views.py::_TIMELINE_BOUNDARIES` to `hansa/views.py::timeline`: rolling-day timeline.
- `hansa/views.py::_desk_id` to `hansa/views.py::status_text`: desk ids, page eligibility, desk record problems, status, to-dos.
- `hansa/views.py::provider_status_problem` to `hansa/views.py::background_note`: provider limits, markers, moved branches, background work.
- `hansa/views.py::TEXT_LINES` to `hansa/views.py::run_text`: readers, check/report flags, OOM retries, effort/run labels.
- `hansa/views.py::BLOCKED_FIELDS` to `hansa/views.py::next_step`: blocked redaction, `/api/task`, project-files, `show`, `next:`.
- `hansa/views.py::merge_served_lanes` to `hansa/views.py::no_read_lines`: `explain` (`lane`, `provider`, `server`, `notify`, overview) and helpers.
- `hansa/views.py::try_text` to `hansa/views.py::diff_text`: `lane try`, `cost`/`--turns`, `diff`.

## Documentation

[Status, work and cost](../desk.md#status-work-and-cost-on-the-web-page), [Page messages](../desk.md#messages-in-the-pages-language), [Chinese messages](../testing.md#the-pages-chinese-messages), [Task states](../tasks.md#task-states).
