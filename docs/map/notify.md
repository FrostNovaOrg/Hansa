# `hansa/notify.py`

## Responsibility

How a coordinator's Claude Code session hears from hansa. A follower, one small background process per session and desk, reads the event log from where it left off, picks what that session waits for (its tasks' and verifications' ends, merge checks, provider rests and readiness, release answers and ends, the server stopping, free space and memory), and posts one message to the session's inbox, a local Unix socket. It also watches whether the session hears and how its turns end, and tells [alerts](alerts.md) when the principal must step in. It does not decide what an alert says to the principal, nor start the session ([cli](cli.md), [bringing up](bringing-up.md)).

## Where to enter

- `hansa/notify.py::start` and `hansa/notify.py::turn_on`: starting the follower for a session (`hansa coordinator`, `hansa notify on`).
- `hansa/notify.py::follow`: the follower's loop, until the session's process ends.
- `hansa/notify.py::items_for` and `hansa/notify.py::message`: which events this session hears, and the message's text.
- `hansa/notify.py::post`: one message to the inbox.
- `hansa/notify.py::handle` and `hansa/notify.py::cmd_feed`: the desk owner's side, when root's follower reads an account's desk.
- `hansa/notify.py::Watch` and `hansa/notify.py::Turns`: a session that does not hear, and turns an API error ended.
- `hansa/notify.py::server_news`: what the follower says about the server's health.
- `hansa/notify.py::hears`: whether a session has a live follower.

## Data

`.hansa/followers/` (one record per follower: session, socket, read position, last seen, last post, and the follower's own state, lock and log), and the turn records the session's hooks write, which it reads.

## Dependencies

It imports `desk`, `run`, `disk`, `states`, `account` and the package at load; `views`, `up`, `after`, `release` and `alert` inside functions. `cli`, `up`, `cost`, `goals`, `menu` and `views` import it at load, so a new load-time import here from any of them makes a cycle; `plugin` and `alert` import it inside functions.

## Traps

- A follower runs itself again on new code when hansa's files change, from where it was; a change to what it keeps between rounds must survive that.
- A task goes to the session that made it, if that session has a live follower, else to every follower; desk-wide events go to all. Keep that rule when adding a kind of message.
- A sandboxed test run cannot make a Unix socket: under the tests' switch, `post` writes to a capture file instead. Keep that path only under the switch.
- Root's follower on an account's desk neither reads nor writes there; it asks the account's hansa for the log.

## Parts of the file

- `LIVE_SECONDS` to `read_log`: sessions, live followers, and reading the event log from a saved position.
- `_next_step` to `waits_review`: events turned into messages, assigned to sessions, and outstanding reviews.
- `_srt_ran` to `cmd_feed`: the desk owner's side of registration, the feed, liveness and the end.
- `source` to `message`: reaching the desk directly or through its account, and preparing and posting messages.
- `agents_rows` to `Watch`: session names and activity, and when a waiting session or review calls for an alert.
- `TURN_WAIT` to `missed_head`: turn outcomes, and when failed turns call for a repost or an alert.
- `CODE_SETTLE` to `_deliver`: the follower's loop, its restart across upgrades, server health and retried delivery.
- `spawn` to `names`: starting, stopping, listing and naming followers, and their sockets.

## Documentation

[Hearing from hansa](../desk.md#hearing-from-hansa), [Concepts](../concepts.md#how-work-moves).
