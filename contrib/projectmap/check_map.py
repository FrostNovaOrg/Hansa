"""Check a project's Markdown map and module cards. This file can be copied on its own."""

import argparse
from collections import Counter
import html
import json
import os
from pathlib import Path
import re
import signal
import string
import subprocess
from urllib.parse import unquote


DEFAULTS = {"ignore": [], "max_map_bytes": 12000, "max_card_bytes": 6000, "generated": []}
REQUIRED = {"map", "cards", "modules"}
GENERATED_TIMEOUT = 60
CARD_HEADING = re.compile(r"# +`[^`]+`(?:[ ,]+`[^`]+`)*")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\n]*)")
QUOTE = re.compile(r" {0,3}>[ \t]?")
LIST_MARKER = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])[ \t]{1,4}")
INLINE_CODE = re.compile(r"(?<![\\`])(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)")
LABEL = r"\[((?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])*)\]"
LINK_LABEL = re.compile(r"(?<![!\\])" + LABEL)
LINK_DEFINITION = re.compile(r"^ {0,3}" + LABEL + r":[ \t]*", re.MULTILINE)
LINK_TITLE = r'''(?:"[^"\n]*"|'[^'\n]*'|\([^\n]*?\))'''
INLINE_LINK_END = re.compile(r"(?:\s+" + LINK_TITLE + r")?\s*\)")
DEFINITION_END = re.compile(r"(?:[ \t]+" + LINK_TITLE + r")?[ \t]*(?=\n|$)")
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
PUNCTUATION_ESCAPE = re.compile(r"\\([" + re.escape(string.punctuation) + r"])")


def relative_path(value):
    return (isinstance(value, str) and bool(value) and not value.startswith("/")
            and "\\" not in value and "\0" not in value and ".." not in value.split("/"))


def load_config(path):
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("config must be a JSON object")
    unknown = config.keys() - REQUIRED - DEFAULTS.keys()
    if unknown:
        raise ValueError("unknown config key: " + sorted(unknown)[0])
    missing = REQUIRED - config.keys()
    if missing:
        raise ValueError("missing config key: " + sorted(missing)[0])
    config = {**DEFAULTS, **config}
    if not relative_path(config["map"]):
        raise ValueError("map must be a relative path")
    for key in ("cards", "modules", "ignore"):
        if not isinstance(config[key], list) or not all(map(relative_path, config[key])):
            raise ValueError(f"{key} must be a list of relative globs")
        if any("**" in part and part != "**" for pattern in config[key] for part in pattern.split("/")):
            raise ValueError(f"{key} globs can only use ** as a whole path segment")
    for key in ("max_map_bytes", "max_card_bytes"):
        if type(config[key]) is not int or config[key] < 0:
            raise ValueError(f"{key} must be a nonnegative integer")
    if not isinstance(config["generated"], list):
        raise ValueError("generated must be a list")
    for entry in config["generated"]:
        if (not isinstance(entry, dict) or entry.keys() != {"file", "command"}
                or not relative_path(entry["file"]) or not isinstance(entry["command"], str)
                or not entry["command"].strip() or "\0" in entry["command"]):
            raise ValueError("each generated entry needs a relative file path and a command")
    return config


def one_line(text):
    return text.replace("\n", r"\n").replace("\r", r"\r")


def read_config(path):
    """Give the two commands the same config diagnostic and exit status."""
    try:
        return load_config(path)
    except FileNotFoundError:
        print(one_line(f"{path}:1: config file not found"))
        raise SystemExit(2)
    except (OSError, ValueError, RecursionError) as exc:
        print(one_line(f"{path}:1: {exc}"))
        raise SystemExit(2)


def visible_path(path):
    return all(not part.startswith(".") for part in path.parts)


def matches(root, patterns):
    found = set()
    for pattern in patterns:
        paths = (root,) if Path(pattern) == Path(".") else root.glob(pattern)
        for path in paths:
            relative = path.relative_to(root)
            if visible_path(relative) and (path.is_dir() or (not pattern.endswith("/") and path.is_file())):
                found.add(relative)
    return found


def module_paths(root, config):
    return sorted(matches(root, config["modules"]) - matches(root, config["ignore"]), key=Path.as_posix)


def check_card_heading(line, card, modules, problems):
    """Record module coverage and return whether the heading has valid syntax."""
    heading = line.removeprefix("\ufeff").rstrip(" \t")
    if not CARD_HEADING.fullmatch(heading):
        problems.append((card, 1, "the first line must name the card's modules, as in: # `path/of/module`"))
        return False
    for module, count in Counter(re.findall(r"`([^`]+)`", heading)).items():
        if count > 1:
            problems.append((card, 1, f"{module}: named twice"))
        if module in modules:
            modules[module].append(card)
        else:
            problems.append((card, 1, f"names {module}, which is not a module: removed, renamed, "
                                      'or not matched by "modules" in the config'))
    return True


def blank(text):
    """Hide Markdown syntax while keeping offsets and line numbers."""
    return re.sub(r"[^\n]", " ", text)


def without_fences(text):
    fence = None
    quotes = indent = 0
    lines = []
    for line in text.splitlines(keepends=True):
        start = depth = 0
        while not fence or depth < quotes:
            quote = QUOTE.match(line, start)
            if not quote:
                break
            start = quote.end()
            depth += 1
        content = line[start:]
        if fence and (depth < quotes or (indent and content.strip() and not content.startswith(" " * indent))):
            fence = None  # A fence in a block quote or list item ends with its container.
        if fence:
            marker = FENCE.match(content[indent:])
        else:
            item = LIST_MARKER.match(content)
            indent = item.end() if item else 0
            marker = FENCE.match(content[indent:])
        if fence:
            lines.append(blank(line))
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip()):
                fence = None
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            quotes = depth
            lines.append(blank(line))
        else:
            lines.append(line)
    return "".join(lines)


def link_destination(text, start):
    """Read an angle-bracket or bare Markdown destination, and return its end offset."""
    if text[start:start + 1] == "<":
        end = re.compile(r"(?:\\.|[^<>\\\n])*>").match(text, start + 1)
        if end:
            return text[start + 1:end.end() - 1], end.end()
        return None, start
    depth, end = 0, start
    while end < len(text):
        char = text[end]
        if char == "\\" and text[end + 1:end + 2] and text[end + 1] in string.punctuation:
            end += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                break
            depth -= 1
        elif char.isspace():
            break
        end += 1
    return (None if depth else text[start:end]), end


def label_key(label):
    return " ".join(label.split()).casefold()


def markdown_links(text):
    """Yield line numbers and destinations of inline and reference-style links."""
    visible = INLINE_CODE.sub(lambda match: blank(match[0]), text)
    definitions, chunks, offset = {}, [], 0
    for label in LINK_DEFINITION.finditer(visible):
        destination, end = link_destination(visible, label.end())
        tail = DEFINITION_END.match(visible, end)
        if destination and tail:
            key = label_key(text[label.start(1):label.end(1)])
            definitions.setdefault(key, destination)
            chunks.extend((visible[offset:label.start()], blank(visible[label.start():tail.end()])))
            offset = tail.end()
    visible = "".join(chunks) + visible[offset:]

    offset = 0
    for label in LINK_LABEL.finditer(visible):
        if label.start() < offset:
            continue
        end = label.end()
        destination = None
        if visible[end:end + 1] == "(":
            start = end + 1
            while start < len(visible) and visible[start].isspace():
                start += 1
            target, end = link_destination(visible, start)
            tail = INLINE_LINK_END.match(visible, end)
            if target is not None and tail:
                destination, offset = target, tail.end()
        if destination is None and definitions:
            ref = LINK_LABEL.match(visible, label.end())
            token = ref if ref and ref[1] else label
            destination = definitions.get(label_key(text[token.start(1):token.end(1)]))
            if ref and destination is not None:
                offset = ref.end()
        if destination is not None:
            line = visible.count("\n", 0, label.start()) + 1
            yield line, html.unescape(PUNCTUATION_ESCAPE.sub(r"\1", destination))


def link_target(source, destination):
    if destination.startswith(("#", "/")) or SCHEME.match(destination):
        return None
    path = unquote(destination.split("#", 1)[0])
    return source.parent / path if path else source


def reference_problems(root, text, heading):
    for span in INLINE_CODE.finditer(text):
        reference = span[2]
        path, operator, name = reference.partition("::")
        first, slash, _ = path.partition("/")
        line = text.count("\n", 0, span.start()) + 1
        if (line == 1 and heading) or not (slash or operator) or not first or first in (".", ".."):
            continue  # the card's module heading is already checked against the module set
        if any(char.isspace() or char in "*<>…" for char in reference) or not (root / first).exists():
            continue  # prose such as `Vec::new` is held only when its first part exists at the root
        target = root / path
        if not target.exists():
            yield line, f"{reference}: no such file or folder"
        elif operator:
            if not target.is_file():
                yield line, f"{reference}: not a file"
                continue
            try:
                content = target.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                yield line, f"{reference}: cannot read the file ({exc.strerror})"
                continue
            if any(not part or not re.search(r"(?<!\w)" + re.escape(part) + r"(?!\w)", content)
                   for part in name.split(".")):
                yield line, f"{reference}: no such name in the file"


def read_file(path):
    if not path.exists():
        raise ValueError("no such file")
    if not path.is_file():
        raise ValueError("not a file")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read file ({exc.strerror})") from exc


def generated_problem(root, file, command):
    try:
        with subprocess.Popen(["/bin/sh", "-c", command], cwd=root, start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as process:
            try:
                output, _ = process.communicate(timeout=GENERATED_TIMEOUT)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                status = process.wait()
                return f"command timed out after {GENERATED_TIMEOUT} seconds (exit code {status})"
            if process.returncode:
                return f"command failed with exit code {process.returncode}"
    except OSError as exc:
        return f"cannot run command ({exc.strerror})"
    try:
        expected = read_file(root / file)
    except ValueError:
        expected = None
    if output != expected:
        return f"not what its command prints; run: {command} > {file}"
    return None


def check(root, config_name, config):
    modules = {path.as_posix(): [] for path in module_paths(root, config)}
    cards = {path for path in matches(root, config["cards"]) if (root / path).is_file()}
    map_path = Path(config["map"])
    problems, map_links = [], set()
    for path, is_card in [(map_path, False)] + [(card, True) for card in cards]:
        name = path.as_posix()
        try:
            data = read_file(root / path)
        except ValueError as exc:
            problems.append((name, 1, str(exc)))
            continue
        try:
            text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            text = None
        limit = config["max_card_bytes" if is_card else "max_map_bytes"]
        if len(data) > limit and (text is not None or not is_card):
            problems.append((name, 1, f"{len(data)} bytes, over the limit of {limit}"))
        if text is None:
            problems.append((name, 1, "cannot be read as UTF-8" if is_card else "not UTF-8 Markdown"))
            continue
        heading = is_card and check_card_heading(text.partition("\n")[0], name, modules, problems)

        visible = without_fences(text)
        for line, destination in markdown_links(visible):
            target = link_target(root / path, destination)
            if target is None:
                continue
            if not (target.is_file() or target.is_dir()):
                problems.append((name, line, f"link to {destination}: no such file"))
            elif not is_card:
                map_links.add(Path(os.path.abspath(target)))
        problems.extend((name, line, message) for line, message in reference_problems(root, visible, heading))

    for module, owners in modules.items():
        if not owners:
            problems.append((config_name, 1, f"no card for module {module}"))
        elif len(owners) > 1:
            label = "two cards" if len(owners) == 2 else f"{len(owners)} cards"
            problems.append((config_name, 1, f"{label} for module {module}: {', '.join(sorted(owners))}"))
    for card in cards:
        if root / card not in map_links:
            problems.append((map_path.as_posix(), 1, f"no link to the card {card.as_posix()}"))
    for entry in config["generated"]:
        file = Path(entry["file"]).as_posix()
        message = generated_problem(root, file, entry["command"])
        if message:
            problems.append((file, 1, message))
    return sorted(problems), len(modules), len(cards)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("project-map.json"))
    path = parser.parse_args().config
    config = read_config(path)
    problems, modules, cards = check(path.parent.resolve(), path.name, config)
    if problems:
        for file, line, message in problems:
            print(one_line(f"{file}:{line}: {message}"))
        return 1
    print(f"project map: ok ({modules} modules, {cards} cards)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
