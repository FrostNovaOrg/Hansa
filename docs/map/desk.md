# `hansa/desk.py`, `hansa/states.py`, `hansa/outside.py`, `hansa/history.py`

## Responsibility

The desk as files: settings, their owners and checks, keys, task records, to-dos, the event log, the desk lock, and path rules (what a lane may write, what no run may read, where desks are). `hansa/states.py` names the task states and their groups; `hansa/outside.py` finds the files a release or alert command names outside its repository, without running it; `hansa/history.py` records who changed each setting (`hansa explain history`). It does not start or judge work ([run](run.md)) or say how work stands ([views](views.md)).

## Where to enter

- `hansa/desk.py::Desk`: one desk; `find`, `settings`, `save_settings`, `change`, `transition`, `new_task`, `event`, `lock` and the key methods.
- `hansa/desk.py::SETTING_SPECS`: every setting, its default and who saves it (principal, coordinator, either, coordinator_adds, hansa).
- `hansa/desk.py::LANE_FIELD_SPECS`, `hansa/desk.py::TARGET_FIELD_SPECS`: a lane's and a release target's fields.
- `hansa/desk.py::validate`: the problems of a settings object itself; `Desk.save_settings` adds those that depend on the desk (owners, tasks, keys).

## Data

`settings.json`, `secrets/`, `tasks/<id>/`, `events.jsonl`, `asks.json`, `PAUSED`, `.hansa/` and the account's list of desks (`hansa/desk.py::desks_file`): [where they are](../desk.md#where-a-desks-files-are).

## Dependencies

At load it imports only `states`, `outside` and the package, so any module may import it. Keep its other imports inside functions.

## Traps

- Change a task only through `Desk.change` (or `update`, `transition`), which hold the desk lock; the event log is append-only, as followers read it from where they left off.
- A new setting needs its entry in `SETTING_SPECS` and its check in `validate`, and, when the principal saves it, a field on the page ([page](page.md)); tests compare whole lists of settings.
- Path rules compare paths as the disk sees them (`hansa/desk.py::_seen`, `hansa/desk.py::stored`, `hansa/desk.py::resolved`); a new rule that compares strings lets a spelling slip past.
- `Desk.redact` takes known keys out of what hansa writes; `Desk.scrub` takes a new key out of files already written, not out of the event log.

## Parts of the file

- `NAME` to `TARGET_FIELDS`: names, limits, provider kinds, home secrets, env rules, settings, lane and target fields.
- `now` to `read_json`: private files, safe writes and copies, the event log's lock and append.
- `_is_int` to `is_host`: `validate` and its checks.
- `_folds` to `_builtin_above`: filesystem aliases and how the disk sees a path.
- `_AdapterFences` to `antigravity_problems`: where an adapter's program and home may be.
- `_ups` to `_as_written`: resolved and stored spellings, system tops, invisible characters, overlaps.
- `connection_fields` to `claude_home`: shared provider connections.
- `release_file_ok` to `listed_targets`: release files and targets, push records, files outside the repository, the releases without asking.
- `message_problem` to `update_message`: Git identities and commit messages.
- `_has_control` to `write_problems`: finding programs, and what a lane's write list may not open.
- `DENY_LIST_WHY` to `stop_text`: what workers may not read.
- `MCP_TOOLS` to `pattern_path_problem`: splitting and reading tool rules.
- `desk_paths_problem` to `run_homes`: the bounds between desks, the list of desks, shared writes.
- `rules_problem` to `is_git_rule`: allow-list and web rules.
- `KeyScrubError` to `Desk`: the desk: settings, keys, events, lock, pause, tasks, to-dos, page token.
- `release_last` to `antigravity_suggestion`: what the page receives, adapter suggestions.

## Where a change starts

- to change a setting's default or who may save it: `hansa/desk.py::SETTING_SPECS`, `hansa/desk.py::Desk.save_settings`
- to change why a setting is refused: `hansa/desk.py::validate`, `hansa/desk.py::SettingsProblem` (the page words it by code)
- to add a lane field or change its limit: `hansa/desk.py::LANE_FIELD_SPECS`, `hansa/cli.py::cmd_lane`
- to change a release target's fields: `hansa/desk.py::TARGET_FIELD_SPECS`, `hansa/desk.py::target_problems`
- to change what a lane may write: `hansa/desk.py::write_problems`, `hansa/desk.py::_run_fence`
- to change what workers may not read, or `hansa hide`: `hansa/desk.py::deny_parts`, `hansa/desk.py::Desk.hide`
- to change the home secrets no run reads: `hansa/desk.py::HOME_SECRETS`
- to change the env names a lane may not set: `hansa/desk.py::env_problems`
- to change allow-list or web rules: `hansa/desk.py::allow_problems`, `hansa/desk.py::web_rule_problem`
- to change commit messages or identity: `hansa/desk.py::task_message`, `hansa/desk.py::identity_problem`
- to change saving or removing a key: `hansa/desk.py::Desk.write_key`, `hansa/desk.py::Desk.scrub`
- to change how a task is queued or its id: `hansa/desk.py::Desk.new_task`, `hansa/cli.py::cmd_add`
- to change a task state or its meaning: `hansa/states.py::STATES`, `hansa/views.py::show_text`
- to change which desk a command finds: `hansa/desk.py::Desk.find`, `hansa/desk.py::refuse_inner_desk`
- to change the account's list of desks: `hansa/desk.py::listed_desks`, `hansa/cli.py::cmd_desks`
- to change pausing, or the to-dos: `hansa/desk.py::Desk.pause`, `hansa/desk.py::Desk.add_ask`
- to change the page's token: `hansa/desk.py::Desk.web_token`
- to change the settings history: `hansa/history.py::record`, `hansa/history.py::text`
- to change what the page gets with the settings: `hansa/desk.py::public_settings`
- to change which outside files a command is held to: `hansa/outside.py::inspect`, `hansa/desk.py::alert_files`

## Documentation

[The desk's files](../desk.md#a-desks-files), [Concepts](../concepts.md#the-desk), [Settings history](../concepts.md#settings-history), [Who changes what](../who-changes-what.md), [Paths hansa refuses](../sandbox.md#paths-hansa-refuses), [Task states](../tasks.md#task-states).
