"""Task attachment snapshots: validate everything before a task is queued."""
from __future__ import annotations

import contextlib
import errno
import os
import stat
from pathlib import Path

from .desk import _above, _chain, _forms, _once, _one_look, _seen, state_link_check
from .pictures import _FLAGS

MAX_FILES = 20
MAX_BYTES = 20 * 1024 * 1024


class SourceError(ValueError):
    """Why a named source could not be opened as the same regular file."""


@contextlib.contextmanager
def open_source(path: Path):
    """Yield the resolved path, metadata and open descriptor for one regular file."""
    try:
        real = path.resolve(strict=True)
    except RuntimeError:  # Path.resolve raises this for a loop on older Python versions
        raise SourceError("is not a regular file") from None
    seen = real.lstat()
    if stat.S_ISDIR(seen.st_mode):
        raise SourceError("is a folder, not a file")
    if not stat.S_ISREG(seen.st_mode):
        raise SourceError("is not a regular file")

    with contextlib.ExitStack() as stack:
        # Keep each resolved folder open while descending, with search access for traversable folders.
        flags = _FLAGS | os.O_DIRECTORY | getattr(os, "O_PATH", getattr(os, "O_SEARCH", 0))
        parent = os.open(real.anchor, flags)
        stack.callback(os.close, parent)
        try:
            for part in real.parts[1:-1]:
                parent = os.open(part, flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(real.name, _FLAGS | os.O_NONBLOCK, dir_fd=parent)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise SourceError("changed before it could be read") from None
            raise
        stack.callback(os.close, fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SourceError("is not a regular file")
        if not os.path.samestat(seen, st):
            raise SourceError("changed before it could be read")
        yield real, st, fd


def read_source(fd: int, limit: int) -> bytes:
    """Read at most one byte past the limit, including when a read returns a partial chunk."""
    chunks, remaining = [], limit + 1
    while remaining:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_denied(paths, real, inode):
    return any(_seen(d) == inode or _above(d, real) for d in paths)


@_once
def _is_link(path: str) -> bool:
    """A missing name is common on the deny list. Other errors cannot rule out a link."""
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _through_link(path: str) -> bool:
    """Whether a denial may pass through a symbolic link whose parent is not /."""
    # Check each component before a later '..' or the final realpath can hide a link.
    parts = os.fspath(path).split("/")[::-1]
    folder, hops = "/", 0
    while parts:
        step = os.path.normpath(os.path.join(folder, parts.pop()))
        try:
            if not _is_link(step):
                folder = step
                continue
            # Workers cannot change /tmp or other links directly in /. Walk their
            # targets too, falling back to per-file checks on a loop or read error.
            if folder != "/" or hops == 40:
                return True
            hops += 1
            parts.extend(reversed(os.readlink(step).split("/")))
        except (OSError, ValueError):
            return True
    return False


class ScanDenials:
    """The fixed side of the worker read check for one bench scan."""

    @_one_look
    def __init__(self, worktree, paths):
        self.inodes, self.forms, self.changing = set(), set(), []
        for path in paths:
            # Even a denial that starts and ends outside the worktree can pass
            # through a link the worker can redirect between two files.
            if _through_link(path) or _above(str(worktree), path):
                self.changing.append(path)
            else:
                self.inodes.add(_seen(path))
                self.forms.update(_seen(form) for form in _forms(path))

    @_one_look
    def denies(self, real, inode):
        # As in _above, compare every spelling with the file's entire chain.
        # This look, including any changing denials, ends with this file.
        return (inode in self.inodes or not self.forms.isdisjoint(_chain(real))
                or _read_denied(self.changing, real, inode))


def read_problem(desk, path, st, denied=None) -> str:
    """Whether an open source may supply content to workers, by its resolved path and inode."""
    from .run import worker_read_denials

    real = str(path) if path else ""
    kept = desk.kept_folder(real, st)
    if kept:
        return f"is a file in {kept}, which no agent reads"
    if not real:
        return "cannot determine the source file's path to check worker read permissions"
    if denied is None:
        denied = worker_read_denials(desk)
    inode = (st.st_dev, st.st_ino, ())
    if isinstance(denied, ScanDenials):
        blocked = denied.denies(real, inode)
    else:
        blocked = _read_denied(denied, real, inode)
    if blocked:
        return "is a file workers may not read"
    return ""


@state_link_check()
def snapshot(desk, paths=(), parent="") -> list:
    """Read the inherited copies and new sources once, bounded in size, under the desk lock.
    Return (name, bytes) pairs; no task or attachment is written on a refusal.
    """
    from .run import worker_read_denials

    sources = [(desk.attachment_dir(parent) / a["name"], a["name"], True)
               for a in desk.meta(parent).get("attachments", [])] if parent else []
    sources += [(Path(p), Path(p).name, False) for p in paths]
    if not sources:
        return []

    def refuse(path, why):
        raise SystemExit(desk.redact(f"hansa: {path} {why}; nothing was queued"))

    if len(sources) > MAX_FILES:
        refuse(sources[MAX_FILES][0], "would give the task more than 20 files")
    try:
        denied = worker_read_denials(desk)
    except RuntimeError as e:
        refuse(sources[-1][0], f"cannot be attached: {e}")
    out, names, total = [], set(), 0
    for path, name, inherited in sources:
        if name in names:
            refuse(path, f"has the same name as another attachment ({name})")
        names.add(name)
        try:
            with open_source(path) as (real, st, fd):
                if not inherited:
                    problem = read_problem(desk, real, st, denied)
                    if problem:
                        refuse(path, problem)
                data = read_source(fd, MAX_BYTES - total)
        except SourceError as e:
            refuse(path, str(e))
        except FileNotFoundError:
            refuse(path, "does not exist")
        except OSError as e:
            refuse(path, f"cannot be read ({e.strerror or e})")
        total += len(data)
        if total > MAX_BYTES:
            refuse(path, "would give the task more than 20 MB in all")
        found = desk.keys_in(data.decode("utf-8", "replace"))
        if found:
            refuse(path, f"holds the key of {', '.join(found)}")
        out.append((name, data))
    return out
