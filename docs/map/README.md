# Project map

This page and its cards say which module a change belongs in and where to enter it, without reading the code. The layout of the docs and tests and the rules for contributing are in [CONTRIBUTING](../../CONTRIBUTING.md); the words (desk, lane, task, principal, coordinator) are in [Concepts](../concepts.md). The [file list](files.md) is generated; a test keeps this map and its cards true (`python3 contrib/projectmap/check_map.py`).

## What the project is

hansa is a file-based desk for a team of AI coding agents: a coordinator plans the work, workers do one task each in a sandbox, hansa checks, merges and, once the principal says yes, releases it. The command line, the web page and the agents all read the same plain files in one folder; see the [README](../../README.md).

## Modules

| Card | Modules | Responsible for |
|---|---|---|
| [run](run.md) | `hansa/run.py` | The server's round: sandboxes, workers' runs and results, checks, merges, lane tries, provider rests and probes. |
| [cli](cli.md) | `hansa/cli.py`, `hansa/card.md`, `hansa/__main__.py`, `hansa/no-signature` | The `hansa` command, who may run each subcommand, the coordinator's card and help topics, and its start. |
| [helpers](helpers.md) | `hansa/agents`, `hansa/helper_bash.py`, `hansa/helper_spawn.py` | The coordinator's scout, reviewer and operator, and the hooks that hold them. |
| [desk](desk.md) | `hansa/desk.py`, `hansa/states.py`, `hansa/outside.py`, `hansa/history.py` | The desk's files: settings and their owners, keys, task records, events, locks and path rules. |
| [views](views.md) | `hansa/views.py`, `hansa/page_messages.py` | What status, show, explain and the page say about the work, and the codes for the page's Chinese. |
| [page](page.md) | `hansa/ui.html`, `hansa/web.py` | The principal's page and its authenticated API. |
| [release](release.md) | `hansa/release.py`, `hansa/changelog.py` | Releases: what goes out, its scan, the principal's answer, the target's run and watch, and the changelog. |
| [bringing up](bringing-up.md) | `hansa/up.py`, `hansa/menu.py`, `hansa/doctor.py`, `hansa/plugin.py`, `hansa/mod`, `bin`, `hansa/__init__.py`, `hansa/account.py`, `install.sh` | Installing, the launcher, the menu, saved starts and `hansa up`, the coordinator's mod, and the desk's account on Linux. |
| [notify](notify.md) | `hansa/notify.py` | Followers that tell a coordinator's session what it waits for, through its inbox. |
| [alerts](alerts.md) | `hansa/alert.py`, `hansa/alert_*.py`, `hansa/aes.py` | Alerts to the principal: the alert command and push services. |
| [records](records.md) | `hansa/goals.py`, `hansa/gaps.py`, `hansa/notes.py`, `hansa/cost.py`, `hansa/after.py`, `hansa/rests.py` | Goals and decisions, verification findings, notes, cost, queuing after merges, and shared provider rests. |
| [resources](resources.md) | `hansa/disk.py`, `hansa/memory.py` | Free space and memory floors that hold new starts, and the daily trim. |
| [worker support](worker-support.md) | `hansa/worker_agent.py`, `hansa/worker_monitor.py`, `hansa/project_files.py`, `hansa/srt_output.py`, `hansa/pictures.py`, `hansa/attach.py` | A worker's hooks, its project settings put back, sandboxed output, its pictures and a task's attachments. |
| [bench](bench.md) | `hansa/bench`, `contrib/bench` | The optional Linux VM bench for workers' checks. |
| [example](example.md) | `hansa/example` | `hansa example`: the sample project, desk and first task. |
| [Codex adapter](codex.md) | `contrib/codex` | Workers on OpenAI's Codex command line. |
| [Antigravity adapter](antigravity.md) | `contrib/antigravity` | Workers on Google's Antigravity command line. |
| [project map kit](projectmap.md) | `contrib/projectmap` | The checker, lister and forms that keep this map true. |
| [tests](tests.md) | `tests` | hansa's test suite, its runner and stand-ins. |

## Main flows

- **A task, from `hansa add` to a merge:** `cli` → `desk` (with `after`, `attach`) → `run` (round, start; `project_files`, `worker_agent`) → `run` (finish, check; `pictures`) → `desk` → `notify` → `views` (`hansa show`) → `cli` (`hansa merge`) → `run` (merge check, land) → `desk` → `notify`.
- **A release:** `cli` (`hansa release`) → `release` (ask, scan) → `desk` → `alert` → `ui.html` and `web`, or `cli` (the one-time code) → `release` (answer) → `run` (round) → `release` (start, finish, watch) → `desk` → `notify` and `alert`.
- **An alert:** `desk` (event) → `alert` (from event, queue) → `alert` (the server's thread, gathering) → the principal's command, and `alert_push` → `alert_services` → `alert_http`.
- **The coordinator's session starting and hearing from hansa:** `bin` → `cli` (card, helpers, rules) → `plugin` → `up` (record) → `notify` (follower) → `notify` (read the log, message, post to the inbox); turn hooks → `up` → `notify` (repost or alert).
- **A page request:** `ui.html` (`api`) → `web` (token, outside rule) → `views`, `desk`, `cost`, `goals` or `release` → `page_messages` → `ui.html` (render, Chinese text).
- **A provider's rest:** `run` (finish reads a limit) → `rests` → `desk` (provider state) → `notify` and `views` (waiting reasons) → `run` (probe) → `rests` (rest ends).

## To change this, go there

| You want to change | Card |
|---|---|
| a lane's settings, its check, setup or merge check | [cli](cli.md) (`hansa lane`), [desk](desk.md) (fields and checks), [run](run.md) (how they run) |
| the sandbox's lists: what a run may read, write or reach | [run](run.md), [desk](desk.md) (path rules) |
| providers, their models, keys and connections | [desk](desk.md), [run](run.md) (`provider_env`), [page](page.md) |
| a provider's rest after a limit, and its end | [run](run.md), [records](records.md) (`rests`) |
| release targets, the yes, one-time codes, forbidden words | [release](release.md) |
| alerts and push services | [alerts](alerts.md) |
| what the coordinator hears, and when | [notify](notify.md) |
| the page's wording, layout, and its Chinese | [page](page.md), [views](views.md) (`page_messages`) |
| what `hansa status`, `show` or `explain` print | [views](views.md) |
| the card and the help topics | [cli](cli.md) |
| a command's options or who may run it | [cli](cli.md) |
| cost and prices | [records](records.md) (`cost`), [desk](desk.md) (`prices`) |
| goals and decisions, findings, notes | [records](records.md) |
| task states | [desk](desk.md) (`states`) |
| free space and memory floors, the daily trim | [resources](resources.md) |
| `hansa up`, the menu, `hansa doctor`, the installer, the coordinator's mod | [bringing up](bringing-up.md) |
| the scout, reviewer and operator | [helpers](helpers.md) |
| a worker's pictures, attachments, subagents | [worker support](worker-support.md) |
| the bench | [bench](bench.md) |
| the sample from `hansa example` | [example](example.md) |
| the Codex adapter | [Codex adapter](codex.md) |
| the Antigravity adapter | [Antigravity adapter](antigravity.md) |
| this map's checker | [project map kit](projectmap.md) |
| the tests and their runner | [tests](tests.md) |
