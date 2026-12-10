"""Hansa's project-memory engine for the Antigravity coordinator and helpers.

Pure Python stdlib, single-project isolated L1 (index.md) + L2 (episodes JSONL + SQLite FTS5)
with hot-cache Stop checkpointing, readonly helper mode, and Pre-Compact / Pre-Clear flushing.
"""
from __future__ import annotations

from .project import DEFAULT_CONFIG, ProjectContext, get_data_root, load_config, resolve_project
from .prompts import build_checkpoint_reason, build_session_start_context
from .store import (
    apply_checkpoint,
    index_stats,
    item_origins,
    read_index,
    rebuild_search_index,
    redact_text,
    search_memory,
)
from .trigger import (
    abandon_checkpoint,
    build_pre_compact_prompt,
    clear_awaiting_checkpoint,
    evaluate_stop,
    get_active_conversation,
    is_awaiting_checkpoint,
    load_runtime_state,
    mark_pre_compact_flushed,
    prune_stale_runtime,
    record_active_conversation,
    record_tool_use,
    save_origin_for,
    set_turn_origin,
)

__all__ = [
    "DEFAULT_CONFIG",
    "ProjectContext",
    "abandon_checkpoint",
    "apply_checkpoint",
    "build_checkpoint_reason",
    "build_pre_compact_prompt",
    "build_session_start_context",
    "clear_awaiting_checkpoint",
    "evaluate_stop",
    "get_active_conversation",
    "get_data_root",
    "index_stats",
    "is_awaiting_checkpoint",
    "item_origins",
    "load_config",
    "load_runtime_state",
    "mark_pre_compact_flushed",
    "prune_stale_runtime",
    "read_index",
    "rebuild_search_index",
    "record_active_conversation",
    "record_tool_use",
    "redact_text",
    "resolve_project",
    "save_origin_for",
    "search_memory",
    "set_turn_origin",
]
