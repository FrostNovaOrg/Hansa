# `contrib/codex`

## Responsibility

The optional Codex adapter, for macOS and Linux: a provider of the kind Codex runs its workers and its provider check through `codex exec` instead of Claude Code. hansa starts the adapter's wrapper in `claude`'s place for that provider's runs alone; the wrapper hands the environment on exactly to the shim, which runs Codex inside the sandbox runtime with the sandbox hansa gave the worker and answers in the shape hansa reads from `claude -p --output-format json`. Choosing the adapter and building its environment is [run providers](run-providers.md)'s (`provider_env`); the provider's settings and the adapter's allowed places are [desk](desk.md)'s; the page's fields are [page](page.md)'s.

## Where to enter

- `contrib/codex/shim/hansa_codex_shim.py::main` and `contrib/codex/shim/hansa_codex_shim.py::call_kind`: how a call is told apart (worker run, provider check, other).
- `contrib/codex/shim/hansa_codex_shim.py::run_codex` and `contrib/codex/shim/hansa_codex_shim.py::codex_argv`: one Codex run.
- `contrib/codex/shim/hansa_codex_shim.py::_run_codex`: stream events, count commands and file changes, and build the report. An unfinished run's report keeps the messages and a short list of recent steps.
- `contrib/codex/shim/hansa_codex_shim.py::srt_settings` and `contrib/codex/shim/hansa_codex_shim.py::sandbox_problem`: the sandbox Codex runs in.
- `contrib/codex/shim/hansa_codex_shim.py::classify` and `contrib/codex/shim/hansa_codex_shim.py::answer`: failures read, and the answer hansa gets.
- `contrib/codex/bin/claude-or-codex`: the Perl wrapper.
- `contrib/codex/dry-run.sh`: a real run tried by hand.
- `hansa/run_providers.py::CODEX_ADAPTER`: where hansa finds it.

## Data

None on the desk. The adapter's own settings file and run logs beside it are ignored by Git (`.gitignore`); `contrib/codex/codex.env.example` shows the settings.

## Dependencies

The shim imports nothing of hansa (Python 3.9, standard library only), and hansa imports nothing of `contrib` (a test walks the package for it): hansa reaches the adapter only as a program. The adapter's tests do import hansa from this checkout, so hansa's own readings judge each answer.

## Traps

- The wrapper is Perl so that the real claude gets hansa's environment exactly; a shell or Python in between would add variables.
- Codex runs with its own sandbox off, so the sandbox runtime is the only boundary; on Linux it drops glob write denies, and hansa refuses to commit a nested `.claude` instead.
- The Antigravity adapter copies some of this shim's code rather than importing it; a fix here may be needed there too ([Antigravity adapter](antigravity.md)).
- Tests use fakes for codex, srt and claude in `contrib/codex/tests/fakes/`, replaying hand-written records; no real Codex runs in them.

## Documentation

[The Codex adapter's README](../../contrib/codex/README.md), [Codex](../codex.md).
