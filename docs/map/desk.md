# `hansa/desk.py`, `hansa/states.py`, `hansa/outside.py`, `hansa/history.py`

## Responsibility

The desk as files: settings, their owners and checks, keys, task records, to-dos, the event log, the desk lock, and path rules (what a lane may write, what no run may read, where desks are). `hansa/states.py` names the task states and their groups; `hansa/outside.py` finds files a release or alert command names outside its repository, without running it; `hansa/history.py` records who changed each setting (`hansa explain history`). It does not start or judge work ([run](run.md)) or say how work stands ([views](views.md)).

## Where to enter

- `hansa/desk.py::Desk`: one desk; `find`, `settings`, `save_settings`, `change`, `transition`, `new_task`, `event`, `lock` and the key methods.
- `hansa/desk.py::SETTING_SPECS`: every setting, its default and who saves it (principal, coordinator, either, coordinator_adds, hansa).
- `hansa/desk.py::LANE_FIELD_SPECS`, `hansa/desk.py::TARGET_FIELD_SPECS`: a lane's and a release target's fields.
- `hansa/desk.py::validate`: a settings object's own problems; `Desk.save_settings` adds the desk's (owners, tasks, keys).

## Data

`settings.json`, `secrets/`, `tasks/<id>/`, `events.jsonl`, `asks.json`, `PAUSED`, `.hansa/` and the account's list of desks (`hansa/desk.py::desks_file`): [where they are](../desk.md#where-a-desks-files-are).

## Dependencies

At load it imports only `states`, `outside` and the package, so any module may import it. Keep its other imports inside functions.

## Traps

- Change a task only through `Desk.change` (or `update`, `transition`), which hold the desk lock. Followers read the event log from where they left off: hansa appends, and only a blocked run's cleanup rewrites lines, in place at their length (`hansa/run.py::_quiet_left_running_events`).
- A new setting needs an entry in `SETTING_SPECS`, a check in `validate` and, if the principal saves it, a page field ([page](page.md)); tests compare whole lists of settings.
- Path rules compare paths as the disk sees them (`hansa/desk.py::_seen`, `hansa/desk.py::stored`, `hansa/desk.py::resolved`); a rule comparing strings lets a spelling slip past.
- `Desk.redact` takes known keys out of what hansa writes; `Desk.scrub` a new key out of files already written, not the event log.

## Parts of the file

- `NAME` to `TARGET_FIELDS`: names, limits, provider kinds, home secrets, env rules, settings, lane and target fields.
- `now` to `read_desk_record`: file I/O, event locks and appends, strict reads (`DeskRecordError`).
- `_is_int` to `is_host`: `validate` and its checks.
- `_folds` to `_builtin_above`: filesystem aliases and how the disk sees a path.
- `_AdapterFences` to `antigravity_problems`: where an adapter's program and home may be.
- `_ups` to `_as_written`: resolved and stored spellings, system tops, invisible characters, overlaps.
- `connection_fields` to `claude_home`: provider entries, shared connections' fields, users and key names, Claude homes.
- `release_file_ok` to `listed_targets`: release files and targets, push records, outside files, releases without asking.
- `message_problem` to `update_message`: Git identities and commit messages.
- `_has_control` to `write_problems`: finding programs; what a lane's write list may not open.
- `DENY_LIST_WHY` to `stop_text`: what workers may not read.
- `MCP_TOOLS` to `pattern_path_problem`: local and shared web names, splitting tool and path rules.
- `desk_paths_problem` to `run_homes`: bounds between desks, the list of desks, shared writes.
- `rules_problem` to `is_git_rule`: allow-list and web rules.
- `KeyScrubError` to `Desk`: settings, keys, events, lock, pause, tasks, to-dos, page token.
- `release_last` to `antigravity_suggestion`: what the page receives, adapter suggestions.

## Where a change starts

- a setting's default or who may save it: `hansa/desk.py::SETTING_SPECS`, `hansa/desk.py::Desk.save_settings`
- why a setting is refused: `hansa/desk.py::validate`, `hansa/desk.py::SettingsProblem` (the page words it by code)
- a lane field or its limit: `hansa/desk.py::LANE_FIELD_SPECS`, `hansa/cli.py::cmd_lane`
- a release target's fields: `hansa/desk.py::TARGET_FIELD_SPECS`, `hansa/desk.py::target_problems`
- what a lane may write: `hansa/desk.py::write_problems`, `hansa/desk.py::_run_fence`
- what workers may not read, or `hansa hide`: `hansa/desk.py::deny_parts`, `hansa/desk.py::Desk.hide`
- the home secrets no run reads: `hansa/desk.py::HOME_SECRETS`
- the env names a lane may not set: `hansa/desk.py::env_problems`
- allow-list or web rules: `hansa/desk.py::allow_problems`, `hansa/desk.py::web_rule_problem`
- commit messages or identity: `hansa/desk.py::task_message`, `hansa/desk.py::identity_problem`
- saving or removing a key: `hansa/desk.py::Desk.write_key`, `hansa/desk.py::Desk.scrub`
- how a task is queued or its id: `hansa/desk.py::Desk.new_task`, `hansa/cli.py::cmd_add`
- a task state or its meaning: `hansa/states.py::STATES`, `hansa/views.py::show_text`; what awaits review: `hansa/states.py::awaiting_review`
- which events alert the principal: `hansa/desk.py::ALERTED`
- which desk a command finds: `hansa/desk.py::Desk.find`, `hansa/desk.py::refuse_inner_desk`
- the account's list of desks: `hansa/desk.py::listed_desks`, `hansa/cli.py::cmd_desks`
- pausing, the to-dos or the page's token: `hansa/desk.py::Desk.pause`, `hansa/desk.py::Desk.add_ask`, `hansa/desk.py::Desk.web_token`
- the settings history: `hansa/history.py::record`, `hansa/history.py::text`
- what the page gets with the settings: `hansa/desk.py::public_settings`
- which outside files a command is held to: `hansa/outside.py::inspect`, `hansa/desk.py::alert_files`

## Documentation

[The desk's files](../desk.md#a-desks-files), [Concepts](../concepts.md#the-desk), [Settings history](../concepts.md#settings-history), [Who changes what](../who-changes-what.md), [Paths hansa refuses](../sandbox.md#paths-hansa-refuses), [Task states](../tasks.md#task-states).
