# `hansa/up.py`, `hansa/menu.py`, `hansa/doctor.py`, `hansa/plugin.py`, `hansa/mod`, `bin`, `hansa/__init__.py`, `hansa/account.py`, `install.sh`

## Responsibility

Installing hansa and bringing a desk up: the installer and the `hansa` launcher, the package's identity (its build, what ships, the session variables every command drops), the installation check, the account's list of desks, the saved starts of the server and the coordinator's session and their restart in tmux (`hansa up`), the principal's terminal menu, the coordinator's mod (a Claude Code plugin with its status line and idle compaction), and, on Linux, running commands as the desk's account. The coordinator's start itself is [cli](cli.md)'s (`cmd_coordinator`); hearing from hansa is [notify](notify.md)'s.

## Where to enter

- `hansa/up.py::desk_up` and `hansa/up.py::all_desks_up`: `hansa up` for one desk or all listed ones.
- `hansa/up.py::record_start` and `hansa/up.py::server_up`: the server's saved start and its restart.
- `hansa/up.py::record_coordinator` and `hansa/up.py::coordinator_up`: the coordinator's saved start and its restart.
- `hansa/up.py::place_card`: the card's copy where the session reads it.
- `hansa/up.py::list_desk`: the account's desk list.
- `hansa/plugin.py::plan` and `hansa/plugin.py::summary`: whether the mod loads, and the status line's data; `hansa/mod/hooks/register.js` is the mod.
- `hansa/menu.py::run` and `hansa/doctor.py::check`.
- `hansa/account.py::switch`: running a command again as the desk's account.
- `hansa/__init__.py::without_session` and `hansa/__init__.py::shipped`: the dropped session identity and the shipped files.

## Data

`.hansa/serve-start.json`, `.hansa/coordinator.json`, the server's log, the turn records, the mod's copy in `.hansa/coordinator-mod/`, and the account's list of desks outside any desk.

## Dependencies

`up` imports `desk`, `run`, `notify` and `account` at load, and `cli`, `plugin` and `views` inside functions; `cli`, `cost`, `menu`, `views` and `plugin` import `up` at load, `run`, `notify`, `alert`, `desk` and `rests` inside functions. `plugin` reaches most reporting modules inside `summary`. The package itself imports nothing of hansa, and `account` only the package, so both load first. `bin/hansa` runs this checkout's package, not one in the current folder.

## Traps

- A restart replays only what the start recorded, and refuses a recorded program that is not hansa's or claude; a new start option needs its record and its replay.
- The mod is loaded only into the coordinator's session; workers must never get it. Its tests run in Claude Code's kit (`tests/test_mod.py`).
- A new file under `hansa/` ships only if `shipped` says so.
- On macOS a desk belongs to whoever runs hansa; the account switch is Linux's alone.

## Parts of `hansa/up.py`

- `DEFAULTS` to `forget_desk`: the installation, the tmux server and the account's list of desks.
- `record_start` to `server_up`: the server's start record, its log and pane, and bringing it back.
- `unpicked` to `notify_replay_words`: launch arguments rebuilt with the conversation, settings and permission options that apply.
- `TURNS_DIR` to `resumed`: the coordinator's turn outcomes, tied to sessions and processes.
- `UNKNOWN` to `desktop_step`: which conversation to resume, and interactive, root-handoff and desktop sessions.
- `_keep` to `notify_on_line`: the coordinator's and follower's start records, and what a restart can replay.
- `UNRULED` to `_card_note`: the coordinator's rules, the card's import, local copies, Git exclusions and stale copies.
- `ALLOWED_WHOLE` to `coordinator_up`: the coordinator's permissions and launch arguments, attaching to a pane or starting it.
- `_same_file` to `all_desks_up`: recorded programs and environments checked before restarting one desk or all.

## Documentation

[Getting started](../getting-started.md), [Starting the server and the coordinator again](../desk.md#starting-the-server-and-the-coordinator-again), [The coordinator as root](../linux-server.md#the-coordinator-as-root-the-desk-as-an-ordinary-account), [The coordinator's mod](../testing.md#the-coordinators-mod), [A Claude Code session's identity](../who-changes-what.md#a-claude-code-sessions-identity-and-the-pages-token).
