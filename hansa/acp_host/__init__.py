"""Hansa Python ACP Host for driving Antigravity (`agy acp`) coordinator and helpers.

Uses the official Apache-2.0 `agentclientprotocol/python-sdk` (`acp`) as an optional runtime
dependency so Claude-only Hansa installations remain zero-dependency.
"""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path


def acp_available() -> bool:
    """Return True when `agent-client-protocol` (`acp`) is importable."""
    return importlib.util.find_spec("acp") is not None


def pi_tui_available() -> bool:
    """Return True when `node` and the local MIT `@earendil-works/pi-tui` shell are installed."""
    base = Path(__file__).resolve().parent / "pi_tui"
    return bool(
        shutil.which("node")
        and (base / "main.mjs").is_file()
        and (base / "node_modules" / "@earendil-works" / "pi-tui" / "dist" / "index.js").is_file()
    )


def textual_available() -> bool:
    """Return True when `textual` is importable for the fallback terminal TUI."""
    return importlib.util.find_spec("textual") is not None


__all__ = ["acp_available", "pi_tui_available", "textual_available"]
