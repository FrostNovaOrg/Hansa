"""Hansa Python ACP Host for driving Antigravity (`agy acp`) coordinator and helpers.

Uses the official Apache-2.0 `agentclientprotocol/python-sdk` (`acp`) as an optional runtime
dependency so Claude-only Hansa installations remain zero-dependency.
"""
from __future__ import annotations

import importlib.util


def acp_available() -> bool:
    """Return True when `agent-client-protocol` (`acp`) is importable."""
    return importlib.util.find_spec("acp") is not None


def textual_available() -> bool:
    """Return True when `textual` is importable for the rich terminal TUI."""
    return importlib.util.find_spec("textual") is not None


__all__ = ["acp_available", "textual_available"]
