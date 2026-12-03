# `hansa/cli.py`, `hansa/card.md`, `hansa/__main__.py`, `hansa/no-signature`

## Responsibility

Parsers, argument checks, who may run each subcommand, and each `cmd_*`. `init`, `merge`, `retry`, `verify`, `lane`, `git`, the server loop and coordinator start work here. Also the card, help topics and `hansa/no-signature`, a gpg stand-in skipping signature checks for `hansa git` (`hansa/cli.py::NO_SIGNATURE`). See [run](run.md) for runs, [run checks](run-checks.md) for queued merges, [release](release.md) for releases, [views](views.md) for status, show, diff and explain text, and [bringing up](bringing-up.md) for saved starts.

## Data

Writes a new desk's folders, first settings, `CLAUDE.md` and `PROJECT.md`, the card, helpers and permissions in `.claude` (backups in `.hansa/`), and each lane's `brief.md`. In `.hansa/` it writes the coordinator's start, server lock and page port and host. Later settings use [desk](desk.md) (`hansa/cli.py::_save`).

## Dependencies

At load: `desk`, `run`, `states`, `views`, `release`, `notify`, `up`, `alert`, `cost`, `goals`, `gaps`, `notes`, `after`, `history`, `plugin`, `account`. In functions: `web`, `menu`, `doctor`, `disk`, `memory`, `changelog`, `attach`, `example`, the bench. Only `__main__` imports `cli` at load; `run`, `run_sandbox`, `up` and others in functions.

## Where a change starts

- a new command or option: `hansa/cli.py::main`, then its `cmd_*`
- hidden commands and who is refused them: `hansa/cli.py::HIDDEN_COMMANDS`, `hansa/cli.py::hidden_refusal`
- who a release, stop, pause, to-do or gap mark is recorded as: `hansa/cli.py::acting_role`
- what `hansa init` makes or refuses: `hansa/cli.py::cmd_init`, `hansa/cli.py::init_desk`
- what `hansa add` refuses or says when it queues: `hansa/cli.py::cmd_add`, `hansa/desk.py::Desk.new_task`
- when `hansa merge` merges, refuses or queues a check: `hansa/cli.py::cmd_merge`, `hansa/run_checks.py::merge_needs_check`
- a follow-up, cancel or close: `hansa/cli.py::cmd_retry`, `hansa/cli.py::cmd_cancel`, `hansa/cli.py::cmd_close`
- which lane verifies and what its worker is given: `hansa/cli.py::cmd_verify`, `hansa/cli.py::queue_verification`
- a lane's fields, brief, removal or try: `hansa/cli.py::cmd_lane`, `hansa/desk.py::LANE_FIELD_SPECS`
- release targets' options: `hansa/cli.py::cmd_lane`, `hansa/desk.py::TARGET_FIELD_SPECS`
- a release request, the answer by code or a stop: `hansa/cli.py::cmd_release`, `hansa/release.py::ask`
- what `hansa git` lets the coordinator run: `hansa/cli.py::cmd_git`, `hansa/cli.py::GIT_READS`
- concurrency, the floors or `hansa hide`: `hansa/cli.py::cmd_disk_floor`, `hansa/cli.py::cmd_hide` and the `cmd_*` beside them
- goal, decision, to-do, gap or note commands: `hansa/cli.py::cmd_goal`, `hansa/cli.py::cmd_ask` and the `cmd_*` named for each
- server start, address or lock: `hansa/cli.py::cmd_serve`
- `hansa/cli.py::cmd_web` prints the account key if usable, falling back for older servers
- the coordinator's start, model, helpers or `--clear-daily`: `hansa/cli.py::cmd_coordinator`, `hansa/cli.py::coordinator_desk`
- coordinator rules: `hansa/cli.py::permissions`, `hansa/cli.py::cmd_coordinator`, `hansa/cli.py::launch_rules` for `hansa up`, `hansa/cli.py::account_state_paths` for both state folders, shared with redaction via `hansa/desk.py::server_desks_file`
- `hansa notify` or `hansa wait`: `hansa/cli.py::cmd_notify`, `hansa/cli.py::cmd_wait`
- the card or a help topic: `hansa/card.md`, `hansa/cli.py::TOPICS` (and its page under `docs/`)
- `ping`, `changelog`, `example`, `desks`, `up`, `menu`, `doctor`, `pause` or `resume`: its `cmd_*`, as `hansa/cli.py::cmd_ping`; `--version`: `hansa/cli.py::_Version`
- a command that stays root on a Linux desk: `hansa/cli.py::main`, `hansa/cli.py::_as_desk_account`

## Traps

- Tests cap the card's size (`test_the_card_is_no_larger_than_its_limit`) and require every topic there. Details go in `docs/` behind `More: hansa help TOPIC`.
- Topics cannot match or prefix a command, lane subcommand, explain target or their plurals.
- Only hooks (`hansa/cli.py::HOOK_COMMANDS`) are allowed among hidden commands from Claude Code shells. Add new hidden commands and callers to `HIDDEN_COMMANDS`.
- As root on a Linux desk owned by an ordinary account, a command reruns as the owner (`hansa/cli.py::_as_desk_account`), root passing a `--file`'s text; except `hansa bench run` and those `main` lists before that call.

## Parts of the file

- `CARD` to `acting_role`: help topics, command groups, hidden commands, who ran a command.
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
- `see_more` to `cmd_help`: the help index, topics from the pages, links for the terminal.
- `_split_claude_args` to `main`: parsers, claude's arguments, `--version`, the desk's account, dispatch.

## Documentation

[Concepts](../concepts.md#everyday-commands), [The desk](../desk.md), [Who changes what](../who-changes-what.md), [CONTRIBUTING](../../CONTRIBUTING.md).
