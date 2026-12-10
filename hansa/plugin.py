"""The coordinator's mod: a Claude Code plugin hansa ships in hansa/mod/ and loads into the coordinator's session only.

`hansa coordinator` starts the session with `--plugin-dir <a copy of hansa/mod>` and `--autocompact <working_at>`,
both for that start only; hansa sets no environment variable but HANSA_MOD_SETTINGS, the path of the desk's own
settings file, HANSA_MOD_CLEAR_DAILY, the window of `--clear-daily HH-HH` when the start gives one, those of the
status line (line_env) and those of what the session started with, what the page held then and the session's home
folder, for the ~ of a login (started_env), and
changes no settings file, so no worker or `claude` the session starts gets it from hansa. When the page's coordinator
model or effort differs from what the page held when the session started (so not when only the person's own --model
or --effort did), the mod sends the page's on the main loop's model requests from the next turn on
(hooks/register.js says when exactly, and what it leaves as it is). The mod compacts the context once a turn has ended
and the session is idle, at idle_at tokens after a minute (hooks/register.js says when exactly): it reads idle_at in the desk's settings file, the one the page saves, at each
decision, so a change there needs nothing kept in step. While the session works, Claude Code's own auto-compact
compacts it, at the window --autocompact gives (working_at, read when the session starts). Both are the principal's,
on the page (desk.COMPACT_DEFAULTS). Below idle_at, Claude Code's own idle compaction (2.1.299 or later) may compact a
session left idle long; hansa neither sets nor reads it. With a window, the mod also clears the session once in each
window, when it has been idle for 5 minutes (hooks/register.js says when exactly).

It needs Claude Code MOD_NEEDS or later, and --autocompact NEEDS or later (on any endpoint). On an older one the
session starts without the mod (and, below NEEDS, without --autocompact), and the start says so and to run claude
update. --autocompact is given whenever Claude Code is new enough, whether or not the mod loads. Preparing the mod
(the version probe, the copy, the start's record) never stops the session: a step that fails leaves the mod off, and
the start says what failed. hansa reads none of the mod's
files, and the mod writes none.

The status line: the mod pins one line of hansa's own under the prompt with Claude Code's $.ui.status (one per
plugin, beside the engine's own pinned notices). Only the person at the terminal sees it, never the model; it does
not touch the statusLine command of a person's own settings, which stays as it is (hansa gives no statusLine). It
shows hansa and the desk's name (alert.desk_name); the session's model as /model shows it ($.session.model), or the
model the mod sent on the main loop's latest model request when it sent another, and the effort of that request as it
went out (turn.step; the effort also a Stop's), before the first request the --effort the start gave
(HANSA_MOD_EFFORT); then, each only when not zero, what is wrong,
what waits for the principal, the work and the workers' worth in the last 24 h; last the page's address without its
key, which approves releases and which the coordinator could read off its own terminal (hansa web prints the link).
Its figures come from summary(), which hansa serve writes at each round into SUMMARY in the desk's folder: counts and
short words, the time it was written, and nothing secret. Outside .hansa/ and secrets/, which the session is denied
Read on: Claude Code does not say whether a mod's $.fs is held to the session's permission rules, so the summary is
where either way it can be read (the session may read it, not change it). The mod reads it every 15 seconds and when
a turn ends; missing or older than two minutes, the line says hansa serve is not running. In the alert language. The
line comes with the mod whenever it loads (MOD_NEEDS is the line's floor too). A session hansa up starts through its
launcher (`hansa notify-launch`) gets a copy of the mod with HANSA_MOD_LINE_ONLY=1 and HANSA_MOD_SETTINGS, prepared
only on a Claude Code of MOD_NEEDS or later: the line, and idle compaction at idle_at read as above; no daily clear
(the mod gives none with HANSA_MOD_LINE_ONLY), no helper guard and no --autocompact; its deny rules and turn hooks are as
before. The page's coordinator model and effort reach it by hansa coordinator's rule (launch_plan): at the start the
launcher puts the page's --effort, and its --model when the page's provider is a subscription on the session's own
login, ahead of the recorded words that name none (with or without the mod), and hands the mod started_env, with that
login's subscription as the provider, so the mod sends the page's changes from the next turn (the model only on that
login). Its record keeps "mod": true, so status_line says what it has, the words hansa put ahead (launch_words, which
hansa notify on leaves out of what it records again) and what the mod was handed (launch_start, for reach). Below
MOD_NEEDS, the launcher's start says it did not load the mod, as hansa coordinator's does (mod_lines).

Where things are kept:
    plugin-XXXXXX/   the copy --plugin-dir loads (home), made new at each start in a folder hansa creates, readable and
                     writable only by whoever runs the session; the earlier copies are removed. home is the desk's
                     .hansa/coordinator-mod/, except for root on an account's desk (see account.py): root writes
                     nothing in the desk, so its copy is under root's home, in a folder of root's own
    start.json       in the desk's .hansa/coordinator-mod/, written by the desk's owner: what hansa did at this start
                     (whether it loaded the mod, and why not) and the --autocompact options of the command line, as
                     given, the daily clear's window handed over, and the provider, model and effort the session
                     started with (STARTED_WITH) and what the page held then (PAGE_AT_START). Removed before the
                     mod is prepared, and tied to this start (coordinator.json's at): an earlier start's is never
                     shown. A run that is not interactive (hansa coordinator -p ...) neither removes nor writes it
    cleared.json     beside it, written by the desk's owner from the session's SessionStart hook for /clear: when the
                     session was last cleared (the daily clear or anyone's), tied to the start as start.json is, and
                     removed with it. Root's session on an account's desk records none
    statusline.json  in the desk's folder, written by hansa serve at each round: the status line's summary

Of a running session, status and the page say only what those records hold, and nothing of what Claude Code or the
mod make of it; the thresholds, as the desk's settings. When the page's coordinator settings reach the session
(reach, page_line; the page's note after a save) is worked out from start.json, or for a session hansa up's launcher
started from what its record keeps (launch_start), as the mod would decide it: from the next turn, or at the next
start; for a session recorded with hansa notify on that the launcher did not start with the mod, or an older launcher
did, not while it runs. The working threshold always waits for the next start by hansa coordinator. hansa cannot see what
the mod sent: the status line shows the model and effort each request went out with.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from . import account, up
from .desk import EFFORTS, NAME, Desk, compact_settings, mkdir_private, model_name_ok, now, provider_entry, write_json
from .states import STARTED, awaiting_review

MOD = Path(__file__).with_name("mod")
NEEDS = (2, 1, 290)  # Claude Code's version --autocompact needs, on a compatible endpoint too
# The oldest Claude Code checked to have what the mod's hooks module uses ($.ui.status, $.session.model, turn.step):
# an event name the engine does not know fails the whole module, so below it the mod is not loaded at all
MOD_NEEDS = (2, 1, 306)
NOT_COPIED = ("tests",)  # in hansa/mod but not in the copy: the mod's own tests
# Written into a plugin's folder by Claude Code when it loads it: never copied from hansa/mod
CLAUDE_WRITES = (".claude-plugin/types", "tsconfig.json")
HELP = "More: hansa help inbox"
WINDOW = re.compile(r"^([0-9]{1,2})-([0-9]{1,2})$")
MISSED = 2  # this many windows ended without a clear: the clear's line is a warning
SUMMARY = "statusline.json"  # in the desk's folder: what hansa serve writes for the line (summary)
# What start.json keeps of what the coordinator's session started with (start_record): the coordinator provider's
# name, the model and the effort, as hansa coordinator handed them to the mod (started_env, line_env)
STARTED_WITH = ("provider", "model", "effort")
# and what the page held for the coordinator when it started (the provider, the model, its provider's when the page
# left it blank, and the effort), before the caller's own --model and --effort: the mod sends the page's model or effort
# only once the page differs from these (started_env)
PAGE_AT_START = ("page_provider", "page_model", "page_effort")
# The thresholds' names, the same in hansa status, the page and the docs
WORDS = {"idle_at": ("compact when idle at", "tokens"), "working_at": ("compact while working at", "tokens")}
ANTIGRAVITY_LIMITS = (("idle", "idle_compact_tokens"), ("working", "working_compact_tokens"),
                     ("hard rotate", "hard_rotate_tokens"))


def _read(path, default=None):
    """One of hansa's own small JSON files: default when it is missing or cannot be read as JSON in UTF-8."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return default


def home(desk: Desk) -> Path:
    """Where this account keeps the copy of the mod for the desk's coordinator."""
    if account.desk_account(desk.root):
        return Path.home() / ".hansa" / "coordinator-mod" / hashlib.sha1(str(desk.root).encode()).hexdigest()[:12]
    return desk.mod_dir


def folder_problem(path: Path) -> str:
    """Why another account could change this folder or one above it; '' when none can: each is owned by this
    account or root, and not writable by others (unless sticky, as /tmp is)."""
    me = account.uid()
    real = Path(os.path.realpath(path))  # where its links lead: those folders are the ones written
    for d in [real, *real.parents]:
        try:
            st = os.stat(d)
        except OSError as e:
            return f"{d} cannot be looked at ({e.strerror})"
        owner = account.owner(d)
        if owner not in (me, 0):
            return f"{d} belongs to {account.name_of(owner)}"
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not st.st_mode & stat.S_ISVTX:
            fix = f"; run chmod go-w {shlex.quote(str(d))}" if owner == me else ""
            return f"others may write in {d}{fix}"
    return ""


def copy(d: Path, src: Path = MOD) -> tuple:
    """A new copy of the mod in a new folder in d, readable and writable only by this account; the earlier copies
    there are removed. Returns the new folder, and what could not be removed, each with why."""
    dest = Path(tempfile.mkdtemp(prefix="plugin-", dir=d))  # new, and 0700
    for f in sorted(src.rglob("*")):
        rel = f.relative_to(src).as_posix()
        if f.is_file() and rel.split("/")[0] not in NOT_COPIED and not any(
                rel == x or rel.startswith(x + "/") for x in CLAUDE_WRITES):
            mkdir_private((dest / rel).parent)
            (dest / rel).write_bytes(f.read_bytes())
            (dest / rel).chmod(0o600)
    left = []
    for old in d.glob("plugin*"):
        if old == dest:
            continue
        try:
            if old.is_dir() and not old.is_symlink():
                shutil.rmtree(old)
            else:
                old.unlink()
        except OSError as e:
            left.append(f"{old} ({e.strerror or e})")
    return dest, left


def parse_window(text) -> tuple:
    """--clear-daily's window, HH-HH in local time (22-03 runs past midnight): (first hour, hour it ends). The mod
    reads it by the same rule (hooks/register.js: window)."""
    m = WINDOW.fullmatch(text) if isinstance(text, str) else None  # as given: no spaces around it
    a, b = (int(m[1]), int(m[2]) or 24) if m else (-1, -1)
    if not (0 <= a <= 23 and 1 <= b <= 24 and a != b):
        raise ValueError(f"--clear-daily takes a window of hours in local time, such as 04-09; not {text!r}")
    return a, b


def _window(x):
    """A recorded window as given; '' for none; None when it is not one."""
    if x == "":
        return ""
    try:
        parse_window(x)
    except ValueError:
        return None
    return x if isinstance(x, str) else None


def windows_ended(window: str, since: float, t: float) -> int:
    """How many of the window's days opened at or after since and ended by t, in local time: a window that had
    opened before since is not counted (the mod skips the window a session started in)."""
    a, b = parse_window(window)
    lt = time.localtime(since - 86400)
    n = 0
    for i in range(400):  # the days from the one before since, up to t
        y, mo, d = lt.tm_year, lt.tm_mon, lt.tm_mday + i
        opened = time.mktime((y, mo, d, a, 0, 0, 0, 0, -1))
        if opened > t:
            break
        ended = time.mktime((y, mo, d + (b <= a), b, 0, 0, 0, 0, -1))
        n += opened >= since and ended <= t
    return n


# -- preparing it for a start --------------------------------------------------------------------------------------
def version(claude: str) -> str:
    """The Claude Code version `claude --version` says (2.1.296), or '' when it says none."""
    try:
        r = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.TimeoutExpired):  # ValueError: what it printed is not UTF-8
        return ""
    m = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", r.stdout or "")
    return ".".join(m.groups()) if m and r.returncode == 0 else ""


def version_problem(v: str, needs: tuple = NEEDS) -> str:
    """Why this Claude Code is older than needs (--autocompact's, by default; MOD_NEEDS for the mod); '' when it is
    not."""
    if not v:
        return "hansa could not tell which Claude Code this is from claude --version"
    if tuple(int(x) for x in v.split(".")) < needs:
        return f"Claude Code {v} is older than {'.'.join(map(str, needs))}"
    return ""


def failed(mod: dict, step: str, e) -> dict:
    """A step of preparing the mod failed: the session starts without the mod (--autocompact as it was)."""
    said = f"{type(e).__name__}: {e}" if isinstance(e, BaseException) else str(e)
    return {**mod, "on": False, "failed": True,
            "why": f"{step} failed ({' '.join(said.split())[:300]})"}


def plan(desk: Desk, claude: str) -> dict:
    """Whether this start loads the mod and passes --autocompact, and why not: {on, autocompact, why, version, left}
    (left: earlier copies that could not be removed); with the mod on, its copy: {copy}, made only then; old, when
    the why is a Claude Code to update. --autocompact whenever this Claude Code is new enough (NEEDS), the mod and its
    line from MOD_NEEDS. Never raises: a step that fails leaves the mod off (failed)."""
    out = {"on": False, "autocompact": False, "version": "", "left": []}
    step = "asking Claude Code its version (claude --version)"
    try:
        out["version"] = v = version(claude)
        old = version_problem(v)
        if old:
            return {**out, "why": old, "old": bool(v)}
        out["autocompact"] = True
        old = version_problem(v, MOD_NEEDS)
        if old:
            return {**out, "why": old, "old": True}
        step = "finding the folder for the mod's copy (the home folder)"
        d = home(desk)
        step = f"making the mod's folder {d}"
        mkdir_private(d)
        bad = folder_problem(d)
        if bad:
            return {**out, "why": f"its copy would be in a folder another account could change: {bad}"}
        step = f"copying the mod into {d}"
        dest, out["left"] = copy(d)
        return {**out, "on": True, "why": "", "copy": str(dest)}
    except Exception as e:  # noqa: BLE001 - the session starts all the same, without it
        return failed(out, step, e)


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def options(cmd: list, option: str) -> list:
    """The words of a command line that give option, as they are there: each word that is option with the word after
    it, and each that starts with option=. hansa reads nothing into them."""
    out, i = [], 0
    while i < len(cmd):
        if cmd[i] == option:
            out += cmd[i:i + 2]
            i += 2
            continue
        if cmd[i].startswith(option + "="):
            out.append(cmd[i])
        i += 1
    return out


def start_record(p: dict, cmd: list, start, clear: str = "", started: dict | None = None) -> dict:
    """What the desk keeps of this start: whether hansa loaded the mod, and why not; the --autocompact options of
    cmd, the whole command line Claude Code is started with; the window of --clear-daily ('' for none), handed to
    the mod when it loads; and what the session started with (started_env's provider, model and effort) and what the
    page held then (PAGE_AT_START). start: coordinator.json's at, which coordinator_desk wrote for this start."""
    started = started or {}
    return {"start": start, "loaded": p["on"], "why": p.get("why", ""),
            "autocompact_options": options(cmd, "--autocompact"), "version": p.get("version", ""), "clear_daily": clear,
            **{k: started.get(k, "") for k in (*STARTED_WITH, *PAGE_AT_START)}}


def forget(desk: Desk) -> None:
    """Remove the earlier start's record and its clears, before the mod is prepared; as the desk's owner. Never raises:
    one left there is not this start's, and status does not show it."""
    for name in ("start.json", "cleared.json"):
        try:
            (desk.mod_dir / name).unlink()
        except OSError:
            pass


def _words(x) -> bool:
    return isinstance(x, list) and all(isinstance(w, str) for w in x)


def record_start(desk: Desk, rec: dict, root: bool = False) -> None:
    """Keep this start in the desk, as the desk's owner, with only what a record holds (rec may be root's, given to
    the account's hansa); a field that is not of its kind is kept as not known (None). root: root's session on the
    account's desk."""
    why, v, opts = rec.get("why"), rec.get("version"), rec.get("autocompact_options")
    clean = {"start": rec.get("start") if _number(rec.get("start")) else None, "at": now(),
             "loaded": rec.get("loaded") if isinstance(rec.get("loaded"), bool) else None,
             "why": _escaped(" ".join(why.split())[:300]) if isinstance(why, str) else "",
             "autocompact_options": opts if _words(opts) else None,
             "version": v if isinstance(v, str) and re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", v) else "",
             "clear_daily": _window(rec.get("clear_daily")), "root": root,
             **({"kind": "antigravity"} if rec.get("kind") == "antigravity" else {}),
             **{k: _started(k, rec.get(k)) for k in (*STARTED_WITH, *PAGE_AT_START)}}
    mkdir_private(desk.mod_dir)
    write_json(desk.mod_dir / "start.json", clean)


def _started(field: str, x):
    """A recorded provider, model or effort the session started with, or the page held then (page_...), as given; ''
    for none; None when it is not one of its kind (a provider's name, a model's name, a level of EFFORTS)."""
    ok = {"provider": lambda v: bool(NAME.match(v)), "model": model_name_ok,
          "effort": lambda v: v in EFFORTS}[field.removeprefix("page_")]
    return x if isinstance(x, str) and (x == "" or ok(x)) else None


def unrecorded_text(where, e) -> str:
    """What the start says when its record could not be written."""
    said = f"{type(e).__name__}: {e}" if isinstance(e, BaseException) else str(e)
    return (f"hansa could not record this start in {where} ({' '.join(said.split())[:300]}): hansa status and the "
            "page say they do not know how this session was started")


def record(desk: Desk, rec: dict) -> str:
    """Keep this start in the desk; '' when it was, else what the start says. Never raises."""
    try:
        record_start(desk, rec)
        return ""
    except Exception as e:  # noqa: BLE001 - the session starts all the same
        return unrecorded_text(desk.mod_dir / "start.json", e)


def mod_lines(p: dict) -> list:
    """What a start says of the mod when it did not load it, and why: one line, or none. The launcher's start says
    this alone."""
    update = " (claude update)" if p.get("old") else ""
    return [f"hansa did not load the coordinator's mod, because {p['why']}{update}. {HELP}"] if not p["on"] else []


def start_lines(p: dict, clear: str = "") -> list:
    """What the start says hansa did not do, and why: a line each for the mod, --autocompact and the daily clear."""
    return mod_lines(p) + ([f"hansa did not pass --autocompact, because {p['why']}."]
                           if not p["autocompact"] else []) + (
        [f"hansa did not hand over the daily clear {clear}, because hansa did not load the coordinator's mod "
         f"({p['why']}): the session is not cleared."] if clear and not p["on"] else [])


# -- the clears, recorded by the SessionStart hook for /clear -------------------------------------------------------
def record_clear(desk: Desk) -> str:
    """Record that the coordinator's session was cleared now, tied to the start coordinator.json names; '' when it
    was recorded or is not this account's to record (only the desk's owner records: root's session on an account's
    desk records none), else what the hook says. Never raises."""
    path = desk.mod_dir / "cleared.json"
    try:
        if account.owner(desk.root) != account.uid():
            return ""
        who = _read(desk.state_dir / "coordinator.json")
        write_json(path, {"start": who.get("at") if isinstance(who, dict) else None, "at": now()})
        return ""
    except Exception as e:  # noqa: BLE001 - the fresh context gets the desk's state all the same
        said = f"{type(e).__name__}: {e}"
        return (f"hansa could not record this clear in {path} ({' '.join(said.split())[:300]}): hansa status and the "
                "page do not count it")


def left_text(p: dict) -> str:
    """What the start says, in one line, of earlier copies it could not remove; '' when there were none."""
    return ("hansa could not remove an earlier copy of the coordinator's mod: " + "; ".join(p["left"])
            if p.get("left") else "")


# -- what hansa says of it -----------------------------------------------------------------------------------------
def _escaped(text: str) -> str:
    """Text with each character that is not printable (an escape sequence's ESC, say) written as Python writes it."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _quoted(words: list) -> str:
    """Words as a shell would take them, on one line."""
    return _escaped(shlex.join(words))


def _running_session_pid(session) -> int | None:
    try:
        return up.still_runs({"session": session})
    except (OSError, ValueError, OverflowError):
        return None


def _antigravity_live(desk: Desk, session: dict) -> dict:
    """The live model and effort from a snapshot belonging to the running coordinator."""
    pid, start = session.get("pid"), session.get("start")
    live = {"running": _running_session_pid(session) is not None, "live_model": None, "live_effort": None}
    if not live["running"]:
        return live
    for name in ("antigravity-status.json", up.COORDINATOR_STATUS):
        snapshot = _read(desk.state_dir / name)
        if not isinstance(snapshot, dict) or type(snapshot.get("pid")) is not int or snapshot["pid"] != pid:
            continue
        snapshot_start = snapshot.get("pid_start") or snapshot.get("start")
        if start and snapshot_start and snapshot_start != start:
            continue
        model, effort = snapshot.get("model"), snapshot.get("effort")
        if not isinstance(effort, str):
            effort = snapshot.get("thought_level")
        live.update(live_model=model if isinstance(model, str) else None,
                    live_effort=effort if isinstance(effort, str) else None)
        break
    return live


def _antigravity_compaction_status(desk: Desk, session) -> dict:
    """The running host's limits, or the checked policy for the next Antigravity start."""
    from .notify import live_antigravity_status

    pid = _running_session_pid(session)
    if pid is None:
        # The restart record may be missing. Even an out-of-date snapshot can identify a process that still runs.
        saved = _read(desk.state_dir / up.COORDINATOR_STATUS, {})
        if isinstance(saved, dict):
            pid = _running_session_pid({"pid": saved.get("pid"), "start": saved.get("pid_start") or saved.get("start")})
    if pid is not None:
        start = up.proc_start(pid)
        snapshot = live_antigravity_status(desk, pid, start) if start else None
        context = None
        if snapshot is not None and (snapshot.get("pid_start") or snapshot.get("start")) == start:
            context = snapshot.get("context_limits")
        return {"context_live": True, "context": context if isinstance(context, dict) else {}}

    if up.desk_coordinator_kind(desk) != "antigravity":
        return {}
    from .acp_host.runtime import checked_coordinator_policy
    from .coord_antigravity import DEFAULT_POLICY

    try:
        context = checked_coordinator_policy(desk)["context"]
    except SystemExit as error:
        problem = _escaped(" ".join(desk.redact(str(error)).split()))
        return {"context_live": False, "context": {}, "context_problem": problem}
    limits = {key: DEFAULT_POLICY["context"][key] if context[key] is None else context[key]
              for _, key in ANTIGRAVITY_LIMITS}
    return {"context_live": False, "context": limits}


def status(desk: Desk) -> dict | None:
    """The coordinator's session as hansa status and the page show it: when it started; whether hansa loaded the mod
    at that start (loaded), and why not; the --autocompact options of its command line, quoted ('' when none); its
    daily clear (_clear); and what it started with (STARTED_WITH) and what the page held then (PAGE_AT_START). None for what that start's record does not tell (none, an earlier start's, or one that does
    not hold it); None in all before a coordinator was started. A notify record names another session: only its
    kind is returned, whether hansa up's launcher gave it the mod (mod), and, when it did, what the session started
    with and what the page held then, as the launcher recorded them (launch_start: none from an older launcher), so
    neither the earlier coordinator's start nor its clears describe it."""
    rec = up.read_coordinator(desk)
    if rec.get("kind") == "notify":
        out = {"kind": "notify", "mod": rec.get("mod") is True}
        began = rec.get("launch_start") if isinstance(rec.get("launch_start"), dict) else {}
        if out["mod"] and began:
            out.update({k: _started(k, began.get(k)) if k in began else None for k in (*STARTED_WITH, *PAGE_AT_START)})
        return out
    who = _read(desk.state_dir / "coordinator.json")
    start = who.get("at") if isinstance(who, dict) else None
    if not _number(start):
        return None
    try:
        started = time.strftime("%m-%d %H:%M", time.localtime(start))
    except (OverflowError, OSError, ValueError):
        return None
    r = _read(desk.mod_dir / "start.json")
    r = r if isinstance(r, dict) and r.get("start") == start else {}
    if (
        r.get("kind") == "antigravity"
        or who.get("kind") == "antigravity"
        or (rec.get("kind") == "coordinator" and rec.get("coordinator_kind") == "antigravity")
    ):
        clear_rec = r if "clear_daily" in r else {"clear_daily": rec.get("clear_daily") or "", "root": False}
        session = rec.get("session") if rec.get("coordinator_kind") == "antigravity" else None
        session = session if isinstance(session, dict) else who
        return {
            "kind": "antigravity",
            "started": started,
            "loaded": True,
            "why": None,
            "autocompact": None,
            "clear": _clear(desk, clear_rec, start, True),
            "context": {},
            **{k: _started(k, r.get(k)) if k in r else None for k in (*STARTED_WITH, *PAGE_AT_START)},
            **_antigravity_live(desk, session),
            **_antigravity_compaction_status(desk, session),
        }
    loaded = r.get("loaded") if isinstance(r.get("loaded"), bool) else None
    why = r.get("why") if loaded is False and isinstance(r.get("why"), str) else ""
    opts = r.get("autocompact_options")
    return {"started": started, "loaded": loaded, "why": _escaped(" ".join(why.split())[:300]) or None,
            "autocompact": _quoted(opts) if _words(opts) else None, "clear": _clear(desk, r, start, loaded),
            # what the session started with and what the page held then (reach): each None when not recorded
            **{k: _started(k, r.get(k)) if k in r else None for k in (*STARTED_WITH, *PAGE_AT_START)}}


def _clear(desk: Desk, r: dict, start: float, loaded) -> dict:
    """The daily clear, from the start's record and the clears its hook recorded: the window handed over ('' none,
    None not known: an older record, or none); root, root's session on an account's desk, whose clears are not
    recorded; known, whether the last clear is known; last, when ('MM-DD HH:MM', None for none since the start); and
    missed, how many windows ended since the later of the start and the last clear (warn: MISSED or more)."""
    window = _window(r.get("clear_daily")) if "clear_daily" in r else None
    out = {"window": window, "root": r.get("root") is True, "known": False, "last": None, "missed": 0, "warn": False}
    if not window or loaded is not True or out["root"]:
        return out
    path = desk.mod_dir / "cleared.json"
    c = _read(path) if path.exists() or path.is_symlink() else {}
    mine = isinstance(c, dict) and c.get("start") == start  # an earlier start's (forget left it): none since
    if not isinstance(c, dict) or (mine and not _number(c.get("at"))):
        return out
    at = c["at"] if mine else None
    try:
        out.update(known=True, last=time.strftime("%m-%d %H:%M", time.localtime(at)) if at else None,
                   missed=windows_ended(window, max(start, at or 0), time.time()))
    except (OverflowError, OSError, ValueError):
        out.update(known=False, last=None, missed=0)
    out["warn"] = out["missed"] >= MISSED
    return out


def status_line(st: dict) -> str:
    """The line on the coordinator's start and any live Antigravity model and effort."""
    if st.get("kind") == "antigravity":
        details = []
        if model := st.get("live_model"):
            details.append(_escaped(model))
        if effort := st.get("live_effort"):
            details.append(f"effort {_escaped(effort)}")
        current = f" ({', '.join(details)})" if details else ""
        return (f"Antigravity ACP coordinator started {st['started']}{current}: "
                "ACP host manages inbox, auto-approval, helpers and compaction.")
    if st.get("kind") == "notify" and st.get("mod"):
        # hansa up started it through its launcher, with the mod's line and idle compaction, and, from a launcher
        # that recorded what the page held then, the page's coordinator model and effort (reach)
        page = (", and the page's coordinator effort (and its model, on the session's own login) from the next turn "
                "after the page changes them"
                if st.get("page_provider") and st.get("page_model") and st.get("page_effort") is not None else "")
        return ("the coordinator's session, which hansa up started, works as it is; nothing needs doing. It was "
                "started outside hansa coordinator, through hansa up's launcher, which gave it hansa's status line, "
                f"the coordinator's mod's compaction when idle, at the desk's idle_at{page}; it has no daily clear. To "
                "have one, start the session with hansa coordinator --clear-daily.")
    if st.get("kind") == "notify":
        # A plain fact, not a fault: it reads first that nothing needs doing (a principal took it for one).
        return ("the coordinator's session, recorded with hansa notify on, works as it is; nothing needs doing. "
                "It was started outside hansa coordinator, so the coordinator's mod (which compacts the session when "
                "it is idle) and the daily clear are not in it, and the page's compaction setting does not reach it. "
                "To have them, start the session with hansa coordinator.")
    if st["loaded"] is None:
        mod = "whether hansa loaded the coordinator's mod: not known"
    elif st["loaded"]:
        mod = "hansa loaded the coordinator's mod"
    else:
        mod = f"hansa did not load the coordinator's mod, because {st['why'] or 'of what is not known'}"
    opts = "not known" if st["autocompact"] is None else st["autocompact"] or "none"
    return f"coordinator's session started {st['started']}: {mod}; --autocompact options of its command line: {opts}."


def clear_line(st: dict) -> str:
    """The line on the coordinator's daily clear, in hansa status and on the page: the window hansa handed over at the
    start and the clears its hook recorded; a warning once MISSED windows or more ended without one."""
    if st.get("kind") == "notify":
        return ""  # status_line already explains why this session has neither the mod nor its daily clear
    c, w = st["clear"], st["clear"]["window"]
    if w is None or (w and st["loaded"] is None):
        return "daily clear: not known."
    if not w:
        return "no daily clear, because the coordinator was started without --clear-daily."
    if not st["loaded"]:
        return f"no daily clear {w}, because hansa did not load the coordinator's mod ({st['why'] or 'why is not known'})."
    if c["root"]:
        return f"daily clear {w}: the last clear is not known (hansa records no clear of root's session on this desk)."
    if not c["known"]:
        return f"daily clear {w}: the last clear is not known."
    said = f"last cleared {c['last']}" if c["last"] else f"not cleared since the start at {st['started']}"
    if c["warn"]:
        return f"WARNING: daily clear {w}: {said}; {c['missed']} windows ended since without a clear."
    return f"daily clear {w}: {said}."


def settings_line(s: dict, st: dict | None, *, desk: Desk | None = None) -> str:
    """hansa status's line on the desk's compaction settings for this session, in their words: idle_at, which the mod
    reads at each decision; working_at, passed as --autocompact at a start (none for a session hansa up starts from
    a recorded command). For Antigravity, use the effective live limits or the policy limits for its next start."""
    ag = st if st and st.get("kind") == "antigravity" else {}
    if not ag and desk is not None:
        rec = up.read_coordinator(desk)
        session = rec.get("session") if rec.get("coordinator_kind") == "antigravity" else None
        ag = _antigravity_compaction_status(desk, session)
    if "context_live" in ag:
        if problem := ag.get("context_problem"):
            return f"coordinator's compaction (Antigravity): the next start will be refused. {problem}"
        live = ag["context_live"]
        source = "running Antigravity ACP host" if live else "Antigravity ACP policy for the next start"
        limits = ag["context"].copy()
        if any(type(limits.get(key)) is not int or limits[key] < 0 for _, key in ANTIGRAVITY_LIMITS):
            return f"coordinator's compaction ({source}): live limits unavailable"
        explicit = s.get("coordinator_compact")
        if not live and isinstance(explicit, dict):
            thresholds = compact_settings(s)
            for desk_key, policy_key in (("idle_at", "idle_compact_tokens"), ("working_at", "working_compact_tokens")):
                if desk_key in explicit:
                    limits[policy_key] = min(thresholds[desk_key], limits[policy_key])
        summary = [f"{label} at {limits[key]:,} tokens" if limits[key] else f"{label} disabled"
                   for label, key in ANTIGRAVITY_LIMITS]
        return f"coordinator's compaction ({source}): " + "; ".join(summary)
    if not st:
        return ""
    notify_session = st.get("kind") == "notify"
    if notify_session and not st.get("mod"):
        return ""
    v = compact_settings(s)
    idle, working = (f"{WORDS[k][0]} {v[k]:,} {WORDS[k][1]}" for k in WORDS)
    line = f"coordinator's compaction, the desk's settings: {idle} (the mod reads it)"
    if notify_session:
        return line
    return f"{line}; {working} (hansa passes it as --autocompact at a start: a change waits for the next start)"


def _login(p: dict):
    """A subscription's login as written (register.js: oneLogin): its config_dir, '' for the default one; None when it
    is not one of its kind. Two are compared by login_key."""
    c = p.get("config_dir", "")
    return c if isinstance(c, str) else None


def page_coordinator(s: dict) -> dict:
    """The page's coordinator provider (None when it is not a string), model (its provider's when the page left it
    blank; '' for none) and effort ('' for none), in the settings s, as reach and launch_plan read them; own: the
    provider's entry ({} for none); given: the page's own model, before its provider's fills a blank one."""
    co = s.get("coordinator") if isinstance(s.get("coordinator"), dict) else {}
    provider = co.get("provider") if isinstance(co.get("provider"), str) else None
    own = provider_entry(s, provider) if provider is not None else None
    own = own if isinstance(own, dict) else {}
    return {"provider": provider, "model": co.get("model") or own.get("model") or "", "effort": co.get("effort") or "",
            "own": own, "given": co.get("model")}


def login_key(config_dir: str, home: str | None) -> str:
    """The folder of a Claude Code login, as hansa tells two logins apart (launch_plan, reach; register.js: loginKey,
    which does the same): config_dir, or ~/.claude for '' (desk.claude_home), with a leading ~ put as home (None: left
    as ~), and ., .. and repeated or trailing /s taken out by the words alone. Never the file system's answer: the mod
    has none of its own, so a symbolic link is another folder in all of them."""
    c = config_dir or "~/.claude"
    if home and (c == "~" or c.startswith("~/")):
        c = home + "/" + c[1:]
    parts = []
    for x in c.split("/"):
        if x in ("", "."):
            continue
        if x == ".." and parts and parts[-1] != "..":
            parts.pop()
        elif x != ".." or not c.startswith("/"):  # above / is / itself
            parts.append(x)
    return ("/" if c.startswith("/") else "") + "/".join(parts)


def login_home() -> str:
    """The home folder a leading ~ in a login stands for: this process's, as Claude Code's (HOME, else the account's);
    the one hansa hands the mod (started_env's home)."""
    return os.path.expanduser("~")


def launch_plan(desk: Desk, words: list, config_dir: str = "") -> dict:
    """What hansa up's launcher (cli.cmd_notify_launch) takes from the page's coordinator settings for a session it
    starts from a recorded command, by hansa coordinator's rule: hansa's words (words: inserted), put ahead of the
    recorded words, so a --model or --effort of their own still wins (Claude Code takes the last one given): the
    page's --effort when it holds a level, and its --model only when its provider is a subscription on the session's
    own login (config_dir: the session's CLAUDE_CONFIG_DIR, '' for the default ~/.claude), each only where the
    recorded words (before --) name none; provider: the subscription on that login the mod is told the session runs
    on (the page's when it is one, else the first such; '' for none: then the mod sends no model); started: the
    provider, model and effort the session starts with ('' each for none); page: what the page holds now
    (PAGE_AT_START's provider, model and effort). Never raises: settings it cannot read add nothing."""
    out = {"inserted": [], "provider": "", "page": {},
           "started": {"provider": "", "model": given_model(words), "effort": given_effort(words)}}
    try:
        s = desk.settings()
        page = page_coordinator(s)
        own_words = words[:words.index("--")] if "--" in words else words
        home = login_home()
        login = login_key(config_dir, home)

        def on_login(name) -> bool:
            p = provider_entry(s, name) if isinstance(name, str) and NAME.match(name) else None
            return (isinstance(p, dict) and p.get("kind") == "subscription" and _login(p) is not None
                    and login_key(_login(p), home) == login)
        names = [n for n in (s.get("providers") if isinstance(s.get("providers"), dict) else {}) if isinstance(n, str)]
        provider = page["provider"] if on_login(page["provider"]) else next((n for n in names if on_login(n)), "")
        inserted = []
        if provider and provider == page["provider"] and model_name_ok(page["model"]) and \
                (not page["given"] or model_name_ok(page["given"])) and not given_model(own_words):
            inserted += ["--model", page["model"]]
        if page["effort"] in EFFORTS[1:] and not given_effort(own_words):
            inserted += ["--effort", page["effort"]]
        return {"inserted": inserted, "provider": provider,
                "page": {"provider": page["provider"], "model": page["model"], "effort": page["effort"]},
                "started": {"provider": provider, "model": given_model(inserted + own_words),
                            "effort": given_effort(inserted + own_words)}}
    except Exception:  # noqa: BLE001 - the session starts on its recorded words alone
        return out


def reach(s: dict, st: dict | None, *, before: dict | None = None) -> dict:
    """When the page's coordinator settings in s reach the coordinator's session st (status()), as the mod decides it
    at each turn (hooks/register.js: wanted), from what start.json recorded: hansa cannot see what the mod sent.
    session: 'mod' (hansa coordinator started it with the mod and recorded what the page held then), 'start' (hansa
    coordinator started it without the mod, or its record does not hold what the page held), 'launched' (hansa up's
    launcher started it from its recorded command with the mod and recorded what the page held then: as 'mod', but
    the working threshold does not reach it, and a provider on another endpoint or login reaches it only once hansa
    coordinator starts it), 'launched_no_page' (hansa up's launcher started it with the mod but handed the mod none of
    the page's values: an older launcher, or the page then held a coordinator model or effort hansa does not accept;
    the mod sends nothing until hansa up starts it again with values hansa accepts), 'recorded' (a session recorded
    with hansa notify on that hansa up's launcher did not start with the mod: the page's coordinator model, provider,
    effort and working threshold do not reach it while it runs), 'antigravity' (ACP) or 'none' (no start recorded).
    For 'mod' and 'launched', model and effort: 'turn' (the mod
    sends the page's from the session's next turn), 'same' (the page holds what it held at the start: the mod sends
    nothing, so the session is on what it started with) or 'start' (a provider on another endpoint or login, a cleared
    effort, or a value the mod would not send: it waits for the next start). For 'antigravity', 'turn' also covers
    applying while idle, 'same' compares with live values when available, and 'start' covers a provider switch,
    a cleared effort with no default, an invalid value, or no running coordinator. When comparing a save with
    'before', a cleared effort is 'unchanged' if the host sees the same resolved coordinator settings.
    Other sessions get None for both fields.
    provider, model (its provider's when the page left it
    blank) and effort: the page's now; at_start: what the page held at the start, started: what the session started
    with, each {provider, model, effort} or None."""
    page = page_coordinator(s)
    provider, model, effort, own = page["provider"], page["model"], page["effort"], page["own"]
    out = {"session": "none", "model": None, "effort": None, "provider": provider, "page_model": model,
           "page_effort": effort, "at_start": None, "started": None}
    if not st:
        return out
    at = {k: st.get(f"page_{k}") for k in STARTED_WITH}
    whole = bool(at["provider"]) and bool(at["model"]) and at["effort"] is not None
    started = {k: st.get(k) for k in STARTED_WITH}
    if st.get("kind") == "antigravity":
        from .acp_host.runtime import desk_coordinator_spec
        from .coord_antigravity import map_effort

        running = bool(st.get("started") and st.get("running", True))
        out.update(session="antigravity", model="start", effort="start", running=running,
                   at_start=at if whole else None,
                   started=started if all(isinstance(v, str) for v in started.values()) else None)
        if not running or not started["provider"]:
            return out
        if provider != started["provider"]:
            out["model_why"] = "provider"
            return out
        if model_name_ok(model):
            current_model = st.get("live_model") or at["model"] or started["model"]
            out["model"] = "same" if model == current_model else "turn"
        else:
            out["model_why"] = "value"
        spec = desk_coordinator_spec(s)
        if spec is not None and (level := spec[2]):
            if (not effort and before is not None and spec == desk_coordinator_spec(before)
                    and page_coordinator(before)["effort"]):
                out["effort"] = "unchanged"
            else:
                current_effort = st.get("live_effort")
                if current_effort is None:
                    current_effort = at["effort"] if at["effort"] is not None else started["effort"]
                out["effort"] = "same" if level == map_effort(current_effort or "") else "turn"
        return out
    if st.get("kind") == "notify":
        # hansa up's launcher started it with the mod and handed over what the page held then: as hansa coordinator's
        if not st.get("mod"):
            return {**out, "session": "recorded"}  # without the mod: nothing is sent
        if not whole:  # the mod, but none of the page's values from its launcher: the mod sends nothing
            return {**out, "session": "launched_no_page"}
    out["started"] = started if all(isinstance(v, str) for v in started.values()) else None
    if st.get("kind") != "notify" and (st.get("loaded") is not True or not whole):
        return {**out, "session": "start"}  # without what the page held, the mod sends nothing
    out.update(session="launched" if st.get("kind") == "notify" else "mod", at_start=at)
    out["effort"] = "same" if effort == at["effort"] else "turn" if effort in EFFORTS[1:] else "start"
    session = started["provider"]
    sendable = (isinstance(provider, str) and bool(NAME.match(provider)) and own.get("kind") in ("subscription", "compatible")
                and model_name_ok(model) and (not page["given"] or model_name_ok(page["given"])))
    if (provider, model) == (at["provider"], at["model"]):
        out["model"] = "same"
    elif sendable and isinstance(session, str) and session and (provider == session or _one_login(s, session, provider)):
        out["model"] = "turn"
    else:
        out["model"] = "start"
        out["model_why"] = "login" if sendable else "value"
    return out


def _one_login(s: dict, a: str, b: str) -> bool:
    """Whether two providers are subscriptions on the same login (register.js: oneLogin): the same login_key, with
    this process's home."""
    p, q = provider_entry(s, a), provider_entry(s, b)
    home = login_home()
    return (isinstance(p, dict) and isinstance(q, dict) and p.get("kind") == q.get("kind") == "subscription"
            and _login(p) is not None and _login(q) is not None
            and login_key(_login(p), home) == login_key(_login(q), home))


def _said(provider, model, effort) -> str:
    return f"{model or 'its default model'} on {provider or 'no provider'}, effort {effort or 'none'}"


def page_line(s: dict, st: dict | None) -> str:
    """hansa status's and hansa explain's line on when the page's coordinator model and effort reach the coordinator's
    session (reach), and whether they differ from what the page held at its start; never what the mod sent."""
    if st and st.get("kind") == "antigravity":
        return ("Changes to the Antigravity coordinator's resolved model and effort on the same provider apply when idle or from "
                "the next turn. Use /model and /effort in the TUI to switch immediately. Switching providers or "
                "clearing effort with no default applies at the next start. Clearing an override applies the provider "
                "or model default between turns if the resolved settings change. When the resolved model and effort "
                "stay the same, the session keeps its current effort, including a manual /effort choice.")
    r = reach(s, st)
    if r["session"] == "none":
        return ("the page's coordinator model, provider and effort: no start of the coordinator's session is "
                "recorded, so they apply when it is started with hansa coordinator.")
    if r["session"] == "recorded":
        return ("the page's coordinator model, provider and effort and its compaction while working do not reach the "
                "coordinator's session: it was started outside hansa coordinator, from a recorded command, and hansa "
                "up's launcher did not start it with the coordinator's mod. The model and effort reach it once hansa up "
                f"starts it again (Claude Code {'.'.join(map(str, MOD_NEEDS))} or later) or hansa coordinator starts "
                "it; the compaction while working, once hansa coordinator starts it.")
    if r["session"] == "launched_no_page":
        return ("the page's coordinator model, provider and effort and its compaction while working do not reach the "
                "coordinator's session while it runs: hansa up's launcher started it from a recorded command with the "
                "coordinator's mod, but handed the mod none of the page's coordinator values (an older hansa's "
                "launcher, or the page then held a coordinator model or effort hansa does not accept), so the mod "
                "sends none of the page's changes. The model and effort reach it once hansa up starts it again while "
                f"the page holds values hansa accepts (Claude Code {'.'.join(map(str, MOD_NEEDS))} or later) or hansa "
                "coordinator starts it; the compaction while working, once hansa coordinator starts it.")
    now_ = _said(r["provider"], r["page_model"], r["page_effort"])
    if r["session"] == "start":
        why = ("hansa did not load the coordinator's mod at its start" if st.get("loaded") is not True
               else "the start's record does not hold what the page held then")
        return f"the page's coordinator settings ({now_}) apply at the coordinator's next start: {why}."
    at, started = r["at_start"], r["started"] or {}
    launched = r["session"] == "launched"  # hansa up's launcher started it: its provider is a subscription on its login
    was = _said(at["provider"], at["model"], at["effort"])
    began = started.get("provider") or ("its own login" if launched else "")
    on = (f"; the session started on {_said(began, started.get('model'), started.get('effort'))}"
          if r["started"] and (started.get("model"), started.get("effort")) != (at["model"], at["effort"]) else "")
    if r["model"] == r["effort"] == "same":
        return (f"the page's coordinator settings are as at the session's start ({was}): the mod sends nothing"
                f"{on}.")
    parts = []
    if r["model"] == "turn":
        parts.append(f"its model {r['page_model']} applies from the session's next turn")
    elif r["model"] == "start" and r.get("model_why") == "login" and launched:
        # hansa up's launcher gives the page's model only on the session's own login, at a restart too
        parts.append(f"its provider {r['provider']} and model {r['page_model']} apply once hansa coordinator starts "
                     f"the session on {r['provider']} ({r['provider']} is another endpoint or login than the "
                     "session's own, which it got at its start)")
    elif r["model"] == "start" and r.get("model_why") == "login":
        parts.append(f"its provider {r['provider']} and model {r['page_model']} wait for the coordinator's next start "
                     f"({r['provider']} is another endpoint or login than {started.get('provider') or 'the session'}'s, "
                     "which the session got at its start)")
    elif r["model"] == "start" and launched:
        parts.append("its provider and model apply once hansa coordinator starts the session (the mod would not send "
                     "them)")
    elif r["model"] == "start":
        parts.append("its provider and model wait for the coordinator's next start (the mod would not send them)")
    if r["effort"] == "turn":
        parts.append(f"its effort {r['page_effort']} applies from the session's next turn")
    elif r["effort"] == "start":
        parts.append("its effort, cleared, waits for the coordinator's next start")
    if r["model"] == "same":
        parts.append("its model is as at the start")
    if r["effort"] == "same":
        parts.append("its effort is as at the start")
    line = ("The status line under the session's prompt shows the model and effort each request went out with."
            if "turn" in (r["model"], r["effort"]) else "")
    return (f"the page's coordinator settings changed since the session's start (then {was}; now {now_}): "
            f"{'; '.join(parts)}{on}. {line}").rstrip()


# -- the status line: the summary hansa serve keeps, and what a start hands the mod ------------------------------------
def summary_path(desk: Desk) -> Path:
    """Where hansa serve keeps the line's summary: in the desk's folder, outside .hansa/ and secrets/, which the
    coordinator's session is denied Read on, so the mod reads it whether or not its $.fs is held to those rules."""
    return desk.root / SUMMARY


def _count(x) -> int:
    return x if isinstance(x, int) and not isinstance(x, bool) and x >= 0 else 0


def summary(desk: Desk, s: dict | None = None, tasks: list | None = None, releases: list | None = None,
            t: float | None = None) -> dict:
    """What hansa status shows, in counts and short words, for the mod's line: never a release's code, a key, the
    page's token, a push address, or a task's title or text. at: when it was written (seconds). s, tasks, releases:
    as the caller read them already (hansa serve's round)."""
    from . import alert, alert_push, cost, disk, memory, notify, release, views
    t = time.time() if t is None else t
    s = desk.settings() if s is None else s
    tasks = desk.tasks() if tasks is None else tasks
    day = t - 86400  # the last 24 h, as hansa status counts them
    since = []  # when each session's stretch of turns ending in API errors began (alert.coordinator_lines)
    for r in notify.live_records(desk):
        holds = r.get("coordinator") if isinstance(r.get("coordinator"), dict) else {}
        turn = holds.get("turn") if isinstance(holds.get("turn"), dict) else {}
        if _number(turn.get("since")) and turn["since"] > 0:
            since.append(turn["since"])
    failed = []  # the channels whose last push failed, by service: never the address
    for e in alert_push.enabled(desk, s):
        last = alert_push.last_result(desk, e["id"]) or {}
        if last.get("ok") is False and isinstance(e.get("service"), str):
            failed.append(e["service"])
    rec = alert._last(desk)  # the alert command's last failed run, unless a later one went out
    f, ok = rec.get("failed"), rec.get("last") if isinstance(rec.get("last"), dict) else {}
    if alert.command(s) and isinstance(f, dict) and not (ok.get("ok") and (ok.get("at") or 0) > (f.get("at") or 0)):
        failed.append("command")
    rows = cost.worker_rows(desk, day, s, tasks)
    rs = release.releases(desk) if releases is None else releases
    # what runs that is not a task (release.at_work), in short words: never a command, a commit or a title
    work = [{"kind": w["kind"], "id": w["id"] if _count(w["id"]) else None, "lane": _escaped(str(w["lane"] or ""))[:20]}
            for w in release.at_work(desk, s, rs)]
    return {"at": t, "desk": _escaped(alert.desk_name(desk))[:80],
            "language": "zh" if s.get("alert_language") == "zh" else "en",
            "page": views.page_address(*views.web_address(desk)),
            "paused": bool(desk.paused()), "disk_low": bool(disk.held(desk)), "memory_low": bool(memory.held(desk)),
            "api_errors_since": min(since) if since else None,
            "push_failed": sorted({_escaped(x)[:20] for x in failed}),
            "no_channel": not alert.configured(desk, s),
            "releases": sum(r.get("state") == "waiting" for r in rs),
            "todos": sum(not a.get("closed") for a in desk.asks()),
            "running": sum(m["state"] in STARTED for m in tasks),
            "at_work": work,
            "queued": sum(m["state"] == "queued" for m in tasks),
            "review": sum(map(awaiting_review, tasks)),
            "failed_24h": sum(m["state"] == "failed" and _number(m.get("finished")) and m["finished"] >= day
                              for m in tasks),
            "usd_24h": int(round(sum(r["usd"] for r in rows if r["usd"] is not None)))}


def write_summary(desk: Desk, s: dict | None = None, tasks: list | None = None, releases: list | None = None) -> None:
    """hansa serve, at each round: the line's summary, replaced whole."""
    write_json(summary_path(desk), summary(desk, s, tasks, releases))


def given_effort(words: list) -> str:
    """The effort a command line gives claude (--effort X, --effort=X); '' for none."""
    out = ""
    for i, w in enumerate(words):
        if w == "--effort" and i + 1 < len(words):
            out = words[i + 1]
        elif w.startswith("--effort="):
            out = w.partition("=")[2]
    return out


def given_model(words: list) -> str:
    """The model a command line gives claude (--model X, --model=X), the last one given; '' for none."""
    out = ""
    for i, w in enumerate(words):
        if w == "--model" and i + 1 < len(words):
            out = words[i + 1]
        elif w.startswith("--model="):
            out = w.partition("=")[2]
    return out


def started_env(provider: str, model: str, page: dict | None = None, home: str | None = None) -> dict:
    """What hansa coordinator (and hansa up's launcher, from launch_plan) hands the mod, beside HANSA_MOD_SETTINGS, of
    what the session started with: the coordinator provider's name (the launcher's: a subscription on the session's
    login) and the model (the last --model of the command line; the effort it started with is
    line_env's HANSA_MOD_EFFORT); and page, what the page held for the coordinator then (PAGE_AT_START: its provider,
    model and effort, before the caller's own --model and --effort). The mod sends the page's coordinator model or
    effort on the main loop's requests, from the next turn on, only once the page differs from what it held then
    (hooks/register.js says when exactly), so the caller's own words hold until the page changes. What is not of its
    kind is not handed over: without the provider, or without all of what the page held, the mod sends nothing.
    home: the session's home folder (login_home), which a leading ~ in a login stands for, so that the mod tells two
    logins apart as hansa does (login_key: it has no file system of its own to ask); a full path, else none."""
    page = page or {}
    held = {"HANSA_MOD_PAGE_PROVIDER": page.get("provider"), "HANSA_MOD_PAGE_MODEL": page.get("model"),
            "HANSA_MOD_PAGE_EFFORT": page.get("effort")}
    # a provider and a model (never blank: a blank model on the page is its provider's), and a level or '' for none
    whole = _started("provider", page.get("provider")) not in (None, "") and \
        _started("model", page.get("model")) not in (None, "") and _started("effort", page.get("effort")) is not None
    return {**({"HANSA_MOD_PROVIDER": provider} if isinstance(provider, str) and NAME.match(provider) else {}),
            **({"HANSA_MOD_MODEL": model} if model_name_ok(model) else {}),
            **(held if whole else {}),
            **({"HANSA_MOD_HOME": home} if isinstance(home, str) and home.startswith("/") else {})}


def line_env(desk: Desk, effort: str, language, only: bool = False) -> dict:
    """What a start hands the mod for its line, in the environment: the summary's path, the desk's name and the
    alert language (the desk's settings', read by the desk's owner) until the summary has them, the effort the start
    gave; only, the launcher's start: no daily clear and no helper guard (its caller hands the settings file, and
    started_env for the page's model and effort)."""
    from . import alert
    return {"HANSA_MOD_SUMMARY": str(summary_path(desk)), "HANSA_MOD_DESK": alert.desk_name(desk),
            "HANSA_MOD_LANGUAGE": "zh" if language == "zh" else "en", "HANSA_MOD_EFFORT": effort,
            **({"HANSA_MOD_LINE_ONLY": "1"} if only else {})}
