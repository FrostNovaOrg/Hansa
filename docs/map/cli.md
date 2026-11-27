# `hansa/cli.py`, `hansa/card.md`, `hansa/__main__.py`, `hansa/no-signature`

## Responsibility

The `hansa` command: its parsers, argument checks, who may run each subcommand, and each `cmd_*`. Many call another module; `init`, `merge`, `retry`, `verify`, `lane`, `git`, `serve`'s loop and the coordinator's start do their work here. Also the card and the `hansa help` topics. Runs and queued merges are in [run](run.md), releases in [release](release.md), the text of status, show, diff and explain in [views](views.md), saved starts in [bringing up](bringing-up.md).

## Data

It writes a new desk's folders, first settings, `CLAUDE.md` and `PROJECT.md`; the card, helpers and permissions in the desk's `.claude` (old versions kept in `.hansa/`); a lane's `brief.md`; and in `.hansa/` the coordinator's start, the server's lock, the page's port and host. Later settings go through [desk](desk.md) (`hansa/cli.py::_save`).

## Dependencies

At load: `desk`, `run`, `states`, `views`, `release`, `notify`, `up`, `alert`, `cost`, `goals`, `gaps`, `notes`, `after`, `history`, `plugin`, `account`. Inside a function: `web`, `menu`, `doctor`, `disk`, `memory`, `changelog`, `attach`, `example`, the bench. Only `__main__` imports `cli` at load; `run`, `up` and the example inside a function.

## Where a change starts

- to add a command or an option: `hansa/cli.py::main`, then the command's `cmd_*`
- to change the hidden commands, and who is refused them: `hansa/cli.py::HIDDEN_COMMANDS`, `hansa/cli.py::hidden_refusal`
- to change who a release, stop, pause, to-do or gap mark is recorded as: `hansa/cli.py::acting_role`
- to change what `hansa init` makes or refuses: `hansa/cli.py::cmd_init`, `hansa/cli.py::init_desk`
- to change what `hansa add` refuses or says when it queues: `hansa/cli.py::cmd_add`, `hansa/desk.py::Desk.new_task`
- to change when `hansa merge` merges, refuses or queues a check: `hansa/cli.py::cmd_merge`, `hansa/run.py::merge_needs_check`
- to change a follow-up, a cancel or a close: `hansa/cli.py::cmd_retry`, `hansa/cli.py::cmd_cancel`, `hansa/cli.py::cmd_close`
- to change which lane verifies and what its worker is given: `hansa/cli.py::cmd_verify`, `hansa/cli.py::queue_verification`
- to change a lane's fields, its brief, its removal or its try: `hansa/cli.py::cmd_lane`, `hansa/desk.py::LANE_FIELD_SPECS`
- to change release targets' options: `hansa/cli.py::cmd_lane`, `hansa/desk.py::TARGET_FIELD_SPECS`
- to change a release request, the answer by code or a stop: `hansa/cli.py::cmd_release`, `hansa/release.py::ask`
- to change what `hansa git` lets the coordinator run: `hansa/cli.py::cmd_git`, `hansa/cli.py::GIT_READS`
- to change concurrency, the floors or `hansa hide`: `hansa/cli.py::cmd_disk_floor`, `hansa/cli.py::cmd_hide` and the `cmd_*` beside them
- to change goals, decisions, to-dos, gaps or notes commands: `hansa/cli.py::cmd_goal`, `hansa/cli.py::cmd_ask` and the `cmd_*` named for each
- to change `hansa serve`'s start, address or lock, or `hansa web`: `hansa/cli.py::cmd_serve`, `hansa/cli.py::cmd_web`
- to change the coordinator's start, model, helpers or `--clear-daily`: `hansa/cli.py::cmd_coordinator`, `hansa/cli.py::coordinator_desk`
- to change the coordinator's permission and deny rules: `hansa/cli.py::permissions`, `hansa/cli.py::cmd_coordinator`; `hansa/cli.py::launch_rules` for one `hansa up` launches
- to change `hansa notify` or `hansa wait`: `hansa/cli.py::cmd_notify`, `hansa/cli.py::cmd_wait`
- to change the card or a help topic: `hansa/card.md`, `hansa/cli.py::TOPICS` (and its page under `docs/`)
- to let a command stay root on a Linux desk: `hansa/cli.py::main`, `hansa/cli.py::_as_desk_account`

## Traps

- A test caps the card's size (`test_the_card_is_no_larger_than_its_limit`), and another wants every topic named in it; details go to `docs/` behind `More: hansa help TOPIC`.
- No topic name may equal a command, a lane subcommand or an explain target, their plural, or a prefix of one.
- A hidden command, but the session's own hooks (`hansa/cli.py::HOOK_COMMANDS`), is refused when called from a Claude Code session's shell; a new one is listed in `HIDDEN_COMMANDS` with who runs it.
- As root on a Linux desk owned by an ordinary account, a command reruns as that account (`hansa/cli.py::_as_desk_account`), root reading a `--file` and handing its text over; except `hansa bench run` and those `main` lists before that call.

## Parts of the file

- `CARD` to `acting_role`: help topics and command groups, hidden commands, and who ran a command.
- `answer_lane_refused` to `make_lane_repo`: making a desk and a lane's first repository and base.
- `desk_spellings` to `no_publish_with_options`: the coordinator's permission and deny rules.
- `_file_problem` to `cmd_diff`: `--file` text, init, example, add, status, desks, show and diff.
- `GIT_READS` to `_mergeable`: `hansa git` and its refusals, `hansa merge` and what must hold first.
- `cmd_retry` to `_lane_reaches`: retry, cancel, close, verify, and which lane reaches a change.
- `_stop_release` to `cmd_release`: release stops and answers, pause, wait, to-dos, goals, decisions, changelog, releases.
- `cmd_notify` to `cmd_ping`: notify, turn hook, launcher, follower, explain, cost, ping.
- `LOCK_WAIT` to `cmd_web`: the server's lock, host and loop, and up, menu, doctor and web.
- `cmd_coordinator` to `_bring`: the coordinator's start, rules, helpers, mod, card and records.
- `LANE_FIELDS` to `_lane_try_log`: saving settings, lanes, targets, worktrees, lane tries.
- `cmd_concurrency` to `cmd_notes`: concurrency, hidden paths, the floors, gaps and notes.
- `see_more` to `cmd_help`: the help index, topics taken from the pages, links made for the terminal.
- `_split_claude_args` to `main`: parsers, claude's arguments, `--version`, the desk's account, dispatch.

## Documentation

[Concepts](../concepts.md#everyday-commands), [The desk](../desk.md), [Who changes what](../who-changes-what.md), [CONTRIBUTING](../../CONTRIBUTING.md).
