# `hansa/up.py`, `hansa/menu.py`, `hansa/doctor.py`, `hansa/plugin.py`, `hansa/mod`, `bin`, `hansa/__init__.py`, `hansa/account.py`, `install.sh`

## Responsibility

Installing and bringing a desk up: the installer and the launcher, the package's identity (build, shipped files, dropped session variables), the installation check, the account's list of desks, the saved starts of server and coordinator and their restart (`hansa up`, in tmux or not), the menu, the mod (status line, idle compaction, daily clear, model and effort), and, on Linux, commands as the desk's account. The coordinator's start itself is [cli](cli.md)'s (`cmd_coordinator`); hearing is [notify](notify.md)'s.

## Where to enter

- `hansa/up.py::desk_up`, `hansa/up.py::server_up`, `hansa/up.py::coordinator_up`: `hansa up`.

## Data

`.hansa/serve-start.json` and `.hansa/coordinator-start.json` (the saved starts; `.hansa/coordinator.json`, who ran it and when, is [cli](cli.md)'s), `.hansa/serve.log`, the turn records in `.hansa/coordinator-turns/`, the card's copies and lists, the mod's copy and its records under `.hansa/coordinator-mod/` (root's copy under root's home), `statusline.json` in the desk's folder, and the account's desk list.

## Dependencies

`up` imports `desk`, `run`, `notify` and `account` at load and `cli`, `plugin` and `views` in functions; `cli`, `cost`, `menu`, `views`, `plugin` and `example` import `up` at load, `run_sandbox`, `notify`, `alert`, `desk` and `rests` inside functions. The package imports no hansa modules. `account` imports only the package, so both load first. `bin/hansa` runs this checkout's package, not one in the current folder.

## Traps

- A restart replays its recorded hansa, options and launch variables, and refuses a recorded program that is not hansa's or claude; a new option needs its record and replay.
- The mod is loaded only into the coordinator's session; workers never get it. Its tests run in Claude Code's kit (`tests/test_mod.py`).
- A new file under `hansa/` ships only if `shipped` says so.
- On macOS a desk belongs to whoever runs hansa; the account switch is Linux's alone.

## Parts of `hansa/up.py`

- `DEFAULTS` to `forget_desk`: the constants, launcher, launch environment, tmux and the account's desk list.
- `record_start` to `server_up`: the server's start record and restart, and the pane command keeping a failed coordinator start's screen.
- `unpicked` to `notify_replay_words`: claude's words edited (picks, rules, settings, notify starts).
- `TURNS_DIR` to `resumed`: turn records by session and pid, the status lines on them, and resume words.
- `UNKNOWN` to `desktop_step`: the conversation a start picks and records, who may record it, interactive, running and desktop sessions.
- `_keep` to `notify_on_line`: the coordinator's start records (hansa coordinator's, notify on's), what a restart replays, and new versus older desks.
- `UNRULED` to `_card_note`: the recorded session's rules; the card's import, copies, exclusions and note.
- `ALLOWED_WHOLE` to `coordinator_up`: allow rules, refused words, question switches and their lines; attaching, starting.
- `_same_file` to `all_desks_up`: recorded programs and environments checked before a restart; the texts for none or a listed desk.

## Where a change starts

- to change what `hansa up` starts, or `--all` visits: `hansa/up.py::desk_up`, `hansa/up.py::all_desks_up`
- to change how the server comes back (record, options, log, pane): `hansa/up.py::record_start`, `hansa/up.py::server_up`
- to change which conversation the coordinator resumes: `hansa/up.py::restart_plan`, `hansa/up.py::conversation_plan`
- to change what `hansa up` refuses to start: `hansa/up.py::recorded_start_problem`
- to change what `hansa up` says outside a desk, or its menu: `hansa/up.py::no_desk_text`, `hansa/cli.py::cmd_up`
- to change what a start records: `hansa/up.py::record_coordinator`, `hansa/up.py::record_session`
- to change what `hansa notify on` and `hansa explain notify` say: `hansa/up.py::notify_on_line`, `hansa/views.py::explain_text`
- to change what `hansa status` says of the coordinator and its turns: `hansa/up.py::coordinator_line`, `hansa/up.py::turn_line`
- to change what the coordinator may run unasked, or which words it refuses: `hansa/up.py::allow_rules`, `hansa/up.py::SESSION_REFUSED_WORDS`
- to change whether the mod loads or `--autocompact` is passed: `hansa/plugin.py::plan`, `hansa/plugin.py::version_problem`
- to change the coordinator's status line: `hansa/plugin.py::summary`, `hansa/mod/hooks/register.js::lineText`
- to change idle compaction or the daily clear: `hansa/mod/hooks/register.js::decide`, `hansa/plugin.py::parse_window`
- to change what `hansa status` and the page say of the mod and clear: `hansa/plugin.py::status_line`, `hansa/plugin.py::clear_line`
- to change when the page's model and effort reach the coordinator, what hansa says: `hansa/mod/hooks/register.js::wanted`, `hansa/plugin.py::started_env`, `hansa/plugin.py::reach`, `hansa/plugin.py::launch_plan`
- to change the card copy a session outside the desk reads: `hansa/up.py::place_card`, `hansa/up.py::card_check`
- to change the menu's words: `hansa/menu.py::run`, `hansa/menu.py::WORDS`
- to change what `hansa doctor` checks: `hansa/doctor.py::check`, `hansa/doctor.py::text`
- to change the account's desk list (`hansa desks`, `--forget`): `hansa/up.py::list_desk`, `hansa/up.py::forget_desk`
- to change the desk's account on Linux, or another user's repository: `hansa/account.py::switch`, `hansa/account.py::foreign_repo`
- to change where the installer puts hansa, or what it prints: `install.sh::install_dir`, `install.sh::steps`

## Documentation

[start](../getting-started.md), [restart](../desk.md#starting-the-server-and-the-coordinator-again), [root](../linux-server.md#the-coordinator-as-root-the-desk-as-an-ordinary-account), [mod](../testing.md#the-coordinators-mod), [id](../who-changes-what.md#a-claude-code-sessions-identity-and-the-pages-token).
