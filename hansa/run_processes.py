"""Process identity, recovery and cleanup, memory kills and server liveness."""
from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import functools
import os
import re
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

from . import account
from .desk import BrokenTaskRecord, Desk, now, read_json, write_json

# Set the child's score before srt can hide /proc; its children inherit it. A shell wrapper
# is safe when serve has threads (preexec_fn is not), and a refused write must not stop a run.
OOM_SCRIPT = '{ printf "500\\n" > /proc/self/oom_score_adj; } 2>/dev/null || :\nexec "$@"'
OOM_VMSTAT = Path("/proc/vmstat")  # replaceable in tests; read by hansa, never through srt


def oom_kill():
    """The machine's count since boot (Linux 4.13+), or unknown. Counting must never prevent a run."""
    if account.LINUX:
        try:
            for line in OOM_VMSTAT.read_text().splitlines():
                words = line.split()
                if len(words) == 2 and words[0] == "oom_kill":
                    value = int(words[1])
                    return value if value >= 0 else None
        except (OSError, ValueError, UnicodeError):
            pass
    return None


def oom_result(start, end=None) -> dict:
    end = oom_kill() if end is None else end
    return {"oom_kills": end - start} if start is not None and end is not None and end > start else {}


def oom_begin(record: dict, prefix: str = "") -> dict:
    """Clear a previous run's counts under its record's lock. Unknown means no count fields at all."""
    for field in ("oom_start", "oom_kills"):
        record.pop(prefix + field, None)
    start = oom_kill()
    return {prefix + "oom_start": start} if start is not None else {}


def oom_text(record: dict) -> str:
    n = record.get("oom_kills")
    return (f"the system's out-of-memory killer killed {n} {'process' if n == 1 else 'processes'} while it ran "
            "(a count for the whole machine)") if n else ""


def oom_lines(record: dict, what: str) -> list:
    out = [f"{what}: {oom_text(record)}"] if oom_text(record) else []
    first = record.get("retried") or record.get("previous")
    if first:
        out += oom_lines(first, f"{what}'s first run")
    return out


def with_oom_score(argv: list, cwd=None, env=None) -> list:
    """Prefer workers and lane commands when Linux's kernel has to kill a process for memory. A program
    Popen would not find (as it looks: by path from cwd, else in env's PATH) starts without the wrapper,
    so Popen still raises and hansa says so, where the shell would print "not found" and exit 127."""
    prog = argv[0]
    dirs = [""] if os.path.dirname(prog) else os.get_exec_path(env)
    found = any(os.path.isfile(p) and os.access(p, os.X_OK)
                for p in (os.path.join(cwd or "", d, prog) for d in dirs))
    return ["/bin/sh", "-c", OOM_SCRIPT, "hansa-oom", *argv] if account.LINUX and found else argv


# A run the system killed (SIGKILL, as Linux's kernel kills the largest process when memory runs short): its exit as
# Popen gives it, and as a shell passes it on
KILLED_EXITS = (-9, 137)


# macOS has no /proc, and Claude Code's sandbox there will not start ps: these ask the kernel with
# sysctl instead. A struct kinfo_proc is 648 bytes; at offset 0 is its start time (a timeval: a long
# of seconds, then an int of microseconds at 8), at 36 its state p_stat (a char), at 40 its pid, and
# at 392 its real user id, at 420 its effective user id (e_ucred.cr_uid). The sandbox refuses a list by
# user (KERN_PROC_UID), not the full list.
_CTL_KERN, _KERN_PROC, _KERN_PROCARGS2 = 1, 14, 49
_KERN_PROC_ALL, _KERN_PROC_PID, _KERN_PROC_PGRP = 0, 1, 2
_KINFO_PROC_SIZE, _SZOMB = 648, 5
_MAC_STATES = {1: "I", 2: "R", 3: "S", 4: "T", _SZOMB: "Z"}


_ON_MAC = sys.platform == "darwin"


@functools.lru_cache(maxsize=1)
def _libc(load):
    """libc, as `load` (ctypes.CDLL) loads it: found and loaded once per process, since finding it looks through
    the library folders each time. Where it cannot be loaded, the next call tries again."""
    import ctypes.util
    return load(ctypes.util.find_library("c"), use_errno=True)


def _sysctl(*mib: int, slack: int = 0):
    """What sysctl gives for this name, or None when it cannot be read (also where libc has no
    sysctl, as glibc 2.32 and later)."""
    try:
        import ctypes
    except ImportError:
        return None
    try:
        libc = _libc(ctypes.CDLL)
        name = (ctypes.c_int * len(mib))(*mib)
        for _ in range(5):  # on a busy machine the list can outgrow the slack between the two calls: ask again
            size = ctypes.c_size_t(0)
            if libc.sysctl(name, len(mib), None, ctypes.byref(size), None, 0) != 0:
                return None
            size.value += slack  # room for a list that grows between the two calls
            buf = ctypes.create_string_buffer(size.value)
            if libc.sysctl(name, len(mib), buf, ctypes.byref(size), None, 0) == 0:
                return buf.raw[:size.value]
            if ctypes.get_errno() != errno.ENOMEM:
                return None
        return None
    except (OSError, AttributeError, TypeError, ValueError, ctypes.ArgumentError):
        return None


def _mac_procs(*mib: int) -> list:
    """The kinfo_proc records sysctl lists for this KERN_PROC query; [] when there are none."""
    data = _sysctl(_CTL_KERN, _KERN_PROC, *mib, slack=_KINFO_PROC_SIZE * 16) or b""
    return [data[i:i + _KINFO_PROC_SIZE] for i in range(0, len(data) - _KINFO_PROC_SIZE + 1, _KINFO_PROC_SIZE)]


def _mac_proc(pid: int):
    """This process's kinfo_proc, or None when there is no such process."""
    found = _mac_procs(_KERN_PROC_PID, int(pid))
    return found[0] if found else None


def _mac_start(pid) -> str:
    k = _mac_proc(pid)
    if k is None:
        return ""
    sec, usec = struct.unpack_from("@li", k, 0)
    return f"{sec}.{usec:06d}"


def _mac_state(pid) -> str:
    k = _mac_proc(pid)
    return "" if k is None else _MAC_STATES.get(k[36], "?")


def _mac_group_running(pgid) -> bool:
    return any(k[36] != _SZOMB for k in _mac_procs(_KERN_PROC_PGRP, int(pgid)))


def _mac_parse_args(data):
    """What KERN_PROCARGS2 gave, as (arguments, environment, whole); None when it holds nothing. The
    executable's path comes first, then NULs up to the next multiple of 8 bytes, then the arguments. Read
    in the middle of an exec it can be half written: all NULs, or a path with a NUL in it, so that the end
    of the path is taken for the first argument and its padding for empty ones. Then `whole` is False."""
    if not data or len(data) < 4:
        return None
    argc = struct.unpack_from("@i", data, 0)[0]
    rest = data[4:]
    end = rest.find(b"\0")  # the executable's path, then NULs up to the first argument
    if end < 0:
        return None
    after = rest[end:].lstrip(b"\0")
    words = after.split(b"\0")
    env = words[argc:]  # the environment ends at an empty string; the kernel's own strings follow it
    return words[:argc], env[:env.index(b"")] if b"" in env else env, \
        end > 0 and len(rest) - len(after) == (end // 8 + 1) * 8


def _mac_procargs(pid: int):
    """A process's arguments and environment, as two lists, and whether they were read whole (_mac_parse_args);
    None when they cannot be read (a process of another account, one in the middle of an exec, one that
    ended meanwhile)."""
    return _mac_parse_args(_sysctl(_CTL_KERN, _KERN_PROCARGS2, pid))


# What listens on the machine's loopback, read as lsof does, through libproc: a process's descriptors
# (PROC_PIDLISTFDS, 8 bytes each: the descriptor, then its type), and for a socket its struct
# socket_fdinfo (PROC_PIDFDSOCKETINFO, 792 bytes): at 256 soi_kind, at 264 its in_sockinfo (the local
# port at 4, network order; the version flag at 24; the local address at 48, an IPv4 one in its last 4
# bytes), and at 344 the TCP state. The kinfo_proc's p_comm is at 243. The sandbox refuses the kernel's
# socket lists (net.inet.tcp.pcblist_n, what netstat reads), and libproc reads other accounts'
# processes only as root.
_PROC_PIDLISTFDS, _PROC_PIDFDSOCKETINFO, _PROX_FDTYPE_SOCKET = 1, 3, 2
_SOCKET_FDINFO_SIZE, _SOCKINFO_TCP, _TCPS_LISTEN = 792, 2, 1


def _loopback_address(vflag: int, raw: bytes) -> str:
    """The local address of a socket, when a connection to the loopback reaches it: '127.0.0.1', '::1'
    or '*' (every address); '' when it listens elsewhere only."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(raw[12:16] if vflag & 1 else raw)
    except ValueError:
        return ""
    if ip.is_unspecified:
        return "*"
    return (f"[{ip}]" if ip.version == 6 else str(ip)) if ip.is_loopback else ""


def mac_loopback_listeners():
    """The TCP servers on this Mac that a connection to its loopback reaches, as (listeners, unread):
    listeners a sorted list of (program, pid, account, address, port), address '*' for one listening on
    every address; unread how many processes of other accounts could not be looked at (all of them
    unless hansa runs as root). None when they cannot be read at all."""
    try:
        import ctypes
        import pwd
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    except (ImportError, OSError):
        return None
    data = _sysctl(_CTL_KERN, _KERN_PROC, _KERN_PROC_ALL, 0, slack=_KINFO_PROC_SIZE * 16)
    if not data:
        return None
    found, unread, me = set(), 0, os.getuid()
    info = ctypes.create_string_buffer(_SOCKET_FDINFO_SIZE)
    for i in range(0, len(data) - _KINFO_PROC_SIZE + 1, _KINFO_PROC_SIZE):
        k = data[i:i + _KINFO_PROC_SIZE]
        pid, uid = struct.unpack_from("@i", k, 40)[0], struct.unpack_from("@I", k, 392)[0]
        if pid <= 0 or k[36] == _SZOMB:
            continue
        n = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, None, 0)
        buf = ctypes.create_string_buffer(max(n, 0) + 8 * 32)  # room for descriptors opened meanwhile
        n = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, buf, len(buf)) if n > 0 else n
        if n <= 0:
            unread += uid != me
            continue
        for j in range(0, n - 7, 8):
            fd, kind = struct.unpack_from("@iI", buf.raw, j)
            if kind != _PROX_FDTYPE_SOCKET or \
                    lib.proc_pidfdinfo(pid, fd, _PROC_PIDFDSOCKETINFO, info, _SOCKET_FDINFO_SIZE) != _SOCKET_FDINFO_SIZE:
                continue
            raw = info.raw
            if struct.unpack_from("@i", raw, 256)[0] != _SOCKINFO_TCP or \
                    struct.unpack_from("@i", raw, 344)[0] != _TCPS_LISTEN:
                continue
            addr = _loopback_address(raw[288], raw[312:328])
            if not addr:
                continue
            try:
                account = pwd.getpwuid(uid).pw_name
            except KeyError:
                account = str(uid)
            port = int.from_bytes(raw[268:270], "big")  # the low 2 bytes of an int, in network order
            found.add((k[243:260].split(b"\0")[0].decode(errors="replace"), pid, account, addr, port))
    return sorted(found, key=lambda x: (x[4], x[0], x[1], x[3])), unread


class CannotLook(Exception):
    """The process list, or the arguments of a process that may be the one looked for, could not be
    read: what is looked for may be running all the same."""


LOOK_TRIES = 5  # reads of the process list, and of a process's arguments, before hansa says it could not look
LOOK_LIMIT = 300  # seconds a task waits, while hansa cannot look for what an earlier server started, before it fails


def _may_lead(pid: int) -> bool:
    """Whether this process leads its own process group, or may: its group cannot be read."""
    try:
        return os.getpgid(pid) == pid
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _mac_pids_with_arg(token: str, since=None) -> list:
    """As pids_with_arg. A process of this account whose arguments cannot be read is read again a few
    times; one that still cannot be, and leads its own process group as hansa's processes do, may be
    the one looked for: CannotLook. One read half written (_mac_parse_args) that leads its group is
    read again too, and taken as it reads once two reads in a row agree (an exec is not half way through
    twice alike: a process whose first argument is empty reads so every time); one never read whole is
    not the one looked for. Not read at all: one that started
    before `since` (the launch word was made then), and one whose effective user is not its real user
    (a setuid program such as sudo, which hansa never starts, and whose arguments cannot be read). (One
    that does not lead its group is not the one looked for either: some of the account's processes never
    let their arguments be read.)"""
    for i in range(LOOK_TRIES):
        data = _sysctl(_CTL_KERN, _KERN_PROC, _KERN_PROC_ALL, 0, slack=_KINFO_PROC_SIZE * 16)
        if data:
            break
        time.sleep(0.05 * (i + 1))
    else:
        raise CannotLook("the process list could not be read")
    found, unsure = [], {}  # unsure: pid -> its last read, None when unread
    for i in range(0, len(data) - _KINFO_PROC_SIZE + 1, _KINFO_PROC_SIZE):
        k = data[i:i + _KINFO_PROC_SIZE]
        pid = struct.unpack_from("@i", k, 40)[0]
        if pid <= 0 or k[36] == _SZOMB or struct.unpack_from("@I", k, 392)[0] != os.getuid() or \
                struct.unpack_from("@I", k, 420)[0] != os.getuid():
            continue
        if since and struct.unpack_from("@l", k, 0)[0] < since - 2:  # 2 s for the rounding of both clocks
            continue
        got = _mac_procargs(pid)
        if got is not None and token.encode() in got[0]:
            found.append(pid)
        elif (got is None or not got[2]) and _may_lead(pid):  # as each process hansa starts does
            unsure[pid] = got
    for i in range(LOOK_TRIES):  # in the middle of an exec, say: a moment later it is read whole, or is gone
        if not unsure:
            break
        time.sleep(0.05 * (i + 1))
        again = {}
        for pid, before in unsure.items():
            got = _mac_procargs(pid)
            if got is not None and token.encode() in got[0]:
                found.append(pid)
            elif (got is None and _mac_state(pid) not in ("", "Z") or got is not None and not got[2] and got != before) \
                    and _may_lead(pid):
                again[pid] = got
        unsure = again
    unread = [pid for pid, got in unsure.items() if got is None]  # one still half written is not the one looked for
    if unread:
        raise CannotLook(f"the arguments of process {unread[0]} could not be read")
    return found


def pids_with_arg(token: str, since=None) -> list:
    """Processes whose command line holds this word: hansa puts one on each process it starts, so a
    restarted server can find one whose number it never recorded; `since`, when given, is the time
    the word was made, and no older process is looked at. CannotLook when the process list cannot be
    read: not the same as an empty list, which says the word is on no process."""
    if not token:
        return []
    found = []
    if Path("/proc").is_dir():
        try:
            entries = list(Path("/proc").iterdir())
        except OSError as e:
            raise CannotLook(f"the process list could not be read: {e}") from None
        for p in entries:
            try:  # one that ends meanwhile is not there, which is right
                if p.name.isdigit() and token.encode() in (p / "cmdline").read_bytes().split(b"\0"):
                    found.append(int(p.name))
            except OSError:
                pass
    else:
        found = _mac_pids_with_arg(token, since)
    return [p for p in found if p != os.getpid()]


def leader(pids: list):
    """The one of these that leads its own process group, as each process hansa starts does.
    CannotLook when the group of one that still runs cannot be read."""
    for p in pids:
        try:
            if os.getpgid(p) == p:
                return p
        except ProcessLookupError:  # ended meanwhile
            pass
        except OSError as e:
            raise CannotLook(f"the process group of process {p} could not be read: {e}") from None
    return None


def _names_folder(folders: list):
    """A test of one argument, or a TMPDIR's value: whether it names one of these folders, or a path inside one,
    as a whole path part (/tmp/hansa-t1-abc names neither /tmp/hansa-t1-abc2 nor /x/tmp/hansa-t1-abc). A folder
    counts under its own path and its real one (on macOS /tmp is /private/tmp)."""
    paths = sorted({os.path.normpath(x) for f in folders if f for x in (f, os.path.realpath(f))}, key=len, reverse=True)
    if not paths:
        return lambda arg: False, lambda value: False
    word = re.compile((r"(?<![\w.~/-])(?:" + "|".join(map(re.escape, paths)) + r")(?![^/\s'\";:,=)])").encode())

    def in_tmpdir(value: bytes) -> bool:
        v = os.path.normpath(value.decode(errors="replace")) if value else ""
        return any(v == x or v.startswith(x + "/") for x in paths)
    return lambda arg: bool(word.search(arg)), in_tmpdir


def task_processes(marks: list, folders: list = ()) -> list:
    """This account's processes whose environment gives HANSA_RUN as one of `marks` (the task's runs' own,
    run_marks), and no other, or that name one of `folders` (the task's own run folders, worker_tmps) in an
    argument or as their TMPDIR, whatever their environment says: [(pid, arguments)]. HANSA_TASK alone finds
    nothing: task ids repeat from desk to desk. One that cleared its environment, and names no such folder, is
    not found."""
    want, found = {f"HANSA_RUN={x}".encode() for x in marks if x}, []
    in_args, in_tmpdir = _names_folder(list(folders))

    def ours(args: list, env: list) -> bool:
        named = [x for x in env if x.startswith(b"HANSA_RUN=")]
        return (bool(named) and all(x in want for x in named)) or any(map(in_args, args)) or \
            any(in_tmpdir(x[7:]) for x in env if x.startswith(b"TMPDIR="))
    if Path("/proc").is_dir():
        for p in Path("/proc").iterdir():
            try:
                if p.name.isdigit() and p.stat().st_uid == os.getuid():
                    args = (p / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
                    try:
                        env = (p / "environ").read_bytes().split(b"\0")
                    except OSError:  # its arguments may still name a folder
                        env = []
                    if ours(args, env):
                        found.append((int(p.name), args))
            except OSError:
                pass
    else:
        for k in _mac_procs(_KERN_PROC_ALL, 0):
            pid = struct.unpack_from("@i", k, 40)[0]
            if pid > 0 and k[36] != _SZOMB and struct.unpack_from("@I", k, 392)[0] == os.getuid():
                args, env, _ = _mac_procargs(pid) or ([], [], True)
                if ours(args, env):
                    found.append((pid, args))
    return [(p, [a.decode(errors="replace") for a in args]) for p, args in found]


# A process's parent and controlling terminal in its kinfo_proc (e_ppid, e_tdev), on macOS; its working folder
# through libproc (PROC_PIDVNODEPATHINFO: a struct proc_vnodepathinfo of 2352 bytes, the folder's path at 152).
_KP_PPID, _KP_TDEV, _PROC_PIDVNODEPATHINFO, _VNODEPATHINFO_SIZE = 560, 572, 9, 2352


def _stat_fields(pid) -> list:
    """The fields of /proc/PID/stat after the process's name. The kernel cuts a name at 15 bytes, perhaps inside
    a character, so the line is decoded with errors='replace': the fields after the last ')' are ASCII."""
    line = Path(f"/proc/{pid}/stat").read_bytes().decode("utf-8", errors="replace")
    return line.rsplit(")", 1)[1].split()


def process_table() -> dict:
    """This account's running processes: {pid: (parent pid, start as proc_start gives it, start in seconds since
    the epoch)}. {} when the list cannot be read."""
    out = {}
    if Path("/proc").is_dir():
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            btime = next(int(x.split()[1]) for x in Path("/proc/stat").read_text().splitlines() if x.startswith("btime "))
            hz = os.sysconf("SC_CLK_TCK")
            entries = list(Path("/proc").iterdir())
        except (OSError, StopIteration, ValueError):
            return {}
        for p in entries:
            try:
                if p.name.isdigit() and p.stat().st_uid == os.getuid():
                    f = _stat_fields(p.name)
                    if f[0] != "Z":
                        out[int(p.name)] = (int(f[1]), f"{boot}:{f[19]}", btime + int(f[19]) / hz)
            except (OSError, IndexError, ValueError):
                pass
        return out
    for k in _mac_procs(_KERN_PROC_ALL, 0):
        pid = struct.unpack_from("@i", k, 40)[0]
        if pid > 0 and k[36] != _SZOMB and struct.unpack_from("@I", k, 392)[0] == os.getuid():
            sec, usec = struct.unpack_from("@li", k, 0)
            out[pid] = (struct.unpack_from("@i", k, _KP_PPID)[0], f"{sec}.{usec:06d}", sec + usec / 1e6)
    return out


def record_descendants(top: int, seen: dict, table: dict | None = None) -> bool:
    """Add to `seen` ({pid: start}) the processes now running below `top` (a process hansa started), or below one
    seen before: whatever their process group, session or environment, so long as their parent is still known
    at a look. `table`: process_table() read already. Whether anything was added."""
    table, added = process_table() if table is None else table, False
    if top in table and seen.get(top) != table[top][1]:
        seen[top], added = table[top][1], True
    grew = True
    while grew:
        grew = False
        for pid, (ppid, start, _) in table.items():
            if seen.get(pid) != start and ppid in seen and table.get(ppid, (0, ""))[1] == seen[ppid]:
                seen[pid], grew, added = start, True, True
    return added


def working_in(folders: list, since: float = 0, table: dict | None = None) -> dict:
    """This account's processes without a controlling terminal whose working folder is one of `folders` or
    inside one, started at `since` or later: {pid: start}. Never this process or its parent. A terminal's shell
    or an editor the principal opened there is left alone, even with its input and output redirected.
    The caller also excludes hansa's own processes and what it started itself, from the same `table`
    (process_table() read already) when given."""
    paths = {os.path.normpath(x) for f in folders if f for x in (f, os.path.realpath(f))}
    if not paths:
        return {}
    lib = buf = None
    if not Path("/proc").is_dir():
        try:
            import ctypes
            lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            buf = ctypes.create_string_buffer(_VNODEPATHINFO_SIZE)
        except (ImportError, OSError):
            return {}
    out = {}
    for pid, (_, start, when) in (process_table() if table is None else table).items():
        if pid in (os.getpid(), os.getppid()) or when < since - 2:  # 2 s for both clocks' rounding
            continue
        try:
            if lib is None:
                fields = _stat_fields(pid)
                if int(fields[4]) != 0:  # tty_nr: the controlling terminal, regardless of open file descriptors
                    continue
                cwd = os.readlink(f"/proc/{pid}/cwd")
            else:
                k = _mac_proc(pid)
                if k is None or struct.unpack_from("@i", k, _KP_TDEV)[0] != -1:  # NODEV
                    continue
                if lib.proc_pidinfo(pid, _PROC_PIDVNODEPATHINFO, 0, buf, _VNODEPATHINFO_SIZE) != _VNODEPATHINFO_SIZE:
                    continue
                cwd = buf.raw[152:152 + 1024].split(b"\0")[0].decode(errors="replace")
        except (OSError, IndexError, ValueError):
            continue
        cwd = os.path.normpath(cwd) if cwd else ""
        if cwd and any(cwd == x or cwd.startswith(x + "/") for x in paths):
            out[pid] = start
    return out


def stop_recorded(found: dict, grace: float = 5) -> list:
    """Stop these processes ({pid: start}) that still run and are still the same process (their start matches),
    politely and then for good, one by one, whatever their group. The ones that were running."""
    keep = {os.getpid(), os.getppid()}

    def running(p, start):
        return p not in keep and alive(p, start) and _state(p) != "Z"
    hit = [(int(p), s) for p, s in found.items() if s and running(int(p), s)]
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2)):
        for p, s in hit:
            if running(p, s):
                try:
                    os.kill(p, sig)
                except OSError:
                    pass
        end = time.time() + wait
        while any(running(p, s) for p, s in hit) and time.time() < end:
            time.sleep(0.1)
        if not any(running(p, s) for p, s in hit):
            break
    return [p for p, _ in hit]


SWEEP_GRACE = 5  # seconds between the polite signal and the one that cannot be refused


def group_members(pgid) -> dict:
    """What still runs in this process group: {pid: start}."""
    out = {}
    if Path("/proc").is_dir():
        for p in Path("/proc").iterdir():
            try:
                if p.name.isdigit():
                    f = _stat_fields(p.name)
                    if f[0] != "Z" and int(f[2]) == int(pgid):
                        out[int(p.name)] = proc_start(int(p.name))
            except (OSError, IndexError, ValueError):
                pass
        return out
    for k in _mac_procs(_KERN_PROC_PGRP, int(pgid)):
        if k[36] != _SZOMB:
            sec, usec = struct.unpack_from("@li", k, 0)
            out[struct.unpack_from("@i", k, 40)[0]] = f"{sec}.{usec:06d}"
    return out


def stop_group(pgid) -> None:
    """Stop what still runs in this process group, politely and then for good. A group with a process in it
    keeps its number, so one that still runs is the one recorded."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except OSError:
            break
        end = time.time() + SWEEP_GRACE
        while group_running(pgid) and time.time() < end:
            time.sleep(0.1)
        if not group_running(pgid):
            break


def run_recorded(m: dict) -> dict:
    """What a task's runs started, as hansa serve recorded it while they ran (record_run): {pid: start}."""
    return {int(p): st for p, st in (m.get("started_procs") or {}).items() if str(p).isdigit()}


def record_run(desk: Desk, m: dict, table: dict) -> None:
    """Record on a running task what its run (worker, verifier, or its check) now runs below
    it, also what left its process group, cleared its environment or works in another folder (as a command's
    is: record_descendants), and the group its own process leads, with that process's start: on the task, so
    that a restarted hansa serve still stops them at the run's end (sweep). Only while the run's process is
    still the one started (pid_start): once its number may be another's, nothing more is added. One that ended
    is let go, so the record stays as long as what runs. `table`: process_table() read for this round."""
    pid, start, was = m.get("pid"), m.get("pid_start") or "", run_recorded(m)
    if not pid or not table:  # a list that could not be read lets nothing go
        return
    seen = {p: st for p, st in was.items() if table.get(p, (0, ""))[1] == st}
    ours = bool(start) and not any(c.isspace() for c in start) and table.get(pid, (0, ""))[1] == start
    group = {}
    if ours:
        record_descendants(pid, seen, table)
        try:
            if os.getpgid(pid) == pid:
                group = {str(pid): start}
        except OSError:
            pass
    groups = m.get("run_groups") or {}
    if seen == was and (not group or isinstance(groups, dict) and group.items() <= groups.items()):
        return
    desk.change(m["id"], lambda x: None if x["state"] != "running" or x.get("pid") != pid
                or (x.get("pid_start") or "") != start else
                {"started_procs": {str(p): st for p, st in seen.items()},
                 "run_groups": {**(x.get("run_groups") if isinstance(x.get("run_groups"), dict) else {}), **group}})


def _args(pid) -> list:
    """A process's arguments; [] when they cannot be read."""
    try:
        return [a.decode(errors="replace") for a in Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")]
    except OSError:
        pass
    got = _mac_procargs(pid) if _ON_MAC else None
    return [a.decode(errors="replace") for a in got[0]] if got else []


def proc_args(pid):
    """A process's exact argument list, empty words kept: what started it, to start it again (up.py). None when it
    cannot be read whole, or holds a word that is not UTF-8."""
    try:
        data = Path(f"/proc/{pid}/cmdline").read_bytes()
        words = (data[:-1] if data.endswith(b"\0") else data).split(b"\0") if data else []
    except OSError:
        got = _mac_procargs(pid) if _ON_MAC else None
        words = got[0] if got and got[2] else []
    try:
        return [w.decode("utf-8") for w in words] or None
    except UnicodeDecodeError:
        return None


def proc_cwd(pid) -> str:
    """A process's working folder; '' when it cannot be read. On macOS through libproc (as working_in), else lsof."""
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        if not _ON_MAC:
            return ""
    try:
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        buf = ctypes.create_string_buffer(_VNODEPATHINFO_SIZE)
        if lib.proc_pidinfo(int(pid), _PROC_PIDVNODEPATHINFO, 0, buf, _VNODEPATHINFO_SIZE) == _VNODEPATHINFO_SIZE:
            return buf.raw[152:152 + 1024].split(b"\0")[0].decode()
    except (ImportError, OSError, ValueError, UnicodeDecodeError):
        pass
    try:
        r = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True,
                           timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return next((x[1:] for x in r.stdout.splitlines() if x.startswith("n")), "")


def sweep(desk: Desk, tid: str, *, run: dict | None = None, quiet: bool = False) -> list:
    """Stop what a task's processes left running once nothing of the task should run any more: a server or
    watcher that left the process group hansa stops, in a session of its own. Never hansa serve itself, nor
    the command doing this. First what hansa serve recorded below the task's runs while they ran (record_run):
    each run's process group, then each recorded process that still runs and is still the same process (its
    start); then what it finds now by the marker of one of the task's runs (HANSA_RUN, run_marks) in their
    environment, or by one of the task's run folders (worker_tmps, run_folders) in their arguments or TMPDIR: a process
    started without the marker still names its run's folder, and one started between two recordings is found so.
    Finally processes working in the ended run's worktree, started since the run, without a controlling terminal:
    also finds an unmarked process never observed below the run. Hansa's own processes and their descendants
    are excluded from this last look. `run` supplies that worktree and started time for a check; by default,
    the task's worker or verifier run. Never fall back to an earlier run's folder or time. The record is cleared.
    What was stopped goes on the task (left_running) and in the event log: with quiet (a blocked run's, block), only
    their process ids, as a command line may hold the run's own text."""
    servers = {os.getpid()}
    try:
        servers.add(int((desk.state_dir / "serve.lock").read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    keep = servers | {os.getppid()}
    ended = set()  # (pid, start) seen ended once: it stays so

    def running(p, start):
        # A zombie reaped between alive() and _state() reads as running (its start and state both unreadable), so
        # one look can say running after an earlier one said ended; the earlier answer stands, else what was
        # stopped could be left out of the list (left_running) when its new parent reaps it during the last look.
        if (p, start) in ended:
            return False
        if alive(p, start) and _state(p) != "Z":
            return True
        ended.add((p, start))
        return False
    m = desk.meta(tid)
    run = m if run is None else run
    seen = {p: st for p, st in run_recorded(m).items() if p not in keep}
    groups = m.get("run_groups") or {}
    if not isinstance(groups, dict):  # recorded before a group kept its leader's start
        groups = {g: seen.get(int(g), "") for g in groups}
    in_groups = []  # what was stopped with its group
    for g, st in groups.items():
        g = int(g)
        if g in keep or not group_running(g):
            continue
        members = group_members(g)
        if alive(g):  # its leader still runs: the one recorded, not a later process of its number
            ours = bool(st) and not any(c.isspace() for c in st) and proc_start(g) == st
        else:  # its leader ended, so the number is still the group's: one recorded still in it
            ours = any(s2 and seen.get(p) == s2 for p, s2 in members.items())
        if ours and not keep & set(members):
            members = [(p, _args(p), s2) for p, s2 in members.items()]
            stop_group(g)
            # a second look settles one its parent reaped during the first (running)
            in_groups += [x for x in members if not running(x[0], x[2]) or not running(x[0], x[2])]
    done = {x[0] for x in in_groups}
    found = [(p, _args(p), st) for p, st in seen.items() if st and p not in done and running(p, st)]
    folders = [*(r["path"] for r in m.get("worker_tmps") or [] if r.get("path")), *(m.get("run_folders") or [])]
    found += [(p, args, proc_start(p)) for p, args in task_processes(m.get("run_marks") or [], folders)
              if p not in keep and p not in done | {x[0] for x in found}]
    if run.get("worktree") and run.get("started"):
        ours, table = {}, process_table()
        for pid in servers:
            record_descendants(pid, ours, table)
        excluded = keep | set(ours) | done | {x[0] for x in found}
        found += [(p, _args(p), st) for p, st in working_in([run["worktree"]], since=run["started"], table=table).items()
                  if p not in excluded]
    found = [(p, args, s) for p, args, s in found if running(p, s)]
    if m.get("started_procs") or m.get("run_groups"):
        desk.change(tid, lambda x: {"started_procs": {}, "run_groups": {}})
    for sig, grace in ((signal.SIGTERM, SWEEP_GRACE), (signal.SIGKILL, 2)):
        for p, _, start in found:
            if running(p, start):
                try:
                    os.kill(p, sig)
                except OSError:
                    pass
        end = time.time() + grace
        while any(running(p, s) for p, _, s in found) and time.time() < end:
            time.sleep(0.1)
        if not any(running(p, s) for p, _, s in found):
            break
    def command(args):
        text = desk.redact(" ".join(args))
        return text if len(text) <= 120 else text[:58] + " ... " + text[-57:]

    stopped = [{"pid": p, "command": "" if quiet else command(args)}
               for p, args, s in in_groups + [x for x in found if not running(x[0], x[2])]]
    if stopped:
        desk.change(tid, lambda x: {"left_running": [*(x.get("left_running") or []), *stopped]})
        desk.event("left_running_stopped", task=tid, processes=[f"{x['pid']} {x['command']}".strip() for x in stopped])
    return stopped


def proc_start(pid) -> str:
    """When a process started, to tell it from a later one given the same number; '' if unknown."""
    if not pid:
        return ""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return boot + ":" + _stat_fields(pid)[19]
    except (OSError, IndexError):
        pass
    return _mac_start(pid) if _ON_MAC else ""


def alive(pid, start: str = "") -> bool:
    """Whether this process is still running, and, when its start is known, still the same one. Only a
    lookup that says there is no such process (ESRCH) counts as gone: one denied for another reason
    (EPERM, EACCES, EIO) leaves it as it is, unless its start reads differently from the one saved."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:  # no such process
        return False
    except OSError:  # denied, not ended: only its start can say it is another process
        pass
    return same_start(pid, start)


def same_start(pid, start: str) -> bool:
    """Whether a process still has the start saved for it; True when either cannot be read."""
    if any(c.isspace() for c in start):  # ps's start text, saved before hansa read it with sysctl
        start = ""
    seen = proc_start(pid) if start else ""
    return not seen or seen == start  # when its start cannot be read now, assume it is the same process


def _state(pid) -> str:
    """A process's state letter (Z: ended, waiting to be reaped); '' if unknown."""
    try:
        return _stat_fields(pid)[0]
    except (OSError, IndexError):
        pass
    return _mac_state(pid) if _ON_MAC else ""


def has_ended(proc) -> bool:
    """Whether hansa's child has ended, found without reaping it: until it is reaped, its number,
    and so its process group's, cannot pass to another process. A lookup denied for a reason other
    than that there is no such process does not say that it ended."""
    if proc.returncode is not None:
        return True
    try:
        os.kill(proc.pid, 0)
    except ProcessLookupError:  # gone altogether
        proc.poll()
        return True
    except OSError:  # denied, not ended
        return False
    return _state(proc.pid) == "Z"


def group_running(pgid) -> bool:
    """Whether anything in this process group still runs (one that only waits to be reaped does not)."""
    if Path("/proc").is_dir():
        for p in Path("/proc").iterdir():
            try:
                if p.name.isdigit():
                    f = _stat_fields(p.name)
                    if f[0] != "Z" and int(f[2]) == pgid:
                        return True
            except (OSError, IndexError, ValueError):
                pass
        return False
    return _mac_group_running(pgid)


def stop(pid, start: str = "", proc=None) -> None:
    """Stop the process group hansa started, politely and then for good, until nothing in it runs,
    also when its leader has ended already. proc: the Popen, when this process started the
    leader; it is reaped only at the end, so the group's number cannot pass to another process
    meanwhile. Without it, a number that now belongs to another process is left alone."""
    if not pid or (proc is not None and proc.returncode is not None) or (proc is None and not alive(pid, start)):
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except OSError:
            break
        end = time.time() + 10
        while group_running(pid) and time.time() < end:
            time.sleep(0.5)
        if not group_running(pid):
            break
    if proc is not None:
        proc.poll()


@contextlib.contextmanager
def recording_start(desk: Desk, key, pid, proc=None):
    """A launched process may run only if its pid can be recorded. Keep a failed start for later
    when even that record cannot be written; the key includes its launch, so a later run is left alone."""
    try:
        yield
    except Exception as e:
        if key is not None:
            desk.failed_starts[key] = e  # mark BEFORE stopping, even when no disk write is possible
        stop(pid, proc=proc)
        if proc is None:
            try:
                os.waitpid(pid, os.WNOHANG)  # stop already waited; normally another server's child
            except ChildProcessError:
                pass
        raise


def retry_start_failure(desk: Desk, key, record) -> bool:
    """Retry only the failed-start record, never its stopped process."""
    error = desk.failed_starts.get(key)
    if error is None:
        return False
    record(error)
    desk.failed_starts.pop(key, None)
    return True


SERVE_ERRORS = contextvars.ContextVar("serve_errors", default=None)


@contextlib.contextmanager
def serve_step():
    """A write failure or a broken task record holds back only this operation; serve reports it after the round.
    Outside a serve round, callers still get the error immediately."""
    try:
        yield
    except (OSError, BrokenTaskRecord) as e:
        errors = SERVE_ERRORS.get()
        if errors is None:
            raise
        errors.append(e if isinstance(e, OSError) else OSError(str(e)))  # a SystemExit would end the server


def save_stopped(pending: dict, key, run: dict, save, fields=None) -> None:
    """Keep a stop this server made until its mark can be saved, only for this launch. No inference after
    a restart: these are in memory, and an already ended process never creates a mark."""
    identity = (run.get("launch"), run.get("started"))
    if fields is not None:
        kept = pending.get(key)
        if kept and kept[0] == identity:
            fields = {**kept[1], **fields}
        pending[key] = (identity, fields)
    kept = pending.get(key)
    if kept is None:
        return
    if kept[0] == identity:
        save(kept[1])
    pending.pop(key, None)


def run_running(run: dict, proc=None) -> bool:
    """An end awaiting its record is still finished, even if the round is now past its limit."""
    return not has_ended(proc) if proc is not None else alive(run.get("pid"), run.get("pid_start", ""))


ROUND_QUIET = 30  # seconds without a finished round after which hansa serve counts as busy
STUCK_AFTER = 300  # seconds without a finished round after which it is said to be busy or stuck


def server_holder(desk: Desk) -> tuple:
    """The hansa serve that serve.lock names (pid, start); (None, '') when it names none."""
    try:
        words = (desk.state_dir / "serve.lock").read_text().split()
        return int(words[0]), " ".join(words[1:])
    except (OSError, ValueError, IndexError):
        return None, ""


def lock_held(desk: Desk):
    """Whether a hansa serve holds serve.lock, asked of the lock itself (a non-blocking shared try): whatever
    process its number now names, only a live server holds it. None when the lock cannot be asked."""
    try:
        f = open(desk.state_dir / "serve.lock", "r")
    except FileNotFoundError:
        return False
    except OSError:
        return None
    with f:  # closing it lets the try go at once
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        return False


def _exists(pid, start: str) -> bool:
    """Whether the process serve.lock names still runs, by alive()'s rule: a process of another account (not ours
    to signal) counts as there while its start, where it can be read (/proc on Linux, for any process), is the one
    serve.lock names, and a lookup that fails for another reason is not its end."""
    return alive(pid, start)


def _server_clock():
    """Seconds awake since boot, shared across processes (unlike monotonic on macOS Python < 3.12)."""
    if sys.platform == "darwin":
        name = "CLOCK_UPTIME_RAW"
    elif sys.platform.startswith("linux"):
        name = "CLOCK_MONOTONIC"
    else:
        return None
    clock = getattr(time, name, None)
    if clock is not None:
        try:
            return time.clock_gettime(clock)
        except (AttributeError, OSError, ValueError):
            pass  # unavailable: write and read wall time only
    return None


def beat(desk: Desk) -> None:
    """hansa serve got through a round, or a step of one: the heartbeat server_state reads."""
    desk.state_dir.mkdir(mode=0o700, exist_ok=True)
    record = {"at": now()}
    clock = _server_clock()
    if clock is not None:
        record["monotonic"] = clock
    write_json(desk.state_dir / "heartbeat", record)  # replaced whole


def pulse(desk: Desk, every: float = 5.0) -> None:
    """hansa serve's process answers: written from a thread while it runs, apart from the rounds, so that a
    server whose rounds stopped coming is still told from one whose process stopped (server_state)."""
    import threading

    def run():
        while True:
            try:
                record = {"pid": os.getpid(), "at": time.time()}
                clock = _server_clock()
                if clock is not None:
                    record["monotonic"] = clock
                write_json(desk.state_dir / "pulse", record)
            except OSError:
                pass
            time.sleep(every)
    threading.Thread(target=run, name="hansa-pulse", daemon=True).start()


def last_round(desk: Desk):
    """When the hansa serve that holds serve.lock last finished a round, by its heartbeat; when it started (the
    time serve.lock was written) where the heartbeat is missing, unreadable or older than this server, which
    it then says nothing about. None when neither is there."""
    return _last_round(desk)[0]


def _last_round(desk: Desk) -> tuple:
    """The last round's wall and monotonic times; a start from serve.lock has only a wall time."""
    try:
        start = (desk.state_dir / "serve.lock").stat().st_mtime  # written once, as the server takes the lock
    except OSError:
        start = None
    hb = read_json(desk.state_dir / "heartbeat")
    mono = hb.get("monotonic") if isinstance(hb, dict) else None
    hb = hb.get("at") if isinstance(hb, dict) else hb  # older servers wrote a bare number
    if isinstance(hb, bool) or not isinstance(hb, (int, float)) or hb <= 0:
        hb = None
    if hb is None or start is not None and hb < start:
        return start, None
    return hb, mono


def _server_elapsed(at, mono=None) -> float:
    """Elapsed time without sleep; old records and monotonic times from before a reboot use wall time."""
    current = _server_clock()
    if current is not None and not isinstance(mono, bool) and isinstance(mono, (int, float)) and 0 <= mono <= current:
        return current - mono
    return time.time() - (at or 0)


def server_state(desk: Desk) -> dict:
    """One rule for whether hansa serve runs. gone: no hansa serve holds serve.lock (lock_held), whatever
    process the number in it names now; where the lock cannot be asked, the process it names is gone or is
    another one started since, or it names none. up: alive, and it finished a round in the last ROUND_QUIET seconds. busy: alive, quiet for
    longer (a round waiting on a worker to stop, say). stuck: alive, quiet for STUCK_AFTER seconds or more.
    quiet: seconds since its last round, excluding sleep where its heartbeat records monotonic time;
    answers: whether its process still wrote its pulse lately (a
    process stopped with Ctrl-Z, say, does not)."""
    pid, start = server_holder(desk)
    last, mono = _last_round(desk)
    quiet = max(0, int(_server_elapsed(last, mono))) if last else 0  # none: no lock either, so gone below
    held = lock_held(desk)
    if held is None:  # the lock cannot be asked: the process it names, and when that one started
        held = bool(pid) and _exists(pid, start) and (bool(start) or quiet < ROUND_QUIET)  # a number alone:
        # written by a server before the start was, so its rounds say whether it runs, as they did then
    if not held:
        return {"state": "gone", "pid": None, "quiet": None, "answers": False}
    pulse = read_json(desk.state_dir / "pulse", {}) or {}
    answers = pulse.get("pid") == pid and _server_elapsed(pulse.get("at"), pulse.get("monotonic")) < ROUND_QUIET
    return {"state": "up" if quiet < ROUND_QUIET else "busy" if quiet < STUCK_AFTER else "stuck",
            "pid": pid, "quiet": quiet, "answers": answers}


def server_up(desk: Desk) -> bool:
    """Whether hansa serve runs: its process is alive, busy or not (server_state)."""
    return server_state(desk)["state"] != "gone"


def quiet_text(seconds: int) -> str:
    mins = seconds // 60
    return f"{mins} minute{'s' if mins != 1 else ''}" if mins else f"{seconds} seconds"


def not_looking(desk: Desk, st: dict | None = None) -> str:
    """Why hansa serve will not look at the desk within seconds, in a clause; '' when it will (up or busy).
    st: server_state, when the caller has it already."""
    st = server_state(desk) if st is None else st
    return ("`hansa serve` is not running" if st["state"] == "gone" else
            f"`hansa serve` is busy or stuck: no round finished for {quiet_text(st['quiet'])}"
            if st["state"] == "stuck" else "")


def server_text(st: dict) -> str:
    """What server_state says, in words, for hansa status and hansa explain server."""
    if st["state"] == "gone":
        return "server NOT running: start it with `hansa up` (see hansa explain server)"
    if st["state"] == "up":
        return "server up"
    quiet = quiet_text(st["quiet"])
    return (f"server up (pid {st['pid']}) but busy: no round finished for {quiet}" if st["state"] == "busy" else
            f"hansa serve (pid {st['pid']}) has not finished a round for {quiet}: busy or stuck"
            + ("" if st["answers"] else "; its process does not answer either (stopped with Ctrl-Z?)")
            + " · next: hansa explain server")
