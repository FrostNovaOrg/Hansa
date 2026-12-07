# `hansa/ui.html`

## Responsibility

The public page shell at `/` and its authenticated API. Root APIs accept desk or account bearer keys. POST needs `X-Hansa: 1`. Non-loopback `--host outside:ADDRESS` is read-only. See [desk forwarding and the desk menu](forwarding.md).

## Data

Saves use [desk](desk.md), `alert_push`, `rests` and [release](release.md). Tests and Ping: `hansa/alert.py::test`, `hansa/alert_push.py::test`, `hansa/run_providers.py::check_provider`. Settings saves create missing lane `brief.md`. `hansa/web.py::start_web` loads keys once. Non-root paths prefix token, tab, settings section and cost period session keys; language is in local storage.

## Dependencies

`web` loads `desk`, `run`, `views`, `alert`, `cost`, `price_catalog`, `goals`, `gaps`, `notes`, `history`, `pictures`, `release`, `page_messages` and `disk`. `hansa/run_providers.py::run_output_hidden` and `hansa/run_results.py::quiet_process_event` hide command text in event replies after a safety stop. Handlers import `alert_push`, `alert_services` and `rests`. `cli` and `views` import `web` in functions. GET `/` rereads `hansa/ui.html`.

## Where a change starts

- API routes in `hansa/web.py::_get`, `hansa/web.py::do_POST` and `hansa/ui.html::api`
- Outside requests in `hansa/web.py::OUTSIDE_OPEN_POSTS` and `hansa/web.py::from_outside`
- Read-only `--host` in `hansa/cli.py::serve_host` and `hansa/web.py::WIDE_READ_ONLY`
- Page words in `hansa/ui.html::T`. Chinese replies use `hansa/ui.html::serverMessagesZh` and `hansa/page_messages.py::describe`, `message`, `annotate`, `status`.
- Tabs in `hansa/ui.html::TABS` and `hansa/ui.html::show`
- Status and header summary in `hansa/ui.html::renderStatus` and `hansa/views.py::status`
- Task panel and pictures in `hansa/ui.html::openTask` and `hansa/views.py::task_page`
- Status events in `hansa/ui.html::eventList` and `hansa/web.py::_events`
- Release answers in `hansa/ui.html::releaseBlock` and `hansa/release.py::answer`. Stop uses `hansa/ui.html::releaseStop` and `hansa/release.py::stop_release`.
- Pause and resume in `hansa/ui.html::loadDispatch` and `hansa/desk.py::Desk.pause`
- Settings fields and saves in `hansa/ui.html::renderSettings` and `hansa/web.py::_save_settings`. Refusals use `hansa/ui.html::settingsReplyProblems`.
- `hansa/ui.html::fetchPrices` posts draft models to `/api/prices/fetch` and fills the table; Save applies them. See [catalog lookup](records.md).
- Providers, models and keys in `hansa/ui.html::providerCard` and `hansa/desk.py::Desk.write_key`
- Ping in `hansa/ui.html::checkButton`. Top-up confirmation in `hansa/ui.html::topUpProvider` and `hansa/web.py::_top_up_provider`.
- Alert test and push addresses in `hansa/ui.html::alertSection` and `hansa/web.py::_push_test`
- Release approvals and forbidden words in `hansa/ui.html::releaseTicks` and `hansa/ui.html::forbiddenWordsField`
- Settings history in `hansa/ui.html::loadHistory` and `hansa/history.py::read`
- Goals, Notes, Known gaps, To-dos and All tasks in the loaders starting with `hansa/ui.html::loadGoals` and in `hansa/web.py::_get`
- To-do answers: `hansa/ui.html::todoAnswerForm`, `hansa/desk.py::Desk.answer_ask_from_page`
- Shortcuts: `hansa/ui.html::openPricesSettings`, `hansa/ui.html::cliChip`, `hansa/ui.html::staleServeNotice` (`serve_code`)
- Work and cost in `hansa/ui.html::loadCost`, `hansa/cost.py::report`, `hansa/ui.html::loadTimeline` and `hansa/ui.html::exportCsv`

## Traps

- `hansa/ui.html::T` needs English and Chinese. `tests/test_page.py` renders both. `tests/test_docs.py` checks states, waiting codes and verdicts.
- Outside reads and `hansa/web.py::OUTSIDE_OPEN_POSTS` (release answer/stop, pause/resume) work with `settings_from_outside` off. Other outside POSTs need it on. `hansa/ui.html::readOutsideRule` locks controls.
- Settings shows key and push secret presence, masks push addresses; replies hold no secrets.
- Run the macOS workflow by hand before page releases. [CONTRIBUTING](../../CONTRIBUTING.md#what-githubs-checks-run)

## Parts of the file

- `hansa/ui.html::head` to `hansa/ui.html::main` has styles, header controls and tab containers.
- `hansa/ui.html::pathname` to `hansa/ui.html::T` sets page directory, choices, token, tabs and translations.
- `hansa/ui.html::EFFORTS` to `hansa/ui.html::headerMenuButton` handles elements, API calls, tab switching, header summary and menus.
- `hansa/ui.html::taskStepTime` to `hansa/ui.html::clearLine` shows task panel, pictures, Chinese messages, waits, events, coordinator mod and daily clears.
- `hansa/ui.html::FLOW_STEPS` to `hansa/ui.html::checkButton` polls and renders Status (strip, lanes, waiting to-dos, top-ups, releases, Ping) and builds the Work and cost timeline.
- `hansa/ui.html::S` to `hansa/ui.html::pick` handles settings state, outside rule, push drafts, load, save and refusals, pause/resume, keys, top-ups, controls, forbidden words and lane fields.
- `hansa/ui.html::alertSection` to `hansa/ui.html::settingsNameProblem` covers alert command, push addresses, coordinator alert minutes, release-target approvals and name checks.
- `hansa/ui.html::MODEL_DRAFTS` to `hansa/ui.html::renderSettings` builds Settings with provider cards, model rows, adapter kinds and fields.
- `hansa/ui.html::historyFold` to `hansa/ui.html::loadHistory` polls settings history.
- `hansa/ui.html::goalsRows` to `hansa/ui.html::loadTasks` builds Goals, Notes, Known gaps, To-dos and All tasks.
- `hansa/ui.html::savedCostPeriod` to `hansa/ui.html::exportCsv` handles the cost calendar, charts and CSV.
- `hansa/ui.html::deskCaption` to `hansa/ui.html::visibilitychange` wires the header, opens the saved tab, and refreshes history and active Status or Goals on return.

## Documentation

[Outside access](../desk.md#opening-the-page-from-outside-the-machine), [Settings](../desk.md#settings-on-the-web-page), [Status, work and cost](../desk.md#status-work-and-cost-on-the-web-page), [Chinese messages](../testing.md#the-pages-chinese-messages).
