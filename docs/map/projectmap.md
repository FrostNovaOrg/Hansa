# `contrib/projectmap`

## Responsibility

The project map kit: a checker that keeps a project's map and module cards true (every module on exactly one card, links that lead somewhere, `path::name` references that exist, size limits, generated files that match their command), a lister of each module's files, by path only, so that editing a file leaves the list as it is, and the forms for a map, a card, a config and sentences to give lanes and verifiers. It is generic and copyable: nothing in it knows hansa. This repository's own map ([the map](README.md)) uses it through `project-map.json`; the test that runs it on this repository is in `tests/test_docs.py`.

## Where to enter

- `contrib/projectmap/check_map.py::check` and `contrib/projectmap/check_map.py::load_config`: the checks, and the config's keys.
- `contrib/projectmap/check_map.py::reference_problems`: the backtick path and name references.
- `contrib/projectmap/check_map.py::check_card_heading`: a card's first line.
- `contrib/projectmap/list_files.py::files_by_module`: the file list, from Git's tracked and unignored files.
- `contrib/projectmap/templates/MAP.md`, `contrib/projectmap/templates/card.md`, `contrib/projectmap/templates/sentences.md`: the forms.

## Data

None. It reads the config, the map, the cards and the modules, and runs the generated entries' commands.

## Dependencies

Both scripts use the standard library only and run on Python 3.9; `list_files.py` imports `check_map.py` from its own folder and writes no bytecode, so the file list stays the same. hansa imports nothing of it. Its tests (`contrib/projectmap/tests/`) copy the scripts into temporary projects and run them as commands.

## Traps

- A module is a path the config's globs match, minus `ignore` and hidden paths; a card names modules, never globs.
- A reference is checked only when its first segment exists at the root; a misspelt top folder is skipped, not reported.
- The kit must stay copyable on its own: no import of hansa, no path of this repository.

## Documentation

[The kit's README](../../contrib/projectmap/README.md).
