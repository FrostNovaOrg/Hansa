"""List the current files and line counts of the modules in a project map."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

# Importing the checker must not create files that the lister can then see.
sys.dont_write_bytecode = True
from check_map import module_paths, one_line, read_config, visible_path  # noqa: E402


def git_files(root):
    """Return worktree paths, or None when there is no Git worktree."""
    try:
        result = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                                cwd=root, capture_output=True, env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError:
        return None
    if result.returncode:
        message = os.fsdecode(result.stderr).strip()
        if "not a git repository" in message:
            return None
        raise ValueError(message or f"git ls-files exited with code {result.returncode}")
    return {Path(os.fsdecode(name)) for name in result.stdout.split(b"\0") if name}


def walk_files(root, modules):
    for module in modules:
        path = root / module
        if path.is_file():
            yield module
        for folder, dirs, files in os.walk(path):
            dirs[:] = [name for name in dirs if not name.startswith(".")]
            for name in files:
                yield (Path(folder) / name).relative_to(root)


def files_by_module(root, modules):
    grouped = {module: [] for module in modules}
    if not grouped:
        return grouped
    paths = git_files(root)
    if paths is None:
        paths = set(walk_files(root, modules))
    for path in sorted(paths, key=Path.as_posix):
        if not visible_path(path) or not (root / path).is_file():
            continue
        owners = grouped.keys() & {path, *path.parents}
        if owners:
            with (root / path).open("rb") as source:
                lines = sum(1 for _ in source)
            for module in owners:
                grouped[module].append((path, lines))
    return grouped


def code_path(path):
    name = one_line(path.as_posix())
    ticks = "`" * (1 + max((len(run) for run in re.findall(r"`+", name)), default=0))
    if name.startswith(("`", " ")) or name.endswith(("`", " ")):
        name = " " + name + " "
    return ticks + name + ticks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("project-map.json"))
    path = parser.parse_args().config
    config = read_config(path)
    root = path.parent.resolve()
    try:
        modules = files_by_module(root, module_paths(root, config))
    except (OSError, ValueError) as exc:
        print(one_line(f"{path}:1: {exc}"))
        return 1
    for index, (module, files) in enumerate(modules.items()):
        if index:
            print()
        print(f"## {code_path(module)}")
        for file, lines in files:
            print(f"- {code_path(file)}: {lines}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
