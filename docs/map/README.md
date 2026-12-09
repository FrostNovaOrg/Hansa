# Project map

This page and its cards say which module a change belongs in and where to enter it, without reading the code. The layout of the docs and tests and the rules for contributing are in [CONTRIBUTING](../../CONTRIBUTING.md); the words (desk, lane, task, principal, coordinator) are in [Concepts](../concepts.md). The [file list](files.md) is generated; a test keeps this map and its cards true (`python3 contrib/projectmap/check_map.py`).

## What the project is

hansa is a file-based desk for a team of AI coding agents: a coordinator plans the work, workers do one task each in a sandbox, hansa checks, merges and, once the principal says yes, releases it. The command line, the web page and the agents all read the same plain files in one folder; see the [README](../../README.md).

## Modules

| Card | Modules | Responsible for |
|---|---|---|
| [run](run.md) | `hansa/run.py` | Dispatch and recovery, bench access, probe scheduling and the server's records. The dispatcher sends finished runs to [run results](run-results.md). |
| [run records](run-records.md) | `hansa/run_records.py` | Worker sessions, usage, progress and verifier verdicts. Bounded log reads, key redaction and publication. |
| [run processes](run-processes.md) | `hansa/run_processes.py` | Process identity, restart recovery, process groups and cleanup, memory kills and server liveness. |
| [run worktrees](run-worktrees.md) | `hansa/run_worktrees.py` | Worktree preparation, Git write boundaries, staging, commits and change scans before landing. |
| [run sandbox](run-sandbox.md) | `hansa/run_sandbox.py` | Sandbox settings and probes, worker tools, temporary folders and lane-command scripts. |
| [run checks](run-checks.md) | `hansa/run_checks.py` | Task checks, lane tries, verification and merge requirements, queued merge checks and landing. |
| [run providers](run-providers.md) | `hansa/run_providers.py` | Provider environments, failure diagnostics, rests, probes and queue waiting reasons. |
| [run workers](run-workers.md) | `hansa/run_workers.py` | Worker and verifier instructions, launch, continued conversations, background resumes and ceiling reports. |
| [run results](run-results.md) | `hansa/run_results.py` | Worker outcomes, interrupted and lost runs, blocked output and its review. |
| [cli](cli.md) | `hansa/cli.py`, `hansa/card.md`, `hansa/__main__.py`, `hansa/no-signature` | The `hansa` command, who may run each subcommand, the coordinator's card and help topics, and its start. |
| [helpers](helpers.md) | `hansa/agents`, `hansa/helper_bash.py`, `hansa/helper_spawn.py` | The coordinator's scout, reviewer and operator, and the hooks that hold them. |
| [desk](desk.md) | `hansa/desk.py`, `hansa/states.py`, `hansa/outside.py`, `hansa/history.py` | The desk's files: settings and their owners, keys, task records, events, locks and path rules. |
| [views](views.md) | `hansa/views.py`, `hansa/page_messages.py` | What status, show, explain and the page say about the work, and the codes for the page's Chinese. |
| [page](page.md) | `hansa/ui.html` | The principal's page and its authenticated API. |
| [forwarding](forwarding.md) | `hansa/web.py` | Desk routes, request forwarding, desk summaries and the header desk menu. |
| [release](release.md) | `hansa/release.py`, `hansa/changelog.py` | Releases: what goes out, its scan, the principal's answer, the target's run and watch, and the changelog. |
| [bringing up](bringing-up.md) | `hansa/up.py`, `hansa/menu.py`, `hansa/doctor.py`, `hansa/plugin.py`, `hansa/mod`, `bin`, `hansa/__init__.py`, `hansa/account.py`, `install.sh` | Installing, the launcher, the menu, `hansa doctor`, saved starts and `hansa up`, the coordinator's mod, and the desk's account on Linux. |
| [notify](notify.md) | `hansa/notify.py` | Followers that tell a coordinator's session, through its inbox, of its tasks and of events of the whole desk. |
| [alerts](alerts.md) | `hansa/alert.py`, `hansa/alert_*.py`, `hansa/aes.py` | Alerts to the principal: the alert command and push services. |
| [records](records.md) | `hansa/goals.py`, `hansa/gaps.py`, `hansa/notes.py`, `hansa/cost.py`, `hansa/price_catalog.py`, `hansa/after.py`, `hansa/rests.py` | Goals and decisions, verification findings, notes, cost and on-demand catalog prices, queuing after merges, and shared provider rests. |
| [resources](resources.md) | `hansa/disk.py`, `hansa/memory.py` | Free space and memory floors that hold new starts, and the daily trim. |
| [worker support](worker-support.md) | `hansa/worker_agent.py`, `hansa/worker_monitor.py`, `hansa/project_files.py`, `hansa/srt_output.py`, `hansa/pictures.py`, `hansa/attach.py` | A worker's hooks, its project settings put back, sandboxed output, its pictures and a task's attachments. |
| [bench](bench.md) | `hansa/bench`, `contrib/bench` | The optional Linux VM bench for workers' checks. |
| [example](example.md) | `hansa/example` | `hansa example`: the sample project, desk and first task. |
| [Codex adapter](codex.md) | `contrib/codex` | Workers on OpenAI's Codex command line. |
| [Antigravity adapter](antigravity.md) | `contrib/antigravity`, `hansa/coord_antigravity.py`, `hansa/acp_host`, `hansa/auto_approve`, `hansa/project_memory` | Antigravity workers and Route 2A ACP coordinator (TUI, auto-approval classifier, helper broker, Hansa's project-memory engine). |
| [project map kit](projectmap.md) | `contrib/projectmap` | The checker, lister and forms that keep this map true. |
| [tests](tests.md) | `tests` | hansa's test suite, its runner and stand-ins. |

## Main flows

- **A task, from `hansa add` to a merge:** `cli` → `desk` (with `after`, `attach`) → `run` (round) → `run_workers` (start; `run_worktrees` prepares the checkout, `run_providers` builds the environment, `run_sandbox` sets permissions and installs the worker hooks) → `run_results` (finish; `run_checks` runs the task check, `run_worktrees` commits the work, `run_processes` stops leftovers, `run_records` reads verdicts and publishes output, `pictures`) → `desk` → `notify` → `views` (`hansa show`) → `cli` (`hansa merge`: merges at once, or queues a merge check or a wait) → `run_checks` (merge check, land; `run_worktrees` scans the change) → `desk` → `notify`.
- **A release:** `cli` (`hansa release`), or `run` (round) → `release` (tick, after merges) → `release` (ask, scan) → `desk` → `alert` → the answer, from `ui.html` and `web` (alert or not) or `cli` (the one-time code) → `release` (answer; a ticked target goes out without one) → `run` (round) → `release` (start, finish, watch) → `desk` → `notify` and `alert`.
- **An alert from an event** (others start in `alert`'s own thread or in `notify`): `desk` (event) → `alert` (from event, queue) → `alert` (the server's thread, gathering) → the principal's command, and `alert_push` → `alert_services` → `alert_http`.
- **The coordinator's session starting and hearing from hansa:** `bin` → `cli` (card, helpers, rules) → `plugin` → `up` (record) → `notify` (follower; or `hansa notify on` from a session already running) → `notify` (read the log, message, post to the inbox); turn hooks → `up` → `notify` (repost or alert).
- **A page request:** `ui.html` (`api`) → `web` (token, outside rule) → `views`, `desk`, `cost`, `goals`, `notes`, `gaps` (verification notes), `history` (settings history), `pictures` or `release` (with `page_messages` where hansa's own sentences are shown) → `ui.html` (render, Chinese text).
- **A provider's rest:** `run_results` (finish) → `run_providers` (reads a limit and decides the rest) → `rests` → `desk` (provider state) → `notify`, `views` (waiting reasons) and, for a credit or model rest, `alert` → `run` (schedules the probe) → `run_providers` (checks the provider) → `rests` (rest ends; or `desk` and `web`, on a new key or a confirmed top-up); a timed rest also ends by itself when its time is up.

## To change this, go there

| You want to change | Card |
|---|---|
| a lane's settings: a field, its check, setup or merge check | [cli](cli.md) (`hansa lane`), [desk](desk.md) (fields and checks), [run workers](run-workers.md) (setup command), [run sandbox](run-sandbox.md) (lane commands), [run checks](run-checks.md) (task and merge checks, lane tries), [views](views.md) (`hansa explain lane`), [page](page.md) (the lane's facts on the page), [tests](tests.md) (whole lists of fields) |
| the sandbox's lists: what a run may read, write or reach | [run sandbox](run-sandbox.md), [run worktrees](run-worktrees.md) (Git write boundaries), [desk](desk.md) (path rules), [cli](cli.md) (`hansa lane`, `hansa hide`), [views](views.md) (`hansa explain lane`), [page](page.md) (what workers may not read) |
| providers, their models, keys and connections | [desk](desk.md), [run providers](run-providers.md) (`provider_env`), [page](page.md), [views](views.md) (`hansa explain provider`) |
| a provider's rest after a limit, and its end | [run providers](run-providers.md), [records](records.md) (`rests`), [views](views.md) (waiting reasons, `page_messages`), [page](page.md) (rests and their Chinese), [notify](notify.md) (what the coordinator is told) |
| release targets, the yes, one-time codes, forbidden words | [release](release.md), [cli](cli.md) (`hansa lane target`, `hansa release`), [desk](desk.md) (target fields), [page](page.md) (the answer, approvals, forbidden words) |
| alerts and push services | [alerts](alerts.md), [page](page.md) (the alert settings), [desk](desk.md) (who saves them) |
| what the coordinator hears, and when | [notify](notify.md), [alerts](alerts.md) (when the principal is told instead) |
| the page's wording, layout, and its Chinese | [page](page.md), [views](views.md) (`page_messages`) |
| desk forwarding, `/api/desks` or the header desk menu | [forwarding](forwarding.md), [views](views.md) (desk summaries and eligibility) |
| what `hansa status`, `show` or `explain` print | [views](views.md) |
| the card and the help topics | [cli](cli.md) |
| a command's options or who may run it | [cli](cli.md) |
| cost and prices | [run records](run-records.md) (worker usage), [records](records.md) (`cost`), [desk](desk.md) (`prices`), [views](views.md) (`hansa cost`'s text), [page](page.md) (the cost tab and prices) |
| goals and decisions, findings, notes | [records](records.md), [cli](cli.md) (the commands), [views](views.md), [page](page.md) (their tabs) |
| task states | [desk](desk.md) (`states`), [views](views.md), [page](page.md) (their names in both languages), [tests](tests.md) (the vocabulary tests) |
| free space and memory floors, the daily trim | [resources](resources.md), [cli](cli.md) (`hansa disk-floor`, `memory-floor`), [views](views.md) (status) |
| `hansa up`, the menu, `hansa doctor`, the installer, the coordinator's mod | [bringing up](bringing-up.md) |
| the scout, reviewer and operator | [helpers](helpers.md), [page](page.md) (the helpers' model and effort) |
| a worker's pictures, attachments, subagents | [worker support](worker-support.md), [views](views.md) and [page](page.md) (where pictures show) |
| the bench | [bench](bench.md), [run](run.md) (hand-ins in the round), [cli](cli.md) (`hansa bench`) |
| the sample from `hansa example` | [example](example.md) |
| the Codex adapter | [Codex adapter](codex.md), [run providers](run-providers.md) and [desk](desk.md) (the provider's kind and settings), [page](page.md) (its fields) |
| the Antigravity adapter | [Antigravity adapter](antigravity.md), [run providers](run-providers.md) and [desk](desk.md) (the provider's kind and settings), [page](page.md) (its fields) |
| this map's checker | [project map kit](projectmap.md) |
| the tests and their runner | [tests](tests.md) |
