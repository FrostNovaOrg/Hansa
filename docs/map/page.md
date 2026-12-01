# `hansa/ui.html`, `hansa/web.py`

## Responsibility

Shells at `/` and `/d/<id>/` are public. GET `/d/<id>` redirects to the slash. APIs take desk or account bearer keys, prefixed APIs only account keys. POST needs `X-Hansa: 1`. The front checks auth, bind, target and the 1 MiB limit before reading prefixed POST bodies. It marks outside requests in `Via` and reads the target's private key without writing it. The target applies `settings_from_outside`. Non-loopback `--host outside:ADDRESS` is read-only.

CR, LF or NUL in a forwarded header value closes the connection with 400 `invalid_forward_header` before body reads.

## Data

Saves use [desk](desk.md), `alert_push`, `rests` and [release](release.md). Alert tests, push tests and Ping use `hansa/alert.py::test`, `hansa/alert_push.py::test` and `hansa/run.py::check_provider`. Settings saves create missing lane `brief.md` files. `hansa/web.py::start_web` loads both keys once. Language shares local storage. Non-root paths prefix token, tab, settings section and cost period session keys.

Forwarding allows 30s from connect through reply. Ping gets 95s (90s check), alert test 40s (30s command, 5s cleanup), push test 35s (30s push). Alert tests run command and push in parallel. POSTs go once, replies buffered. `not_reached` marks POST connect or send failure. `no_reply` marks an incomplete reply to a POST that may have taken effect. GET streams close if interrupted.

## Dependencies

`web` imports `desk`, `run`, `views`, `alert`, `cost`, `goals`, `gaps`, `notes`, `history`, `pictures`, `release` and `disk` at load. Handlers import `alert_push`, `alert_services` and `rests`. `cli` and `views` import `web` in functions. GET `/` reads `hansa/ui.html` from disk each time. Prefixed shells go to the target's `/`.

## Where a change starts

UI names are in `hansa/ui.html`.

- API routes in `hansa/web.py::_get`, `hansa/web.py::do_POST` and `api`
- Desk forwarding in `hansa/web.py::_desk_request`, `hansa/web.py::_forward_desk`, `hansa/web.py::_desk_forward_timeout`, `hansa/views.py::desk_page` and `hansa/desk.py::Desk.read_web_token`.
- Outside requests in `hansa/web.py::OUTSIDE_OPEN_POSTS` and `hansa/web.py::from_outside`
- Read-only `--host` in `hansa/cli.py::serve_host` and `hansa/web.py::WIDE_READ_ONLY`
- `hansa/cli.py::cmd_serve` records prefix support after binding and saving host and port.
- Page words in `T`. Chinese replies use `serverMessagesZh` and `hansa/page_messages.py::describe`, `message`, `annotate` or `status`.
- Tab choice and switching in `TABS` and `show`
- Status and header summary in `renderStatus` and `hansa/views.py::status`
- Task panel and pictures in `openTask` and `hansa/views.py::task_page`
- Status events in `eventList` and `hansa/web.py::_events`
- Release answers in `releaseBlock` and `hansa/release.py::answer`. Stop uses `releaseStop` and `hansa/release.py::stop_release`.
- Pause and resume in `loadDispatch` and `hansa/desk.py::pause`
- Settings fields and saves in `renderSettings` and `hansa/web.py::_save_settings`. Refusals use `settingsReplyProblems`.
- Providers, models and keys in `providerCard` and `hansa/desk.py::write_key`
- Ping in `checkButton`. Confirm top-ups in `topUpProvider` and `hansa/web.py::_top_up_provider`.
- Alert test and push addresses in `alertSection` and `hansa/web.py::_push_test`
- Release approvals and forbidden words in `releaseTicks` and `forbiddenWordsField`
- Settings history in `loadHistory` and `hansa/history.py::read`
- Goals, Notes, Known gaps, To-dos and All tasks in `loadGoals` and later tab loaders, with `hansa/web.py::_get`
- Work and cost in `loadCost` and `hansa/cost.py::report`, with `loadTimeline` and `exportCsv`

## Traps

- `T` needs English and Chinese entries. `tests/test_page.py` renders both. `tests/test_docs.py` checks states, waiting codes and verdicts.
- With the target's switch off, outside requests can read or use `OUTSIDE_OPEN_POSTS` (release answer/stop, pause/resume). Other POSTs need the switch on. `readOutsideRule` locks controls.
- The front buffers POSTs in memory. Settings forms or pause reasons can exceed the body limit.
- Settings shows key and push secret presence and masks push addresses. Keep secrets out of API replies.
- Run the workflow by hand before a page release to include macOS. [CONTRIBUTING](../../CONTRIBUTING.md#what-githubs-checks-run)

## Parts of the file

- `head` to `main` has styles, header controls and tab containers.
- `pathname` to `T` sets page directory, choices, token, tabs and translations.
- `EFFORTS` to `headerMenuButton` handles elements, API calls, tab switching, header summary and menus.
- `taskStepTime` to `clearLine` shows task panel, pictures, Chinese messages, waits, events, coordinator mod and daily-clear lines.
- `FLOW_STEPS` to `checkButton` polls and renders Status (strip, lanes, waiting to-dos, top-ups, releases, Ping) and builds the Work and cost timeline.
- `S` to `pick` handles settings state, outside rule, push drafts, save refusals, pause and resume, load, save, keys, top-ups, controls, forbidden words and lane fields.
- `alertSection` to `settingsNameProblem` covers alert command, push addresses, coordinator alert minutes, release-target approvals and name checks.
- `MODEL_DRAFTS` to `renderSettings` builds Settings, provider cards, model rows, adapter kinds and fields.
- `historyFold` to `loadHistory` polls settings history on its own.
- `goalsRows` to `loadTasks` builds Goals, Notes, Known gaps, To-dos and All tasks.
- `savedCostPeriod` to `exportCsv` handles the cost calendar, charts and CSV.
- `deskCaption` to `visibilitychange` wires the header, opens the saved tab and refreshes settings history and active Status or Goals on return.

## Documentation

[Outside access](../desk.md#opening-the-page-from-outside-the-machine), [Settings](../desk.md#settings-on-the-web-page), [Status, work and cost](../desk.md#status-work-and-cost-on-the-web-page), [Chinese messages](../testing.md#the-pages-chinese-messages).
