"""Read worker session records, reports and usage."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from .desk import Desk, read_json


class ForkedSession(str):
    """The session id of a follow-up that went on in its parent's conversation (continuation), with the uuids of
    the rows its record copied from the parent's: Claude Code's forked record begins with copies of the parent's
    user and assistant rows, under their uuids there, relabelled with the new session (FORK_FACTS 1 in
    tests/kit.py). Every reading of a record (_rows, _record) leaves those rows out, so what hansa reads of
    the follow-up's record (tokens, replies, notes, leftovers, sandbox failures) is its own only."""
    copied: frozenset = frozenset()

    def __new__(cls, sid: str, copied=()):
        s = super().__new__(cls, sid)
        s.copied = frozenset(copied)
        return s


def _own(d: dict, sid) -> bool:
    """Whether a record's row is the session's own, not a copy of the parent's (ForkedSession)."""
    copied = getattr(sid, "copied", None)
    return not copied or d.get("uuid") not in copied


def _record(home: Path, sid: str):
    """A worker's session record as Claude Code writes it while it works:
    (texts, replies, last write, {reply id: (model, token counts)})."""
    texts, replies, last, counts = [], set(), None, {}
    for f in home.glob(f"projects/*/{sid}.jsonl") if sid else []:
        last = max(last or 0, f.stat().st_mtime)
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or not _own(d, sid):
                continue
            msg = d.get("message") or {} if d.get("type") == "assistant" else {}
            if msg.get("id"):
                replies.add(msg["id"])
                if isinstance(msg.get("usage"), dict):
                    counts[msg["id"]] = (msg.get("model") or "?", msg["usage"])
            content = msg.get("content")
            texts += [c["text"].strip() for c in content if isinstance(c, dict) and c.get("type") == "text"
                      and c.get("text", "").strip()] if isinstance(content, list) else []
    return texts, len(replies), last, counts


def notes_of(home: Path, sid: str, limit: int = 6000) -> str:
    """What a worker wrote along the way, from its session record."""
    return "\n\n".join(_record(home, sid)[0])[-limit:]


def last_call(home: Path, sid: str, stopped: float) -> str:
    """The last tool call a session record shows the worker starting, whether or not it holds its result, and
    how many minutes before `stopped` it started: for a run stopped at the time ceiling. Empty when the record
    has no call or cannot be read."""
    found = None
    for d in _rows(home, sid) or []:
        content = (d.get("message") or {}).get("content") if d.get("type") == "assistant" else None
        for c in content if isinstance(content, list) else []:
            if isinstance(c, dict) and c.get("type") == "tool_use":
                found = (c, d.get("timestamp"))
    if not found:
        return ""
    c, stamp = found
    args = c.get("input") if isinstance(c.get("input"), dict) else {}
    name = str(c.get("name") or "?")
    if name == "Bash" and isinstance(args.get("command"), str):
        what = " ".join(args["command"].split())
        what = f"Bash: {what[:300]}" + ("…" if len(what) > 300 else "")
    else:
        where = next((args[k] for k in ("file_path", "notebook_path", "path", "pattern") if isinstance(args.get(k), str)), "")
        what = f"{name}: {where}" if where else name
    when = ""
    try:
        began = datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
        when = f", {max(0, round((stopped - began) / 60))} minutes before the stop"
    except ValueError:
        pass
    return f"The last call it started{when}: {what}"


def _rows(home: Path, sid: str):
    """A session record's rows, in order; None when it cannot be read."""
    rows = []
    try:
        for f in home.glob(f"projects/*/{sid}.jsonl") if sid else []:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and _own(d, sid):
                    rows.append(d)
    except OSError:
        return None
    return rows


def _strings(x):
    """Every string inside a row, however deep."""
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)


# Only when a result row carries no id in structured form: the id comes right after the colon. An agent's
# result also says "the agentId below", which is not an id.
BASH_ID = re.compile(r"running in background with ID:\s*([A-Za-z0-9_-]+)", re.I)
AGENT_ID = re.compile(r"\bagentId:\s*([A-Za-z0-9_-]+)")
NOTICE = re.compile(r"<task-notification>(.*?)(?:</task-notification>|$)", re.S)
NOTICE_ID = re.compile(r"<task-id>\s*([A-Za-z0-9_-]+)\s*</task-id>")
NOTICE_STATUS = re.compile(r"<status>\s*([^<]*?)\s*</status>")
ENDED = re.compile(r"\b(completed|complete|done|finished|failed|killed|stopped|cancell?ed|exited|timed[ _]out|timeout|error)\b",
                   re.I)


def background_left(home: Path, sid: str, after: int = 0) -> list:
    """What a worker started in the background (a Bash command or an agent) and had no notice of
    ending by the end of its session record, by description: it was still running when the worker
    ended, so the worker may have written its report without it. Empty when the record cannot be read.
    Only what was started in the record's rows from `after` on (a resumed run's own: see resume)."""
    rows = _rows(home, sid) or []
    started, ended = {}, set()  # background id: description
    calls = {}  # tool use id: (tool name, input)
    for i, d in enumerate(rows):
        content = (d.get("message") or {}).get("content")
        for c in content if isinstance(content, list) else []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and isinstance(c.get("input"), dict):
                calls[c.get("id")] = (c.get("name"), c["input"])
                if c.get("name") in ("TaskStop", "KillShell", "KillBash"):  # the worker stopped it itself
                    ended.update(str(v) for k, v in c["input"].items() if k in ("task_id", "shell_id", "id"))
            elif c.get("type") == "tool_result" and c.get("tool_use_id") in calls:
                name, given = calls[c["tool_use_id"]]
                said = "\n".join(_strings(c.get("content")))
                result = d.get("toolUseResult") if isinstance(d.get("toolUseResult"), dict) else {}
                bid = None
                if name == "Bash" and given.get("run_in_background"):
                    bid = result.get("backgroundTaskId")
                    if not bid and "backgroundTaskId" not in result:
                        found = BASH_ID.search(said)
                        bid = found and found.group(1)
                elif name in ("Agent", "Task"):
                    if result.get("agentId") or result.get("status"):
                        bid = result.get("status") == "async_launched" and result.get("agentId")
                    elif given.get("run_in_background") or re.search(r"async|background", said, re.I):
                        found = AGENT_ID.search(said)
                        bid = found and found.group(1)
                if bid and i >= after:
                    what = given.get("description") or given.get("command") or given.get("prompt") or name
                    started[str(bid)] = " ".join(str(what).split())[:100]
        for s in _strings(d):
            for n in NOTICE.findall(s) if "<task-notification>" in s else []:
                tid = NOTICE_ID.search(n)
                status = NOTICE_STATUS.search(n)
                if tid and ENDED.search(status.group(1) if status else n):
                    ended.add(tid.group(1))
    return [what for bid, what in started.items() if bid not in ended]


def report_after_notices(home: Path, sid: str):
    """(report, [what it wrote in each later turn]) when the session ended on turns a background notice
    opened (a watch it started timing out, say): Claude Code then takes its answer to the last notice as
    the result, and the report is its last message before the first of those notices. Whether or not it
    used tools in those turns, what it wrote there is kept, in order: a correction, or the real report
    of a worker that ended a turn waiting. None when the session did not end so, or its record cannot be read."""
    rows = _rows(home, sid)
    if rows is None:
        return None
    rows = [d for d in rows if d.get("type") in ("user", "assistant")]

    def blocks(d, kind):
        content = (d.get("message") or {}).get("content") if d.get("type") == "assistant" else None
        return [c for c in content if isinstance(c, dict) and c.get("type") == kind] if isinstance(content, list) else []

    def texts(d):
        return [c["text"].strip() for c in blocks(d, "text") if isinstance(c.get("text"), str) and c["text"].strip()]

    # A turn opens on a user row with turnOrigin; tool results are user rows without it. A notice
    # that came in while the worker was busy is part of the work, and the walk back goes past it: only a notice
    # that opened a turn after the worker had stopped is after the report.
    openers = [i for i, d in enumerate(rows) if d.get("type") == "user" and d.get("turnOrigin")]
    cuts = []  # the turns those notices opened, by their first row
    while openers and rows[openers[-1]]["turnOrigin"] == "task_notification":
        i = openers.pop()
        if i > 0 and rows[i - 1].get("type") == "assistant" and not blocks(rows[i - 1], "tool_use"):
            cuts.insert(0, i)
    if not cuts:
        return None
    said = [(i, (rows[i].get("message") or {}).get("id")) for i in range(cuts[0]) if texts(rows[i])]
    if not said:
        return None
    last_id = said[-1][1]
    ids = [i for i, mid in said if mid == last_id] if last_id else [said[-1][0]]
    report = "\n\n".join(t for i in ids for t in texts(rows[i]))
    later = ["\n\n".join(t for d in rows[i:j] for t in texts(d)) for i, j in zip(cuts, cuts[1:] + [len(rows)])]
    return report, [x for x in later if x]


FORKED_ROWS = "forked-rows.json"  # beside a continued run's task.md: the uuids of the rows its record copied


def own_session(desk: Desk, m: dict) -> str:
    """The session id of a task's current run, for reading its record: of a follow-up whose run went on in its
    parent's conversation, a ForkedSession that leaves the rows copied from the parent's record out."""
    sid = m.get("session_id") or ""
    c = m.get("conversation") or {}
    if not sid or not c.get("from") or c.get("own") != sid:
        return sid
    copied = read_json(desk.tasks_dir / m["id"] / FORKED_ROWS, []) if m.get("id") else []
    return ForkedSession(sid, copied if isinstance(copied, list) else [])


def forked_before(m: dict) -> dict:
    """The tokens of the parent's conversation a continued follow-up's run began with: Claude Code's answer to a
    forked call counts them in its modelUsage and total_cost_usd (FORK_FACTS 2), so they are taken off it."""
    c = m.get("conversation") or {}
    return (c.get("before") or {}) if c.get("from") and c.get("own") == m.get("session_id") else {}


def holds_usage(total: dict, part: dict) -> bool:
    """Whether usage `total` (usage_of) holds `part` in full: each of its models, with at least its tokens."""
    return all(m in total and all((total[m].get(k) or 0) >= (u.get(k) or 0)
                                  for k in ("in", "out", "cache_read", "cache_write")) for m, u in part.items())


def less_usage(total: dict, part: dict) -> dict:
    """Usage `total` without `part` (holds_usage), by model; a model left with no tokens is left out."""
    out = {}
    for m, u in total.items():
        t, b = dict(u), part.get(m) or {}
        for k in ("in", "out", "cache_read", "cache_write"):
            t[k] = (t.get(k) or 0) - (b.get(k) or 0)
        cost = (t.get("claude_code_usd"), b.get("claude_code_usd") if b else 0)
        t["claude_code_usd"] = None if None in cost else cost[0] - cost[1]
        if any(t[k] for k in ("in", "out", "cache_read", "cache_write")):
            out[m] = t
    return out


def continued_usage(desk: Desk, tid: str, run: dict, before: dict, home, sid: str, rows: int) -> dict:
    """A continued run's own tokens (resume, wrap_up): the session record's rows after it began (rows); when
    those carry no counts, its answer's, less the part before it (`before`) where the answer holds that part:
    a resumed call's modelUsage and total_cost_usd cover the whole conversation, earlier calls included (RESUME_FACTS 2
    in tests/kit.py), while what Claude Code restores of a stopped call's totals is not known."""
    forked = isinstance(sid, ForkedSession)  # its record, less the parent's rows, is its own from its first row
    own = read_detail(desk, tid, "usage", {}, usage_from_record, home, sid, rows) \
        if home is not None and (rows or forked) else {}
    if own:
        return own
    said = read_detail(desk, tid, "usage", {}, usage_of, run)
    return less_usage(said, before) if before and holds_usage(said, before) else said


def run_usage(desk: Desk, tid: str, m: dict, run: dict, home, sid: str) -> dict:
    """The tokens of a task's run that began with its own start (not a continuation of it): its answer's, else its
    record's (a run stopped before Claude Code wrote its totals). Of a follow-up that went on in its parent's
    conversation (own_session), its own part only: the answer counts the parent's in (FORK_FACTS 2)."""
    if isinstance(sid, ForkedSession):
        return continued_usage(desk, tid, run, forked_before(m), home, sid, 0)
    usage = read_detail(desk, tid, "usage", {}, usage_of, run)
    if not usage and home is not None:
        usage = read_detail(desk, tid, "usage", {}, usage_from_record, home, sid)
    return usage


def add_usage(a: dict, b: dict) -> dict:
    """Two runs' usage (usage_of) as one: the tokens added up by model, and the cost where both say it."""
    out = {m: dict(u) for m, u in a.items()}
    for m, u in b.items():
        t = out.get(m)
        if t is None:
            out[m] = dict(u)
            continue
        for k in ("in", "out", "cache_read", "cache_write"):
            t[k] = (t.get(k) or 0) + (u.get(k) or 0)
        cost = (t.get("claude_code_usd"), u.get("claude_code_usd"))
        t["claude_code_usd"] = None if None in cost else cost[0] + cost[1]
    return out


def usage_of(run: dict) -> dict:
    out = {}
    for model, u in (run.get("modelUsage") or {}).items():
        out[model] = {"in": u.get("inputTokens", 0), "out": u.get("outputTokens", 0),
                      "cache_read": u.get("cacheReadInputTokens", 0),
                      "cache_write": u.get("cacheCreationInputTokens", 0),
                      "claude_code_usd": u.get("costUSD"), "basis": u.get("costBasis", "")}
    return out


def usage_from_record(home: Path, sid: str, after: int = 0) -> dict:
    """Token counts from the session record, for a run stopped before Claude Code wrote its totals
    (cancelled, or stopped at the time ceiling). Some providers leave output tokens out of the
    record, so these can be short. Only the record's rows from `after` on: a resumed run's own (see resume),
    as the run before the resume has its numbers already."""
    if after:
        counts = {}
        for d in (_rows(home, sid) or [])[after:]:
            msg = d.get("message") or {} if d.get("type") == "assistant" else {}
            if msg.get("id") and isinstance(msg.get("usage"), dict):
                counts[msg["id"]] = (msg.get("model") or "?", msg["usage"])
    else:
        counts = _record(home, sid)[3]
    out = {}
    for model, u in counts.values():
        t = out.setdefault(model, {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0,
                                   "claude_code_usd": None, "basis": "session record"})
        t["in"] += u.get("input_tokens") or 0
        t["out"] += u.get("output_tokens") or 0
        t["cache_read"] += u.get("cache_read_input_tokens") or 0
        t["cache_write"] += u.get("cache_creation_input_tokens") or 0
    return out


DENIAL_KEPT = 20000  # characters of a refused call kept on the task: whole, but for a file written by a heredoc


def denial_of(d) -> str:
    """A refused call as the task keeps it: whole, so that hansa show --full can say which part was refused
    (hansa show alone gives its first line, cut)."""
    if not isinstance(d, dict):
        what = str(d)
    else:
        inp = d.get("tool_input") or {}
        what = f"{d.get('tool_name', '?')}: {inp.get('command') or inp.get('file_path') or inp.get('pattern') or ''}"
    return what if len(what) <= DENIAL_KEPT else what[:DENIAL_KEPT] + f" ... (cut at {DENIAL_KEPT} characters)"


def refusal_reasons(home: Path, sid: str) -> dict:
    """What Claude Code told the worker when it refused a call, from the session record: {tool use id: the
    error text of its tool result} ("Contains expansion", say). Empty when the record cannot be read."""
    out = {}
    for d in _rows(home, sid) or []:
        content = (d.get("message") or {}).get("content") if d.get("type") == "user" else None
        for c in content if isinstance(content, list) else []:
            if not (isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error") and c.get("tool_use_id")):
                continue
            said = c.get("content")
            if isinstance(said, list):
                said = " ".join(x.get("text", "") for x in said if isinstance(x, dict))
            said = " ".join(str(said or "").replace("<tool_use_error>", "").replace("</tool_use_error>", "").split())
            if said:
                out[c["tool_use_id"]] = said[:DENIAL_KEPT]
    return out


def read_detail(desk: Desk, tid: str, what: str, default, fn, *args):
    """fn(*args), a reading that only adds detail to a run's end; on an error, default, with the error in the
    event log, so the run still ends."""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001 - any error: the run ends on the plainest reading
        desk.event("detail_unread", task=tid, what=what, error=f"{type(e).__name__}: {e}"[:300])
        return default
