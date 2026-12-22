"""Read worker session records, reports and usage."""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from .desk import Desk, claude_home, provider_entry, read_json, write_bytes


# The verdicts a verification can give, in the order its prompt lists them. "holds, with notes" comes before "holds"
# (which it starts with), so that the verdict line's pattern (VERDICT) tries it first. The holding ones come first,
# then "does not hold", the last definite one; "unsure" settles nothing.
VERDICTS = ("holds, with notes", "holds", "does not hold", "unsure")
HOLDING_VERDICTS = VERDICTS[:2]
DEFINITE_VERDICTS = VERDICTS[:3]  # a verdict that stands until a later definite one (standing_verification)
UNHELD_VERDICTS = VERDICTS[2:]  # a verdict after which the work goes back, or is merged despite it
# How a verification ends: after the task and its worker's report, so that hansa's words come last
VERIFY_END = """## Your report and verdict
Report what you ran and what happened (the command and the lines that matter); then, for each
thing the task asked, whether it holds, holds with notes, does not hold or is unsure, with that evidence; then
anything the change does that the task did not ask for and each part no test watches. End with
exactly one of these lines, as your report's last line:
""" + "".join(f"VERDICT: {v}\n" for v in VERDICTS) + """Write it in English exactly as shown, whatever the report's language: hansa reads only those words.
Say "does not hold" when any of these is true:
- In ordinary use, something the task asked for is missing or does not hold (that the worker's
  report says so changes nothing, unless the task or a later note allows it), or something that
  worked before no longer does.
- In any state, the change merges into the wrong branch, loses work, shows a key, or reports
  a check passed that did not pass.
- The only tests for a defect the task names still pass with the code undone: such a test checks
  nothing, even if the task asked for it that way.
Say "holds, with notes" when everything holds in ordinary use and the gaps found show only in
rare combinations of states, except for the failures above that always mean "does not hold".
Examples: something coming between two steps (a cancel, a restart, a failed write); records or
settings left from before the change; a setting made by hand. List these gaps under "Notes",
each with what it would take to meet it.
A coverage test the task asked for that passes either
way does not count against the change; a test whose name promises one case and tests another
does, coverage or not.
Judge by what you saw when you ran it, not by the verdict you think is expected. A note that
takes back one demand of the task takes back that one only.
When the task's own text is wrong (it says something about the code that is not so, two of its
demands cannot both hold, or it would lose data or break what works), say so at the top of your
report, with what you found, and judge the rest. If the fault is real, the part the worker left
out because of it does not count against the change.
If nothing else is against the change, end with `VERDICT: unsure`.
"""
# A verdict line: only spaces and the emphasis or code marks *, _ and ` may come before and after "VERDICT:"
VERDICT = re.compile(r"^[ \t*_`]*VERDICT:[ \t*_`]*(" + "|".join(map(re.escape, VERDICTS)) + r")\b", re.I)
CODEX_WARNED = "Codex warned: "  # the Codex adapter's line after the answer, one for each warning (codex_warnings)
QUESTION = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*Question:\*\*|\*\*Question\*\*:|Question:)(.*)", re.I)


def report_asks(report: str) -> bool:
    """Any Question line with a finding outside a fenced block, anywhere in the worker's report."""
    from .gaps import outside_fences
    lines = report.splitlines()
    for line, shown in zip(lines, outside_fences(lines)):
        if shown and (match := QUESTION.match(line)):
            text = match[1].strip()
            if text and not re.fullmatch(r"(?:none|nothing)\.?", text, re.I):
                return True
    return False


def verdict_of(text: str, warnings: int = 0) -> str:
    """The verdict one message gives: its last non-blank line outside fenced blocks, when that is a verdict line;
    "unsure" when another verdict line there, outside fences, names a different one; else "". The last `warnings`
    lines the Codex adapter added after the answer are left out first."""
    from .gaps import outside_fences
    lines = text.splitlines()
    while warnings and lines and (not lines[-1].strip() or lines[-1].startswith(CODEX_WARNED)):
        warnings -= bool(lines.pop().strip())
    said = [line for line, shown in zip(lines, outside_fences(lines)) if shown and line.strip()]
    last = VERDICT.match(said[-1]) if said else None
    if not last:
        return ""
    named = {m[1].lower() for m in map(VERDICT.match, said) if m}
    return last[1].lower() if len(named) == 1 else "unsure"


def verdict_of_parts(parts: list[str], warnings: int = 0) -> str:
    """The verdict of a report and what followed it, each part read as one message: the last part that gives one.
    The Codex adapter's warning lines follow the last part."""
    found = [verdict_of(x, warnings if i == len(parts) - 1 else 0) for i, x in enumerate(parts)]
    return next((v for v in reversed(found) if v), "")


def verdict_of_answer(run: dict, result: str, late=None) -> str:
    """A verification's verdict: from its answer (result, the text its run.json gives), or, when it went on after
    a background notice (report_after_notices), from its report and what it wrote after. The adapters' tool
    tail and Codex's warning lines are left out."""
    tail = run.get("report_tail_lines")
    if run.get("is_error") and isinstance(tail, int) and 1 < tail <= 10:
        result = result.rsplit("\n", tail)[0]
    warned = run.get("codex_warnings")
    return verdict_of_parts([late[0], *late[1]] if late else [result], len(warned) if isinstance(warned, list) else 0)


def config_home(desk: Desk, name: str, p: dict) -> Path:
    """Where Claude Code keeps this provider's login or settings, and its session records."""
    return claude_home(desk.state_dir, name, p)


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


def progress_of(desk: Desk, m: dict) -> dict | None:
    """How far a running worker has got: model replies so far, minutes since it last did
    anything, and the last thing it wrote. A safety stop hides even a still-present conversation record."""
    from .run_providers import run_output_hidden
    if run_output_hidden(desk, m):
        return None
    if (m.get("state") == "running" and m.get("phase") not in ("starting", "checking")
            and m.get("setup_ran") and not (desk.state_dir / "runs" / m["id"] / "setup.log.done").exists()):
        return {"replies": 0, "idle_min": None, "note": "",
                "setup_min": max(0, int((time.time() - (m.get("started") or time.time())) // 60))}
    p = provider_entry(desk.settings(), m.get("provider") or "")
    home = config_home(desk, m["provider"], p) if p else None
    sid = own_session(desk, m)
    texts, replies, last, _ = _record(home, sid) if home else ([], 0, None, {})
    note = texts[-1].splitlines()[0] if texts else ""
    if last is None and home and sid:
        try:
            d = json.loads((home / "progress" / f"{sid}.json").read_text(encoding="utf-8"))
            if (not isinstance(d, dict) or type(d.get("replies")) is not int
                    or type(d.get("last")) not in (int, float) or not math.isfinite(d["last"])
                    or not isinstance(d.get("note"), str)):
                raise ValueError("malformed progress")
            replies, last, note = d["replies"], d["last"], d["note"]
        except (OSError, ValueError, UnicodeError, OverflowError):
            pass
    wu = m.get("wrap_up") or {}  # continued after a ceiling, writing its report (wrap_up): which ceiling
    return {"replies": replies, "idle_min": int((time.time() - last) // 60) if last is not None else None,
            "note": desk.redact(note[:160]),
            **({"wrap_up": {"count": wu.get("limit_turns") or wu.get("limit_min"),
                            "unit": "turns" if wu.get("limit_turns") else "minutes"}}
               if wu and m.get("state") == "running" else {})}


OUTPUT_MARGIN = 4096  # bytes dropped around a cut inside a line, longer than any key
OUTPUT_OMISSION = r"\[hansa: ([0-9]{1,20}) bytes left out here(?:, [^\]\n]+)?\]"
_OUTPUT_OMISSION_BYTES = re.compile(rb"^" + OUTPUT_OMISSION.encode("ascii") + rb"\n", re.M)
TASK_LOG_SLACK = 4096  # room for the omission line and changes in size from decoding or redaction


def margin_said(margin: bool) -> str:
    """What the line saying how much output was left out adds when a cut fell inside a line (OUTPUT_MARGIN)."""
    return (f", with {OUTPUT_MARGIN} bytes on each side of a cut inside a line, so that no key is left in part"
            if margin else "")


def read_bounded(path: Path, head: int, tail: int, *, errors: str = "surrogateescape", slack: int = 0) -> str:
    """A file's text, or of a longer one its first `head` and last `tail` bytes, cut at whole lines, with a line
    in between saying how much was left out. Slack allows a saved log's cut line to fit without cutting it again.
    A cut that falls inside a line drops OUTPUT_MARGIN bytes more on its side, so no key is left there in part.
    The default decoding keeps bytes that are not UTF-8 as one character each: written back with errors="replace",
    each is one byte again."""
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size <= head + tail + slack:
            return f.read(size).decode("utf-8", errors=errors)
        first = f.read(head)
        f.seek(size - tail)
        last = f.read(tail)
    a, b = first.rfind(b"\n"), last.find(b"\n")
    first = first[:a + 1] if a >= 0 else first[:max(0, len(first) - OUTPUT_MARGIN)]
    last = last[b + 1:] if b >= 0 else last[OUTPUT_MARGIN:]
    return (first.decode("utf-8", errors=errors)
            + f"\n[hansa: {size - len(first) - len(last)} bytes left out here{margin_said(a < 0 or b < 0)}]\n"
            + last.decode("utf-8", errors=errors))


def read_task_log(path: Path, *, saved: bool = True) -> str:
    """Read a task log with UTF-8 replacement and universal newlines, keeping both ends of a large log."""
    text = read_bounded(path, TRY_KEEP // 2, TRY_KEEP // 2, errors="replace", slack=TASK_LOG_SLACK if saved else 0)
    return text.replace("\r\n", "\n").replace("\r", "\n")


# What a failed step's output says about the machine or the build script rather than the change: (the pattern,
# the line hansa adds). Matched line by line, so the words must be on one line.
# mktemp refused where it may not write: macOS's (mkdtemp failed on /var/folders/...) or Linux's (failed to create
# ...), only for Operation not permitted, not for a full disk or other errors.
MKTEMP_REFUSED = re.compile(r"(mkdtemp failed on|mktemp:).*Operation not permitted")
# Maven's own words for a download that failed, on the line that says 407: Maven 3.9's Apache binary prints
# "status code: 407, reason phrase: Proxy Authentication Required (407)", a distribution's "proxy authentication
# failed for ..., status: 407 Proxy Authentication Required". A 407 or the words inside a path do not count.
MAVEN_407 = re.compile(r"(?<![\w/.-])407(?![\w/.-])")
PROXY_AUTH = re.compile(r"(?<![\w/.-])proxy\s+authentication(?![\w/-])", re.I)
MAVEN_WORDS = re.compile(r"Could not transfer artifact|Could not resolve|Failed to read artifact descriptor"
                         r"|Plugin \S+ .*could not be resolved")
NOT_MAVEN = re.compile(r"npm ERR!|npm error|^\s*curl:|Received status code|Could not (GET|HEAD) '")  # npm, curl, Gradle
MKTEMP_HINT = ("mktemp was refused: macOS's mktemp -d, mktemp -t PREFIX and a bare mktemp ignore TMPDIR and write "
               "under /var/folders, which a lane may not write; give it a template in TMPDIR instead: "
               "mktemp -d \"${TMPDIR:-/tmp}/name.XXXXXX\" or mktemp -d -p \"$TMPDIR\". More: hansa help java")
MKTEMP_OUTSIDE_HINT = ("mktemp was refused: the folder it writes in is outside what the lane may write; give it a "
                       "template in TMPDIR: mktemp -d \"${TMPDIR:-/tmp}/name.XXXXXX\". More: hansa help java")
MAVEN_407_HINT = ("Maven got 407 Proxy Authentication Required: hansa gives Maven the sandbox's proxy through "
                  "MAVEN_ARGS (-gs <file>), and a build script that sets MAVEN_ARGS itself drops it (in bash "
                  "MAVEN_ARGS=(-B) makes an array, which is not exported); keep it: MAVEN_ARGS=(-B ${MAVEN_ARGS:-}). "
                  "More: hansa help java")


def maven_407(line: str) -> bool:
    """Whether the line is Maven saying a download got 407 from the proxy."""
    return bool(MAVEN_407.search(line) and PROXY_AUTH.search(line) and MAVEN_WORDS.search(line)
                and not NOT_MAVEN.search(line))


def output_hints(text: str, platform: str = "") -> list:
    """The lines hansa adds to a failed check's, merge check's or try step's report when its output shows a
    known cause that is not the change itself: mktemp refused (macOS's, on macOS or under /var/folders), or Maven
    without the sandbox's proxy. platform: sys.platform's word for the machine the step ran on."""
    lines = text.splitlines()
    mac = (platform or sys.platform) == "darwin"
    out = []
    refused = [x for x in lines if MKTEMP_REFUSED.search(x)]
    if any(mac or "/var/folders/" in x for x in refused):
        out.append(MKTEMP_HINT)
    elif refused:
        out.append(MKTEMP_OUTSIDE_HINT)
    if any(maven_407(x) for x in lines):
        out.append(MAVEN_407_HINT)
    return out


def cut_redacted(data: bytes, most: int, *, combine_omissions: bool = False) -> bytes:
    """Text with keys already removed, cut again to at most `most` bytes when a key's longer [key of NAME] label
    made it longer: its start and end, at whole lines where there are some, with a line in between saying how much
    was left out. No margin is needed here: no key is left to split, and a character a cut splits is dropped.
    For a task log, combine_omissions includes the first cut in the new omission line."""
    if len(data) <= most:
        return data
    half = max(0, most // 2 - 128)  # 128: room for the line in between
    first, last = data[:half], data[len(data) - half:]
    a, b = first.rfind(b"\n"), last.find(b"\n")
    first, last = (first[:a + 1] if a >= 0 else first), (last[b + 1:] if b >= 0 else last)
    previous = _OUTPUT_OMISSION_BYTES.search(data) if combine_omissions else None
    if previous:
        first = _OUTPUT_OMISSION_BYTES.sub(b"", first, count=1)
        last = _OUTPUT_OMISSION_BYTES.sub(b"", last, count=1)
    omitted = len(data) - len(first) - len(last)
    if previous:
        omitted += int(previous[1]) - len(previous[0])
    note = f"\n[hansa: {omitted} bytes left out here, after keys were removed]\n"
    return (first.decode("utf-8", errors="ignore") + note + last.decode("utf-8", errors="ignore")).encode("utf-8")


def publish(desk: Desk, tid: str, *names: str) -> None:
    """Move the output into the task's folder, keys removed. Read the logs outside the lock and keep both ends."""
    from .disk import TRIMMED
    raw, d = desk.state_dir / "runs" / tid, desk.tasks_dir / tid
    for name in names:
        pending, dst = raw / name, d / name
        is_log = name in TRIMMED
        while True:
            if is_log:
                src = pending if pending.exists() else dst  # in d: a retry, or a run started before separation
                try:
                    before = src.stat()
                    text = read_task_log(src, saved=src == dst)
                except FileNotFoundError:
                    if src == pending:
                        continue
                    break
            with desk.lock():  # a key saved meanwhile is either known here or scrubbed from it after (Desk.scrub)
                if is_log:
                    # Start over if another writer replaced the file, as a key scrub or trim can do.
                    try:
                        same = os.path.samestat(before, src.stat())
                    except FileNotFoundError:
                        continue
                    if not same or (src == dst and pending.exists()):
                        continue
                else:
                    src = pending if pending.exists() else dst
                    if not src.exists():
                        break
                    text = src.read_text(encoding="utf-8", errors="replace")
                data = desk.redact(text).encode("utf-8", errors="replace")
                if is_log:
                    data = cut_redacted(data, TRY_KEEP + TASK_LOG_SLACK, combine_omissions=True)
                write_bytes(dst, data)
                if src == pending:
                    src.unlink()
                break
    try:
        raw.rmdir()
    except OSError:
        pass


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


TRY_KEEP = 4 * 2 ** 20  # bytes of each step's output kept, its first and last half (try_log)
