"""Hansa Python ACP Host for driving Antigravity (`agy acp`) coordinator and helpers.

Uses the official Apache-2.0 `agentclientprotocol/python-sdk` (`acp`) as an optional runtime
dependency so Claude-only Hansa installations remain zero-dependency.
"""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

# A05/RT-10: the oldest Node `@earendil-works/pi-tui` supports (its `engines.node` in pi_tui/package-lock.json)
MIN_NODE_VERSION = (22, 19, 0)


def acp_available() -> bool:
    """Return True when `agent-client-protocol` (`acp`) is importable."""
    return importlib.util.find_spec("acp") is not None


def node_version(node_bin: str) -> tuple[int, int, int] | None:
    """The (major, minor, patch) `node --version` reports, or None when it cannot be run or read."""
    try:
        out = subprocess.run([node_bin, "--version"], capture_output=True, text=True, timeout=5,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"\s*v?(\d+)\.(\d+)\.(\d+)", out.stdout or "")
    if out.returncode != 0 or not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def pi_tui_available() -> bool:
    """Return True when `node` (at least MIN_NODE_VERSION) and the local MIT `@earendil-works/pi-tui` shell
    (entry script and installed node_modules) are present."""
    base = Path(__file__).resolve().parent / "pi_tui"
    if not (base / "main.mjs").is_file():
        return False
    if not (base / "node_modules" / "@earendil-works" / "pi-tui" / "dist" / "index.js").is_file():
        return False
    node = shutil.which("node")
    if not node:
        return False
    version = node_version(node)
    return version is not None and version >= MIN_NODE_VERSION


def textual_available() -> bool:
    """Return True when `textual` is importable for the fallback terminal TUI."""
    return importlib.util.find_spec("textual") is not None


__all__ = ["MIN_NODE_VERSION", "acp_available", "node_version", "pi_tui_available", "textual_available"]
