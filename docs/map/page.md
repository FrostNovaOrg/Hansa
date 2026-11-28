# `hansa/ui.html`, `hansa/web.py`

## Responsibility

`hansa/web.py` serves the public page shell (`hansa/ui.html`) and authenticates API requests with the desk or account bearer token. POST also needs `X-Hansa`. With `settings_from_outside` off, outside requests can read, answer or stop releases, and pause or resume. `--host outside:ADDRESS` is read-only. API answers draw on [views](views.md), [desk](desk.md), [records](records.md) and [release](release.md).

## Data

Saves go through [desk](desk.md), `alert_push`, `rests` and [release](release.md). Alert tests, push tests and Ping use `hansa/alert.py::test`, `hansa/alert_push.py::test` and `check_provider`. A settings save creates a lane's missing `brief.md`. `hansa/web.py::start_web` loads `hansa/desk.py::Desk.web_token` and `hansa/desk.py::account_web_token` once. Language uses shared local storage. Non-root page paths prefix session keys for token, tab, settings section and cost period.

## Dependencies

`hansa/web.py` imports `desk`, `run`, `views`, `alert`, `cost`, `goals`, `gaps`, `notes`, `history`, `pictures`, `release` and `disk` at load, and `alert_push`, `alert_services` and `rests` inside handlers. Only `cli` imports it, in `hansa/cli.py::cmd_serve` and `hansa/cli.py::serve_host`. `hansa/ui.html` is read as a file and imports nothing.

## Where a change starts

- an API route or a new one: `hansa/web.py::_get` or `hansa/web.py::do_POST`, and `hansa/ui.html::api`
- what a request from outside may do: `hansa/web.py::OUTSIDE_OPEN_POSTS`, `hansa/web.py::from_outside`
- `hansa serve --host` and the page that only shows: `hansa/cli.py::serve_host`, `hansa/web.py::WIDE_READ_ONLY`
- when the server records page prefix support: `hansa/cli.py::cmd_serve`, after binding and writing the page's host and port
- the page's words in either language: `hansa/ui.html::T`
- hansa's own sentences in Chinese: `hansa/ui.html::serverMessagesZh`, `hansa/page_messages.py::describe` (or another maker: `message`, `annotate`, `status`)
- a tab or which one opens: `hansa/ui.html::TABS`, `hansa/ui.html::show`
- Status or the header's summary: `hansa/ui.html::renderStatus`, `hansa/views.py::status`
- the task panel or pictures: `hansa/ui.html::openTask`, `hansa/views.py::task_page`
- Status's events: `hansa/ui.html::eventList`, `hansa/web.py::_events`
- a release's answer or Stop: `hansa/ui.html::releaseBlock`, `hansa/release.py::answer`; Stop: `hansa/ui.html::releaseStop`, `hansa/release.py::stop_release`
- pause and resume: `hansa/ui.html::loadDispatch`, `hansa/desk.py::pause`
- a settings field or the save: `hansa/ui.html::renderSettings`, `hansa/web.py::_save_settings`
- a refused save's words: `hansa/ui.html::settingsReplyProblems`
- a provider's card, models or key: `hansa/ui.html::providerCard`, `hansa/desk.py::write_key`
- Ping: `hansa/ui.html::checkButton`, `hansa/run.py::check_provider`; a confirmed top-up: `hansa/ui.html::topUpProvider`, `hansa/web.py::_top_up_provider`
- the alert test and push addresses: `hansa/ui.html::alertSection`, `hansa/web.py::_push_test`
- release approvals or forbidden words: `hansa/ui.html::releaseTicks`, `hansa/ui.html::forbiddenWordsField`
- the settings history: `hansa/ui.html::loadHistory`, `hansa/history.py::read`
- Goals, Notes, Known gaps, To-dos or All tasks: `hansa/ui.html::loadGoals` and each tab's `load` after it, `hansa/web.py::_get`
- Work and cost, its timeline or CSV: `hansa/ui.html::loadCost`, `hansa/cost.py::report`

## Traps

- Every string needs an English and a Chinese entry in `T`; `tests/test_page.py` renders both, and `tests/test_docs.py`'s vocabulary tests hold state, code and verdict words to hansa's.
- A new POST route is refused from outside unless it joins `OUTSIDE_OPEN_POSTS` (a safety decision) or the principal turns on `settings_from_outside`; the page locks its buttons by `hansa/ui.html::readOutsideRule`.
- The settings answer says whether a key or push secret is set and shows a push address hidden, never their values; keep secrets out of API answers.
- Before a release whose changes touch the page, start the workflow by hand so it runs on macOS too ([CONTRIBUTING](../../CONTRIBUTING.md#what-githubs-checks-run)).

## Parts of the file

- `head` to `main`: the document, styles, header controls and tab containers.
- `pathname` to `T`: directory, choices, token, tabs and translations.
- `EFFORTS` to `headerMenuButton`: elements, the API call, tab switching, the header's summary and menus.
- `taskStepTime` to `clearLine`: the task panel, pictures, hansa's sentences in Chinese, waiting reasons, events, the coordinator's mod and daily-clear lines.
- `FLOW_STEPS` to `checkButton`: the Status tab (strip, lanes, polling, render, waiting to-dos and top-ups, releases, Ping), and Work and cost's timeline.
- `S` to `pick`: settings state, the outside rule, push drafts, refused-save words, pause and resume, load, save, keys, top-ups, form controls, forbidden words, lane fields.
- `alertSection` to `settingsNameProblem`: the alert command, push addresses, coordinator alert minutes, release-target approvals, name checks.
- `MODEL_DRAFTS` to `renderSettings`: provider cards, model rows, adapter kinds and fields, the Settings tab.
- `historyFold` to `loadHistory`: the settings history, polled on its own.
- `goalsRows` to `loadTasks`: the Goals, Notes, Known gaps, To-dos and All tasks tabs.
- `savedCostPeriod` to `exportCsv`: the Work and cost tab: calendar, charts, CSV export.
- `deskCaption` to the `visibilitychange` handler: wiring the header, opening the kept tab, and on return to the tab reloading the settings history and Status or Goals.

## Documentation

[The page from outside the machine](../desk.md#opening-the-page-from-outside-the-machine), [Settings on the page](../desk.md#settings-on-the-web-page), [Status, work and cost on the page](../desk.md#status-work-and-cost-on-the-web-page), [Its Chinese messages](../testing.md#the-pages-chinese-messages).
