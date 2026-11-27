# `hansa/ui.html`, `hansa/web.py`

## Responsibility

The principal's page. `hansa/web.py` serves the page and its API on the loopback: every request needs the page's token, a change also needs the `X-Hansa` header, and a request from outside the machine may only read, answer or stop a release, and pause or resume, unless the principal allows changes from outside. `hansa/ui.html` is the whole page in one file: its styles, both languages, tabs, settings forms and polling. What the API returns is built in [views](views.md), [desk](desk.md) (`public_settings`), [records](records.md) and [release](release.md); the page only lays it out.

## Where to enter

- `hansa/web.py::start_web`: the server and every API route, read and write.
- `hansa/web.py::from_outside` and `hansa/web.py::OUTSIDE_OPEN_POSTS`: what a request from outside may do.
- `hansa/web.py::_save_settings`: the page's settings save.
- `hansa/ui.html::T`: every English and Chinese string of the page; `hansa/ui.html::serverMessagesZh` for hansa's own sentences in Chinese.
- `hansa/ui.html::api`: the one function that calls the server.
- `hansa/ui.html::loadStatus`, `hansa/ui.html::renderSettings`, `hansa/ui.html::loadCost`: the status, settings and cost tabs.

## Data

None on the desk of its own: settings and keys are saved through [desk](desk.md). The page keeps its token in the tab's session storage and the language and tab choices in the browser.

## Dependencies

`hansa/web.py` imports `desk`, `run`, `views`, `alert`, `cost`, `goals`, `gaps`, `notes`, `history`, `pictures`, `release` and `disk` at load, and the push modules and `rests` inside handlers. Only `cli` imports it, inside the functions of `hansa serve` that bind the page. `hansa/ui.html` is read as a file and imports nothing.

## Traps

- Every string needs an English and a Chinese entry in `T`; `tests/test_page.py` has tests that render a view in both languages. Words for states, codes and verdicts are checked against what hansa gives (`tests/test_docs.py`, its vocabulary tests).
- A new API change route is closed to a request from outside unless it joins `OUTSIDE_OPEN_POSTS` (a decision about safety), or the principal has turned on `settings_from_outside`.
- The page never shows a key or a push address whole; keep secrets out of API answers.
- Before a release whose changes touch the page, start the workflow by hand so it runs on macOS too ([CONTRIBUTING](../../CONTRIBUTING.md#what-githubs-checks-run)).

## Parts of the file

- `head` to `main`: the document, its styles for narrow screens and reduced motion, the header's controls and the tabs' containers.
- `keptChoice` to `T`: the browser's kept choices, the page's token, the tabs' names and both languages' text.
- `EFFORTS` to `headerMenuButton`: building elements, the authenticated API call, switching tabs and the status header.
- `detailOpen` to `clearLine`: a task's details, pictures, hansa's message codes, events and the coordinator's status.
- `FLOW_STEPS` to `checkButton`: the dashboard, the timeline, reviews, to-dos and release controls.
- `S` to `pick`: settings drafts, checks, saves, errors, forbidden-word exceptions and the form controls.
- `alertSection` to `settingsNameProblem`: the alert command, push addresses, release-target approvals and name errors.
- `MODEL_DRAFTS` to `renderSettings`: provider connections, model rows, adapter fields and the whole settings tab.
- `historyFold` to `loadHistory`: the settings history, on its own polling.
- `goalsRows` to `loadTasks`: the Goals, Notes, Known gaps, To-dos and All tasks tabs.
- `savedCostPeriod` to `exportCsv`: work and cost data, charts, the calendar and the CSV export.
- `deskCaption` to `initialTab`: wiring the header, starting the chosen tab, and refreshing when the tab is seen again.

## Documentation

[Opening the page from outside the machine](../desk.md#opening-the-page-from-outside-the-machine), [Settings on the web page](../desk.md#settings-on-the-web-page), [Status, work and cost on the web page](../desk.md#status-work-and-cost-on-the-web-page), [The page's Chinese messages](../testing.md#the-pages-chinese-messages).
