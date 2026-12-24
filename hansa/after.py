"""Tasks queued after other tasks' merges. Waiting never claims a lane or a concurrency slot."""
from __future__ import annotations

from .desk import event_record, work_lane_problem


def validate(desk, opts: dict) -> None:
    """Before creating any task files, pin dependencies to one repository and base branch.
    Unassigned work may use any ordinary lane on that target; it must never drift to another one."""
    from .run import merge_target
    ids = list(dict.fromkeys(opts.get("after") or []))
    if not ids:
        return
    s = desk.settings()
    target = merge_target(s, opts.get("lane"))
    if opts.get("lane") and target is None:
        raise SystemExit(f"hansa: --after needs an existing lane {opts['lane']}; nothing was queued")
    for tid in ids:
        try:
            m = desk.meta(tid)
        except SystemExit as e:
            raise SystemExit(f"{e}; nothing was queued") from None
        at = merge_target(s, m.get("lane"))
        if not m.get("lane"):
            known = m.get("after_target")
            targets = {(known["repo"], known["base"])} if known else {
                merge_target(s, ln) for ln in s["lanes"] if not work_lane_problem(s, ln)}
            at = next(iter(targets)) if len(targets) == 1 else None
        if at is None or m.get("kind") == "verify":
            raise SystemExit(f"hansa: --after {tid} needs a work task with a known repository and base branch; "
                             "nothing was queued")
        target = target or at
        if at != target:
            raise SystemExit(f"hansa: --after {tid} is on another repository or base branch; "
                             "dependencies must share the new task's repository and base; nothing was queued")
    saved = {"repo": target[0], "base": target[1]}
    if opts.get("after_target") and opts["after_target"] != saved:
        raise SystemExit("hansa: the dependency repository or base branch changed; nothing was queued")
    opts.update(after=ids, after_target=saved)


def lane_matches(s: dict, m: dict, lane: str) -> bool:
    from .run import merge_target
    target = m.get("after_target")
    return not target or merge_target(s, lane) == (target["repo"], target["base"])


def latest_retry(tid, read, children=None, *, follow_restored=False):
    """Follow the saved successors. A listing can also see a child saved before its parent's pointer."""
    seen = set()
    while tid not in seen:
        seen.add(tid)
        task = read(tid) or {}
        successor = ((task.get("restored_parent") if follow_restored else None)
                     or task.get("replaced_by") or (children or {}).get(tid))
        if task.get("state") == "merged" or task.get("kind") == "verify" or not successor:
            return tid, task
        tid = successor
    return tid, {}  # malformed chain


def retry_children(tasks: list) -> dict:
    """Include a child saved before the parent recorded its replacement."""
    def order(task):
        created = task.get("created")
        return created if isinstance(created, (int, float)) else 0, len(task["id"]), task["id"]

    children = {}
    for t in sorted(tasks, key=order):
        if t.get("parent") and t.get("kind") != "verify" and not t.get("restored_parent"):
            children[t["parent"]] = t["id"]
    return children


def latest_retries(ids, tasks: list, *, follow_restored=False) -> dict:
    """Resolve prerequisites and the current retry shown in the to-do list from a task listing."""
    by_id = {t["id"]: t for t in tasks}
    children = retry_children(tasks)
    return {tid: latest_retry(tid, by_id.get, children, follow_restored=follow_restored) for tid in ids}


def retry_roots(ids, read) -> dict:
    """The first readable work task on each parent chain. Read shared ancestors just once."""
    roots = {}
    for tid in ids:
        path = {}
        at = tid
        while at and at not in roots and at not in path:
            task = read(at)
            if not task or task.get("kind") == "verify":
                roots[at] = None
                break
            path[at] = None
            at = task.get("parent")
        if path:
            # At a gap (or cycle), share the last readable task with every branch that reaches it.
            root = roots.get(at) or next(reversed(path))
            roots.update(dict.fromkeys(path, root))
    return roots


def pending(m: dict, tasks: list) -> list:
    """Look up each prerequisite on the repository and base the dependent was queued for."""
    if not m.get("after"):
        return []
    out = []
    for tid, (latest, t) in latest_retries(m["after"], tasks).items():
        state = t.get("state", "missing")
        if state == "merged":
            target = m.get("after_target") or {}
            if ((not t.get("merge_repo") or t["merge_repo"] == target.get("repo"))
                    and (not t.get("merge_base") or t["merge_base"] == target.get("base"))):
                continue
            state = "elsewhere"
        why = ("closed without merging" if t.get("error") == "closed without merging"
               or (state == "blocked" and t.get("closed")) else
               {"failed": "failed without merging", "cancelled": "cancelled without merging",
                "blocked": "is blocked (its provider's safety check stopped it; the principal decides what happens to it)",
                "missing": "task or retry record is missing", "replaced": "replacement is missing",
                "elsewhere": "merged into another repository or base branch"}.get(state, ""))
        if latest in getattr(tasks, "broken", ()):  # there, but its record is broken: waited for, not missing
            why = ""
        out.append({"task": tid, "latest": latest, "state": state, "why": why, "held": bool(why)})
    return out


def waiting(m: dict, dependencies: list) -> str:
    parts = []
    for dep in dependencies:
        name = dep["latest"] + (f" (latest follow-up to {dep['task']})" if dep["latest"] != dep["task"] else "")
        parts.append(f"HELD: {name} {dep['why']}; hansa cancel {m['id']}"
                     + ("" if dep["state"] == "blocked" else f", or hansa retry {dep['latest']}")
                     if dep["held"] else f"waiting for {name} to be merged into {m['after_target']['base']}")
    return "; ".join(parts)


def announce(desk, tid: str) -> None:
    """One coordinator event per held dependency/latest attempt, also across restart or a failed save.
    Append before marking it told; on a save failure the existing event prevents a second post."""
    with desk.lock():
        m = desk.meta(tid)
        if m["state"] != "queued":
            return
        told = m.get("after_notified") or []
        held = [d for d in pending(m, desk.tasks()) if d["held"] and [d["task"], d["latest"]] not in told]
        if not held:
            return
        recorded = set()
        if desk.events_path.exists():
            with desk.events_path.open(encoding="utf-8", errors="replace") as source:
                for line in source:
                    e = event_record(line)
                    if e and e.get("event") == "task_after_held" and e.get("task") == tid:
                        recorded.add((e.get("after"), e.get("latest")))
        for dep in held:
            key = [dep["task"], dep["latest"]]
            if tuple(key) not in recorded:
                desk.event("task_after_held", task=tid, after=dep["task"], latest=dep["latest"])
            told = [*told, key]
        desk.update(tid, after_notified=told)
