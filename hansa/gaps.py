"""Verification notes and their fixed, later, wontfix or queued marks."""
from __future__ import annotations

import re
import sys
import time

from . import after
from .desk import Desk, lane_place, now, work_lane_problem


def outside_fences(lines: list[str]) -> list[bool]:
    """For each line, whether it is outside a fenced code block (``` or ~~~); the fence lines are inside.
    A fence that is never closed runs to the end."""
    shown, fence = [], ""
    for line in lines:
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        shown.append(not fence and not marker)
    return shown


def split_notes(report: str) -> list[str]:
    """Top-level Markdown list items in the last Notes section, with their continuations.

    A section starts at a Notes heading of any level or, after the last such heading,
    at a plain ``Notes:`` line (bold ``**Notes:**`` too).  A plain line's list runs to
    the next heading or to the next non-list line at the left margin, such as a
    ``VERDICT:`` line. After a Notes section starts, an unindented ``Not looked at:``
    line outside a fence ends the search for notes (bold labels too).
    """
    lines = report.splitlines()
    shown = outside_fences(lines)
    headings, visible = [], []
    plain = section = None
    for i, line in enumerate(lines):
        if not shown[i]:
            visible.append(False)
            continue
        if (plain is not None or section is not None) and re.match(
                r"^(?:#{1,6}\s*)?(?P<bold>\*\*|__)?Not looked at(?P=bold)?:", line, re.I):
            lines = lines[:i]
            break
        visible.append(True)
        if re.fullmatch(r" {0,3}(?:\*\*|__)?Notes:(?:\*\*|__)?\s*", line, re.I):
            plain = i
        atx = re.match(r"^ {0,3}(#{1,6})(?:\s+(.*?)\s*|\s*)$", line)
        if atx:
            title = re.sub(r"\s+#+\s*$", "", atx[2] or "").strip()
            heading = (i, i + 1, len(atx[1]), title)
        elif i and visible[i - 1] and lines[i - 1].strip() and re.fullmatch(r" {0,3}(=+|-+)\s*", line):
            heading = (i - 1, i + 1, 1 if line.lstrip().startswith("=") else 2, lines[i - 1].strip())
        else:
            continue
        headings.append(heading)
        if heading[3].casefold() == "notes":
            section = heading
    heading_lines = {h[0] for h in headings}
    if plain is not None and (section is None or plain > section[0]):
        start, end = plain + 1, len(lines)
        for i in range(start, len(lines)):
            line = lines[i]
            if not line.strip():
                continue
            if i in heading_lines or (len(line) == len(line.lstrip())
                                      and not re.match(r"^(?:[-+*]|\d+[.)])\s+\S", line)):
                end = i
                break
    elif section is None:
        return []
    else:
        _, start, level, _ = section
        end = next((h[0] for h in headings if h[0] >= start and h[2] <= level), len(lines))
    items = []
    for i in range(start, end):
        match = re.match(r"^( *)(?:[-+*]|\d+[.)])\s+\S", lines[i]) if visible[i] else None
        if match:
            items.append((i, len(match[1])))
    indent = min((n for _, n in items), default=4)
    if indent > 3:  # indented code alone is not a list
        return []
    roots = [i for i, n in items if n == indent]
    notes = []
    for pos, first in enumerate(roots):
        last = roots[pos + 1] if pos + 1 < len(roots) else end
        for i in range(first + 1, last):
            if visible[i] and (i in heading_lines or re.match(r"^\W*VERDICT:", lines[i], re.I)
                               or (not lines[i - 1].strip() and lines[i].strip()
                                   and len(lines[i]) - len(lines[i].lstrip()) <= indent)):
                last = i
                break
        notes.append("\n".join(lines[first:last]).rstrip())
    return notes


def collect(desk: Desk, verification: dict, report: str, kept: float) -> list[dict]:
    vid, tid = verification["id"], verification.get("parent") or ""
    title = desk.meta(tid).get("title", "") if tid else ""
    texts = split_notes(report) or [f"The notes could not be split; read hansa show {vid} --report."]
    return [{"id": f"{vid}.{i}", "task": tid, "title": title, "kept": kept, "text": text}
            for i, text in enumerate(texts, 1)]


def all_notes(desk: Desk, tasks=None) -> list[dict]:
    return sorted((n for m in (desk.tasks() if tasks is None else tasks) for n in m.get("verification_notes", [])),
                  key=lambda n: (n["kept"], int(n["id"].split(".")[0][1:]), int(n["id"].split(".")[1])))


def page_list(desk: Desk) -> list[dict]:
    """The command's saved notes, with only the page's fields and current keys removed."""
    rows = []
    for n in all_notes(desk):
        row = {k: desk.redact(n[k]) for k in ("id", "task", "title", "text")}
        row["mark"] = {k: desk.redact(v) if isinstance(v, str) else v
                       for k, v in (n.get("mark") or {}).items() if k in ("kind", "why", "by", "at", "task")}
        rows.append(row)
    return rows


def _verification(desk: Desk, nid: str) -> dict:
    match = re.fullmatch(r"(t\d+)\.[1-9]\d*", nid)
    if match and (desk.tasks_dir / match[1] / "meta.json").is_file():
        m = desk.meta(match[1])
        if any(n["id"] == nid for n in m.get("verification_notes", [])):
            return m
    raise SystemExit(f"hansa: no verification note {nid}; nothing was changed")


def mark_usage(nid: str = "ID", *, prefix: str = "hansa gaps ") -> str:
    command = f"{prefix}mark {nid}"
    return f'{command} fixed|later|wontfix "why" or {command} queued T ["why"]'


def show(desk: Desk, nid: str) -> str:
    m = _verification(desk, nid)
    n = next(n for n in m["verification_notes"] if n["id"] == nid)
    mark = n.get("mark") or {}
    stamp = lambda at: time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(at))
    note = Desk.display_text(n["text"], indent="  ", width=None)
    why = Desk.display_text(mark.get("why", ""), width=None) if mark else "—"
    fix = ""
    if mark.get("kind") == "queued":
        task = mark["task"]
        latest, _ = after.latest_retries([task], desk.tasks())[task]
        fix = f"fix task: {task}\n"
        if latest != task:
            fix += f"latest retry: {latest}\n"
    return (f"{nid} · task {n['task']}: {n['title']}\nkept: {stamp(n['kept'])}\n"
            + f"mark: {mark.get('kind', 'not marked')}\n" + fix + f"why: {why}\n"
            + (f"by: {mark['by']}\nmarked: {stamp(mark['at'])}\n" if mark else "")
            + f"\nnote:\n{note}" + ("" if mark else "\nnext: " + mark_usage(nid)))


def list_text(desk: Desk, include_marked=False) -> str:
    lines = []
    for n in all_notes(desk):
        mark = n.get("mark") or {}
        if mark and not include_marked:
            continue
        line = f"{n['id']}  {n['task']}  {Desk.display_text(n['text'].splitlines()[0], width=160)}"
        if include_marked:
            kind = mark.get("kind", "not marked")
            label = f"{kind} {mark['task']}" if kind == "queued" else kind
            line += f"  [{label}]"
            if mark.get("why"):
                line += " " + Desk.display_text(mark["why"], width=None)
        lines.append(line)
        if not mark:
            lines.append("next: " + mark_usage(n["id"]))
    return "\n".join(lines) if lines else "no verification notes" + ("" if include_marked else " not marked")


def _task_target(settings: dict, task: dict) -> tuple | None:
    if task.get("merge_repo") and task.get("merge_base"):
        return task["merge_repo"], task["merge_base"]
    if task.get("after_target"):
        return task["after_target"]["repo"], task["after_target"]["base"]
    lanes = settings["lanes"]
    if task.get("lane"):
        target = lane_place(lanes.get(task["lane"]))
        if target:
            return task.get("repo") or target[0], target[1]
        return None
    targets = {lane_place(lanes[name]) for name in lanes if not work_lane_problem(settings, name)}
    return next(iter(targets)) if len(targets) == 1 else None


def _settled_mark(mark: dict, latest: str, task: dict) -> dict | None:
    if task.get("state") == "merged":
        return {"kind": "fixed", "why": f"{latest} merged", "by": "hansa", "at": now()}
    if task.get("state") == "cancelled" or (task.get("state") == "blocked" and task.get("closed")):
        return None
    return mark


def _with_mark(note: dict, mark: dict | None) -> dict:
    note = dict(note)
    if mark is None:
        note.pop("mark", None)
    else:
        note["mark"] = mark
    return note


def _queued_updates(tasks: list):
    queued = {mark["task"] for m in tasks for n in m.get("verification_notes", [])
              if (mark := n.get("mark") or {}).get("kind") == "queued"}
    if not queued:
        return
    retries = after.latest_retries(queued, tasks)
    for m in tasks:
        notes = m.get("verification_notes") or []
        updated = []
        for n in notes:
            mark = n.get("mark") or {}
            if mark.get("kind") == "queued":
                settled = _settled_mark(mark, *retries[mark["task"]])
                if settled is not mark:
                    n = _with_mark(n, settled)
            updated.append(n)
        if updated != notes:
            yield m["id"], updated


def settle_queued(desk: Desk, tasks: list | None = None) -> None:
    """Use saved task ends so interrupted writes can be retried and a new mark always wins.

    The dispatcher's snapshot can rule out work. Re-read under the lock before changing any notes.
    """
    if tasks is not None and next(_queued_updates(tasks), None) is None:
        return
    try:
        with desk.lock():
            for vid, notes in _queued_updates(desk.tasks()):
                desk.update(vid, verification_notes=notes)
    except OSError as e:
        print(f"hansa: could not settle queued verification notes ({desk.redact(str(e))})", file=sys.stderr)


def mark(desk: Desk, nid: str, kind: str, why: str, by: str, session=None, *, task: str | None = None) -> None:
    if kind not in ("fixed", "later", "wontfix", "queued"):
        raise SystemExit("hansa: mark must be fixed, later, wontfix or queued; nothing was changed")
    if kind == "queued" and not task:
        raise SystemExit("hansa: queued needs the task id; nothing was changed")
    if kind != "queued" and not why.strip():
        raise SystemExit("hansa: why is required; nothing was changed")
    with desk.lock():
        m = _verification(desk, nid)
        notes = m["verification_notes"]
        record = {"kind": kind, "why": desk.redact(why.strip()), "by": by, "at": now()}
        if session:
            record["session"] = session
        if kind == "queued":
            fix = desk.meta(task)
            if fix.get("kind") == "verify":
                raise SystemExit(f"hansa: {task} is a verification; queued needs a work task; nothing was changed")
            subject = next(n["task"] for n in notes if n["id"] == nid)
            settings = desk.settings()
            target = _task_target(settings, desk.meta(subject))
            fix_target = _task_target(settings, fix)
            if not target or not fix_target:
                unknown = subject if not target else task
                raise SystemExit(f"hansa: {unknown} has no known repository and base branch; nothing was changed")
            if fix_target != target:
                difference = "repository" if fix_target[0] != target[0] else "base branch"
                raise SystemExit(f"hansa: {task} is on another {difference} than {subject}; nothing was changed")
            record = _settled_mark({**record, "task": task}, *after.latest_retries([task], desk.tasks())[task])
        desk.update(m["id"], verification_notes=[_with_mark(n, record) if n["id"] == nid else n for n in notes])
