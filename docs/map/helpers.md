# `hansa/agents`, `hansa/helper_bash.py`, `hansa/helper_spawn.py`

## Responsibility

The coordinator's own helpers: the definitions of the scout and the reviewer (read-only) and the operator (hands-on, with the coordinator's rights), and the two hooks Claude Code runs for them. `hansa/helper_bash.py` lets the read-only helpers' shell run only commands that read; `hansa/helper_spawn.py` refuses to start one of the three as a messaging teammate. Copying the definitions into the desk and applying the principal's helper model and effort is [cli](cli.md)'s; workers' subagents are [worker support](worker-support.md)'s.

## Where to enter

- `hansa/agents/scout.md`, `hansa/agents/reviewer.md`, `hansa/agents/operator.md`: each helper's tools, effort, limits and instructions.
- `hansa/helper_bash.py::refusal`: what counts as a reading command, and which characters may stand outside quotes in a `find` or `hansa` command, whose words it judges.
- `hansa/helper_spawn.py::main`: the refused Agent call.
- `hansa/cli.py::helper_text`, `hansa/cli.py::bring_helpers` and `hansa/cli.py::coordinator_desk`: where the definitions are copied and their hook command filled in; `hansa/cli.py::refresh_helpers` copies them again after a save that changes the helpers' model or effort.
- `hansa/desk.py::HELPERS`: where hansa finds the definitions.
- `hansa/mod/hooks/register.js::helpers`: the page's helpers' model and effort, which the coordinator's mod gives every subagent of its session; `hansa/views.py::helpers_model_line` says so in `hansa explain`.

## Data

None of their own. The copies live in the desk's `.claude` folder, under `agents`, rewritten at each coordinator start and after a save of the helpers' model or effort, so the next helper a running session starts uses them; `hansa/cli.py::helpers_state` tells whether they hold the page's values.

## Dependencies

The hooks import nothing of hansa and run under `python3 -I` as files, so they start fast; `helper_bash` also reads nothing of the desk. Keep them so. The scout's and the reviewer's definitions carry a placeholder for the Bash hook command that `helper_text` replaces; one that loses it loses its hook.

## Traps

- `hansa/__init__.py::shipped` decides what ships; of this folder, the `.md` files directly in it. A new helper is one more definition here, and the spawn hook names the three it guards, so a new one joins that list.
- Claude Code resolves role names loosely (case, spaces, dashes, underscores); the spawn hook normalises names the same way.
- A helper runs on the coordinator's model and its own definition's effort, unless the principal set the helpers' model or effort on the page. Those hold for every subagent of a session with the coordinator's mod, not only these three ([bringing up](bringing-up.md)): a model named in one Agent call wins over the page's model, but the page's effort wins over one the call names. Without the mod, only these definitions carry them.

## Documentation

[Who changes what](../who-changes-what.md), [Choosing models](../models.md), [Concepts](../concepts.md).
