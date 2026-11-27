# `hansa/notify.py`

## Responsibility

How a coordinator's Claude Code session hears from hansa: a follower (a process per session and desk) reads the event log from where it left off, picks the events that session should hear (task, verification and lane news, merges, releases, provider news, free space, memory, the server, srt), and posts them as a message to its inbox until the session ends or `hansa notify off` stops it. It watches refused posts, the session's status (waiting) and review work, and the turns its hooks record, and hands [alerts](alerts.md) the cases for the principal; it does not word them or start the session ([cli](cli.md), [bringing up](bringing-up.md)).

## Where a change starts

- to change what `hansa notify` or `hansa status` says sessions hear: `hansa/notify.py::list_text`, `hansa/views.py::status_text`
- to change `hansa notify on`/`off`, or an older inbox it moves: `hansa/notify.py::turn_on`, `hansa/notify.py::turn_off`
- to change how a session hansa starts (`hansa coordinator`, `hansa up`) hears: `hansa/cli.py::_notified`, `hansa/notify.py::start`
- to change which events are posted, or a task's line and next step: `hansa/notify.py::_item`, `hansa/notify.py::task_line`
- to change a merge check or merge message: `hansa/notify.py::_item`, `hansa/views.py::merge_failure_reason`
- to change a release answer, end, void or stop: `hansa/notify.py::_release_item`, `hansa/release.py::watch_text`
- to change a provider rest, credit or ready message: `hansa/notify.py::_item`, `hansa/views.py::ready_news`
- to change the server stopped, stuck or back lines: `hansa/notify.py::server_news`, `hansa/notify.py::_item`
- to change who hears a task, or a cancel's silence to its canceller: `hansa/notify.py::items_for`, `hansa/notify.py::hears_of`
- to change a message's header or shortened older lines: `hansa/notify.py::message`, `hansa/notify.py::short`
- to change retries, or the record of a refused or gone inbox: `hansa/notify.py::_deliver`, `hansa/alert.py::inbox_gone_text`
- to change what a fresh follower posts of what was missed: `hansa/notify.py::handle`, `hansa/notify.py::missed_head`
- to change what waits for review: `hansa/notify.py::waits_review`, `hansa/notify.py::reviews_for`
- to change the principal's `coordinator` alert cases: `hansa/notify.py::Watch`, `hansa/alert.py::from_follower`
- to change a repost after an API error ends a turn: `hansa/notify.py::Turns`, `hansa/notify.py::repost_text`

## Data

`.hansa/followers/` holds the register: a record per follower (session, socket, read position, last seen, last post, `hansa status`'s view). A follower's `<key>.state.json`, `.lock` and `.log` sit beside it, except for root on an account's desk, where `hansa/notify.py::private_dir` puts them under root's home. It reads the event log, task records, settings, releases, asks, the turn record `.hansa/coordinator-turns/<pid>.json` the hooks write.

## Dependencies

At load it imports `desk`, `run`, `disk`, `states`, `account` and the package; `views`, `up`, `after`, `release` and `alert` inside functions. `cli`, `up`, `cost`, `goals`, `menu` and `views` import it at load, so a new load-time import here from any of them makes a cycle; `plugin` and `alert` import it inside functions.

## Traps

- A follower restarts on hansa's Python files changing, from where it was; a new thing it keeps between rounds must survive `hansa/notify.py::_restart`.
- A task goes to its maker's session if that session has a live follower, else to all; desk-wide events go to all, and a cancellation not to its canceller. Keep that for a new message kind.
- A sandboxed test run cannot make a Unix socket: under `HANSA_TESTS=1`, `hansa/notify.py::post` writes to `HANSA_NOTIFY_CAPTURE` instead. Keep that under the switch.
- Root's follower on an account's desk keeps its files under root's home and asks the account's hansa (`hansa notify-feed`).

## Parts of the file

- `hansa/notify.py::LIVE_SECONDS` to `hansa/notify.py::gone`: module limits, key and id shapes, a command's session.
- `hansa/notify.py::register_dir` to `hansa/notify.py::read_log`: the register, liveness, who hears, the log.
- `hansa/notify.py::_next_step` to `hansa/notify.py::_process_folder`: a task's line, next step, start hint.
- `hansa/notify.py::_item` to `hansa/notify.py::_release_item`: one event as a key and line, per session or desk, releases too.
- `hansa/notify.py::items_for` to `hansa/notify.py::waits_review`: which items a session hears, work that waits for review.
- `hansa/notify.py::_srt_ran` to `hansa/notify.py::_server`: process and srt liveness, the record write, server state.
- `hansa/notify.py::handle` to `hansa/notify.py::cmd_feed`: the desk's answers to a follower's requests, turn record, `hansa notify-feed`.
- `hansa/notify.py::source` to `hansa/notify.py::private_dir`: direct or through the account's hansa, a follower's folder.
- `hansa/notify.py::clean` to `hansa/notify.py::message`: safe text, posting, a message's shape.
- `hansa/notify.py::agents_rows` to `hansa/notify.py::session_name`: the session's row, status and name from `claude agents --json`.
- `hansa/notify.py::NAME_FIRST` to `hansa/notify.py::Watch`: when status and name are looked up, the name kept, the alert cases.
- `hansa/notify.py::TURN_WAIT` to `hansa/notify.py::repost_text`: failed-turn kinds, reposts and alerts, the repost's text.
- `hansa/notify.py::refused_since` to `hansa/notify.py::missed_head`: the current refusal, the log, the missed header.
- `hansa/notify.py::CODE_SETTLE` to `hansa/notify.py::follow`: changed Python files, resuming, the follower's loop.
- `hansa/notify.py::server_news` to `hansa/notify.py::_deliver`: server health lines, posting with retries.
- `hansa/notify.py::spawn` to `hansa/notify.py::names`: starting, stopping, listing and naming followers, their sockets.

## Documentation

[Hearing from hansa](../desk.md#hearing-from-hansa), [Concepts](../concepts.md#how-work-moves), [Alerts](../releases.md#alerts).
