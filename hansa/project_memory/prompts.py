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


def build_session_start_context(
    project: ProjectContext,
    index_text: str,
    stats: Dict[str, Any],
    *,
    max_bytes: Optional[int] = None,
) -> str:
    """SessionStart injection, hard-capped at `max_bytes` UTF-8 bytes (default from DEFAULT_CONFIG)."""
    cap = int(max_bytes if max_bytes is not None else DEFAULT_CONFIG["max_session_start_bytes"])
    raw = _EMPTY_MARKER_RE.sub("(empty)", index_text or "").strip()
    body = escape_memory_text(raw) if raw else "(No saved memories for this project yet.)"
    head = (
        f'<project-memory project="{_attr(project.name)}" root="{_attr(project.canonical_root)}" '
        f'storage="{_attr(project.storage_mode)}" items="{_attr(stats.get("item_count", 0))}">\n'
    )
    tail = "\n</project-memory>\n" + SESSION_START_INSTRUCTIONS
    fixed = len(head.encode("utf-8")) + len(tail.encode("utf-8"))
    if fixed + len(body.encode("utf-8")) > cap:
        notice = "\n" + TRUNCATION_NOTICE
        budget = max(0, cap - fixed - len(notice.encode("utf-8")))
        cut, _ = truncate_utf8(body, budget, at_line=True)
        body = cut.rstrip() + notice
    msg = head + body + tail
    if len(msg.encode("utf-8")) > cap:
        # Pathological wrapper size (e.g. an enormous root path): enforce the cap regardless.
        msg, _ = truncate_utf8(msg, cap)
    return msg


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
