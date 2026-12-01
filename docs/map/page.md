# `hansa/ui.html`, `hansa/web.py`

## Responsibility

The HTML shell is public, including at `/d/<id>/`. GET `/d/<id>` redirects to the slash. API calls take a desk or account key. Prefixed API calls require the account key. POST also needs `X-Hansa: 1`. For a prefixed POST the front checks auth, bind, target eligibility and the 1 MiB limit before reading the body. It sends its outside verdict in `Via` and uses the target's private key. The target applies its own `settings_from_outside` switch. A `--host outside:ADDRESS` bind beyond loopback is read-only.

## Data

Saves use [desk](desk.md), `alert_push`, `rests` and [release](release.md). Alert tests, push tests and Ping use `hansa/alert.py::test`, `hansa/alert_push.py::test` and `hansa/run.py::check_provider`. Settings save creates missing lane `brief.md` files. `hansa/web.py::start_web` loads both keys once. Local storage shares language. Session keys for token, tab, settings section and cost period use the page path.

Forwarding allows 30 seconds from connect through the reply body. Ping gets 95 seconds for a 90-second check, the alert test 40 for a 30-second command plus 5 for cleanup, and the push test 35 for a 30-second push. The alert test runs its command and push channels in parallel. The front sends each POST once and buffers its reply. For POST, `not_reached` reports a failed connect or send. `no_reply` means the change may have happened and the reply did not complete. GET streams and closes on interruption after the reply starts.

## Dependencies

`web` imports `desk`, `run`, `views`, `alert`, `cost`, `goals`, `gaps`, `notes`, `history`, `pictures`, `release` and `disk` at load. Handlers import `alert_push`, `alert_services` and `rests`. `cli` and `views` import `web` in functions.

## Where a change starts

- API routes in `hansa/web.py::_get`, `hansa/web.py::do_POST` and `hansa/ui.html::api`
- Desk forwarding in `hansa/web.py::_desk_request`, `hansa/web.py::_forward_desk`, `hansa/web.py::_desk_forward_timeout` and `hansa/views.py::desk_page`
- Outside requests in `hansa/web.py::OUTSIDE_OPEN_POSTS` and `hansa/web.py::from_outside`
- Read-only `--host` in `hansa/cli.py::serve_host` and `hansa/web.py::WIDE_READ_ONLY`
- Prefix support is recorded after binding in `hansa/cli.py::cmd_serve`
- Page words in `hansa/ui.html::T`
- Chinese replies in `hansa/ui.html::serverMessagesZh` and `hansa/page_messages.py::describe`, `message`, `annotate` or `status`
- a tab or which one opens: `hansa/ui.html::TABS`, `hansa/ui.html::show`
- Status or the header's summary: `hansa/ui.html::renderStatus`, `hansa/views.py::status`
- the task panel or pictures: `hansa/ui.html::openTask`, `hansa/views.py::task_page`
- Status's events: `hansa/ui.html::eventList`, `hansa/web.py::_events`
- Release answers in `hansa/ui.html::releaseBlock` and `hansa/release.py::answer`. Stop uses `hansa/ui.html::releaseStop` and `hansa/release.py::stop_release`.
- pause and resume: `hansa/ui.html::loadDispatch`, `hansa/desk.py::pause`
- a settings field or the save: `hansa/ui.html::renderSettings`, `hansa/web.py::_save_settings`
- a refused save's words: `hansa/ui.html::settingsReplyProblems`
- a provider's card, models or key: `hansa/ui.html::providerCard`, `hansa/desk.py::write_key`
- Ping in `hansa/ui.html::checkButton`. Top-up uses `hansa/ui.html::topUpProvider` and `hansa/web.py::_top_up_provider`.
- the alert test and push addresses: `hansa/ui.html::alertSection`, `hansa/web.py::_push_test`
- release approvals or forbidden words: `hansa/ui.html::releaseTicks`, `hansa/ui.html::forbiddenWordsField`
- the settings history: `hansa/ui.html::loadHistory`, `hansa/history.py::read`
- Goals through All tasks in `hansa/ui.html::loadGoals` and following tab loaders
- Work and cost in `hansa/ui.html::loadCost` and `hansa/cost.py::report`

## Traps

- `T` entries need English and Chinese. `tests/test_page.py` renders both and `tests/test_docs.py` checks vocabulary.
- From outside, only release answer and stop, pause and resume are open with the target's switch off. `hansa/ui.html::readOutsideRule` locks controls.
- The front keeps POST bodies in memory. Large settings forms or pause reasons can exceed its limit.
- Settings replies show key and push secret presence and mask push addresses.
- Run the macOS workflow before releasing page changes. [CONTRIBUTING](../../CONTRIBUTING.md#what-githubs-checks-run)

## Parts of the file

- `head` to `main` contains the layout, styles and header.
- `pathname` to `T` handles path, token, tabs and translations.
- `EFFORTS` to `headerMenuButton` handles elements, API calls, tabs and header menus.
- `taskStepTime` to `clearLine` builds task details, pictures, translations, events and coordinator lines.
- `FLOW_STEPS` to `checkButton` builds Status and the Work and cost timeline.
- `S` to `pick` handles settings forms and drafts, outside restrictions, saves, keys, top-ups, pause and resume.
- `alertSection` to `settingsNameProblem` handles alert channels, coordinator minutes, release approvals and name checks.
- `MODEL_DRAFTS` to `renderSettings` builds providers, models and the Settings tab.
- `historyFold` to `loadHistory` polls settings history.
- `goalsRows` to `loadTasks` builds Goals, Notes, Known gaps, To-dos and All tasks.
- `savedCostPeriod` to `exportCsv` handles the cost calendar, charts and CSV.
- `deskCaption` to `visibilitychange` wires the header and restores or reloads the tab.

## Documentation

[The page from outside the machine](../desk.md#opening-the-page-from-outside-the-machine), [Settings on the page](../desk.md#settings-on-the-web-page), [Status, work and cost on the page](../desk.md#status-work-and-cost-on-the-web-page), [Its Chinese messages](../testing.md#the-pages-chinese-messages).
