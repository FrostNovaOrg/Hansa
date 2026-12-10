from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import sqlite3
import unicodedata
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .project import DEFAULT_CONFIG, ProjectContext, get_data_root, load_config, readonly_mode

MAX_EPISODE_SUMMARY_BYTES = 4096
MAX_EPISODE_FILES = 256
EPISODE_RETAIN_MONTHS = 12
MAX_LOG_BYTES = 1024 * 1024
_DB_SIDECARS = ("-wal", "-shm", "-journal")

SECTION_ORDER: Tuple[str, ...] = ("decisions", "gotchas", "preferences", "active_work")

SECTION_META: Dict[str, Tuple[str, str]] = {
    "decisions": ("Architecture & Decisions", "D"),
    "gotchas": ("Gotchas & Bugfixes", "G"),
    "preferences": ("User Preferences", "P"),
    "active_work": ("Active Work / Open Loops", "W"),
}

HEADING_TO_SECTION: Dict[str, str] = {
    meta[0].lower(): key for key, meta in SECTION_META.items()
}

ITEM_LINE_RE = re.compile(r"^- \[([A-Z]+-\d+)\]\s+(\d{4}-\d{2}-\d{2})\s+(.+)$")

# The kinds of turn an index item can be saved on (meta.json's item_origins, written by apply_checkpoint):
# a principal turn, the host's memory flush, or a checkpoint the Stop hook asked for. An item saved before
# origins were recorded, or where the saving path could not tell, is of ORIGIN_UNKNOWN.
ORIGIN_PRINCIPAL = "principal"
ORIGIN_MEMORY_FLUSH = "memory_flush"
ORIGIN_CHECKPOINT = "checkpoint"
ORIGIN_UNKNOWN = "unknown"
SAVE_ORIGINS: Tuple[str, ...] = (ORIGIN_PRINCIPAL, ORIGIN_MEMORY_FLUSH, ORIGIN_CHECKPOINT)
_ORIGIN_AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})")
PRIVATE_BLOCK_RE = re.compile(r"<private\b[^>]*>[\s\S]*?</private>", re.IGNORECASE)

SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("sk_token", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    ("kv_secret", re.compile(r"(?i)\b(api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?([A-Za-z0-9._~+/=-]{16,})['\"]?")),
)


@dataclass
class IndexItem:
    item_id: str
    date: str
    text: str


def _secret_rule(label: str) -> Any:
    if label == "kv_secret":
        return lambda m: (len(m.group(1)), "=<redacted>")  # the key is kept, the separator and value replaced
    placeholder = f"<redacted:{label}>"
    return lambda _m: (0, placeholder)


# redact_text's passes, in order: (pattern, rule); rule(match) gives (how many characters at the start of the match are
# kept, the placeholder that replaces the rest of it). Auto-approval's redaction runs these same passes and counts the
# characters each one hides.
REDACTION_PASSES: Tuple[Tuple[re.Pattern[str], Any], ...] = (
    (PRIVATE_BLOCK_RE, lambda _m: (0, "[private-redacted]")),
    *((pattern, _secret_rule(label)) for label, pattern in SECRET_PATTERNS),
)


def redact_text(text: str) -> str:
    if not text:
        return ""
    cleaned = text
    for pattern, rule in REDACTION_PASSES:
        def replace(m: re.Match[str], rule: Any = rule) -> str:
            keep, placeholder = rule(m)
            return m.group(0)[:keep] + placeholder

        cleaned = pattern.sub(replace, cleaned)
    return cleaned


def _normalize_item_text(text: str, max_chars: int = 220) -> str:
    collapsed = re.sub(r"\s+", " ", redact_text(text)).strip()
    if len(collapsed) > max_chars:
        collapsed = collapsed[: max_chars - 1].rstrip() + "…"
    return collapsed


def _readonly_mode() -> bool:
    """True when PROJECT_MEMORY_MODE marks a readonly (helper) or disabled session."""
    return readonly_mode()


def truncate_utf8(text: str, max_bytes: int, *, at_line: bool = False) -> Tuple[str, bool]:
    """Cut text to at most max_bytes UTF-8 bytes without splitting a character.

    With at_line=True the cut backs up to the last full line when one fits. Returns
    (text, truncated)."""
    raw = text.encode("utf-8")
    limit = max(0, int(max_bytes))
    if len(raw) <= limit:
        return text, False
    cut = raw[:limit].decode("utf-8", errors="ignore")
    if at_line and "\n" in cut:
        cut = cut[: cut.rfind("\n")]
    return cut, True


def _today_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d")


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


@contextlib.contextmanager
def _project_lock(memory_dir: Path) -> Iterator[None]:
    memory_dir.mkdir(parents=True, exist_ok=True)
    lock_path = memory_dir / ".lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def append_log(name: str, message: str) -> None:
    if _readonly_mode():
        return
    try:
        path = get_data_root() / "logs" / name
        entry, _ = truncate_utf8(f"[{_now_iso()}] {message}", MAX_LOG_BYTES - 1)
        data = entry.encode("utf-8") + b"\n"
        with _project_lock(path.parent):
            if path.exists() and path.stat().st_size + len(data) > MAX_LOG_BYTES:
                path.replace(path.with_name(name + ".1"))
            with path.open("ab") as log:
                log.write(data)
    except (OSError, UnicodeError):
        pass  # Logging is best effort.


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _load_meta(project: ProjectContext) -> Dict[str, Any]:
    meta_path = project.memory_dir / "meta.json"
    if meta_path.is_file():
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {
        "name": project.name,
        "key": project.key,
        "canonical_root": str(project.canonical_root),
        "storage_mode": project.storage_mode,
        "created_at": _now_iso(),
        "next_seq": {meta[1]: 1 for meta in SECTION_META.values()},
    }


def normalize_origin(origin: Any) -> str:
    """One of SAVE_ORIGINS, else ORIGIN_UNKNOWN."""
    kind = str(origin or "").strip().lower()
    return kind if kind in SAVE_ORIGINS else ORIGIN_UNKNOWN


def _clean_origins(raw: Any) -> Dict[str, Dict[str, str]]:
    """meta.json's item_origins with every entry well-formed ({"turn": a SAVE_ORIGINS kind, "at": an ISO time});
    anything else is left out, so its item reads as of unknown origin."""
    out: Dict[str, Dict[str, str]] = {}
    if not isinstance(raw, dict):
        return out
    for item_id, entry in raw.items():
        if not isinstance(item_id, str) or not isinstance(entry, dict):
            continue
        turn = normalize_origin(entry.get("turn"))
        at = entry.get("at")
        if turn == ORIGIN_UNKNOWN or not isinstance(at, str) or not _ORIGIN_AT_RE.fullmatch(at):
            continue
        out[item_id.upper()] = {"turn": turn, "at": at}
    return out


def item_origins(project: ProjectContext) -> Dict[str, Dict[str, str]]:
    """{item id: {"turn": kind, "at": UTC ISO time}} for the items whose origin was recorded when saved (read only,
    never raises); an item missing here is of unknown origin."""
    meta_path = project.memory_dir / "meta.json"
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return _clean_origins(data.get("item_origins") if isinstance(data, dict) else None)



def _parse_index(content: str) -> Dict[str, List[IndexItem]]:
    sections: Dict[str, List[IndexItem]] = {k: [] for k in SECTION_ORDER}
    current: Optional[str] = None
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            heading = line[3:].strip().lower()
            current = HEADING_TO_SECTION.get(heading)
            continue
        if current and line.startswith("- ["):
            m = ITEM_LINE_RE.match(line)
            if m:
                sections[current].append(IndexItem(m.group(1), m.group(2), m.group(3).strip()))
    return sections


def _render_index(project: ProjectContext, sections: Dict[str, List[IndexItem]]) -> str:
    lines: List[str] = [f"# Project Memory: {project.name}", ""]
    for key in SECTION_ORDER:
        heading, _ = SECTION_META[key]
        lines.append(f"## {heading}")
        items = sections.get(key, [])
        if not items:
            lines.append("<!-- empty -->")
        else:
            for item in items:
                lines.append(f"- [{item.item_id}] {item.date} {item.text}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _sync_next_seq(meta: Dict[str, Any], sections: Dict[str, List[IndexItem]]) -> Dict[str, int]:
    seq: Dict[str, int] = dict(meta.get("next_seq") or {})
    for key, (_, prefix) in SECTION_META.items():
        cur = int(seq.get(prefix, 1))
        for item in sections.get(key, []):
            parts = item.item_id.split("-")
            if len(parts) == 2 and parts[0] == prefix and parts[1].isdigit():
                cur = max(cur, int(parts[1]) + 1)
        seq[prefix] = cur
    meta["next_seq"] = seq
    return seq


def _snapshot_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _stage_snapshot(project: ProjectContext) -> Optional[Path]:
    """Copy index.md to a NEW uniquely named snapshot (no pruning yet); returns it, or None
    without index.md. The name carries microseconds plus a random suffix and is created
    exclusively, so it never replaces (or, on failure, removes) a retained snapshot even when
    the timestamp repeats."""
    index_path = project.memory_dir / "index.md"
    if not index_path.is_file():
        return None
    snap_dir = project.memory_dir / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    stamp = _snapshot_stamp()
    for attempt in range(64):
        target = snap_dir / f"index-{stamp}-{uuid.uuid4().hex[:6]}.md"
        try:
            os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        except FileExistsError:
            if attempt == 63:
                raise
            continue
        break
    try:
        shutil.copy2(index_path, target)
    except BaseException:
        _unlink_quiet(target)  # ours: created exclusively above
        raise
    return target


def _prune_snapshots(project: ProjectContext, retain: int, keep: Optional[Path] = None) -> None:
    """Keep the newest `retain` snapshots; `keep` (the one just taken) always counts as one."""
    snap_dir = project.memory_dir / "snapshots"
    if not snap_dir.is_dir():
        return
    snaps = sorted(p for p in snap_dir.glob("index-*.md") if p != keep)
    room = max(1, retain) - (1 if keep is not None and keep.is_file() else 0)
    for old in snaps[: max(0, len(snaps) - room)]:
        _unlink_quiet(old)


def _backup_meta(meta_path: Path) -> Optional[Path]:
    """A second name for the live meta.json (hard link: no data blocks needed), or None when
    there is no meta.json yet. Without hard-link support, a copy (whose failure aborts the save
    before anything live changed)."""
    if not meta_path.is_file():
        return None
    backup = meta_path.with_name(f".{meta_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.bak")
    try:
        os.link(meta_path, backup)
    except FileExistsError:
        raise
    except OSError:
        try:
            shutil.copy2(meta_path, backup)
        except BaseException:
            _unlink_quiet(backup)
            raise
    return backup


def _unlink_quiet(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _stage_text(path: Path, content: str) -> Path:
    """Write content to an fsynced temp file next to `path` (not yet replacing it)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.staged")
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        _unlink_quiet(tmp_path)
        raise
    return tmp_path


def _meta_text(project: ProjectContext, meta: Dict[str, Any]) -> str:
    meta["name"] = project.name
    meta["key"] = project.key
    meta["canonical_root"] = str(project.canonical_root)
    meta["storage_mode"] = project.storage_mode
    meta["updated_at"] = _now_iso()
    return json.dumps(meta, ensure_ascii=False, indent=2) + "\n"



class IndexReadError(OSError):
    """The live index needs recovery before another checkpoint can be saved."""


def _read_index_if_present(project: ProjectContext) -> Optional[str]:
    index_path = project.memory_dir / "index.md"
    try:
        return index_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        if isinstance(exc, FileNotFoundError) and not index_path.is_symlink():
            return None
        snapshots = project.memory_dir / "snapshots"
        try:
            latest = max((p.name for p in snapshots.glob("index-*.md") if p.is_file()), default=None)
        except OSError:
            latest = None
        if latest:
            # what to copy comes first, so a short session-start budget still keeps the snapshot's name
            restore = f"Copy snapshots/{latest} over index.md in {project.memory_dir} (the newest snapshot)."
        else:
            restore = (f"Restore from backup if {snapshots} has no index-*.md. "
                       "Otherwise copy the newest snapshot over index.md.")
        advice = f"{restore} Could not read index.md."
        raise IndexReadError(getattr(exc, "errno", None), advice) from exc


def read_index(project: ProjectContext) -> str:
    return _read_index_if_present(project) or ""


def index_stats(project: ProjectContext, config: Optional[Dict[str, Any]] = None,
                *, index_text: Optional[str] = None) -> Dict[str, Any]:
    cfg = config if config is not None else load_config()
    try:
        text = read_index(project) if index_text is None else index_text
    except IndexReadError as exc:
        return {"error": exc.strerror}
    sections = _parse_index(text) if text else {k: [] for k in SECTION_ORDER}
    item_count = sum(len(v) for v in sections.values())
    byte_size = len(text.encode("utf-8"))
    max_items = int(cfg.get("max_index_items", DEFAULT_CONFIG["max_index_items"]))
    max_bytes = int(cfg.get("max_index_bytes", DEFAULT_CONFIG["max_index_bytes"]))
    warn_ratio = float(cfg.get("compact_warn_ratio", 0.85))
    over_cap = item_count > max_items or byte_size > max_bytes
    approaching_cap = (
        not over_cap
        and (item_count >= int(max_items * warn_ratio) or byte_size >= int(max_bytes * warn_ratio))
    )
    target_bytes = int(max_bytes * 0.70)
    capacity_warning: Optional[str] = None
    if over_cap:
        capacity_warning = (
            f"OVER CAPACITY: index.md is {byte_size} bytes / {item_count} items "
            f"(limit {max_bytes} bytes / {max_items} items). Consolidate and prune below "
            f"~{target_bytes} bytes on the next checkpoint: merge duplicates, drop stale/completed entries, "
            "and keep each L1 line <= 180 chars."
        )
    elif approaching_cap:
        capacity_warning = (
            f"APPROACHING CAPACITY: index.md is {byte_size} bytes / {item_count} items "
            f"(limit {max_bytes} bytes / {max_items} items). Prefer updating/pruning existing entries "
            "and keeping L1 lines concise."
        )
    return {
        "item_count": item_count,
        "byte_size": byte_size,
        "max_items": max_items,
        "max_bytes": max_bytes,
        "over_cap": over_cap,
        "approaching_cap": approaching_cap,
        "needs_compaction": over_cap or approaching_cap,
        "capacity_warning": capacity_warning,
        "per_section": {k: len(sections[k]) for k in SECTION_ORDER},
    }


_DB_TIMEOUT_SEC = 5.0


def _open_db(project: ProjectContext) -> sqlite3.Connection:
    db_path = project.memory_dir / "search.sqlite"
    conn = sqlite3.connect(str(db_path), timeout=_DB_TIMEOUT_SEC)
    try:
        _init_db(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    # Bookkeeping for catch-up: the JSONL signature the index was last fully synced to.
    conn.execute("CREATE TABLE IF NOT EXISTS index_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS episodes (
            id TEXT PRIMARY KEY,
            ts TEXT NOT NULL,
            conversation_id TEXT,
            summary TEXT NOT NULL,
            body TEXT NOT NULL,
            files TEXT NOT NULL,
            ops_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
            episode_id UNINDEXED,
            summary,
            body,
            files,
            tokenize='unicode61'
        )
        """
    )


_SQLITE_CORRUPT_CODES = (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB


def _is_corrupt_db_error(exc: BaseException) -> bool:
    """DatabaseError meaning the file is damaged (not a transient lock/busy OperationalError)."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (int(code) & 0xFF) in _SQLITE_CORRUPT_CODES
    return not isinstance(exc, sqlite3.OperationalError)


def _quarantine_db(project: ProjectContext) -> Optional[Path]:
    """Move a damaged search.sqlite (and its WAL/SHM side files) aside; returns the new path."""
    db_path = project.memory_dir / "search.sqlite"
    if not db_path.exists():
        return None
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = db_path.with_name(f"search.sqlite.corrupt-{ts}")
    os.replace(db_path, target)
    for suffix in _DB_SIDECARS:
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            try:
                os.replace(side, target.with_name(target.name + suffix))
            except OSError:
                pass
    return target


def _prune_quarantined_dbs(project: ProjectContext) -> None:
    # The UTC timestamp in each basename records when it was set aside. Its WAL,
    # SHM and rollback journal belong to the same copy.
    files = [p for p in project.memory_dir.glob("search.sqlite.corrupt-*") if p.is_file()]
    databases = sorted(p.name for p in files if not p.name.endswith(_DB_SIDECARS))
    keep = {base + suffix for base in databases[-2:] for suffix in ("", *_DB_SIDECARS)}
    for path in files:
        if path.name not in keep:
            _unlink_quiet(path)


def _expire_episode_months(conn: sqlite3.Connection, project: ProjectContext) -> None:
    today = dt.date.today()
    first = today.year * 12 + today.month - EPISODE_RETAIN_MONTHS
    year, month = divmod(first, 12)
    oldest = f"{year:04d}-{month + 1:02d}"
    files = {p for p in (project.memory_dir / "episodes").glob("*.jsonl") if p.is_file()}
    expired = {p for p in files if re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", p.stem) and p.stem < oldest}
    if not expired:
        return
    # Use membership in the retained files, including legacy records whose UTC ts
    # falls outside their local month. A read failure aborts before removing data.
    conn.execute("CREATE TEMP TABLE retained_ids (id TEXT PRIMARY KEY)")
    ids = ((rec["id"],) for path in files - expired for rec in _read_episode_file(path))
    conn.executemany("INSERT OR IGNORE INTO retained_ids VALUES (?)", ids)
    conn.execute("DELETE FROM episodes WHERE id NOT IN (SELECT id FROM retained_ids)")
    conn.execute("DELETE FROM episodes_fts WHERE episode_id NOT IN (SELECT id FROM retained_ids)")
    # Commit before unlinking so that an interruption leaves a complete JSONL
    # log or an index that search knows to supplement from the remaining files.
    conn.execute("DELETE FROM index_state WHERE key = 'jsonl_sig'")
    conn.commit()
    conn.execute("VACUUM")
    for path in expired:
        path.unlink()


def _read_episode_file(path: Path, newest_first: bool = False) -> Iterator[Dict[str, Any]]:
    # Split on LF only. Unicode line separators can occur inside a JSON string.
    with path.open("rb") as fh:
        for bline in reversed(fh.readlines()) if newest_first else fh:
            line = bline.decode("utf-8", errors="replace").strip(" \t\r")
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("id"), str) and rec["id"]:
                yield rec


def _iter_episode_records(project: ProjectContext, *, newest_first: bool = False) -> Iterator[Dict[str, Any]]:
    """Yield episode records from the JSONL source of truth, skipping malformed lines."""
    ep_dir = project.memory_dir / "episodes"
    for path in sorted(ep_dir.glob("*.jsonl"), reverse=newest_first):
        try:
            yield from _read_episode_file(path, newest_first)
        except OSError:
            continue


def _episode_index_fields(rec: Dict[str, Any]) -> Tuple[str, str, str, str, str, str, str]:
    ops = rec.get("ops") if isinstance(rec.get("ops"), list) else []
    summary = str(rec.get("episode_summary") or "")
    files = rec.get("files") if isinstance(rec.get("files"), list) else []
    body_parts = [summary] + [str(op["text"]) for op in ops if isinstance(op, dict) and op.get("text")]
    return (
        str(rec["id"]),
        str(rec.get("ts") or ""),
        str(rec.get("conversation_id") or ""),
        summary,
        "\n".join(p for p in body_parts if p),
        ", ".join(str(f) for f in files),
        json.dumps(ops, ensure_ascii=False),
    )


def _index_episode(conn: sqlite3.Connection, fields: Tuple[str, str, str, str, str, str, str]) -> None:
    ep_id, ts, conv, summary, body, files_text, ops_json = fields
    conn.execute(
        "INSERT OR REPLACE INTO episodes(id, ts, conversation_id, summary, body, files, ops_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ep_id, ts, conv, summary, body, files_text, ops_json),
    )
    conn.execute("DELETE FROM episodes_fts WHERE episode_id = ?", (ep_id,))
    conn.execute(
        "INSERT INTO episodes_fts(episode_id, summary, body, files) VALUES (?, ?, ?, ?)",
        (ep_id, summary, body, files_text),
    )


# Version of the JSONL reader the stored signature was made with. Bumped when the reader changed
# what it finds (v2: LF-only splitting, so U+2028/U+2029 episodes are no longer dropped): an index
# synced by an older reader then counts as out of step, is merged with the log on search, and is
# synced on the next save.
_SIGNATURE_VERSION = "v2:"


def _jsonl_signature(project: ProjectContext) -> str:
    """Versioned fingerprint of the JSONL episode log (file names + sizes); "" when empty."""
    ep_dir = project.memory_dir / "episodes"
    parts: List[str] = []
    if ep_dir.is_dir():
        for path in sorted(ep_dir.glob("*.jsonl")):
            try:
                parts.append(f"{path.name}:{path.stat().st_size}")
            except OSError:
                continue
    return _SIGNATURE_VERSION + "|".join(parts) if parts else ""


def _stored_signature(conn: sqlite3.Connection) -> Optional[str]:
    try:
        row = conn.execute("SELECT value FROM index_state WHERE key = 'jsonl_sig'").fetchone()
    except sqlite3.OperationalError:  # index written before index_state existed
        return None
    return str(row[0]) if row else None


def _store_signature(conn: sqlite3.Connection, sig: str) -> None:
    conn.execute("INSERT OR REPLACE INTO index_state(key, value) VALUES ('jsonl_sig', ?)", (sig,))


def _sync_missing_episodes(conn: sqlite3.Connection, project: ProjectContext) -> int:
    """Index every JSONL episode the SQLite index lacks (e.g. one saved while the DB was locked)."""
    have = {row[0] for row in conn.execute("SELECT id FROM episodes")}
    added = 0
    for rec in _iter_episode_records(project):
        if rec["id"] not in have:
            _index_episode(conn, _episode_index_fields(rec))
            have.add(rec["id"])
            added += 1
    return added


def rebuild_search_index(project: ProjectContext) -> int:
    """Quarantine the SQLite search index and rebuild it from the JSONL episodes.

    Call with the project lock held. Returns the number of episodes indexed. In readonly mode it
    returns 0 without touching the disk."""
    if _readonly_mode():
        return 0
    _quarantine_db(project)
    _prune_quarantined_dbs(project)
    conn = _open_db(project)
    try:
        _expire_episode_months(conn, project)
        count = _sync_missing_episodes(conn, project)
        _store_signature(conn, _jsonl_signature(project))
        conn.commit()
    finally:
        conn.close()
    return count


def _index_saved_episode(
    project: ProjectContext,
    record: Dict[str, Any],
    sig_before: str,
    warnings: List[str],
) -> None:
    """Add a just-written episode to the derived SQLite index; never fails the save.

    When the index was not in step with the JSONL log before this save (a previous save hit a
    locked database, a crash, an index from an older version), every missing episode is synced."""
    try:
        _prune_quarantined_dbs(project)
        conn = _open_db(project)
        try:
            _expire_episode_months(conn, project)
            caught_up = 0
            if _stored_signature(conn) != sig_before:
                caught_up = _sync_missing_episodes(conn, project)  # includes `record`
            else:
                _index_episode(conn, _episode_index_fields(record))
            _store_signature(conn, _jsonl_signature(project))
            conn.commit()
        finally:
            conn.close()
        if caught_up > 1:
            warnings.append(f"Search index caught up with {caught_up - 1} earlier unindexed episode(s).")
    except sqlite3.DatabaseError as exc:
        if _is_corrupt_db_error(exc):
            try:
                n = rebuild_search_index(project)  # includes the record appended above
                warnings.append(f"Search index was corrupt ({exc}); quarantined and rebuilt from {n} episode(s).")
            except (sqlite3.DatabaseError, OSError) as exc2:
                warnings.append(f"Search index rebuild failed ({exc2}); episode kept in JSONL only.")
        else:
            warnings.append(
                f"Search index update skipped ({exc}); episode kept in JSONL and indexed on the next save."
            )
    except OSError as exc:
        warnings.append(f"Search index update skipped ({exc}); episode kept in JSONL and indexed on the next save.")


def _episode_limit_error(summary: str, files: List[str]) -> Optional[str]:
    if len(summary.encode("utf-8")) > MAX_EPISODE_SUMMARY_BYTES:
        return f"episode_summary exceeds {MAX_EPISODE_SUMMARY_BYTES} UTF-8 bytes."
    if len(files) > MAX_EPISODE_FILES:
        return f"files exceeds {MAX_EPISODE_FILES} entries."
    return None


def _new_episode_record(
    project: ProjectContext,
    *,
    conversation_id: str,
    episode_summary: str,
    files: List[str],
    ops_applied: List[Dict[str, Any]],
) -> Dict[str, Any]:
    ep_id = f"ep-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    clean_summary = redact_text(episode_summary).strip()
    clean_files = [redact_text(str(f)).strip() for f in files if str(f).strip()]
    return {
        "id": ep_id,
        "ts": _now_iso(),
        "project": project.name,
        "project_key": project.key,
        "conversation_id": conversation_id,
        "episode_summary": clean_summary,
        "files": clean_files,
        "ops": ops_applied,
    }


def _write_episode_jsonl(project: ProjectContext, record: Dict[str, Any]) -> Tuple[Path, Optional[int]]:
    """Append (and fsync) one episode line. Returns (file, size before) for rollback.

    On failure the file is put back to its previous size before the error is raised."""
    ep_dir = project.memory_dir / "episodes"
    ep_dir.mkdir(parents=True, exist_ok=True)
    month_file = ep_dir / f"{dt.datetime.now().strftime('%Y-%m')}.jsonl"
    try:
        prior: Optional[int] = month_file.stat().st_size
    except FileNotFoundError:
        prior = None
    try:
        with open(month_file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        _truncate_back(month_file, prior)
        raise
    return month_file, prior


def _truncate_back(path: Path, prior: Optional[int]) -> None:
    """Best-effort: undo an append (truncation needs no free space)."""
    try:
        if prior is None:
            if path.exists():
                path.unlink()
        elif path.exists() and path.stat().st_size > prior:
            os.truncate(path, prior)
    except OSError:
        pass


def _append_episode(
    project: ProjectContext,
    *,
    conversation_id: str,
    episode_summary: str,
    files: List[str],
    ops_applied: List[Dict[str, Any]],
    warnings: Optional[List[str]] = None,
) -> str:
    """Write one episode to JSONL then the search index (kept for callers outside apply_checkpoint).

    Returns "" without writing in readonly mode."""
    if _readonly_mode():
        return ""
    error = _episode_limit_error(episode_summary, files)
    if error:
        raise ValueError(error)
    record = _new_episode_record(
        project,
        conversation_id=conversation_id,
        episode_summary=episode_summary,
        files=files,
        ops_applied=ops_applied,
    )
    with _project_lock(project.memory_dir):
        sig_before = _jsonl_signature(project)
        _write_episode_jsonl(project, record)
        _index_saved_episode(project, record, sig_before, warnings if warnings is not None else [])
    return str(record["id"])


def apply_checkpoint(
    project: ProjectContext,
    *,
    ops: Optional[List[Dict[str, Any]]] = None,
    episode_summary: str = "",
    files: Optional[List[str]] = None,
    skip: bool = False,
    conversation_id: str = "",
    config: Optional[Dict[str, Any]] = None,
    origin: str = ORIGIN_UNKNOWN,
) -> Dict[str, Any]:
    """Apply one memory_save batch. `origin` is the kind of turn it was saved on (SAVE_ORIGINS, as far as the
    saving path can tell; anything else is ORIGIN_UNKNOWN): each item it adds or rewrites is recorded in
    meta.json's item_origins with that kind and the UTC time of the save, which session start shows."""
    if project.excluded:
        return {
            "status": "excluded",
            "project": project.name,
            "message": "Project path is excluded from memory persistence.",
        }
    if _readonly_mode():
        mode = (os.environ.get("PROJECT_MEMORY_MODE") or "").strip().lower()
        return {
            "status": "readonly",
            "project": project.name,
            "error": f"memory writes are disabled under PROJECT_MEMORY_MODE={mode}",
        }

    cfg = config if config is not None else load_config()
    raw_ops = ops or []
    clean_files = files or []

    error = _episode_limit_error(episode_summary, clean_files)
    if error:
        return {"status": "refused", "error": error}

    if skip and not raw_ops:
        stats = index_stats(project, cfg)
        if "error" in stats:
            return {"status": "refused", "error": stats["error"]}
        return {
            "status": "skipped",
            "project": project.name,
            "memory_dir": str(project.memory_dir),
            "stats": stats,
        }

    today = _today_str()
    max_item_chars = int(cfg.get("max_item_chars", 220))
    applied: List[Dict[str, Any]] = []
    warnings: List[str] = []

    with _project_lock(project.memory_dir):
        meta = _load_meta(project)
        index_path = project.memory_dir / "index.md"
        existing_text = _read_index_if_present(project)
        index_had_file = existing_text is not None
        sections = _parse_index(existing_text) if existing_text else {k: [] for k in SECTION_ORDER}
        previous_items = sum(len(items) for items in sections.values())
        seq = _sync_next_seq(meta, sections)
        origins = _clean_origins(meta.get("item_origins"))
        save_origin = normalize_origin(origin)
        saved_at = _now_iso()

        def mark_origin(item_id: str) -> None:
            # the item's text is now this save's: its origin is this turn's (unknown when it cannot be told)
            if save_origin == ORIGIN_UNKNOWN:
                origins.pop(item_id.upper(), None)
            else:
                origins[item_id.upper()] = {"turn": save_origin, "at": saved_at}

        mutated_index = False

        for raw in raw_ops:
            if not isinstance(raw, dict):
                continue
            action = str(raw.get("action", "")).strip().lower()
            section = str(raw.get("section", "")).strip().lower()
            if section not in SECTION_META:
                warnings.append(f"Unknown section ignored: {section!r}")
                continue
            _, prefix = SECTION_META[section]
            items = sections[section]

            if action == "add":
                text = _normalize_item_text(str(raw.get("text", "")), max_chars=max_item_chars)
                if not text:
                    warnings.append("Empty text for add ignored")
                    continue
                norm = text.lower()
                dup = next((it for it in items if it.text.lower() == norm), None)
                if dup is not None:
                    dup.date = today
                    applied.append({"action": "dedup_touch", "section": section, "id": dup.item_id, "text": dup.text})
                    mutated_index = True
                    continue
                next_num = seq[prefix]
                seq[prefix] = next_num + 1
                item_id = f"{prefix}-{next_num:02d}"
                items.append(IndexItem(item_id=item_id, date=today, text=text))
                mark_origin(item_id)
                applied.append({"action": "add", "section": section, "id": item_id, "text": text})
                mutated_index = True

            elif action == "update":
                target_id = str(raw.get("id", "")).strip().upper()
                text = _normalize_item_text(str(raw.get("text", "")), max_chars=max_item_chars)
                if not target_id or not text:
                    warnings.append(f"Invalid update op: {raw!r}")
                    continue
                found = None
                for sec_key in SECTION_ORDER:
                    for it in sections[sec_key]:
                        if it.item_id.upper() == target_id:
                            found = it
                            break
                    if found:
                        break
                if found is not None:
                    found.date = today
                    found.text = text
                    mark_origin(found.item_id)
                    applied.append({"action": "update", "section": section, "id": found.item_id, "text": text})
                    mutated_index = True
                else:
                    # Graceful fallback: add as new item if ID wasn't found
                    next_num = seq[prefix]
                    seq[prefix] = next_num + 1
                    item_id = f"{prefix}-{next_num:02d}"
                    items.append(IndexItem(item_id=item_id, date=today, text=text))
                    mark_origin(item_id)
                    applied.append({"action": "add_fallback", "section": section, "id": item_id, "text": text})
                    warnings.append(f"ID {target_id} not found; added as {item_id}")
                    mutated_index = True

            elif action == "delete":
                target_id = str(raw.get("id", "")).strip().upper()
                if not target_id:
                    warnings.append("Missing id for delete ignored")
                    continue
                removed = False
                for sec_key in SECTION_ORDER:
                    before = len(sections[sec_key])
                    sections[sec_key] = [it for it in sections[sec_key] if it.item_id.upper() != target_id]
                    if len(sections[sec_key]) < before:
                        removed = True
                if removed:
                    applied.append({"action": "delete", "section": section, "id": target_id})
                    mutated_index = True
                else:
                    warnings.append(f"ID {target_id} not found for delete")
            else:
                warnings.append(f"Unknown action ignored: {action!r}")

        meta_path = project.memory_dir / "meta.json"
        # only the items still in the index keep an origin (a deleted item's goes with it)
        live_ids = {it.item_id.upper() for items in sections.values() for it in items}
        meta["item_origins"] = {k: v for k, v in sorted(origins.items()) if k in live_ids}
        write_index = mutated_index or not index_had_file
        rendered = _render_index(project, sections) if write_index else existing_text or ""
        stats = index_stats(project, cfg, index_text=rendered)
        if write_index:
            if stats["item_count"] != sum(len(items) for items in sections.values()):
                raise ValueError("rendered index.md failed validation; nothing was written")
            if stats["over_cap"]:
                previous_bytes = index_path.stat().st_size if index_had_file else 0
                exceeded = []
                if stats["item_count"] > max(stats["max_items"], previous_items):
                    exceeded.append(f"max_index_items ({stats['max_items']} items)")
                if stats["byte_size"] > max(stats["max_bytes"], previous_bytes):
                    exceeded.append(f"max_index_bytes ({stats['max_bytes']} UTF-8 bytes)")
                if exceeded:
                    error = f"index.md exceeds {' and '.join(exceeded)}. Merge or remove items first."
                    return {"status": "refused", "error": error}

        record: Optional[Dict[str, Any]] = None
        if applied or episode_summary.strip():
            record = _new_episode_record(
                project,
                conversation_id=conversation_id,
                episode_summary=episode_summary.strip() or f"{len(applied)} index operation(s)",
                files=clean_files,
                ops_applied=applied,
            )
        sig_before = _jsonl_signature(project)

        # PM-4 two-phase save.
        # Phase 1 (only new files; nothing live changes): a uniquely named snapshot of index.md,
        # meta.json and index.md staged to fsynced temp files, and the episode line appended and
        # fsynced. A failure here removes what was staged and truncates the episode back.
        # Phase 2 (renames only, no free blocks needed): meta.json gets a hard-linked backup, then
        # the staged meta.json replaces it FIRST and the staged index.md replaces index.md
        # SECOND. If the meta rename fails, index.md was never touched; if the index rename
        # fails, meta.json is put back from the backup (the backup stays on disk if even that
        # rename fails). If the save is interrupted after the index rename already completed,
        # index.md is put back from the new snapshot (or removed when there was none before);
        # the snapshot stays on disk if that rename fails. Old snapshots are pruned only after
        # both renames succeeded.
        snap_dir = project.memory_dir / "snapshots"
        snap_dir_existed = snap_dir.is_dir()
        meta_tmp: Optional[Path] = None
        index_tmp: Optional[Path] = None
        meta_backup: Optional[Path] = None
        new_snapshot: Optional[Path] = None
        episode_file: Optional[Path] = None
        episode_prior: Optional[int] = None
        keep_snapshot = False  # set when it is the only copy of the old index.md

        def _undo_staging() -> None:
            _unlink_quiet(meta_tmp)
            _unlink_quiet(index_tmp)
            if episode_file is not None:
                _truncate_back(episode_file, episode_prior)
            if not keep_snapshot:
                _unlink_quiet(new_snapshot)
            if not snap_dir_existed:
                try:
                    snap_dir.rmdir()
                except OSError:
                    pass

        try:  # Phase 1
            if write_index:
                new_snapshot = _stage_snapshot(project)
            meta_tmp = _stage_text(meta_path, _meta_text(project, meta))
            if write_index:
                index_tmp = _stage_text(index_path, rendered)
            if record is not None:
                episode_file, episode_prior = _write_episode_jsonl(project, record)
        except BaseException:
            _undo_staging()
            raise

        meta_had_file = meta_path.is_file()
        try:  # Phase 2
            meta_backup = _backup_meta(meta_path)
            os.replace(meta_tmp, meta_path)
            meta_tmp = None
            if index_tmp is not None:
                os.replace(index_tmp, index_path)
                index_tmp = None
        except BaseException:
            if meta_tmp is not None and not os.path.lexists(meta_tmp):
                meta_tmp = None  # interrupted right after the meta rename
            if index_tmp is not None and not os.path.lexists(index_tmp):
                index_tmp = None  # interrupted right after the index rename
            if write_index and index_tmp is None:  # index.md was replaced: put the old one back
                if new_snapshot is not None:
                    try:
                        os.replace(new_snapshot, index_path)
                        new_snapshot = None
                    except OSError:
                        keep_snapshot = True  # the old index.md survives only as this snapshot
                elif not index_had_file:
                    _unlink_quiet(index_path)
            if meta_tmp is None:  # meta.json was replaced: put the old one back
                if meta_backup is not None:
                    try:
                        os.replace(meta_backup, meta_path)
                        meta_backup = None
                    except OSError:
                        pass  # keep the backup on disk for recovery
                elif not meta_had_file:
                    _unlink_quiet(meta_path)
            else:
                _unlink_quiet(meta_backup)
                meta_backup = None
            _undo_staging()
            raise
        _unlink_quiet(meta_backup)
        if write_index:
            _prune_snapshots(project, int(cfg.get("snapshot_retain", 10)), keep=new_snapshot)

        # The derived search index never fails the save (it catches up on the next one).
        episode_id: Optional[str] = None
        if record is not None:
            episode_id = str(record["id"])
            _index_saved_episode(project, record, sig_before, warnings)

    if stats.get("capacity_warning"):
        warnings.append(str(stats["capacity_warning"]))
    return {
        "status": "saved" if (applied or episode_id) else "no_changes",
        "project": project.name,
        "project_key": project.key,
        "storage_mode": project.storage_mode,
        "memory_dir": str(project.memory_dir),
        "episode_id": episode_id,
        "origin": save_origin,
        "applied_count": len(applied),
        "applied": applied,
        "warnings": warnings,
        "capacity_warning": stats.get("capacity_warning"),
        "stats": stats,
    }


def _fts_query_string(query: str) -> Optional[str]:
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    if not tokens:
        return None
    return " OR ".join(f'"{t}"' for t in tokens[:12])


def search_memory(
    project: ProjectContext,
    query: str,
    *,
    limit: int = 5,
) -> Dict[str, Any]:
    try:
        limit = max(1, min(int(limit), 30))
    except (TypeError, ValueError, OverflowError):
        limit = 5
    q = str(query or "").strip()

    warnings: List[str] = []
    try:
        index_text = read_index(project)
        stats = index_stats(project, index_text=index_text)
    except IndexReadError as exc:
        index_text = ""
        stats = {"error": exc.strerror}
        warnings.append(exc.strerror)
    sections = _parse_index(index_text) if index_text else {k: [] for k in SECTION_ORDER}
    origins = item_origins(project) if index_text else {}

    index_matches: List[Dict[str, Any]] = []
    q_lower = q.lower()
    terms = [t for t in re.split(r"\s+", q_lower) if t]

    for sec_key in SECTION_ORDER:
        for item in sections[sec_key]:
            hay = f"{item.item_id} {item.text}".lower()
            if not q or q == "*" or q_lower in hay or (terms and all(t in hay for t in terms)):
                index_matches.append(
                    {"id": item.item_id, "section": sec_key, "date": item.date, "text": item.text,
                     "origin": origins.get(item.item_id.upper(), {"turn": ORIGIN_UNKNOWN})}
                )

    episodes: List[Dict[str, Any]] = []
    if _readonly_mode():
        # Readonly (helper) sessions never open SQLite: even a mode=ro open of a WAL database creates
        # -wal/-shm files, and immutable=1 ignores committed episodes still in the live WAL. The
        # JSONL log is the source of truth (written before the index), so it is always complete.
        episodes = _search_episodes_jsonl(project, q, limit)
    else:
        try:
            episodes, in_step = _search_episodes_db(project, q, limit)
            if not in_step:
                # The index lags the JSONL log (a save met a locked database, or a crash): merge
                # both candidate sets read-only (the next save indexes the log's extras), newest
                # first by ts, JSONL first on ties, so recent JSONL-only episodes are never pushed
                # out by older indexed ones.
                episodes = _merge_newest(_search_episodes_jsonl(project, q, limit), episodes, limit)
        except sqlite3.DatabaseError as exc:
            # PM-4: a corrupt/unreadable search index must never crash memory_search. Fall back to a
            # bounded scan of the JSONL episodes (read-only; the index is rebuilt on the next save).
            warnings.append(f"Episode search index unavailable ({exc}); used JSONL fallback.")
            episodes = _search_episodes_jsonl(project, q, limit)

    result: Dict[str, Any] = {
        "project": project.name,
        "project_key": project.key,
        "storage_mode": project.storage_mode,
        "memory_dir": str(project.memory_dir),
        "query": q,
        "index_matches": index_matches[:limit],
        "episodes": episodes[:limit],
        "stats": stats,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def fold_text(text: str) -> str:
    """Case- and accent-insensitive form (NFKD, combining marks dropped, casefold), so "cafe"
    finds "café" in the JSONL scan just as FTS5 unicode61 (remove_diacritics) does."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _merge_newest(first: List[Dict[str, Any]], second: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """Deduplicate by id (first list wins), sort newest-first by ts (stable: first list wins
    ties), and keep `limit`."""
    seen: set = set()
    merged: List[Dict[str, Any]] = []
    for ep in list(first) + list(second):
        if ep["id"] in seen:
            continue
        seen.add(ep["id"])
        merged.append(ep)
    merged.sort(key=lambda e: str(e.get("ts") or ""), reverse=True)
    return merged[:limit]


def _search_episodes_jsonl(project: ProjectContext, q: str, limit: int) -> List[Dict[str, Any]]:
    """Newest-first scan of the whole JSONL log until `limit` matches: folded substring match, or
    any whole-word folded query token (as FTS). No record cap: an old match is still found."""
    q_fold = fold_text(q)
    tokens = re.findall(r"\w+", q_fold)[:12]
    word_res = [re.compile(rf"(?<!\w){re.escape(t)}(?!\w)") for t in tokens]
    out: List[Dict[str, Any]] = []
    for rec in _iter_episode_records(project, newest_first=True):
        if len(out) >= limit:
            break
        fields = _episode_index_fields(rec)
        if not q or q == "*":
            hit = True
        else:
            hay = fold_text(f"{fields[3]}\n{fields[4]}\n{fields[5]}")
            hit = q_fold in hay or any(r.search(hay) for r in word_res)
        if hit:
            out.append(_row_to_episode((fields[0], fields[1], fields[3], fields[5], fields[6])))
    return out


def _search_episodes_db(project: ProjectContext, q: str, limit: int) -> Tuple[List[Dict[str, Any]], bool]:
    """Search the SQLite index. Returns (episodes, in_step): in_step is False when the index lags
    the JSONL log (or cannot tell), so the caller merges JSONL results in."""
    episodes: List[Dict[str, Any]] = []
    db_path = project.memory_dir / "search.sqlite"
    in_step = True
    if not db_path.is_file():
        return episodes, not _jsonl_signature(project)
    if db_path.is_file():
        # Open read-only without running WAL/DDL writes outside _project_lock() (P2-8). Only full
        # sessions get here (readonly ones search the JSONL log, see search_memory).
        uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=_DB_TIMEOUT_SEC)
        try:
            in_step = _stored_signature(conn) == _jsonl_signature(project)
            seen_ids = set()
            if not q or q == "*":
                rows = conn.execute(
                    "SELECT id, ts, summary, files, ops_json FROM episodes ORDER BY ts DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                for row in rows:
                    seen_ids.add(row[0])
                    episodes.append(_row_to_episode(row))
            else:
                fts_q = _fts_query_string(q)
                if fts_q:
                    try:
                        rows = conn.execute(
                            """
                            SELECT e.id, e.ts, e.summary, e.files, e.ops_json
                            FROM episodes_fts f
                            JOIN episodes e ON e.id = f.episode_id
                            WHERE episodes_fts MATCH ?
                            ORDER BY bm25(episodes_fts)
                            LIMIT ?
                            """,
                            (fts_q, limit),
                        ).fetchall()
                        for row in rows:
                            seen_ids.add(row[0])
                            episodes.append(_row_to_episode(row))
                    except sqlite3.OperationalError:
                        pass

                # Substring LIKE fallback (essential for CJK phrases without spaces)
                if len(episodes) < limit:
                    like_pat = f"%{q}%"
                    rows = conn.execute(
                        """
                        SELECT id, ts, summary, files, ops_json
                        FROM episodes
                        WHERE summary LIKE ? OR body LIKE ? OR files LIKE ?
                        ORDER BY ts DESC
                        LIMIT ?
                        """,
                        (like_pat, like_pat, like_pat, limit),
                    ).fetchall()
                    for row in rows:
                        if row[0] not in seen_ids:
                            seen_ids.add(row[0])
                            episodes.append(_row_to_episode(row))
                            if len(episodes) >= limit:
                                break
        finally:
            conn.close()
    return episodes, in_step


def _row_to_episode(row: Tuple[Any, ...]) -> Dict[str, Any]:
    try:
        ops = json.loads(row[4]) if row[4] else []
    except Exception:
        ops = []
    return {
        "id": row[0],
        "ts": row[1],
        "summary": row[2],
        "files": [f.strip() for f in str(row[3]).split(",") if f.strip()],
        "ops": ops,
    }
