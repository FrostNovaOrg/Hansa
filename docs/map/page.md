# `hansa/ui.html`, `hansa/web.py`

## Responsibility

Public shells at `/` and `/d/<id>/`. GET `/d/<id>` redirects to the slash. APIs take desk or account bearer keys (account only with a prefix). POST needs `X-Hansa: 1`. The front checks auth, bind, target and the 1 MiB limit before reading prefixed POST bodies. It marks outside requests in `Via` and only reads the target's key. The target applies `settings_from_outside`. Non-loopback `--host outside:ADDRESS` is read-only.

CR, LF or NUL in a forwarded header closes the connection (400 `invalid_forward_header`) before body reads.

## Data

Saves use [desk](desk.md), `alert_push`, `rests` and [release](release.md). Alert test, push test, Ping: `hansa/alert.py::test`, `hansa/alert_push.py::test`, `hansa/run.py::check_provider`. Settings saves create missing lane `brief.md`. `hansa/web.py::start_web` loads keys once. Language shares local storage. Non-root paths prefix token, tab, settings section and cost period session keys.

Forwards get 30s, connect to reply. Ping gets 95s (90s check), alert test 40s (30s command, 5s cleanup), push test 35s (30s push). Alert tests run command and push in parallel. POSTs go once with buffered replies. `not_reached`: connect/send failed; `no_reply`: incomplete reply after a possible change. Interrupted GET streams close.

## Dependencies

`web` loads `desk`, `run`, `views`, `alert`, `cost`, `goals`, `gaps`, `notes`, `history`, `pictures`, `release` and `disk`. Handlers import `alert_push`, `alert_services` and `rests`. `cli` and `views` import `web` in functions. GET `/` rereads `hansa/ui.html`. Prefixed shells go to the target's `/`.

## Where a change starts

UI names in `hansa/ui.html`.

- API routes in `hansa/web.py::_get`, `hansa/web.py::do_POST` and `api`
- GET `/api/desks`: account keys get `hansa/views.py::desks` rows minus addresses, and `here` (own ID or null); desk keys, also forwarded, get empty lists.
- Desk forwarding in `hansa/web.py::_desk_request`, `hansa/web.py::_forward_desk`, `hansa/web.py::_desk_forward_timeout`, `hansa/views.py::desk_page` and `hansa/desk.py::Desk.read_web_token`.
- Outside requests in `hansa/web.py::OUTSIDE_OPEN_POSTS` and `hansa/web.py::from_outside`
- Read-only `--host` in `hansa/cli.py::serve_host` and `hansa/web.py::WIDE_READ_ONLY`
- `hansa/cli.py::cmd_serve` records prefix support after binding and saving host and port.
- Page words in `T`. Chinese replies use `serverMessagesZh` and `hansa/page_messages.py::describe`, `message`, `annotate`, `status`.
- Tabs: `TABS`, `show`
- Status and header summary in `renderStatus` and `hansa/views.py::status`
- Desk menu: `loadDesks` (root `/api/desks`), `goToDesk` (keeps the key for the destination)
- Task panel and pictures in `openTask` and `hansa/views.py::task_page`
- Status events in `eventList` and `hansa/web.py::_events`
- Release answers in `releaseBlock` and `hansa/release.py::answer`. Stop uses `releaseStop` and `hansa/release.py::stop_release`.
- Pause/resume: `loadDispatch`, `hansa/desk.py::pause`
- Settings fields and saves in `renderSettings` and `hansa/web.py::_save_settings`. Refusals use `settingsReplyProblems`.
- Providers, models and keys in `providerCard` and `hansa/desk.py::write_key`
- Ping in `checkButton`. Top-up confirmation in `topUpProvider` and `hansa/web.py::_top_up_provider`.
- Alert test and push addresses in `alertSection` and `hansa/web.py::_push_test`
- Release approvals and forbidden words in `releaseTicks` and `forbiddenWordsField`
- Settings history: `loadHistory`, `hansa/history.py::read`
- Goals, Notes, Known gaps, To-dos, All tasks: loaders from `loadGoals`, `hansa/web.py::_get`
- Work and cost in `loadCost`, `hansa/cost.py::report`, `loadTimeline` and `exportCsv`

## Traps

- `T` needs English and Chinese. `tests/test_page.py` renders both. `tests/test_docs.py` checks states, waiting codes and verdicts.
- Outside reads and `OUTSIDE_OPEN_POSTS` (release answer/stop, pause/resume) work with the target's switch off. Other POSTs need it on. `readOutsideRule` locks controls.
- The front buffers POSTs in memory. Settings forms and pause reasons can exceed the body limit.
- Settings shows key and push secret presence, masks push addresses. Keep API replies free of secrets.
- Run the workflow by hand for macOS before page releases. [CONTRIBUTING](../../CONTRIBUTING.md#what-githubs-checks-run)

## Parts of the file

- `head` to `main` has styles, header controls and tab containers.
- `pathname` to `T` sets page directory, choices, token, tabs and translations.
- `EFFORTS` to `headerMenuButton` handles elements, API calls, tab switching, header summary and menus.
- `taskStepTime` to `clearLine` shows task panel, pictures, Chinese messages, waits, events, coordinator mod and daily clears.
- `FLOW_STEPS` to `checkButton` polls/renders Status (strip, lanes, waiting to-dos, top-ups, releases, Ping) and builds the Work and cost timeline.
- `S` to `pick` handles settings state, outside rule, push drafts, load, save and refusals, pause/resume, keys, top-ups, controls, forbidden words and lane fields.
- `alertSection` to `settingsNameProblem` covers alert command, push addresses, coordinator alert minutes, release-target approvals and name checks.
- `MODEL_DRAFTS` to `renderSettings` builds Settings with provider cards, model rows, adapter kinds/fields.
- `historyFold` to `loadHistory` polls settings history separately.
- `goalsRows` to `loadTasks` builds Goals, Notes, Known gaps, To-dos and All tasks.
- `savedCostPeriod` to `exportCsv` handles the cost calendar, charts and CSV.
- `deskCaption` to `visibilitychange` wires the header and desk menu, opens the saved tab, refreshes history and active Status or Goals on return.

## Documentation

[Outside access](../desk.md#opening-the-page-from-outside-the-machine), [Settings](../desk.md#settings-on-the-web-page), [Status, work and cost](../desk.md#status-work-and-cost-on-the-web-page), [Chinese messages](../testing.md#the-pages-chinese-messages).
