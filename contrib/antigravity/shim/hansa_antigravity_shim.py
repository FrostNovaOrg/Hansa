#!/usr/bin/env python3
"""A stand-in for `claude` that runs Google's Antigravity command-line agent (`agy`) as a hansa worker: hansa's
optional Antigravity adapter, shaped as the Codex adapter (contrib/codex) is.

hansa starts bin/claude-or-agy, which runs this, in claude's place, with claude's command line, and with
HANSA_ANTIGRAVITY_RUN=1 and the provider's settings in the environment. A worker run (-p, --output-format json,
--session-id) runs `agy` in srt, with the sandbox hansa gave the worker in --settings, and answers on stdout in the
shape hansa reads from `claude -p --output-format json`. Without the switch, a call is the real claude's: this
process execs it, with the same arguments, stdin and environment.

Not built yet (later tasks): stopping a run (signals, a watchdog, --max-turns, which is read and kept), telling
agy's errors apart for hansa (usage limit, lost sign-in, unknown model), and the provider check.

Python 3.9, standard library only. It imports neither hansa nor the Codex adapter: the code it shares with the
Codex shim is copied here.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

RUN_SETTING = "HANSA_ANTIGRAVITY_RUN"  # exactly "1": hansa selected this adapter and supplied the provider's settings
BIN_SETTING = "HANSA_ANTIGRAVITY_BIN"  # the path of agy
HOME_SETTING = "HANSA_ANTIGRAVITY_HOME"  # the workers' home: agy's HOME, which keeps its sign-in
SRT_SETTING = "HANSA_ANTIGRAVITY_SRT"  # the path of srt
READ_POLICY = "HANSA_ANTIGRAVITY_READ_POLICY"  # JSON, as HANSA_CODEX_READ_POLICY: home, denied, check_denied
# What the sandbox lets through besides the lane's list (measured, agy 1.5.14): the first two on every run, the
# third when the hourly token is refreshed
AGY_HOSTS = ("daily-cloudcode-pa.googleapis.com", "www.googleapis.com", "oauth2.googleapis.com")
# Of the workers' home, all a run may write (measured): agy's own state, its application support and caches.
# Nothing else there: a run must not leave shell startup files, a GEMINI.md or agent files for the next run.
HOME_WRITE = (".gemini/antigravity-cli", "Library/Application Support/antigravity", "Library/Caches")
# Certificates for agy's TLS checks: without SSL_CERT_FILE they fail inside srt (measured, macOS)
DEFAULT_CA_FILE = "/etc/ssl/cert.pem"
PRINT_TIMEOUT = "86400s"  # agy's own limit on a run; hansa's ceilings stop it sooner
DEFAULT_MAX_TURNS = 300  # hansa always gives --max-turns; its own default
MAX_REPORT_CHARS = 40_000 - 1  # hansa/views.py's REPORT_CHARS includes the final newline
POLL = 0.2  # seconds between looks at agy's output, while it writes nothing new
ERROR_PREFIX = "Antigravity: "  # an error answer's result, before agy's own words
SHIM = "hansa-antigravity-shim: "  # an error answer's result for the adapter's own refusals
# The project folders at the top of the worktree a run may not write, whole, as in the Codex shim
PROJECT_CONFIG_DIRS = (".claude", ".codex", ".agents")
NESTED_CONFIG = (*PROJECT_CONFIG_DIRS,
                 ".claude/settings.json", ".claude/settings.local.json", ".claude/hooks", ".claude/skills")
# hansa's worker deny list in git's folders (run.py: GIT_COMMON_DENY, GIT_OWN_DENY, GIT_OPS); the tests hold
# these to hansa's own
GIT_COMMON_DENY = ("objects", "refs", "packed-refs", "HEAD", "config", "hooks", "info", "logs", "config.worktree")
GIT_OPS = ("MERGE_HEAD", "MERGE_MODE", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")
GIT_OWN_DENY = ("HEAD", "logs", "commondir", "gitdir", "config.worktree", *GIT_OPS)
ZSH_PREFIX = "TMPPREFIX"  # zsh's here-documents go under it, not TMPDIR (see the Codex shim)
# What reaches agy from hansa's environment, each by its name (agy's commands inherit agy's whole environment,
# measured): the system's basics, the run's temporary folder, git's identity, and hansa's for commands (the task,
# the run, the Codex shim's COMMAND_VARS). Nothing else: no ANTHROPIC_*, CLAUDE_*, HANSA_ANTIGRAVITY_* or other
# HANSA_ setting, no GIT_ASKPASS or GIT_CONFIG_* (which may carry a credential or a command).
PASSED_VARS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "USER", "LOGNAME", "SHELL", "TERM", "TZ",
               "TMPDIR", "SSL_CERT_FILE")
COMMAND_VARS = ("HANSA_PICTURES_DIR", "HANSA_BENCH_DIR", "HANSA_BENCH_EPOCH")  # as the Codex shim's
HANSA_VARS = ("HANSA_TASK", "HANSA_RUN", *COMMAND_VARS)
GIT_ID_VARS = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
               "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE")

# Run inside srt: the lane's env and sandbox prelude (hansa's CLAUDE_ENV_FILE, copied where the sandbox can read
# it), then agy, with HOME set after whatever the lane's env said.
INNER = ('hansa_agy_f=$1; hansa_agy_h=$2; shift 2; '
         'if [ -n "$hansa_agy_f" ]; then . "$hansa_agy_f"; rm -f "$hansa_agy_f"; fi; '
         'HOME=$hansa_agy_h; AGY_CLI_DISABLE_AUTO_UPDATE=true; export HOME AGY_CLI_DISABLE_AUTO_UPDATE; '
         'unset hansa_agy_f hansa_agy_h; exec "$@"')


# ---- the call (from the Codex shim: parse, call_kind, real_claude) ---------------------------------------

VALUE_OPTS = {"--session-id", "--resume", "-r", "--max-turns", "--model", "--append-system-prompt", "--effort",
              "--settings", "--setting-sources", "--permission-mode", "--output-format", "--input-format",
              "--system-prompt", "--fallback-model", "--tools"}


def parse(argv: list) -> dict:
    """What this shim reads of claude's arguments. Variadic lists (--allowedTools, say) hold rules, never these."""
    out, i = {"print": False}, 0
    while i < len(argv):
        a = argv[i]
        name, eq, val = a.partition("=")
        if a in ("-p", "--print"):
            out["print"] = True
        elif eq and name in VALUE_OPTS and name.startswith("--"):
            out[name] = val
        elif a in VALUE_OPTS and i + 1 < len(argv):
            out[a] = argv[i + 1]
            i += 1
        elif a in ("--resume", "-r", "--continue", "-c"):
            out["--resume"] = ""
        i += 1
    if "-r" in out:
        out["--resume"] = out.pop("-r")
    return out


def call_kind(argv: list, env) -> str:
    """"run" (a worker run on the Antigravity provider), "check" (hansa's provider check on it: no session id),
    "resume", "pass" (the real claude's: no HANSA_ANTIGRAVITY_RUN=1), or "invalid" (selected, but neither a run
    nor a check)."""
    if env.get(RUN_SETTING) != "1":
        return "pass"
    a = parse(argv)
    if "--resume" in a:
        return "resume"
    if a["print"] and a.get("--output-format") == "json":
        return "run" if a.get("--session-id") else "check"
    return "invalid"


def real_claude(env: dict) -> str:
    """The real claude: HANSA_REAL_CLAUDE, else the first claude on PATH that is not this shim, else
    ~/.local/bin/claude."""
    me = {os.path.realpath(__file__), os.path.realpath(Path(__file__).resolve().parent.parent / "bin" / "claude-or-agy")}
    path = env.get("PATH", "").split(os.pathsep)
    for c in [env.get("HANSA_REAL_CLAUDE"), *(os.path.join(d, "claude") for d in path if d),
              os.path.expanduser("~/.local/bin/claude")]:
        if c and os.path.isfile(c) and os.access(c, os.X_OK) and os.path.realpath(c) not in me:
            return c
    raise SystemExit("hansa-antigravity-shim: the real claude was not found; set HANSA_REAL_CLAUDE")


# ---- the sandbox (from the Codex shim: both, under, git_folders, git_required, config_deny, own_git_write) ------

def both(paths) -> list:
    """Each path as given and with links resolved (/tmp is /private/tmp on macOS), once (hansa's full_paths)."""
    return list(dict.fromkeys(x for p in paths if p for x in (str(p), os.path.realpath(str(p)))))


def under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def git_folders(wt: str):
    """(the worktree's .git, its own git folder, the repository's common one), read as files; (None, None, None)
    without a .git, the folders None when it leads nowhere readable. A main checkout's own folder is the common
    one."""
    dot = os.path.join(wt, ".git")
    if os.path.isdir(dot):
        return dot, dot, dot
    try:
        text = Path(dot).read_text(encoding="utf-8").strip()
    except OSError:
        return None, None, None
    if not text.startswith("gitdir:"):
        return dot, None, None
    own = os.path.normpath(os.path.join(wt, text[len("gitdir:"):].strip()))
    try:
        common = os.path.join(own, Path(own, "commondir").read_text(encoding="utf-8").strip())
    except OSError:
        return dot, None, None
    return dot, own, os.path.normpath(common)


def glob_regex(pattern: str):
    """A denyWrite glob as srt's macOS sandbox reads it (see the Codex shim)."""
    out = re.sub(r"[.^$+{}()|\\]", lambda m: "\\" + m.group(0), pattern)
    out = re.sub(r"\[([^\]]*?)$", r"\\[\1", out)
    out = out.replace("**/", "\0S").replace("**", "\0G").replace("*", "[^/]*").replace("?", "[^/]")
    return re.compile("^" + out.replace("\0S", "(.*/)?").replace("\0G", ".*") + "(/.*)?$", re.I)


def denied(path: str, deny_write: list) -> bool:
    """Whether `path`, as given or with links resolved, is at or under a deny_write entry (globs on macOS only)."""
    spellings = both([path])
    for d in deny_write:
        if any(c in d for c in "*?["):
            if not sys.platform.startswith("linux") and any(glob_regex(d).match(s) for s in spellings):
                return True
        elif any(under(s, d) for s in spellings):
            return True
    return False


def git_required(wt: str):
    """What in git's folders hansa's worker settings deny for the worktree `wt`, as (named, others); a str: why it
    cannot be told. As the Codex shim's."""
    dot, own, common = git_folders(wt)
    if dot is None:
        return f"the worktree {wt} has no .git"
    if common is None:
        return f"the git folder the worktree's {dot} leads to could not be read"
    linked = os.path.realpath(own) != os.path.realpath(common)
    named = [dot, *(os.path.join(common, n) for n in GIT_COMMON_DENY)]
    others = []
    linux = sys.platform.startswith("linux")
    if linked:
        named += [os.path.join(own, n) for n in GIT_OWN_DENY
                  if not (linux and n in GIT_OPS and not os.path.lexists(os.path.join(own, n)))]
        for folder, keep in ((common, "worktrees"), (os.path.join(common, "worktrees"), os.path.basename(own))):
            try:
                others += [os.path.join(folder, n) for n in sorted(os.listdir(folder)) if n != keep]
            except OSError:
                pass
    return named, [x for x in dict.fromkeys(others) if x not in named]


def config_deny(wt: str) -> list:
    """srt's denyWrite for the project folders: PROJECT_CONFIG_DIRS at the top, NESTED_CONFIG below it (macOS
    globs; Linux keeps only the fixed entries)."""
    return both([os.path.join(wt, d) for d in PROJECT_CONFIG_DIRS]) + [
        f"{w}/**/{n}" for w in both([wt]) for n in NESTED_CONFIG]


def own_git_write(wt: str) -> list:
    """A linked worktree's own git folder (its index), as the Codex shim opens it; [] otherwise."""
    dot, own, common = git_folders(wt)
    if own is None or common is None:
        return []
    if os.path.dirname(os.path.realpath(own)) != os.path.join(os.path.realpath(common), "worktrees"):
        return []
    if any(c in p for p in both([own]) for c in "*?[]"):
        return []
    return [own]


def home_read_open(deny_read, home: str):
    """(denyRead without the entries that are the workers' home or inside it, those entries), as the Codex shim
    leaves its home readable. An entry above the home stays (paths_problem refuses it)."""
    homes = both([home])
    kept, left = [], []
    for d in deny_read or []:
        inside = bool(d) and any(under(x, h) for x in both([str(d)]) for h in homes)
        (left if inside else kept).append(d)
    return kept, left


def home_link_problem(home: str) -> str:
    """Why the folders of the workers' home a run may write are not plain folders: any of HOME_WRITE, or a folder
    between it and the home, that is a symbolic link (looked at with lstat, never resolved). srt would grant the
    link's target, and a run that put a link there would open more to the next. A missing folder is no link: the
    shim makes it. '' when there is none. The home itself may be reached through links above it."""
    for n in HOME_WRITE:
        p = home
        for part in n.split("/"):
            p = os.path.join(p, part)
            if os.path.islink(p):
                return f"{p} is a symbolic link; it must be a real folder (remove the link)"
    return ""


def home_writes(home: str) -> list:
    """The folders of the workers' home a run may write (HOME_WRITE), as given and with links resolved."""
    return both([os.path.join(home, n) for n in HOME_WRITE])


def absolute(path: str, account_home: str) -> str:
    """`path` with a leading ~ spelled out from the account's home: srt expands ~ from $HOME, which agy's run
    changes (measured). '' for a path that stays relative."""
    p = str(path)
    if p == "~" or p.startswith("~/"):
        p = account_home.rstrip("/") + p[1:] if account_home else p
    return p if p.startswith("/") else ""


def srt_settings(box: dict, wt: str, tmp: str, home: str, account_home: str = "", denied_by_policy=()) -> dict:
    """srt's settings for the run, from the sandbox hansa gave Claude Code in --settings, every path absolute:
    writes in the worktree, its own git folder, the run's temporary folder, the lane's write list and HOME_WRITE in
    the workers' home (nothing else there); git's data and the project folders never written; the no-read list
    (the box's and the read policy's) never read, but for the workers' home; the lane's network list and
    AGY_HOSTS; allowLocalBinding as the box has it; a pty for agy's commands. Raises ValueError for a path that
    cannot be made absolute."""
    sb = box.get("sandbox") or {}
    fs, net = sb.get("filesystem") or {}, sb.get("network") or {}

    def paths(entries):
        out = []
        for e in entries or []:
            if not e:
                continue
            a = absolute(e, account_home)
            if not a:
                raise ValueError(f"the sandbox path {e!r} is not absolute")
            out.append(a)
        return out
    hosts = list(dict.fromkeys([*(net.get("allowedDomains") or []), *AGY_HOSTS]))
    network = {"allowedDomains": hosts, "deniedDomains": []}  # srt refuses settings without deniedDomains
    if net.get("allowLocalBinding"):
        network["allowLocalBinding"] = True
    deny_read = list(dict.fromkeys([*paths(fs.get("denyRead")), *paths(denied_by_policy)]))
    return {"network": network, "allowPty": True, "filesystem": {
        "allowWrite": list(dict.fromkeys(both([wt, *own_git_write(wt), tmp]) + home_writes(home)
                                         + paths(fs.get("allowWrite")))),
        "denyRead": home_read_open(deny_read, home)[0],
        "allowRead": paths(fs.get("allowRead")),
        "denyWrite": list(dict.fromkeys([*paths(fs.get("denyWrite")), *config_deny(wt)]))}}


def local_binding_problem(box: dict, platform: str = None) -> str:
    """Why agy cannot start in this box: it opens a local port at start (measured: `listen tcp 127.0.0.1:0: bind:
    operation not permitted` without it), which srt on macOS allows only with allowLocalBinding. '' when it can."""
    platform = sys.platform if platform is None else platform
    net = (box.get("sandbox") or {}).get("network") or {}
    if platform != "darwin" or net.get("allowLocalBinding"):
        return ""
    return ("agy must open a local port at start, and this lane's sandbox does not allow it: add `localhost` to "
            "the lane's network list for that. On macOS this lets the lane's commands reach every service on the "
            "machine's loopback, not only agy's own port")


def sandbox_problem(fs: dict, wt: str, tmp: str, home: str, agy: str) -> str:
    """Why srt with these settings is not the boundary hansa means; '' when it is. As the Codex shim: git's data
    and the project folders denied. Then: agy and the workers' home readable, the home outside the worktree and
    every other write grant (so that only HOME_WRITE in it can be written)."""
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return f"Antigravity worker runs require macOS or Linux ({sys.platform})"
    deny_write = [str(x) for x in fs.get("denyWrite") or []]
    if any(c in wt for c in "*?[]"):
        return f"the worktree's path {wt} holds a glob character"
    if any(c in home for c in "*?[]"):
        return f"{HOME_SETTING} ({home}) holds a glob character"
    need = git_required(wt)
    if isinstance(need, str):
        return need
    named, others = need
    for p in named:
        if not any(x in deny_write for x in both([p])):
            return f"the sandbox settings hansa gave do not deny writing {p}"
    for p in others:
        if not denied(p, deny_write):
            return f"the sandbox settings hansa gave do not deny writing {p}"
    for d in config_deny(wt):
        if sys.platform.startswith("linux") and any(c in d for c in "*?["):
            continue
        if d not in deny_write:
            return f"srt's settings do not deny writing {d}"
    homes, opened = both([home]), home_writes(home)
    if "/" in homes:
        return f"{HOME_SETTING} ({home}) is the filesystem root; use a dedicated folder"
    for what, p in ((HOME_SETTING, home), (BIN_SETTING, agy)):
        for d in fs.get("denyRead") or []:
            if any(under(x, y) for x in both([p]) for y in both([d])):
                return f"{what} ({p}) is under {d}, which the sandbox may not read; put it elsewhere"
    for g in fs.get("allowWrite") or []:
        if g in opened:
            continue
        for x in both([g]):
            if any(under(h, x) for h in homes):
                return (f"{HOME_SETTING} ({home}) is in {g}, which the run may write; a run could leave files there "
                        "for the next; use a folder outside it")
            if any(under(x, h) for h in homes) and not any(under(x, o) for o in opened):
                return f"{g}, which the run may write, is in {HOME_SETTING} ({home}); only {', '.join(HOME_WRITE)} may be"
    return ""


def agy_argv(agy: str, model: str, effort: str, log_file: str) -> list:
    """agy's command line: no -p (the task goes on stdin; with -p stdin is ignored, measured)."""
    return [agy, "--output-format", "stream-json", "--dangerously-skip-permissions",
            *(("--model", model) if model else ()), *(("--effort", effort) if effort else ()),
            "--print-timeout", PRINT_TIMEOUT, "--log-file", log_file]


def agy_env(env: dict, home: str, tmp: str, zsh_prefix: str) -> dict:
    """agy's environment, built from nothing: PASSED_VARS, HANSA_VARS and GIT_ID_VARS from hansa's, by name; HOME the workers' home, no auto-update, SSL_CERT_FILE when unset and
    DEFAULT_CA_FILE exists, the run's temporary folder. agy's commands inherit all of it."""
    out = {k: env[k] for k in (*PASSED_VARS, *HANSA_VARS, *GIT_ID_VARS) if k in env}
    out["HOME"] = home
    out["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    out["TMPDIR"] = tmp
    out[ZSH_PREFIX] = zsh_prefix
    if not out.get("SSL_CERT_FILE") and os.path.isfile(DEFAULT_CA_FILE):
        out["SSL_CERT_FILE"] = DEFAULT_CA_FILE
    return out


# ---- what agy said -----------------------------------------------------------------------------------------

def answer(subtype: str, result: str, sid: str, turns: int = 0, model: str = "", usage=None, **extra) -> dict:
    """Claude Code's answer, as the Codex shim builds it."""
    if len(result) > MAX_REPORT_CHARS:
        note = "\n\n[Report truncated.]"
        result = result[:MAX_REPORT_CHARS - len(note)] + note
    u = {model: usage} if usage else {}
    return {"type": "result", "subtype": subtype, "is_error": subtype != "success", "result": result,
            "num_turns": turns, "session_id": sid, "usage": u, "modelUsage": u, "total_cost_usd": 0,
            "permission_denials": [], **extra}


def emit(ans: dict) -> int:
    sys.stdout.write(json.dumps(ans) + "\n")
    sys.stdout.flush()
    return 0 if ans["subtype"] == "success" else 1


def usage_of(u: dict) -> dict:
    """agy's usage as Claude Code's modelUsage. input_tokens includes the cached part (measured); thinking_tokens
    are added to output only when total_tokens shows they are not already inside input + output."""
    def n(k):
        try:
            return max(int(u.get(k) or 0), 0)
        except (TypeError, ValueError):
            return 0
    inp, out, cached, thinking = n("input_tokens"), n("output_tokens"), n("cache_read_tokens"), n("thinking_tokens")
    if thinking and n("total_tokens") - inp - out >= thinking:
        out += thinking
    return {"inputTokens": max(inp - cached, 0), "outputTokens": out, "cacheReadInputTokens": cached,
            "cacheCreationInputTokens": 0}


def error_words(result_ev, stderr: str, other_lines: list) -> str:
    """agy's own words for a failed run: the result event's error, else the AGY_ERROR: line of stderr (its
    short_error, when it is JSON with one), else the last lines of stderr, else the lines of stdout that were not
    JSON. '' when it said nothing."""
    err = (result_ev or {}).get("error")
    if isinstance(err, dict):
        err = err.get("message") or err.get("short_error") or json.dumps(err)
    if err:
        return str(err).strip()
    for line in reversed(stderr.splitlines()):
        if line.startswith("AGY_ERROR:"):
            rest = line[len("AGY_ERROR:"):].strip()
            try:
                said = json.loads(rest)
            except ValueError:
                said = None
            if isinstance(said, dict) and said.get("short_error"):
                return str(said["short_error"]).strip()
            return rest
    lines = [x for x in stderr.splitlines() if x.strip()]
    if lines:
        return "\n".join(lines[-10:])[-4000:].strip()
    return "\n".join(other_lines[-10:])[-4000:].strip()


class Progress:
    """Best-effort progress for hansa, replaced whole while agy's events arrive (the Codex shim's)."""

    def __init__(self, home: str, sid: str):
        self.path = Path(home) / "progress" / f"{sid}.json" if home else None
        self.changed, self.wrote = None, None

    def event(self, replies: int, said: str):
        if self.path is None:
            return
        last = time.time()
        said = said.strip()
        note = said.splitlines()[0] if said else ""
        if self.changed == (replies, note) and last - self.wrote < 10:
            return
        self.changed, self.wrote = (replies, note), last
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=f".{self.path.name}.", delete=False) as f:
                tmp = Path(f.name)
                json.dump({"replies": replies, "last": last, "note": note}, f)
            os.replace(tmp, self.path)
        except (OSError, UnicodeError):
            pass  # progress must never fail a task (a full disk, for example)
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


class Events:
    """What agy's stream-json said so far: one JSON object per line."""

    def __init__(self, progress: Progress):
        self.progress = progress
        self.tools = set()  # the step_index of each tool step seen: the run's replies
        self.texts = {}  # step_index: the text so far of an agent_response step
        self.note = ""
        self.model, self.conversation, self.result, self.init = "", "", None, False
        self.step_usage = []  # each DONE agent_response's usage, for a result without one
        self.other = []  # lines that were not JSON objects

    def line(self, raw: bytes):
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            return
        try:
            ev = json.loads(text)
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            self.other.append(text)
            return
        kind = ev.get("event")
        if kind == "init":
            self.init = True
            init = ev.get("init") if isinstance(ev.get("init"), dict) else {}
            self.model = str(init.get("model") or "")
            self.conversation = str(ev.get("conversation_id") or self.conversation)
        elif kind == "step_update" and isinstance(ev.get("step_update"), dict):
            step = ev["step_update"]
            index = step.get("step_index")
            if step.get("step_type") == "tool":
                if index not in self.tools:
                    self.tools.add(index)
                info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
                name = str(step.get("tool_name") or info.get("name") or "")
                command = params.get("CommandLine")
                if name and step.get("state") == "ACTIVE":
                    self.note = f"{name}: {command}" if command else name
            elif step.get("step_type") == "agent_response":
                if isinstance(step.get("text_delta"), str):
                    self.texts[index] = self.texts.get(index, "") + step["text_delta"]
                    if self.texts[index].strip():
                        self.note = self.texts[index]
                if step.get("state") == "DONE" and isinstance(step.get("usage"), dict):
                    self.step_usage.append(step["usage"])
        elif kind == "result" and isinstance(ev.get("result"), dict):
            self.result = ev["result"]
            self.conversation = str(self.result.get("conversation_id") or self.conversation)
            return
        else:
            return
        self.progress.event(len(self.tools), self.note)

    def usage(self):
        u = (self.result or {}).get("usage")
        if isinstance(u, dict):
            return usage_of(u)
        if self.step_usage:
            keys = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
            return usage_of({k: sum(int(s.get(k) or 0) for s in self.step_usage
                                    if isinstance(s.get(k), (int, float))) for k in keys})
        return None


# ---- the run -----------------------------------------------------------------------------------------------

def run_agy(argv: list, env: dict) -> int:
    with ExitStack() as files:
        return _run_agy(argv, env, files)


def _run_agy(argv: list, env: dict, files: ExitStack) -> int:
    a = parse(argv)
    sid = a["--session-id"]
    model = a.get("--model") or ""
    effort = a.get("--effort") or ""
    try:  # read and kept for the next task, which stops a run at hansa's --max-turns
        max_turns = int(a.get("--max-turns") or DEFAULT_MAX_TURNS)  # noqa: F841
    except ValueError:
        max_turns = DEFAULT_MAX_TURNS  # noqa: F841
    agy = env.get(BIN_SETTING) or ""
    home = env.get(HOME_SETTING) or ""
    if home.startswith("/"):
        home = os.path.normpath(home)  # no .. in srt's settings; links are not resolved
    srt = env.get(SRT_SETTING) or shutil.which("srt", path=env.get("PATH")) or ""

    def failed(why):
        return emit(answer("error_during_execution", SHIM + why, sid, model=model))
    try:
        box = json.loads(a.get("--settings") or "{}")
        if not isinstance(box, dict):
            box = {}
    except ValueError:
        box = {}
    if not (box.get("sandbox") or {}).get("enabled"):
        return failed("no sandbox in the --settings hansa gave; Antigravity runs only in one")
    why = local_binding_problem(box)
    if why:
        return failed(why)
    try:
        policy = json.loads(env.get(READ_POLICY) or "{}")
        account_home = policy.get("home", env.get("HOME") or "")
        principal_denied = policy.get("denied", [])
        if not isinstance(account_home, str) or not isinstance(principal_denied, list) or not all(
                isinstance(p, str) and p.startswith("/") for p in principal_denied):
            raise ValueError("invalid paths")
    except (ValueError, AttributeError, TypeError):
        return failed("invalid read policy from hansa")
    for what, v in ((BIN_SETTING, agy), (HOME_SETTING, home), (f"srt ({SRT_SETTING})", srt)):
        if not v:
            return failed(f"{what} is not set; set it in the provider's settings on the page")
    for what, v in ((BIN_SETTING, agy), (HOME_SETTING, home), (SRT_SETTING, srt)):
        if not v.startswith("/"):
            return failed(f"{what} ({v}) is not an absolute path")
    wt = os.getcwd()
    tmp = os.path.abspath(env.get("TMPDIR") or tempfile.gettempdir())
    try:
        box_srt = srt_settings(box, wt, tmp, home, account_home, principal_denied)
    except ValueError as e:
        return failed(str(e))
    why = home_link_problem(home) or sandbox_problem(box_srt["filesystem"], wt, tmp, home, agy)
    if why:
        return failed(why)
    try:
        for n in HOME_WRITE:
            Path(home, n).mkdir(parents=True, exist_ok=True)
        mine = tempfile.mkdtemp(prefix="agy-", dir=tmp)  # in the run's temporary folder: srt may write it
        files.callback(shutil.rmtree, mine, ignore_errors=True)
    except OSError as e:
        return failed(str(e))
    lane_env = ""
    if env.get("CLAUDE_ENV_FILE"):  # hansa's lane env and prelude, which the sandbox may not read where it is
        try:
            lane_env = os.path.join(mine, "lane-env.sh")
            fd = os.open(lane_env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(Path(env["CLAUDE_ENV_FILE"]).read_bytes())
        except OSError as e:
            return failed(f"the lane's env could not be read: {e}")
    sfile = os.path.join(mine, "srt.json")
    try:
        fd = os.open(sfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(box_srt, out, indent=1)
        # the task: the standing instructions, a blank line, then hansa's stdin (agy has no documented way to
        # append to its system prompt in this mode)
        task = files.enter_context(tempfile.TemporaryFile(dir=mine))
        system = a.get("--append-system-prompt") or ""
        task.write((system + "\n\n").encode("utf-8") if system else b"")
        task.write(sys.stdin.buffer.read())
        task.seek(0)
        jsonl = files.enter_context(tempfile.TemporaryFile(dir=mine))
        err = files.enter_context(tempfile.TemporaryFile(dir=mine))
    except OSError as e:
        return failed(str(e))
    zsh_prefix = os.path.join(mine, "zsh")
    command = [srt, "--settings", sfile, "--", "/bin/sh", "-c", INNER, "hansa-agy", lane_env, home,
               *agy_argv(agy, model, effort, os.path.join(tmp, "agy.log"))]
    events = Events(Progress(env.get("CLAUDE_CONFIG_DIR", ""), sid))
    try:
        proc = subprocess.Popen(command, cwd=wt, env=agy_env(env, home, tmp, zsh_prefix), stdin=task, stdout=jsonl,
                                stderr=err, start_new_session=True)
    except OSError as e:
        return failed(f"srt could not start: {e}")
    # agy's stdout is a file the shim follows, as the Codex shim follows Codex's: complete lines as they arrive
    offset, partial, ended = 0, b"", False
    while not ended:
        ended = proc.poll() is not None  # before the read: what agy wrote is then all in the file
        chunk = os.pread(jsonl.fileno(), max(os.fstat(jsonl.fileno()).st_size - offset, 0), offset)
        offset += len(chunk)
        lines = (partial + chunk).split(b"\n")
        partial = lines.pop()
        if ended and partial:
            lines.append(partial)
            partial = b""
        for line in lines:
            events.line(line)
        if not chunk and not ended:
            time.sleep(POLL)
    code = proc.wait()
    try:
        err.seek(0)
        stderr = err.read().decode("utf-8", "replace")
    except OSError:
        stderr = ""
    model_name = events.model or model
    usage = events.usage()
    extra = {"antigravity_conversation_id": events.conversation} if events.conversation else {}
    turns = len(events.tools)
    res = events.result
    response = str((res or {}).get("response") or "")
    if code == 0 and res is not None and res.get("status") == "SUCCESS" and response.strip():
        return emit(answer("success", response, sid, turns, model_name, usage, **extra))
    words = error_words(res, stderr, events.other)
    if not words:
        if res is None:
            words = f"agy ended (exit {code}) without a result"
        elif res.get("status") != "SUCCESS":
            words = f"agy's run ended with status {res.get('status')} (exit {code})"
        else:
            words = f"agy ended (exit {code}) with an empty response"
    return emit(answer("error_during_execution", ERROR_PREFIX + words, sid, turns, model_name, usage, **extra))


def given_env() -> dict:
    """The environment bin/claude-or-agy was given, from its snapshot (HANSA_SHIM_ENV0), as the Codex shim reads
    it. Without one, ours."""
    snap = os.environ.pop("HANSA_SHIM_ENV0", None)
    if snap:
        try:
            pairs = (x.partition(b"=") for x in base64.b64decode(snap).split(b"\0") if b"=" in x)
            return {os.fsdecode(k): os.fsdecode(v) for k, _, v in pairs}
        except ValueError:
            pass
    return dict(os.environ)


def main(argv: list) -> int:
    env = given_env()
    kind = call_kind(argv, env)
    if kind == "pass":
        c = real_claude(env)
        os.execve(c, [c, *argv], env)  # same arguments, stdin, environment; claude's exit code is the caller's
    a = parse(argv)
    if kind == "resume":
        return emit(answer("error_during_execution", SHIM + "resume is not supported on the Antigravity provider",
                           a.get("--resume") or "", model=a.get("--model") or ""))
    if kind == "check":
        return emit(answer("error_during_execution", SHIM + "the provider check on Antigravity is not built yet",
                           str(uuid.uuid4()), model=a.get("--model") or ""))
    if kind == "invalid":
        return emit(answer("error_during_execution", SHIM + "the adapter was started for a call that is neither a "
                           "run nor a provider check", a.get("--session-id") or "", model=a.get("--model") or ""))
    return run_agy(argv, env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
