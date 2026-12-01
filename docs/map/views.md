# `hansa/views.py`, `hansa/page_messages.py`

## Responsibility

`views` builds page and `desks` data and formats `status`, `show`, `explain`, `diff`, `desks`, `ask`, `lane try` and `cost`. It shares helpers with `merge`, `wait` and [notify](notify.md). `history` uses `hansa/history.py::text`. `page_messages` decodes English to `{code, values, text}` for Chinese. `hansa/page_messages.py::release_problem_zh` words release failures directly. [Page layout](page.md), [cost](records.md), [waits](run.md) (`hansa/run.py::waiting_detail`).

## Where a change starts

- `hansa status` or `/api/status` in `hansa/views.py::status` and `hansa/views.py::status_text`
- `hansa show` or `/api/task` in `hansa/views.py::show_text` and `hansa/views.py::task_page`
- `show` `--check`/`--check-log`/`--merge-check-log`/`--report` in `hansa/views.py::check_output_text` and `hansa/views.py::report_text`
- Check failures lifted into `show` in `hansa/views.py::failure_spans` and `hansa/views.py::failed_check_lines`
- `next:` steps in `show` and posts use `hansa/views.py::next_step` and `hansa/views.py::interruption_next`
- Merge waits, status and results in `hansa/views.py::merge_check_text` and `hansa/views.py::merge_result_lines`
- Safety-blocked output in `hansa/views.py::BLOCKED_FIELDS` and `hansa/views.py::blocked_show_text`
- `explain` (`lane`, `provider`, `server`, `notify`, `--all`) in `hansa/views.py::explain_text` and `hansa/views.py::no_read_lines`
- `diff` (`--stat`, paths, `--new`) in `hansa/views.py::diff_text` and `hansa/views.py::blocked_no_commit`
- `desks` or menu summaries in `hansa/views.py::desks` and `hansa/views.py::desks_text`
- To-dos (`/api/todos`, `ask`) in `hansa/views.py::todo_list` and `hansa/views.py::asks_text`
- `ask_ready` news in `hansa/views.py::ready_news`
- `/api/timeline` in `hansa/views.py::timeline` and `hansa/views.py::timeline_data`
- `/api/tasks` in `hansa/views.py::task_list`
- `lane try` or `cost` (`--turns`) in `hansa/views.py::try_text` and `hansa/views.py::cost_text`
- Page address or held-port text in `hansa/views.py::page_text` and `hansa/views.py::page_held_text`
- Chinese status/task/resource codes in `hansa/page_messages.py::status` and `hansa/page_messages.py::describe`
- Chinese provider or release errors in `hansa/page_messages.py::provider` and `hansa/page_messages.py::release_problem_zh`

## Data

Views read desk, task and lane files, `notes/PROJECT.md`, `hansa/agents`, `events.jsonl`, page and server records, the desk list and Git. The sole writer, `hansa/views.py::ready_news`, updates `told_ready` in `asks.json` under the desk lock via `hansa/desk.py::Desk.ready_news` and logs `ask_ready`. For listing and forwarding, `hansa/views.py::desk_page` checks server and page records including `page_prefix_version`. It calls `hansa/desk.py::Desk.read_web_token`, which rejects links and invalid keys without writes. Collisions use only `hansa/views.py::listed_desk_ids` paths. `hansa/views.py::timeline_events` caches starts in `_TIMELINE_BOUNDARIES`.

## Dependencies

At load `views` imports `desk`, `run`, `release`, `notify`, `up`, `alert`, `alert_push`, `cost`, `goals`, `gaps`, `history`, `pictures`, `plugin`, `disk`, `memory`, `states`, `account` and the package. `cli`, `menu` and `web` import it at load. `alert`, `desk`, `notify`, `plugin` and `up` import it in functions.

`page_messages` imports only the standard library at load. In functions it imports `alert`, `desk`, `disk`, `memory`, `rests` and `run`. `views`, `desk`, `run` and `release` import it in functions.

## Traps

- Page translations need a code in `hansa/page_messages.py::describe` or `hansa/page_messages.py::message`, Chinese in `hansa/ui.html::serverMessagesZh` and tests; decode whole forms only; release failures are already Chinese.
- Keep polled views write-free. `desks` uses `strict=True` in `alert.desk_name`, `Desk.tasks` and `views.web_address`.
- Keep unsafe fields out of `hansa/views.py::BLOCKED_FIELDS`; `hansa/views.py::blocked_show_text` and `hansa/views.py::blocked_no_commit` guard task output.
- `hansa/views.py::show_text` uses terminal format if `page_messages is None` (`hansa/pictures.py::lines`, `\r`). `hansa/views.py::REPORT_CHARS` caps default previews.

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
