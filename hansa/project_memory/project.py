from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_DATA_ROOT = Path.home() / ".agent-memory"

DEFAULT_CONFIG: Dict[str, Any] = {
    "score_threshold": 5.0,
    "read_score_cap": 1.5,
    "min_turns_fallback": 0,
    "min_substantive_chars": 400,
    "share_worktrees": True,
    "max_index_items": 60,
    "max_index_bytes": 6144,
    "max_item_chars": 220,
    "compact_warn_ratio": 0.85,
    "snapshot_retain": 10,
    "excluded_paths": ["/tmp", "/private/tmp", "/var/folders"],
}


@dataclass(frozen=True)
class ProjectContext:
    name: str
    key: str
    canonical_root: Path
    checkout_root: Path
    memory_dir: Path
    storage_mode: str  # "in_repo" | "central_isolated"
    excluded: bool


def get_data_root(data_root: Optional[Path] = None) -> Path:
    if data_root is not None:
        return Path(data_root).expanduser().resolve()
    env_root = os.environ.get("PROJECT_MEMORY_HOME")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return DEFAULT_DATA_ROOT


def load_config(data_root: Optional[Path] = None) -> Dict[str, Any]:
    root = get_data_root(data_root)
    cfg = dict(DEFAULT_CONFIG)
    cfg_path = root / "config.json"
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


def _run_git(cwd: Path, args: List[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0:
            out = proc.stdout.strip()
            return out or None
    except Exception:
        pass
    return None


def _slugify(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    return slug[:48] or "project"


def _is_excluded(path: Path, excluded_paths: List[str]) -> bool:
    resolved = str(path)
    for raw in excluded_paths:
        if not raw:
            continue
        ex = str(Path(raw).expanduser().resolve())
        if resolved == ex or resolved.startswith(ex + os.sep):
            return True
    return False


def resolve_project(
    cwd: Optional[str] = None,
    *,
    data_root: Optional[Path] = None,
    config: Optional[Dict[str, Any]] = None,
) -> ProjectContext:
    root_dir = get_data_root(data_root)
    cfg = config if config is not None else load_config(root_dir)

    raw_cwd = Path(cwd).expanduser() if cwd else Path.cwd()
    if raw_cwd.is_file():
        raw_cwd = raw_cwd.parent
    try:
        resolved_cwd = raw_cwd.resolve()
    except Exception:
        resolved_cwd = raw_cwd

    checkout_root = resolved_cwd
    canonical_root = resolved_cwd

    toplevel = _run_git(resolved_cwd, ["rev-parse", "--show-toplevel"])
    if toplevel:
        checkout_root = Path(toplevel).resolve()
        canonical_root = checkout_root
        if cfg.get("share_worktrees", True):
            common_dir = _run_git(resolved_cwd, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
            if not common_dir:
                raw_common = _run_git(resolved_cwd, ["rev-parse", "--git-common-dir"])
                if raw_common:
                    p = Path(raw_common)
                    common_dir = str((resolved_cwd / p).resolve() if not p.is_absolute() else p.resolve())
            if common_dir:
                common_path = Path(common_dir).resolve()
                if common_path.name == ".git" and common_path.parent.is_dir():
                    canonical_root = common_path.parent

    excluded = _is_excluded(canonical_root, cfg.get("excluded_paths", DEFAULT_CONFIG["excluded_paths"]))
    name = canonical_root.name or "root"
    digest = hashlib.sha256(str(canonical_root).encode("utf-8")).hexdigest()[:8]
    key = f"{_slugify(name)}-{digest}"

    in_repo_checkout = checkout_root / ".agents" / "memory"
    in_repo_canonical = canonical_root / ".agents" / "memory"
    if in_repo_checkout.is_dir():
        memory_dir = in_repo_checkout
        storage_mode = "in_repo"
    elif in_repo_canonical.is_dir():
        memory_dir = in_repo_canonical
        storage_mode = "in_repo"
    else:
        memory_dir = root_dir / "projects" / key
        storage_mode = "central_isolated"

    return ProjectContext(
        name=name,
        key=key,
        canonical_root=canonical_root,
        checkout_root=checkout_root,
        memory_dir=memory_dir,
        storage_mode=storage_mode,
        excluded=excluded,
    )
