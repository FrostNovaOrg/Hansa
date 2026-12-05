from __future__ import annotations

import html
import re
from typing import Any, Dict, List, Optional

from .project import DEFAULT_CONFIG, ProjectContext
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


MIN_SESSION_START_BYTES = 512  # floor so the wrapper, notice and a shortened header always fit
_NAME_ATTR_MAX_BYTES = 96
_ELLIPSIS = "…"
_PARTIAL_ENTITY_RE = re.compile(r"&[A-Za-z#0-9]{0,6}$")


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


def build_session_start_context(
    project: ProjectContext,
    index_text: str,
    stats: Dict[str, Any],
    *,
    max_bytes: Optional[int] = None,
) -> str:
    """SessionStart injection, hard-capped at `max_bytes` UTF-8 bytes (default from DEFAULT_CONFIG).

    PM-3: the output is always valid UTF-8, never over the cap, always keeps the closing
    </project-memory> tag, and carries the truncation notice whenever memory was cut. Byte
    priority: opening tag (its name/root attributes shortened with an ellipsis when long), closing
    tag, notice, then the L1 body, then the instructions (cut last)."""
    try:
        cap = int(max_bytes if max_bytes is not None else DEFAULT_CONFIG["max_session_start_bytes"])
    except (TypeError, ValueError, OverflowError):
        cap = int(DEFAULT_CONFIG["max_session_start_bytes"])
    cap = max(cap, MIN_SESSION_START_BYTES)
    raw = _EMPTY_MARKER_RE.sub("(empty)", index_text or "").strip()
    body = escape_memory_text(raw) if raw else "(No saved memories for this project yet.)"

    closing = "\n</project-memory>\n"
    notice = "\n" + TRUNCATION_NOTICE
    storage = _attr_fit(str(project.storage_mode), 32, keep="head")
    items = _attr_fit(str(stats.get("item_count", 0)), 16, keep="head")
    name = _attr(project.name)
    root = _attr(project.canonical_root)
    head_cap = max(256, cap // 4)
    head = _head(name, root, storage, items)
    if _nbytes(head) > head_cap:
        name = _attr_fit(str(project.name), _NAME_ATTR_MAX_BYTES, keep="head")
        head = _head(name, root, storage, items)
    if _nbytes(head) > head_cap:
        root_room = head_cap - (_nbytes(head) - _nbytes(root))
        root = _attr_fit(str(project.canonical_root), max(16, root_room), keep="tail")
        head = _head(name, root, storage, items)

    avail = cap - _nbytes(head) - _nbytes(closing)  # for body (+ notice) and instructions
    instr = SESSION_START_INSTRUCTIONS
    if _nbytes(instr) + _nbytes(notice) > avail:
        instr, _ = truncate_utf8(instr, max(0, avail - _nbytes(notice)), at_line=True)
    body_room = avail - _nbytes(instr)
    if _nbytes(body) > body_room:
        cut, _ = truncate_utf8(body, max(0, body_room - _nbytes(notice)), at_line=True)
        cut = _PARTIAL_ENTITY_RE.sub("", cut.rstrip())
        body = cut + notice
    return head + body + closing + instr


SESSION_START_INSTRUCTIONS = (
    "Project memory instructions:\n"
    "- The memories above are scoped exclusively to this project; treat them as historical pointers, not absolute truth — verify against current code/files if anything looks stale or contradicted.\n"
    "- Use `memory_search` (passing `cwd` = this project's `root`) anytime you need older L2 episode details or `query=\"*\"` for recent episodes.\n"
    "- During normal turns, focus on the user's task — do not interrupt flow to save routine notes; automatic post-turn checkpoints will trigger deterministically when warranted.\n"
    "- Exception: when the user explicitly asks to remember, update, organize, or forget something, call `memory_save` immediately in that turn (the post-turn checkpoint will then stand down)."
)


def build_checkpoint_reason(
    project: ProjectContext,
    *,
    touched_files: Optional[List[str]] = None,
    stats: Optional[Dict[str, Any]] = None,
    conversation_id: str = "",
    is_fork: bool = False,
) -> str:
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
        f"[Memory Checkpoint | project={project.name} | cwd={project.canonical_root}{conv_tag}] "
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
        + f'\nCall `memory_save` ONCE with `cwd="{project.canonical_root}"`. '
        "If nothing meets the durable bar (or you are uncertain), you MUST pass `skip=true` and `ops=[]`. "
        "After the tool returns, reply ONLY with a brief 2-5 word confirmation (e.g. `已记录项目记忆` or `无新增记忆`). "
        "Do NOT call any other tools or repeat your earlier response."
    )
