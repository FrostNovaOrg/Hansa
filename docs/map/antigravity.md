# `contrib/antigravity`

## Responsibility

The optional Antigravity adapter, for macOS: a provider of the kind `antigravity` runs its workers through Google's `agy` instead of Claude Code, shaped as the Codex adapter is. hansa starts the adapter's wrapper in `claude`'s place for that provider's runs alone; the shim runs `agy` in the sandbox runtime inside the worker's sandbox and answers in the shape hansa reads from `claude -p --output-format json`. Its provider check makes no model call. Choosing the adapter and its environment is [run providers](run-providers.md)'s; the provider's settings and set-up suggestions are [desk](desk.md)'s.

## Where to enter

- `contrib/antigravity/shim/hansa_antigravity_shim.py::main` and `contrib/antigravity/shim/hansa_antigravity_shim.py::call_kind`: telling calls apart.
- `contrib/antigravity/shim/hansa_antigravity_shim.py::run_agy` and `contrib/antigravity/shim/hansa_antigravity_shim.py::agy_argv`: one run.
- `contrib/antigravity/shim/hansa_antigravity_shim.py::Events`: stream messages and tool steps for progress and the report. Both reply and ceiling counts omit the measured `command_status` polls.
- `contrib/antigravity/shim/hansa_antigravity_shim.py::run_check`: the provider check.
- `contrib/antigravity/shim/hansa_antigravity_shim.py::srt_settings`: the sandbox `agy` runs in.
- `contrib/antigravity/shim/hansa_antigravity_shim.py::classify` and `contrib/antigravity/shim/hansa_antigravity_shim.py::final_error`: failures read.
- `contrib/antigravity/bin/claude-or-agy`: the Perl wrapper.
- `hansa/run_providers.py::ANTIGRAVITY_ADAPTER` and `hansa/desk.py::antigravity_suggestion`.

## Data

None on the desk. One sign-in folder serves one project; the adapter refuses a start when a folder it relies on has become a link.

## Dependencies

The shim imports neither hansa nor the Codex adapter: what it shares with the Codex shim is copied. hansa imports nothing of `contrib`. The adapter's tests import hansa, and share a kit (`contrib/antigravity/tests/agykit.py`) with fakes for agy, srt and claude.

## Traps

- It has been tried on macOS only; on another system hansa reports the provider as unusable (`hansa/run_providers.py::antigravity_problem`).
- Resume is not supported: a `--resume` call gets an error answer.
- A fix in code it shares with the Codex shim may be needed there too ([Codex adapter](codex.md)).

## Documentation

[The Antigravity adapter's README](../../contrib/antigravity/README.md), [Antigravity](../antigravity.md).
