# `hansa/desk.py`, `hansa/states.py`, `hansa/outside.py`, `hansa/history.py`

## Responsibility

The desk as files: the settings, who may save each one and what makes them valid, the keys, the tasks' records, the event log and the locks, and the rules on paths (what a lane may write, what no run may read, where desks and installations are). `hansa/states.py` names the task states and their groups; `hansa/outside.py` finds the paths a command names outside its repository, without running it; `hansa/history.py` keeps who changed each setting. It does not start or judge work ([run](run.md)) or word it for a person ([views](views.md)).

## Where to enter

- `hansa/desk.py::Desk`: one desk; `change`, `transition`, `event`, `lock`, `settings`, `save_settings`, `new_task` and the key methods.
- `hansa/desk.py::SETTING_SPECS`: every setting, its default and who saves it (the principal, the coordinator, either).
- `hansa/desk.py::LANE_FIELD_SPECS` and `hansa/desk.py::TARGET_FIELD_SPECS`: a lane's and a release target's fields.
- `hansa/desk.py::validate`: every problem with a settings object, in words.
- `hansa/desk.py::write_problems` and `hansa/desk.py::deny_parts`: the paths a lane may not write or read.
- `hansa/desk.py::HOME_SECRETS`: the home folder's secrets no run may read.
- `hansa/desk.py::public_settings`: the settings as the page receives them.
- `hansa/states.py::STATES` and `hansa/history.py::record`.

## Data

`settings.json`, `secrets/`, `tasks/<id>/` (task text and record), `lanes/<lane>/brief.md`, `events.jsonl`, `asks.json` (to-dos), `PAUSED`, and under `.hansa/` the desk lock, `providers.json`, attachments, the page's token and `settings-history.jsonl`.

## Dependencies

At load it imports only `states`, `outside` and the package, so any module may import it. It reaches `alert`, `after`, `goals`, `attach`, `rests`, `history`, `release`, `run`, `up`, `views`, `page_messages`, `account` and the push modules inside methods: `Desk.event` hands each event to `hansa/alert.py::from_event`, and `Desk.new_task` checks dependencies and attachments. Keep those imports inside the methods.

## Traps

- Change a task only through `Desk.change` (or `transition`) under the desk lock; the event log is append-only: followers read it from where they left off, and the page reads its latest lines.
- A new setting needs its owner and default in `SETTING_SPECS` and its check in `validate`, and, when the principal saves it, a field on the page ([page](page.md)); tests compare whole lists of settings, so search them for a neighbour's name.
- Path rules compare spellings after resolving case, links and filesystem aliases; a new rule must use the same helpers, or one spelling slips past.
- Keys never reach a published file: `redact` and `scrub` remove them, and history withholds private values.

## Parts of the file

- `NAME` to `TARGET_FIELDS`: names, provider kinds, private paths, setting owners, and desk, lane and target defaults.
- `now` to `read_json`: private files and folders, safe replacement, and the event log's lock and append.
- `_is_int` to `is_host`: checking and upgrading settings: forbidden patterns, mailboxes, connections, environment and network entries.
- `_folds` to `_as_written`: path spellings and filesystem aliases, and where adapters and their homes may be.
- `connection_fields` to `listed_targets`: shared provider connections, release targets, outside files, push destinations and saved approvals.
- `message_problem` to `update_message`: Git identities, and task, merge and update commit messages.
- `_has_control` to `write_problems`: finding programs, and keeping home, tool, repository and installation paths out of lane writes.
- `DENY_LIST_WHY` to `is_git_rule`: no-read, web and tool rules, overlapping writes, and the bounds between desks.
- `KeyScrubError` to `Desk`: the desk itself, its locks, settings revisions, keys, tasks, to-dos and events.
- `release_last` to `antigravity_suggestion`: the settings the page receives, recent target outcomes and adapter set-up suggestions.

## Documentation

[The desk](../desk.md#a-desks-files), [Concepts](../concepts.md#the-desk), [Settings history](../concepts.md#settings-history), [Who changes what](../who-changes-what.md), [Paths hansa refuses](../sandbox.md#paths-hansa-refuses).
