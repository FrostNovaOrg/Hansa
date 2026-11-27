# `hansa/ui.html`, `hansa/web.py`

## Responsibility

The principal's page. `hansa/web.py` serves it where `hansa serve` binds: the page to all, the API only with the page's token, a change (POST) also with `X-Hansa`. From outside the machine a change is refused, except to answer or stop a release and to pause or resume, while `settings_from_outside` is off; a page bound beyond the machine's own address (`--host outside:ADDRESS`) refuses every change. `hansa/ui.html` is the whole page. The API's answers are built in [views](views.md), [desk](desk.md), [records](records.md) and [release](release.md).

## Data

None of its own: saves go through [desk](desk.md) (settings, keys, pause), `alert_push` (push addresses) and `rests` (a confirmed top-up); a settings save creates a lane's missing `brief.md`. The token is `hansa/desk.py::web_token`'s. The browser keeps the language in local storage and the token, tab, settings section and cost period in the tab's session storage.

## Dependencies

`hansa/web.py` imports `desk`, `run`, `views`, `alert`, `cost`, `goals`, `gaps`, `notes`, `history`, `pictures`, `release` and `disk` at load, and `alert_push`, `alert_services` and `rests` inside handlers. Only `cli` imports it, in `hansa/cli.py::cmd_serve` and `hansa/cli.py::serve_host`. `hansa/ui.html` is read as a file and imports nothing.

## Where a change starts

- to change an API route or add one: `hansa/web.py::_get` or `hansa/web.py::do_POST`, and `hansa/ui.html::api`
- to change what a request from outside may do: `hansa/web.py::OUTSIDE_OPEN_POSTS`, `hansa/web.py::from_outside`
- to change `hansa serve --host` and the page that only shows: `hansa/cli.py::serve_host`, `hansa/web.py::WIDE_READ_ONLY`
- to change the page's words in either language: `hansa/ui.html::T`
- to change hansa's own sentences in Chinese: `hansa/ui.html::serverMessagesZh`, `hansa/page_messages.py::describe`
- to change a tab or which one opens: `hansa/ui.html::TABS`, `hansa/ui.html::show`
- to change the Status tab or the header's summary: `hansa/ui.html::renderStatus`, `hansa/views.py::status`
- to change the task panel or pictures: `hansa/ui.html::openTask`, `hansa/views.py::task_page`
- to change Status's events: `hansa/ui.html::eventList`, `hansa/web.py::_events`
- to change a release's answer or Stop: `hansa/ui.html::releaseBlock` (Stop: `hansa/ui.html::releaseStop`), `hansa/release.py::answer`
- to change pause and resume on the page: `hansa/ui.html::loadDispatch`, `hansa/desk.py::pause`
- to change a settings field or the save: `hansa/ui.html::renderSettings`, `hansa/web.py::_save_settings`
- to change a refused save's words: `hansa/ui.html::settingsReplyProblems`
- to change a provider's card, models or key: `hansa/ui.html::providerCard`, `hansa/desk.py::write_key`
- to change Ping or a confirmed top-up: `hansa/ui.html::checkButton`, `hansa/ui.html::topUpProvider`, `hansa/web.py::_top_up_provider`
- to change the alert command's test and push addresses: `hansa/ui.html::alertSection`, `hansa/web.py::_push_test`
- to change release approvals or forbidden words: `hansa/ui.html::releaseTicks`, `hansa/ui.html::forbiddenWordsField`
- to change the settings history: `hansa/ui.html::loadHistory`, `hansa/history.py::read`
- to change Goals, Notes, Known gaps, To-dos or All tasks: `hansa/ui.html::loadGoals` and each tab's `load` after it, `hansa/web.py::_get`
- to change Work and cost, its timeline or CSV: `hansa/ui.html::loadCost`, `hansa/cost.py::report`

## Traps

- Every string needs an English and a Chinese entry in `T`; `tests/test_page.py` renders both, and `tests/test_docs.py`'s vocabulary tests hold state, code and verdict words to hansa's.
- A new POST route is refused from outside unless it joins `OUTSIDE_OPEN_POSTS` (a safety decision) or the principal turns on `settings_from_outside`; the page locks its buttons by `hansa/ui.html::readOutsideRule`.
- The settings answer says whether a key or push secret is set and shows a push address hidden, never their values; keep secrets out of API answers.
- Before a release whose changes touch the page, start the workflow by hand so it runs on macOS too ([CONTRIBUTING](../../CONTRIBUTING.md#what-githubs-checks-run)).

## Parts of the file

- `head` to `main`: the document, styles, header controls and tab containers.
- `keptChoice` to `T`: kept choices, the token, tab names and both languages' text.
- `EFFORTS` to `headerMenuButton`: elements, the API call, tab switching, the header's summary line and menus.
- `taskStepTime` to `clearLine`: the task panel, pictures, hansa's sentences in Chinese, waiting reasons, events, the coordinator's mod and daily-clear lines.
- `FLOW_STEPS` to `checkButton`: the Status tab (strip, lanes, polling, render, waiting to-dos and top-ups, releases, Ping), and Work and cost's timeline.
- `S` to `pick`: settings state, the outside rule, push drafts, refused-save words, pause and resume, load, save, keys, top-ups, form controls, forbidden words, lane fields.
- `alertSection` to `settingsNameProblem`: the alert command, push addresses, coordinator alert minutes, release-target approvals, name checks.
- `MODEL_DRAFTS` to `renderSettings`: provider cards, model rows, adapter kinds and fields, and the Settings tab.
- `historyFold` to `loadHistory`: the settings history, polled on its own.
- `goalsRows` to `loadTasks`: the Goals, Notes, Known gaps, To-dos and All tasks tabs.
- `savedCostPeriod` to `exportCsv`: the Work and cost tab: calendar, charts and CSV export.
- `deskCaption` to `initialTab`: wiring the header, opening the kept tab, and refreshing Status or Goals on return to the browser tab.

## Documentation

[Opening the page from outside the machine](../desk.md#opening-the-page-from-outside-the-machine), [Settings on the web page](../desk.md#settings-on-the-web-page), [Status, work and cost on the web page](../desk.md#status-work-and-cost-on-the-web-page), [The page's Chinese messages](../testing.md#the-pages-chinese-messages).
