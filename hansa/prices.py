"""The account's price table, shared by desks with the same list of desks."""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from pathlib import Path

from . import account
from .desk import Desk, desks_file, mkdir_private, price_problems, server_desks_file, write_text

MAX_BYTES = 1024 * 1024


def prices_file(desk: Desk | None = None) -> Path:
    """A server may have started with a different state folder from the caller's."""
    listed = server_desks_file(desk) if desk is not None else None
    return (listed or desks_file()).with_name("prices.json")


def _check_file(path, st):
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"{path.name} is a symbolic link")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{path.name} is not a regular file")
    if st.st_uid != account.uid():
        raise ValueError(f"{path.name} belongs to another account")


def _load(path: Path) -> tuple[str, dict]:
    """Return the validated source document and its price entries."""
    def invalid_constant(token):
        raise ValueError(f"{token} is not JSON")

    try:
        seen = path.lstat()
    except FileNotFoundError:
        return '{"version":1,"prices":{}}', {}
    _check_file(path, seen)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        _check_file(path, os.fstat(f.fileno()))
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("prices.json exceeds 1 MiB")
    try:
        text = raw.decode("utf-8").strip(" \t\r\n")
        data = json.loads(text, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as e:
        raise ValueError("prices.json could not be read as UTF-8 JSON") from e
    if not isinstance(data, dict):
        raise ValueError("prices.json must hold an object")
    if type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("prices.json needs version 1")
    if not isinstance(data.get("prices"), dict):
        raise ValueError("prices must be an object")
    return text, data["prices"]


def _usable(entries: dict) -> tuple[dict, dict]:
    good, skipped = {}, {}
    for model, pr in entries.items():
        problem = next(price_problems(model, pr), None)
        if problem:
            skipped[model] = str(problem)
        else:
            good[model] = pr
    return good, skipped


def read(desk: Desk, *, explain_skipped: bool = False) -> tuple[dict, str, list]:
    """Return usable prices, a file problem (or ''), and skipped names (or their validation problems)."""
    good, problem, skipped = read_table(desk)
    return good, problem, list(skipped.values() if explain_skipped else skipped)


def read_table(desk: Desk) -> tuple[dict, str, dict]:
    """Keep each skipped model paired with its reason for the settings page."""
    try:
        _, entries = _load(prices_file(desk))
    except (OSError, ValueError, RecursionError) as e:
        return {}, f"Cannot read the account's prices: {e}.", {}
    good, skipped = _usable(entries)
    return good, "", skipped


def _checked(changes: list) -> tuple[dict, list]:
    if not isinstance(changes, list):
        raise ValueError("expected a list of price changes")
    updates = {}
    problems = []
    for item in changes:
        if not isinstance(item, dict) or not isinstance(item.get("model"), str) or not {"was", "now"} <= item.keys():
            raise ValueError("each price change needs a model name, was and now")
        model = item["model"]
        if model in updates:
            raise ValueError(f"more than one change for {model}")
        for key in ("now", "was"):
            if item[key] is not None:
                problems.extend(price_problems(model, item[key]))
        updates[model] = item["now"]
    return updates, problems


def _members(text: str) -> dict:
    """Slice out the values of an already validated JSON object. Re-encoding untouched
    numbers can round them or turn an out-of-range price like 1e309 into Infinity."""
    decode = json.JSONDecoder().raw_decode
    separators = re.compile(r"[\s,:]*")
    pos = separators.match(text, 1).end()  # after {
    members = {}
    while text[pos] != "}":
        name, end = decode(text, pos)
        start = separators.match(text, end).end()
        _, end = decode(text, start)
        members[name] = text[start:end]
        pos = separators.match(text, end).end()
    return members


def _updated(text: str, updates: dict) -> str:
    def object_text(members):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + v for k, v in members.items()) + "}"

    document = _members(text)
    entries = _members(document["prices"])
    for model, price in updates.items():
        if price is None:
            entries.pop(model, None)
        else:
            entries[model] = json.dumps(price, separators=(",", ":"))
    document["prices"] = object_text(entries)
    raw = (object_text(document) + "\n").encode("utf-8", "backslashreplace")
    if len(raw) > MAX_BYTES:
        raise ValueError("the new prices.json would exceed 1 MiB")
    return raw.decode("utf-8")


def change(desk: Desk, changes: list) -> dict:
    """Apply {model, was, now} changes together. None means absent (including skipped) or remove.
    Return ok and the applied prices, or a problem and, for stale edits, each conflicting current price.
    """
    from .up import _private_lock

    try:
        path = prices_file(desk)
        mkdir_private(path.parent)
        lock = path.with_suffix(".lock")
        try:
            _check_file(lock, lock.lstat())
        except FileNotFoundError:
            pass
        with _private_lock(path) as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            updates, problems = _checked(changes)
            if problems:
                return {"ok": False, "problem": f"Cannot change the account's prices: {problems[0]}.", "problems": problems}
            text, entries = _load(path)
            current, _ = _usable(entries)
            conflicts = {c["model"]: current.get(c["model"]) for c in changes
                         if current.get(c["model"]) != c["was"]}
            if conflicts:
                return {"ok": False, "problem": "Account prices changed for " + ", ".join(conflicts) + ".",
                        "conflicts": conflicts}
            write_text(path, _updated(text, updates), mode=0o600, follow_symlinks=False)
    except (OSError, ValueError, RecursionError) as e:
        return {"ok": False, "problem": f"Cannot change the account's prices: {e}."}
    return {"ok": True, "applied": updates}
