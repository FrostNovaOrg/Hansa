# Project map kit

Give a coordinator one page for finding where changes belong and short cards describing the modules. The checker catches drift in module coverage, links, path and name references, size limits, and generated files.

- [check_map.py](check_map.py) checks the map and cards and reports problems by file and line.
- [list_files.py](list_files.py) lists the files of each module, by path only, so editing a file leaves the list as it is. It uses Git's tracked and unignored untracked files when run in a Git worktree.
- [templates](templates/) contains the map, card, example config, and sentences for project rules and review instructions.

Copy both scripts to your project's root, along with `project-map.json` and the forms. Fill in the config with paths and globs relative to the root. Fill in the map and cover each module on exactly one card. A card can cover several related modules. Leave line numbers and counts out of the hand-written forms because they go stale first.

Run `python3 check_map.py` from your project's tests. Both scripts need Python 3.9 or later. They accept `--config FILE` for a different config location. To keep a file list in the map, save the output of `python3 list_files.py` to a Markdown file and add that file and command to `generated` in the config.

Run the kit's tests from hansa's root with `python3 -m unittest contrib.projectmap.tests`.
