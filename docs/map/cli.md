# `hansa/cli.py`, `hansa/card.md`, `hansa/__main__.py`, `hansa/no-signature`

## Responsibility

The `hansa` command: its parsers, who may run each subcommand, the checks on its arguments, and the call into the module that does the work. Also the coordinator's interface: the card it reads on every turn and the `hansa help` topics, and the start of the coordinator's session with its rules. The work itself is elsewhere: runs and merges in [run](run.md), releases in [release](release.md), the text it prints in [views](views.md), the saved starts in [bringing up](bringing-up.md).

## Where to enter

- `hansa/cli.py::main`: the parsers and the dispatch to `cmd_*`.
- `hansa/cli.py::cmd_add`, `hansa/cli.py::cmd_merge`, `hansa/cli.py::cmd_retry`, `hansa/cli.py::cmd_release`: the commands a task's life passes through.
- `hansa/cli.py::cmd_lane` and `hansa/cli.py::LANE_FIELDS`: a lane's settings and release targets.
- `hansa/cli.py::cmd_coordinator` and `hansa/cli.py::coordinator_desk`: the coordinator's start, its card, helpers and permissions; `hansa/cli.py::launch_rules` for the deny rules.
- `hansa/cli.py::TOPICS` and `hansa/cli.py::cmd_help`: the help topics, each a section of a page under `docs/`.
- `hansa/cli.py::HIDDEN_COMMANDS`: the commands hansa and the session's hooks run, with no help text.
- `hansa/card.md`: the coordinator's standing instructions.
- `hansa/cli.py::GIT_READS` and `hansa/cli.py::NO_SIGNATURE`: the Git commands `hansa git` lets a review run, and the stand-in it gives Git for signature programs (`hansa/no-signature`, which checks nothing and fails).

## Data

The desk's `CLAUDE.md` and its `.claude` folder (the card's copy, the helpers' definitions, the session's permissions), the coordinator's start record and the server's lock and page address. Everything else it changes through [desk](desk.md).

## Dependencies

At load it imports most modules: `desk`, `run`, `views`, `release`, `notify`, `up`, `alert`, `cost`, `goals` and others. It imports `web`, `menu`, `doctor`, `disk`, `memory`, `changelog`, `attach`, `example` and the bench inside the command that needs them. Nothing imports `cli` at load but `__main__`; `run`, `up` and the example import it inside a function only.

## Traps

- A test caps the card's size (`test_the_card_is_no_larger_than_its_limit`); details go to a page under `docs/` with a `More: hansa help TOPIC` pointer. If the card and a page state the same fact, change both.
- No topic name may equal or prefix a command, a lane subcommand or an explain target; a test holds it.
- A hidden command is refused when it is called from a Claude Code session's shell; a new one needs its caller in `HIDDEN_COMMANDS`.
- On a Linux server whose desk belongs to an ordinary account, a command run as root runs itself again as that account (`hansa/cli.py::_as_desk_account`, through `hansa/account.py::switch`), except the commands `hansa/cli.py::main` lists before that call. A new command that must stay root, or reads its own account's files, joins that list.

## Parts of the file

- `CARD` to `no_publish_with_options`: help topics and command roles, desk and repository setup, the coordinator's permission rules.
- `_file_problem` to `cmd_diff`: task input, init and example, queuing, and the status, desk, task and diff commands.
- `GIT_READS` to `_mergeable`: the Git commands a review may run, and whether a task may merge.
- `cmd_retry` to `_lane_reaches`: retry, follow-up, cancel, close and verify, and which lane reaches a change.
- `_stop_release` to `cmd_release`: release answers and stops, pause and wait, to-dos, goals, decisions, changelog and release requests.
- `cmd_notify` to `cmd_ping`: session and turn notifications, explain, cost and the provider ping.
- `LOCK_WAIT` to `cmd_web`: the server's start and lock, its loop, and up, menu, doctor and web.
- `cmd_coordinator` to `_bring`: the coordinator's start with its rules, helpers, mod and card, and its records.
- `LANE_FIELDS` to `_lane_try_log`: lanes and targets, their worktrees, and lane tries.
- `cmd_concurrency` to `cmd_notes`: concurrency, hidden paths, the free space and memory floors, gaps and notes.
- `see_more` to `cmd_help`: the help index, sections taken from the pages and links rewritten for the terminal.
- `_split_claude_args` to `main`: the parsers, the arguments handed on to Claude Code, the desk's account and the dispatch.

## Documentation

[Concepts](../concepts.md#everyday-commands), [The desk](../desk.md), [Who changes what](../who-changes-what.md), [CONTRIBUTING](../../CONTRIBUTING.md).
