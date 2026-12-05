from __future__ import annotations

import html
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from .project import DEFAULT_CONFIG, ProjectContext, default_cwd_reaches, prompt_cwd_for, prompt_cwd_info
from .store import truncate_utf8

_EMPTY_MARKER_RE = re.compile(r"^\s*<!--\s*empty\s*-->\s*$", re.MULTILINE)
TRUNCATION_NOTICE = (
    "[project-memory truncated: SessionStart byte budget reached; "
    "use `memory_search` for the remaining entries]"
)


def escape_memory_text(text: str) -> str:
    """Neutralize markup in stored memory so it can never open or close the wrapper tag."""
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _attr(value: Any) -> str:
    return html.escape(str(value), quote=True)


_NAME_ATTR_MAX_BYTES = 96
_ELLIPSIS = "…"
_PARTIAL_ENTITY_RE = re.compile(r"&[A-Za-z#0-9]{0,6}$")
_CLOSING = "\n</project-memory>\n"
# Longest first: the first one that fits is used whenever memory had to be cut.
_NOTICES = ("\n" + TRUNCATION_NOTICE, "\n[project-memory truncated]", "\n[truncated]")
# When no allowed `cwd` reaches this store, the notice must not send the caller to memory_search.
UNREACHABLE_TRUNCATION_NOTICE = "[project-memory truncated: SessionStart byte budget reached]"
_UNREACHABLE_NOTICES = ("\n" + UNREACHABLE_TRUNCATION_NOTICE,) + _NOTICES[1:]


def _nbytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _attr_fit(value: str, max_bytes: int, *, keep: str) -> str:
    """Escaped attribute value of at most max_bytes; when too long, keep the head or the tail
    of the raw value (keep="head"/"tail") with an ellipsis, never splitting a character or entity."""
    full = _attr(value)
    if _nbytes(full) <= max_bytes:
        return full
    room = max(0, max_bytes - _nbytes(_ELLIPSIS))
    chars = reversed(value) if keep == "tail" else iter(value)
    picked: List[str] = []
    used = 0
    for ch in chars:
        cost = _nbytes(_attr(ch))
        if used + cost > room:
            break
        picked.append(ch)
        used += cost
    if keep == "tail":
        return _ELLIPSIS + _attr("".join(reversed(picked)))
    return _attr("".join(picked)) + _ELLIPSIS


def _head(name: str, root: str, storage: str, items: str) -> str:
    return f'<project-memory project="{name}" root="{root}" storage="{storage}" items="{items}">\n'


def _head_candidates(
    project: ProjectContext, stats: Dict[str, Any], cap: int, display_root: str
) -> List[Tuple[str, bool]]:
    """Opening tags, richest first, each with whether its root attribute is the full path."""
    storage = _attr_fit(str(project.storage_mode), 32, keep="head")
    items = _attr_fit(str(stats.get("item_count", 0)), 16, keep="head")
    name = _attr(project.name)
    full_root = _attr(display_root)
    root = full_root
    head_cap = max(256, cap // 4)
    head = _head(name, root, storage, items)
    if _nbytes(head) > head_cap:
        name = _attr_fit(str(project.name), _NAME_ATTR_MAX_BYTES, keep="head")
        head = _head(name, root, storage, items)
    if _nbytes(head) > head_cap:
        root_room = head_cap - (_nbytes(head) - _nbytes(root))
        root = _attr_fit(display_root, max(16, root_room), keep="tail")
        head = _head(name, root, storage, items)
    out = [(head, root == full_root)]
    small_root = _attr_fit(display_root, max(16, cap // 4), keep="tail")
    out.append((f'<project-memory root="{small_root}">\n', small_root == full_root))
    out.append(("<project-memory>\n", False))
    return out


def _instructions(cwd_line: str) -> str:
    return SESSION_START_INSTRUCTIONS.replace(_ROOT_CWD_LINE, cwd_line)


def build_session_start_context(
    project: ProjectContext,
    index_text: str,
    stats: Dict[str, Any],
    *,
    max_bytes: Optional[int] = None,
    prompt_cwd: Optional[str] = None,
) -> str:
    """SessionStart injection, hard-capped at `max_bytes` UTF-8 bytes (default from DEFAULT_CONFIG).

    PM-3: for any positive cap the output is valid UTF-8 and never longer than the cap. It keeps
    the closing </project-memory> tag whenever that fits, and a truncation notice (shortened if
    need be) whenever memory was cut. As the cap shrinks, the instructions are cut and then
    dropped, the opening tag loses attributes (name/root first shortened with an ellipsis), and
    finally only the closing tag remains. A cap of 0 or less gives "".

    The root attribute shows the cwd prompt_cwd_info(project, prompt_cwd) picks: a path the
    memory tools accept that reaches this project's store, when there is one. The
    `memory_search` line then points at the root when it is shown in full; when it is shortened
    with an ellipsis, it says to omit `cwd` if PROJECT_MEMORY_DEFAULT_CWD reaches this store
    (within the allowed roots), else to pass the full accepted path. When no allowed cwd reaches
    the store, it says L2 search is unavailable (never "omit cwd", which would search another
    store), and a truncation notice does not point at memory_search either. Under a small cap
    the full-path advice is kept ahead of the other instruction lines (whole, then compact);
    when not even that fits, the output gives no memory_search advice or notice at all."""
    try:
        cap = int(max_bytes if max_bytes is not None else DEFAULT_CONFIG["max_session_start_bytes"])
    except (TypeError, ValueError, OverflowError):
        cap = int(DEFAULT_CONFIG["max_session_start_bytes"])
    if cap <= 0:
        return ""
    raw = _EMPTY_MARKER_RE.sub("(empty)", index_text or "").strip()
    body = escape_memory_text(raw) if raw else "(No saved memories for this project yet.)"

    # The root shown is the cwd the memory tools should get: this checkout's own store, within
    # the allowed roots when they are known (prompt_cwd_for), not merely the canonical git root.
    display_root, reachable = prompt_cwd_info(project, prompt_cwd)
    notices = _NOTICES if reachable else _UNREACHABLE_NOTICES
    min_notice = _nbytes(notices[-1])
    chosen: Optional[Tuple[str, bool]] = None
    for head, root_full in _head_candidates(project, stats, cap, display_root):
        if _nbytes(head) + _nbytes(_CLOSING) + min_notice <= cap:
            chosen = (head, root_full)
            break
    if chosen is None:
        closing = _CLOSING if _nbytes(_CLOSING) <= cap else _CLOSING.strip()
        return closing if _nbytes(closing) <= cap else ""
    head, root_full = chosen
    # The full accepted path must travel with any memory_search advice when the root attribute
    # is shortened and omitting `cwd` would not reach this store.
    needs_path = reachable and not root_full and not default_cwd_reaches(project)
    if not reachable:
        cwd_line = _UNAVAILABLE_CWD_LINE
    elif root_full:
        cwd_line = _ROOT_CWD_LINE
    elif not needs_path:
        cwd_line = _OMIT_CWD_LINE
    else:
        cwd_line = _full_path_cwd_line(display_root)
    instr = _instructions(cwd_line)

    avail = cap - _nbytes(head) - _nbytes(_CLOSING)  # for body (+ notice) and instructions
    if _nbytes(body) + _nbytes(instr) <= avail:
        return head + body + _CLOSING + instr
    if needs_path:
        # Keep the line carrying the full path rather than the boilerplate before it: the whole
        # instructions, else that line alone, else a compact form. When not even that fits,
        # drop memory_search advice entirely, and with it the notice that points at it.
        options = (instr, cwd_line.rstrip("\n"), _compact_cwd_line(display_root))
        fitting = next((o for o in options if _nbytes(o) + min_notice <= avail), None)
        if fitting is None:
            notices = _UNREACHABLE_NOTICES
            instr = _instructions("")
        else:
            instr = fitting
            notice = next(n for n in notices if _nbytes(instr) + _nbytes(n) <= avail)
            body_room = avail - _nbytes(instr) - _nbytes(notice)
            cut, _ = truncate_utf8(body, max(0, body_room), at_line=True)
            cut = _PARTIAL_ENTITY_RE.sub("", cut.rstrip())
            body = cut + notice if cut else notice.lstrip("\n")
            return head + body + _CLOSING + instr
    notice = next(n for n in notices if _nbytes(n) <= avail)  # min_notice fits by construction
    if _nbytes(instr) + _nbytes(notice) > avail:
        instr, _ = truncate_utf8(instr, max(0, avail - _nbytes(notice)), at_line=True)
    body_room = avail - _nbytes(instr) - _nbytes(notice)
    cut, _ = truncate_utf8(body, max(0, body_room), at_line=True)
    cut = _PARTIAL_ENTITY_RE.sub("", cut.rstrip())
    body = cut + notice if cut else notice.lstrip("\n")
    return head + body + _CLOSING + instr


_ROOT_CWD_LINE = (
    "- Use `memory_search` (passing `cwd` = this project's `root`) anytime you need older L2 episode details "
    "or `query=\"*\"` for recent episodes.\n"
)
_OMIT_CWD_LINE = (
    "- Use `memory_search` (omit `cwd` — not the shortened `root` shown above) anytime "
    "you need older L2 episode details or `query=\"*\"` for recent episodes.\n"
)


def _cwd_literal(path: str) -> str:
    """The path as a JSON string literal (what the tool call takes) with < and > as \\u
    escapes, so a path can never form markup in the injected text."""
    return json.dumps(path, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def _full_path_cwd_line(path: str) -> str:
    """memory_search advice naming the full accepted `cwd` (the root attribute is shortened)."""
    return (
        f"- Use `memory_search` (pass `cwd` = {_cwd_literal(path)}, the full path of the `root` shortened above) "
        "anytime you need older L2 episode details or `query=\"*\"` for recent episodes.\n"
    )


def _compact_cwd_line(path: str) -> str:
    """The shortest memory_search advice that still names the full accepted `cwd`."""
    return f"- Use `memory_search` with `cwd` = {_cwd_literal(path)}."


_UNAVAILABLE_CWD_LINE = (
    "- L2 `memory_search` for this checkout is unavailable under the current allowed-roots confinement "
    "(no allowed `cwd` reaches this checkout's memory store); rely on the memories above.\n"
)
SESSION_START_INSTRUCTIONS = (
    "Project memory instructions:\n"
    "- The memories above are scoped exclusively to this project; treat them as historical pointers, not absolute truth — verify against current code/files if anything looks stale or contradicted.\n"
    + _ROOT_CWD_LINE
    + "- During normal turns, focus on the user's task — do not interrupt flow to save routine notes; automatic post-turn checkpoints will trigger deterministically when warranted.\n"
    "- Exception: when the user explicitly asks to remember, update, organize, or forget something, call `memory_save` immediately in that turn (the post-turn checkpoint will then stand down)."
)


def build_checkpoint_reason(
    project: ProjectContext,
    *,
    touched_files: Optional[List[str]] = None,
    stats: Optional[Dict[str, Any]] = None,
    conversation_id: str = "",
    is_fork: bool = False,
    prompt_cwd: Optional[str] = None,
) -> str:
    # F-06: the cwd the agent is told to pass must be one the MCP server accepts (see
    # project.prompt_cwd_for), also for direct callers that pass no prompt_cwd.
    cwd_shown = prompt_cwd or prompt_cwd_for(project)
    files_hint = ""
    if touched_files:
        shown = ", ".join(touched_files[:10])
        files_hint = f" Files touched: {shown}."

    compact_hint = ""
    if stats and stats.get("needs_compaction"):
        target_bytes = int(int(stats.get("max_bytes", 6144)) * 0.70)
        compact_hint = (
            f" [CONSOLIDATE NOW] index.md is {stats.get('byte_size')} bytes / {stats.get('item_count')} items "
            f"(soft cap {stats.get('max_bytes')} bytes). In this same `memory_save` call, merge duplicates, "
            f"delete completed `[W-xx]` or disproven constraints, resolve contradictions, and compress L1 below ~{target_bytes} bytes."
        )

    conv_tag = f" | conv={conversation_id}" if conversation_id and conversation_id != "default" else ""

    base = (
        f"[Memory Checkpoint | project={project.name} | cwd={cwd_shown}{conv_tag}] "
        "Review ONLY what changed in the recent exchange since the last checkpoint (or session start). "
        "Do NOT read source files, grep, or run shell commands to verify.\n"
        "Strict saving criteria (Applicable + Durable across multiple future sessions):\n"
        "- SAVE: user-confirmed architecture/business decisions (`decisions`), non-obvious user confirmations or corrections (`preferences`/`decisions`), "
        "bug root causes or env/deploy gotchas (`gotchas`), external resource pointers, or active open loops (`active_work`). "
        "Include concise Why/Scope so future sessions can judge if a constraint still holds; convert relative dates to YYYY-MM-DD; keep each L1 item <= 180 chars (put extra detail in `episode_summary`).\n"
        "- DO NOT SAVE: completed work logs (commits, file sizes, test counts), code structure derivable by reading files, "
        "unconfirmed AI proposals or raw web-search output, secrets, or anything the user asked to forget/delete.\n"
        "- NO COSMETIC REWRITES: only `update`/`delete` an existing ID (`[D-xx]`/`[G-xx]`/`[P-xx]`/`[W-xx]`) when its factual meaning changed or became obsolete — never rewrite for phrasing/style alone."
        f"{files_hint}{compact_hint}"
    )

    if is_fork:
        return (
            base
            + '\nOutput ONLY valid JSON matching {"skip": boolean, "episode_summary": string, '
            '"files": string[], "ops": [{"action": "add"|"update"|"delete", '
            '"section": "decisions"|"gotchas"|"preferences"|"active_work", "id"?: string, "text"?: string}]}. '
            'If nothing meets the bar, return {"skip": true, "ops": []}.'
        )

    return (
        base
        + f'\nCall `memory_save` ONCE with `cwd="{cwd_shown}"`. '
        "If nothing meets the durable bar (or you are uncertain), you MUST pass `skip=true` and `ops=[]`. "
        "After the tool returns, reply ONLY with a brief 2-5 word confirmation (e.g. `已记录项目记忆` or `无新增记忆`). "
        "Do NOT call any other tools or repeat your earlier response."
    )
