# `tests`

## Responsibility

hansa's own test suite and its runner: the tests of every module but the adapters' and the map kit's (each has its own, under `contrib/`), the documentation tests, the coordinator mod's validation, the bench's local tests, and the stand-ins for `claude` and `srt` the suite uses instead of real programs. It does not hold the GitHub workflow (`.github/workflows/tests.yml`), which runs the runner.

## Where to enter

- `tests/run_parallel.py::SUITES`: what a run with no names runs, and what every CI job runs.
- `tests/test_hansa.py`: the main suite; it imports the split subject files and the bench classes at its end.
- `tests/desk_case.py::DeskCase` and `tests/kit.py::setUpModule`: the base of a subject file and the suite's environment.
- `tests/kit.py::skip_in_sandbox` and `tests/kit.py::skip_unless_ports`: tests a sandbox cannot run.
- `tests/kit.py::until`: the one wait a new test uses.
- `tests/git_env.py`: Git with no identity from the account, as on GitHub's machines.
- `tests/test_docs.py`: Markdown links, Chinese twins, the page's and docs' vocabulary, and this map.
- `tests/test_mod.py`: the coordinator's mod, in Claude Code's test kit.

## Data

None on a desk. Each test makes its own desks and repositories in temporary folders.

## Dependencies

The tests import hansa from this checkout. A test file split out of `tests/test_hansa.py` must be imported at its end, or the runner's default run skips it.

## Traps

- Tests pin behaviour exactly: whole lists of settings, counts of places that write a file, the order of steps, messages. Search them for any name or message you change, and run those classes.
- Wait for the thing itself through `until`, never a fixed sleep; a test needing a port, a Unix socket or the real `srt` must skip in a sandbox and fails on GitHub's machines instead.
- A commit in a test repository passes its own identity.
- `tests/desk_case.py::first_repository`: the first commit every `DeskCase` test starts from is the same one, copied; one that needs a hash or a time of its own makes a repository itself.
- The map's test (`tests/test_docs.py`) fails when a file is added to a module, removed or renamed, or when a card names a function that is gone: regenerate the file list with the command it prints, and correct the card.

## Documentation

[CONTRIBUTING](../../CONTRIBUTING.md#tests), [Documentation tests](../testing.md), [What the runner runs](../testing.md#what-the-runner-runs).
