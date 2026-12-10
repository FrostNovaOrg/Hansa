from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
    # Hard UTF-8 byte budget for the whole SessionStart injection (wrapper + L1 + instructions).
    "max_session_start_bytes": 16384,
    # Seconds that must pass after a checkpoint, a memory flush or a memory_save before the Stop hook asks for
    # another checkpoint (each costs model calls over the whole context); the score keeps adding up meanwhile.
    "min_checkpoint_interval_sec": 600.0,
    "excluded_paths": ["/tmp", "/private/tmp", "/var/folders"],
}

# (kind, minimum, maximum) for each numeric config key; out-of-range values are clamped and
# unparseable ones (strings, bools, NaN, null) fall back to DEFAULT_CONFIG.
_NUMERIC_BOUNDS: Dict[str, Tuple[type, float, float]] = {
    "score_threshold": (float, 0.0, 1000.0),
    "read_score_cap": (float, 0.0, 100.0),
    "min_turns_fallback": (int, 0, 1000),
    "min_substantive_chars": (int, 0, 1_000_000),
    "max_index_items": (int, 1, 10_000),
    "max_index_bytes": (int, 256, 1_048_576),
    "max_item_chars": (int, 16, 4096),
    "compact_warn_ratio": (float, 0.1, 1.0),
    "snapshot_retain": (int, 1, 1000),
    "max_session_start_bytes": (int, 1, 262_144),
    "min_checkpoint_interval_sec": (float, 0.0, 86_400.0),
}

ALLOWED_ROOTS_ENV = "HANSA_MEMORY_ALLOWED_ROOTS"


def default_data_root() -> Path:
    """The account-level data root, resolved when asked (never frozen at import time)."""
    return Path.home() / ".agent-memory"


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
    if env_root and env_root.strip():
        return Path(env_root.strip()).expanduser().resolve()
    return default_data_root()


def coerce_number(raw: Any, kind: type, lo: float, hi: float, default: Any) -> Any:
    """A finite number clamped to [lo, hi] as `kind`, else `default`.

    Rejects bools, None, strings that are not numbers, NaN/inf (JSON 1e309) and integers too
    large for a float (a huge JSON integer raises OverflowError in float())."""
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(val):
        return default
    val = min(max(val, lo), hi)
    return int(val) if kind is int else val


_coerce_number = coerce_number  # earlier private name


def validate_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Merge user config over DEFAULT_CONFIG, keeping every known value well-typed and bounded."""
    cfg = dict(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    for key, value in raw.items():
        if key in _NUMERIC_BOUNDS:
            kind, lo, hi = _NUMERIC_BOUNDS[key]
            cfg[key] = _coerce_number(value, kind, lo, hi, DEFAULT_CONFIG[key])
        elif key == "share_worktrees":
            cfg[key] = value if isinstance(value, bool) else DEFAULT_CONFIG[key]
        elif key == "excluded_paths":
            if isinstance(value, list):
                cfg[key] = [str(p) for p in value if isinstance(p, str) and p.strip()]
        else:
            cfg[key] = value
    return cfg


def load_config(data_root: Optional[Path] = None) -> Dict[str, Any]:
    root = get_data_root(data_root)
    loaded: Any = {}
    cfg_path = root / "config.json"
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            loaded = {}
    return validate_config(loaded if isinstance(loaded, dict) else {})


DEFAULT_CWD_ENV = "PROJECT_MEMORY_DEFAULT_CWD"


def allowed_roots_from_env(env: Optional[Dict[str, str]] = None) -> List[Path]:
    """Realpath'd roots the memory tools are confined to; [] = unconfined.

    HANSA_MEMORY_ALLOWED_ROOTS (os.pathsep separated) wins when it names any root. Otherwise a
    non-empty PROJECT_MEMORY_DEFAULT_CWD (what the coordinator host sets to the desk) is the
    single allowed root, so the coordinator's memory tools stay on the desk by default (F-06)."""
    src = env if env is not None else os.environ
    parts = [p.strip() for p in (src.get(ALLOWED_ROOTS_ENV) or "").split(os.pathsep) if p.strip()]
    if not parts:
        default_cwd = (src.get(DEFAULT_CWD_ENV) or "").strip()
        parts = [default_cwd] if default_cwd else []  # one path: never split on os.pathsep
    roots: List[Path] = []
    for part in parts:
        if "\x00" in part:
            continue
        try:
            roots.append(Path(os.path.realpath(os.path.expanduser(part))))
        except (OSError, ValueError):
            continue
    return roots


_READONLY_MODES = ("readonly", "read-only", "ro", "helper", "off", "0", "false", "disabled")


def readonly_mode(env: Optional[Dict[str, str]] = None) -> bool:
    """True when PROJECT_MEMORY_MODE marks a readonly (helper) or disabled session: such a
    session must never create or modify any file or directory."""
    src = env if env is not None else os.environ
    return (src.get("PROJECT_MEMORY_MODE") or "full").strip().lower() in _READONLY_MODES


def _same_store(path: str, project: "ProjectContext") -> bool:
    """True when `path` resolves to the very memory directory `project` uses."""
    try:
        data_root = project.memory_dir.parent.parent if project.storage_mode == "central_isolated" else None
        return resolve_project(path, data_root=data_root).memory_dir == project.memory_dir
    except Exception:  # noqa: BLE001 - any doubt: not the same store
        return False


def _clean_path(raw: Optional[str]) -> str:
    """realpath of a user/env path, or "" when it is empty or holds a NUL byte."""
    raw = (raw or "").strip()
    if not raw or "\x00" in raw:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(raw))
    except (OSError, ValueError):
        return ""


def default_cwd_reaches(project: "ProjectContext") -> bool:
    """True when omitting `cwd` reaches this project's store: PROJECT_MEMORY_DEFAULT_CWD (what
    the memory tools use then) resolves to this project's memory directory and, when allowed
    roots are set, lies within them (else the memory tools refuse it)."""
    default_cwd = _clean_path(os.environ.get(DEFAULT_CWD_ENV))
    if not default_cwd:
        return False
    roots = allowed_roots_from_env()
    if roots and path_within_roots(default_cwd, roots) is None:
        return False
    return _same_store(default_cwd, project)


def prompt_cwd_info(project: "ProjectContext", workspace_cwd: Optional[str] = None) -> Tuple[str, bool]:
    """(cwd, reachable): the `cwd` a generated prompt should tell the agent to pass to the memory
    tools (F-06), and whether passing it reaches this project's own memory store.

    Without allowed roots this is the hook's workspace cwd, else the checkout root (reachable).
    With allowed roots (HANSA_MEMORY_ALLOWED_ROOTS, else PROJECT_MEMORY_DEFAULT_CWD) it is the
    first of [workspace, checkout root, canonical root, PROJECT_MEMORY_DEFAULT_CWD, *roots] that
    is BOTH within the roots AND resolves to project.memory_dir; when none does, the result is
    (workspace or checkout root, False): the memory tools cannot reach this store at all."""
    workspace = _clean_path(workspace_cwd)
    fallback = workspace or str(project.checkout_root)
    roots = allowed_roots_from_env()
    if not roots:
        return fallback, True
    candidates = [
        workspace,
        str(project.checkout_root),
        str(project.canonical_root),
        _clean_path(os.environ.get(DEFAULT_CWD_ENV)),
        *(str(r) for r in roots),
    ]
    seen = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        if path_within_roots(cand, roots) is not None and _same_store(cand, project):
            return os.path.realpath(cand), True
    return fallback, False


def prompt_cwd_for(project: "ProjectContext", workspace_cwd: Optional[str] = None) -> str:
    """The `cwd` part of prompt_cwd_info()."""
    return prompt_cwd_info(project, workspace_cwd)[0]


def path_within_roots(path: str, roots: List[Path]) -> Optional[Path]:
    """Return realpath(path) when it lies at or under one of roots (symlinks resolved), else None."""
    try:
        real = Path(os.path.realpath(os.path.expanduser(path)))
    except (OSError, ValueError):
        return None
    for root in roots:
        if real == root or root in real.parents:
            return real
    return None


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
