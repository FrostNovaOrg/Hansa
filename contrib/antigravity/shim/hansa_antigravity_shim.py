#!/usr/bin/env python3
"""A stand-in for `claude` that runs Google's Antigravity command-line agent (`agy`) as a hansa worker: hansa's
optional Antigravity adapter, shaped as the Codex adapter (contrib/codex) is.

hansa starts bin/claude-or-agy, which runs this, in claude's place, with claude's command line, and with
HANSA_ANTIGRAVITY_RUN=1 and the provider's settings in the environment. A worker run (-p, --output-format json,
--session-id) runs `agy` in srt, with the sandbox hansa gave the worker in --settings, and answers on stdout in the
shape hansa reads from `claude -p --output-format json`. Without the switch, a call is the real claude's: this
process execs it, with the same arguments, stdin and environment.

A run is stopped at hansa's --max-turns and on a stop signal; whatever ended it, what ran below srt is stopped
(by process, by process group and by session: agy's commands leave both), and the run's stored conversation is
deleted from the workers' home. A watchdog in its own session stops the run when the adapter is killed outright.

A failed run is answered with the fields and sentences the Codex shim gives for the same kind of failure (classify):
a lost sign-in, an unknown model, a usage limit (its reset from agy's quota command), credit, a safety stop, a
dropped connection; anything else in agy's own words. hansa's provider check (the same call without --session-id)
makes no model call: in a sandbox of its own it runs agy's quota command and `agy models`.

Python 3.9, standard library only. It imports neither hansa nor the Codex adapter: the code it shares with the
Codex shim is copied here.
"""
import base64
import errno
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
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
# agy 1.5.14, measured in tests/fixtures/three_messages.jsonl: command_status polls a running command.
COMMAND_POLLS = ("command_status",)
POLL = 0.2  # seconds between looks at agy's output, while it writes nothing new
LOOK = 2  # seconds between looks at what runs below srt, as the Codex shim looks
STOP_GRACE = 3  # seconds between SIGTERM and SIGKILL; hansa waits 10 after its SIGTERM (agy itself ends in 0.4)
WATCHDOG = "--hansa-antigravity-watchdog"
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# For the tests only, as the Codex shim's: no watchdog (so the shim's own handling of a signal is what stops srt)
NO_WATCHDOG = "HANSA_ANTIGRAVITY_TEST_NO_WATCHDOG"
# Where agy keeps a run's conversation, in the workers' home (measured): conversations/<id>.db with SQLite's side
# files, and brain/<id>/. A later run's commands can read every one stored there, so each run's is deleted.
AGY_STATE = ".gemini/antigravity-cli"
CONVERSATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
DB_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal")
ERROR_PREFIX = "Antigravity: "  # an error answer's result, before agy's own words
SHIM = "hansa-antigravity-shim: "  # an error answer's result for the adapter's own refusals
# The project folders at the top of the worktree a run may not write, whole, as in the Codex shim
PROJECT_CONFIG_DIRS = (".claude", ".codex", ".agents")
NESTED_CONFIG = (*PROJECT_CONFIG_DIRS,
                 ".claude/settings.json", ".claude/settings.local.json", ".claude/hooks", ".claude/skills")
# hansa's worker deny list in git's folders (run_worktrees.py: GIT_COMMON_DENY, GIT_OWN_DENY, GIT_OPS); the tests hold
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
# The levels a model id may end in (agy models: gemini-4-neon-high, gemini-3.8-flash-low), as hansa's --effort values
LEVELS = ("low", "medium", "high", "xhigh", "max")
# The quota command (no model call, measured): its JSON names groups of models and, in each, buckets with what
# remains and when it resets. A reset_time in 1970 means none.
USAGE_ARGS = ("-p", "/usage", "--output-format", "json", "--print-timeout", "60s")
CALL_TIMEOUT = 75  # seconds the shim waits for the quota command or `agy models` (agy's own limit is 60 s)
# The usage group of a model, by the start of its id (measured: the groups' names in agy 1.5.14)
USAGE_GROUPS = (("gemini-", "Gemini Models"), ("claude-", "Claude and GPT models"), ("gpt-", "Claude and GPT models"))
MODELS_SHOWN = 10  # ids named when the model hansa gave is not listed
# Home logins and common credentials a provider check may not read (the Codex shim's CHECK_HOME_SECRETS)
CHECK_HOME_SECRETS = (".ssh", ".aws", ".config/gh", ".claude", ".claude.json", ".netrc", ".gnupg", ".docker",
                      ".kube", ".npmrc", ".pypirc", ".codex", ".gemini", ".config/openai", ".openai", ".anthropic",
                      ".config/anthropic", ".git-credentials", ".config/git/credentials", ".config/gcloud", ".azure")

# srt sets its child's TMPDIR to this variable of its own environment, else to /tmp/claude, whatever TMPDIR it was
# given (srt 0.0.77, generateProxyEnvVars; measured: agy's commands saw TMPDIR=/tmp/claude, a folder that did not
# exist). hansa starts its own srt calls with it too (run_sandbox.py).
SRT_TMP_VAR = "CLAUDE_CODE_TMPDIR"
# Run inside srt: the lane's env and sandbox prelude (hansa's CLAUDE_ENV_FILE, copied where the sandbox can read
# it), then agy, with HOME set after whatever the lane's env said, and without SRT_TMP_VAR (no CLAUDE_* for agy).
INNER = ('hansa_agy_f=$1; hansa_agy_h=$2; shift 2; '
         'if [ -n "$hansa_agy_f" ]; then . "$hansa_agy_f"; rm -f "$hansa_agy_f"; fi; '
         'HOME=$hansa_agy_h; AGY_CLI_DISABLE_AUTO_UPDATE=true; export HOME AGY_CLI_DISABLE_AUTO_UPDATE; '
         'unset hansa_agy_f hansa_agy_h ' + SRT_TMP_VAR + '; exec "$@"')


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


def home_scope_problem(antigravity_home: str, account_home: str, wt: str = "") -> str:
    """Refuse a home whose read/write grant covers root, the account home, or a worker's worktree.
    Compare each path as given and resolved, as srt's grants do. An unknown account home is left unchecked."""
    homes = both([antigravity_home])
    if "/" in homes:
        return f"{HOME_SETTING} ({antigravity_home}) is the filesystem root; use a dedicated folder"
    for what, folder in (("account's home", account_home), ("worktree", wt)):
        if folder and any(under(p, h) for p in both([folder]) for h in homes):
            return (f"{HOME_SETTING} ({antigravity_home}) is the {what} or a folder above it; "
                    "opening it would grant reads and writes across that folder; use a dedicated folder")
    return ""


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


def model_level(model: str) -> str:
    """The level a model id ends in (gemini-4-neon-high: high); '' when it ends in none."""
    m = re.search(r"-(" + "|".join(LEVELS) + r")$", model or "")
    return m.group(1) if m else ""


def agy_argv(agy: str, model: str, effort: str, log_file: str) -> list:
    """agy's command line: no -p (the task goes on stdin; with -p stdin is ignored, measured). A model id that ends
    in its level decides the level: no --effort then (agy refuses one that names another, measured); a name without
    one takes it from --effort."""
    if model_level(model):
        effort = ""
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


def run_srt_env(env: dict, home: str, tmp: str, zsh_prefix: str) -> dict:
    """srt's environment for a worker's run: agy_env, and SRT_TMP_VAR the run's temporary folder, so that srt gives
    agy, and agy its commands, that folder as TMPDIR, not its own /tmp/claude (INNER takes SRT_TMP_VAR away again).
    The quota command and the model list, agy alone, keep agy_env: no command of a model's runs there."""
    return {**agy_env(env, home, tmp, zsh_prefix), SRT_TMP_VAR: tmp}


# ---- processes (from the Codex shim: _sysctl, process_table, its descendants as Seen.look, stop_tree as
# Seen.stop, watchdog; here each process's group and session too) ---------------------------------------------

def _sysctl(*mib):
    import ctypes
    import ctypes.util
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    name = (ctypes.c_int * len(mib))(*mib)
    for _ in range(5):
        size = ctypes.c_size_t(0)
        if libc.sysctl(name, len(mib), None, ctypes.byref(size), None, 0) != 0:
            return b""
        size.value += 648 * 16
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(name, len(mib), buf, ctypes.byref(size), None, 0) == 0:
            return buf.raw[:size.value]
        if ctypes.get_errno() != errno.ENOMEM:
            return b""
    return b""


def process_table(pid=None) -> dict:
    """{pid: (parent pid, start, process group, session)} of the running processes; {} when it cannot be read.
    /proc on Linux; on macOS sysctl, as hansa does (its sandbox will not start ps): a kinfo_proc is 648 bytes, its
    start at 0, state at 36, pid at 40, parent at 560, group at 564; the session from getsid (None when refused).
    A lookup of one pid includes an unreaped process."""
    out = {}
    if os.path.isdir("/proc"):
        for p in os.listdir("/proc") if pid is None else (str(pid),):
            try:
                if p.isdigit():
                    with open(f"/proc/{p}/stat") as fh:
                        f = fh.read().rsplit(")", 1)[1].split()
                    if pid is not None or f[0] != "Z":
                        out[int(p)] = (int(f[1]), f[19], int(f[2]), int(f[3]))
            except (OSError, IndexError, ValueError):
                pass
        return out
    try:
        # CTL_KERN, KERN_PROC, KERN_PROC_ALL or KERN_PROC_PID
        data = _sysctl(1, 14, 0, 0) if pid is None else _sysctl(1, 14, 1, pid)
    except (OSError, AttributeError, ImportError, TypeError, ValueError):
        return {}
    for i in range(0, len(data) - 647, 648):
        k = data[i:i + 648]
        p = struct.unpack_from("@i", k, 40)[0]
        if p > 0 and (pid is not None or k[36] != 5):
            try:
                sid = os.getsid(p)
            except OSError:
                sid = None
            out[p] = (struct.unpack_from("@i", k, 560)[0], "%d.%06d" % struct.unpack_from("@li", k, 0),
                      struct.unpack_from("@i", k, 564)[0], sid)
    return out


def protected(shim: int = 0, given=None) -> dict:
    """What a stop never signals: process 1 (and 0), this process, `shim` (the adapter, for its watchdog), the
    parent of each (hansa, for the adapter), and their process groups and sessions; with `given`'s."""
    out = {k: set((given or {}).get(k) or ()) | {0, 1} for k in ("pids", "groups", "sessions")}
    me = os.getpid()
    table = process_table()
    for pid in {me, shim or me}:
        parent = os.getppid() if pid == me else table.get(pid, (0,))[0]
        for p in (pid, parent):
            out["pids"].add(p)
            for k, look in (("groups", os.getpgid), ("sessions", os.getsid)):
                try:
                    out[k].add(look(p))
                except OSError:
                    pass
    return {k: sorted(v) for k, v in out.items()}


def started_since(start, since) -> bool:
    try:
        return float(start) >= float(since)
    except (TypeError, ValueError):
        return False


def signal_group(top: int, start: str, sig: int) -> None:
    """Skip a reused srt pid when its original start is known. A missing leader can still have group members."""
    if start:
        row = process_table(top).get(top)
        if row is not None and row[1] != start:
            return
    try:
        os.killpg(top, sig)
    except OSError:
        pass


class Seen:
    """Everything that ran below srt (`top`, the leader of its own group and session), remembered while the run
    goes on, with its process group and session: agy's commands run in sessions of their own, and what they leave
    has parent 1 once they end (measured). A process is recorded when its parent is a recorded one, or when it
    shares a recorded group or session and started after srt did. Never what `protect` names. A command's shell
    that lives less than one look (LOOK) and leaves processes in its new group is not recorded; those are taken by
    hansa's own sweep at the run's end, which finds them by HANSA_RUN in their environment or the run's temporary
    folder as their TMPDIR (agy's commands inherit both from agy: HANSA_RUN from agy_env, TMPDIR from srt, which
    sets it from SRT_TMP_VAR, run_srt_env)."""

    def __init__(self, top: int, protect: dict, start=None):
        self.top = top
        self.start = process_table(top).get(top, (0, ""))[1] if start is None else start
        self.protect = {k: set(v) for k, v in protect.items()}
        self.procs = {}  # pid: start
        self.groups, self.sessions = set(), set()
        self.since = None  # srt's start

    def add(self, pid, row):
        self.procs[pid] = row[1]
        if row[2] not in self.protect["groups"]:
            self.groups.add(row[2])
        if row[3] is not None and row[3] not in self.protect["sessions"]:
            self.sessions.add(row[3])

    def look(self) -> dict:
        """Record what runs now; the process table it read."""
        table = process_table()
        if (self.top in table and self.top not in self.procs and self.top not in self.protect["pids"]
                and (not self.start or table[self.top][1] == self.start)):
            self.since = table[self.top][1]
            self.add(self.top, table[self.top])
        grew = True
        while grew:
            grew = False
            for pid, row in table.items():
                if pid in self.procs or pid in self.protect["pids"]:
                    continue
                ppid, start, group, session = row
                if (ppid in self.procs and table.get(ppid, (0, None))[1] == self.procs[ppid]
                        or self.since is not None and started_since(start, self.since)
                        and (group in self.groups or session in self.sessions)):
                    self.add(pid, row)
                    grew = True
        return table

    def members(self, table: dict) -> list:
        """The recorded processes still running (all recorded ones when the table cannot be read)."""
        return [p for p, s in self.procs.items() if p not in self.protect["pids"]
                and (not table or table.get(p, (0, None))[1] == s)]

    def stop(self, proc=None, grace: float = STOP_GRACE) -> None:
        """SIGTERM to srt's group, then to every recorded process and to each recorded group that still has
        members (a session's members are recorded ones); up to `grace` seconds while any runs, then SIGKILL the
        same way."""
        def send(sig):
            table = self.look()  # before the signal: what runs below agy is found by its parent while agy lives
            if self.top not in self.protect["pids"] and self.top not in self.protect["groups"]:
                signal_group(self.top, self.start, sig)
            alive = self.members(table)
            for pid in alive:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            for g in {table[p][2] for p in alive if p in table} & self.groups:
                if g == self.top:
                    signal_group(g, self.start, sig)
                    continue
                try:
                    os.killpg(g, sig)
                except OSError:
                    pass
        send(signal.SIGTERM)
        end = time.time() + grace
        while time.time() < end:
            if not self.members(self.look()):
                break
            time.sleep(0.1)
        send(signal.SIGKILL)


def watchdog(shim: int, top: int, given: dict, start: str) -> None:
    """Watches the adapter from a session of its own: when it dies without stopping the run (SIGKILL), stop srt's
    group and all it recorded. As the Codex shim's."""
    seen = Seen(top, protected(shim, given), start)
    while True:
        time.sleep(0.5)
        if os.getppid() != shim:
            seen.stop()
            return
        table = seen.look()
        if table and top not in table:  # srt ended: the adapter cleans up after it
            return


# ---- the run's stored conversation ---------------------------------------------------------------------------

def forget_conversation(home: str, cid: str) -> str:
    """Delete the run's conversation `cid` from the workers' home: conversations/<id>.db with SQLite's side files
    and brain/<id>/, in AGY_STATE, by those names only. Only for an id of the shape agy gives; a link at one of the
    names is removed as a link, a folder on the way that is a link is not gone through. Why something could not
    be deleted; '' when all is gone or there was nothing."""
    if not home or not isinstance(cid, str) or not CONVERSATION_ID.fullmatch(cid):
        return ""
    base = home
    for part in AGY_STATE.split("/"):
        base = os.path.join(base, part)
        if os.path.islink(base):
            return f"{base} is a symbolic link; it was not followed"
        if not os.path.isdir(base):
            return ""
    problems = []
    for folder, names in (("conversations", [cid + s for s in DB_SUFFIXES]), ("brain", [cid])):
        d = os.path.join(base, folder)
        if os.path.islink(d):
            problems.append(f"{d} is a symbolic link; it was not followed")
            continue
        for name in names:
            path = os.path.join(d, name)
            try:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                problems.append(f"{path}: {e.strerror or e}")
    return "; ".join(problems)


# ---- what agy said -----------------------------------------------------------------------------------------

def answer(subtype: str, result: str, sid: str, turns: int = 0, model: str = "", usage=None, **extra) -> dict:
    """Claude Code's answer, as the Codex shim builds it."""
    u = {model: usage} if usage else {}
    return {"type": "result", "subtype": subtype, "is_error": subtype != "success", "result": result,
            "num_turns": turns, "session_id": sid, "usage": u, "modelUsage": u, "total_cost_usd": 0,
            "permission_denials": [], **extra}


def emit(ans: dict) -> int:
    sys.stdout.write(json.dumps(ans) + "\n")
    sys.stdout.flush()
    return 0 if ans["subtype"] == "success" else 1


def usage_of(u: dict) -> dict:
    """agy's usage as Claude Code's modelUsage. input_tokens is the part of the input that missed the cache and
    cache_read_tokens the part that hit it (measured: a call's whole input is their sum); thinking_tokens are added
    to output only when total_tokens shows they are not already inside input + output."""
    def n(k):
        try:
            return max(int(u.get(k) or 0), 0)
        except (TypeError, ValueError):
            return 0
    inp, out, cached, thinking = n("input_tokens"), n("output_tokens"), n("cache_read_tokens"), n("thinking_tokens")
    if thinking and n("total_tokens") - inp - out >= thinking:
        out += thinking
    return {"inputTokens": inp, "outputTokens": out, "cacheReadInputTokens": cached,
            "cacheCreationInputTokens": 0}


def json_object(text: str):
    """`text` parsed as a JSON object; None when it is not JSON, not an object, or too deeply nested."""
    try:
        got = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return got if isinstance(got, dict) else None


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
            said = json_object(rest)
            if said and said.get("short_error"):
                return str(said["short_error"]).strip()
            return rest
    lines = [x for x in stderr.splitlines() if x.strip()]
    if lines:
        return "\n".join(lines[-10:])[-4000:].strip()
    return "\n".join(other_lines[-10:])[-4000:].strip()


# ---- what kind of failure (as the Codex shim's classify: the fields and sentences hansa/run_providers.py reads) -----------

# Measured (agy 1.5.14) unless marked: each matched in all agy said (its result's error and all of stderr)
# Not signed in: "Error: authentication required. Run 'agy' to log in, then retry.", "authentication failed or
# timed out"; UNAUTHENTICATED is the canonical status an AGY_ERROR line would carry for it (assumed)
LOGIN_TEXT = re.compile(r"authentication required|authentication failed or timed out|Run 'agy' to log in", re.I)
LOGIN_STATUSES = ("UNAUTHENTICATED",)
# A host agy needs refused by the sandbox's proxy: `Eligibility check failed: Get "https://…": Forbidden`
ELIGIBILITY_TEXT = re.compile(r"Eligibility check failed:\s*(?:[A-Z]+\s+)?\"?(\w+://[^\s\"]+)\"?\s*:\s*Forbidden", re.I)
# `invalid model selection (--model "…" --effort "…"): model … is not recognized as a known model …`, then a list
UNKNOWN_MODEL_TEXT = re.compile(r"is not recognized as a known model", re.I)
MODEL_LIST_HEAD = "Available models:"
# The same, for a level the model has not or one the model name contradicts: a plain failure (the effort may be
# one task's own)
SELECTION_TEXT = re.compile(r"invalid model selection", re.I)
# Documented, not measured: the provider's safety filters, a spend cap or prepaid balance, the quota, capacity
SAFETY_TEXT = re.compile(r"blocked by content safety filters", re.I)
SAFETY_SAID = ERROR_PREFIX + "the provider's safety check stopped the run ({})"
CREDIT_TEXT = re.compile(r"spend(?:ing)?[ _-]?cap|prepaid[ _-]?(?:credit[ _-]?)?balance|"
                         r"insufficient[ _-]?(?:credits?|balance|funds)", re.I)
QUOTA_TEXT = re.compile(r"exhausted your quota|weekly[ _-]?(?:quota|limit)|quota (?:exceeded|exhausted)", re.I)
QUOTA_STATUSES = ("RESOURCE_EXHAUSTED",)
CAPACITY_TEXT = re.compile(r"MODEL_CAPACITY_EXHAUSTED|no capacity available", re.I)
# The connection dropped mid-run (`API error (attempt 1): request failed: Post "…": EOF`, measured)
DROPPED_TEXT = re.compile(r"\bEOF\b|connection (?:reset|closed|aborted)|broken pipe|stream (?:closed|ended|error)",
                          re.I)
# A timeout (agy's own print_timeout, measured; a model call's DEADLINE_EXCEEDED), or no connection at all
CONNECT_TEXT = re.compile(r"DEADLINE_EXCEEDED|print[_ ]timeout|timed? ?out\b|\btimeout\b|connection refused|"
                          r"no such host|network (?:is )?unreachable|\bUNAVAILABLE\b", re.I)
SERVER_TEXT = re.compile(r"(?:\bHTTP|\bstatus(?: code)?|\bcode|API error)\D{0,12}?\b(5\d\d)\b|"
                         r"\b(5\d\d) (?:Internal|Bad Gateway|Service Unavailable|Gateway Time)", re.I)
SERVER_STATUSES = {"INTERNAL": 500, "UNAVAILABLE": 503}


def agy_error(stderr: str) -> dict:
    """The last AGY_ERROR: line of stderr, read as JSON; {} when there is none, or it is not a JSON object."""
    for line in reversed(stderr.splitlines()):
        if line.startswith("AGY_ERROR:"):
            return json_object(line[len("AGY_ERROR:"):].strip()) or {}
    return {}


def one_line(text: str, n: int = 400) -> str:
    """Text on one line for display, with … where it was cut (the Codex shim's)."""
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def login_failure(said: str, home: str, agy: str) -> dict:
    """A lost sign-in, with the command that opens agy, under the workers' home, for signing in (the Codex shim's
    login_failure)."""
    login = (f"HOME={shlex.quote(home)} " if home else "") + shlex.quote(agy or "agy")
    hint = f"sign in again with `{login}`, which opens agy for signing in"
    return {"result": f"Not logged in (Antigravity: {said}); {hint}", "login_hint": hint}


# A line of stderr that states an error: agy's own `error: …` / `Error: …`, and its refusal of a model selection
# (measured with and without `error: `)
ERROR_LINE = re.compile(r"^\s*(?:error|Error|ERROR)\s*:|^\s*invalid model selection\b")
ATTEMPT_LINE = re.compile(r"^\s*API error \(attempt \d+\)\s*:", re.I)  # a retried request's failure


def final_error(result_ev, stderr: str) -> str:
    """What the kind of a failure is told from: the run's final error alone. The result event's error when there is
    one, with the AGY_ERROR: line (agy prints one, as a turn ends on a model or API error); else that line; else the
    last line of stderr that states an error; else the last `API error (attempt N): …` line. '' when none. What agy
    wrote before it (a retried attempt, a model's or a command's words) decides nothing."""
    err = (result_ev or {}).get("error") if isinstance(result_ev, dict) else None
    if isinstance(err, dict):
        err = err.get("message") or err.get("short_error") or json.dumps(err)
    line = agy_error(stderr)
    parts = [str(err).strip()] if err and str(err).strip() else []
    if line:
        parts.append(json.dumps(line))
    if parts:
        return "\n".join(parts)
    lines = stderr.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if ERROR_LINE.match(lines[i]):
            # an unknown model's sentence is followed by its list; nothing after the sentence counts
            return lines[i]
    for line in reversed(lines):
        if ATTEMPT_LINE.match(line):
            return line
    return ""


def classify(words: str, stderr: str = "", home: str = "", agy: str = "agy", reset=None, result=None) -> dict:
    """agy's failure as hansa reads Claude Code's: the fields of an error answer ("result", maybe "api_error_status",
    "stop_reason", "login_hint"), worded as the Codex shim words the same kind, so that hansa's unusable_reason,
    network_reason, safety_stopped and reset_time class it as they would Claude's. `words`: agy's own (error_words),
    shown; the kind is told from the final error alone (final_error, of `result`, agy's result event, and stderr),
    a lost sign-in first, so that "authentication failed or timed out" is no timeout. `reset`: called for a usage
    limit, the Unix time it resets or None."""
    words = str(words or "")
    said = one_line(words) or "no message"
    whole = final_error(result, stderr)
    err = agy_error(stderr)
    status = str(err.get("status") or "") if whole else ""
    if LOGIN_TEXT.search(whole) or status in LOGIN_STATUSES:
        return login_failure(said, home, agy)
    if m := SAFETY_TEXT.search(whole):
        return {"result": SAFETY_SAID.format(m.group(0)), "stop_reason": "content_filter"}
    if m := ELIGIBILITY_TEXT.search(whole):
        url = m.group(1)
        host = re.sub(r"^\w+://", "", url).split("/")[0].split(":")[0]
        return {"result": f"{ERROR_PREFIX}the sandbox refused agy the host {host}, which it needs: the adapter's host "
                          f"list ({', '.join(AGY_HOSTS)}) or the lane's network list lacks it (agy: {one_line(m.group(0))})"}
    if UNKNOWN_MODEL_TEXT.search(whole):
        line = next(x for x in whole.splitlines() if UNKNOWN_MODEL_TEXT.search(x))
        line = re.sub(r"^\s*error:\s*", "", line.split(MODEL_LIST_HEAD)[0], flags=re.I)
        return {"result": f"API Error: 404 the model is not available (Antigravity: {one_line(line)})",
                "api_error_status": 404}
    if SELECTION_TEXT.search(whole):
        line = next(x for x in whole.splitlines() if SELECTION_TEXT.search(x))
        return {"result": ERROR_PREFIX + one_line(re.sub(r"^\s*error:\s*", "", line.split(MODEL_LIST_HEAD)[0], flags=re.I))}
    if CREDIT_TEXT.search(whole):
        return {"result": f"API Error: 402 credit balance too low (Antigravity: {said})", "api_error_status": 402}
    if CAPACITY_TEXT.search(whole):
        return {"result": f"API Error: Repeated 529 Overloaded errors (Antigravity: {said})", "api_error_status": 529}
    if QUOTA_TEXT.search(whole) or status in QUOTA_STATUSES:
        when = reset() if reset else None
        return {"result": f"API Error: 429 usage limit reached (Antigravity: {said})"
                          + (f" · resets_at: {when}" if when else ""), "api_error_status": 429}
    code = SERVER_STATUSES.get(status)
    if m := SERVER_TEXT.search(whole):
        code = int(m.group(1) or m.group(2))
    if code:
        return {"result": f"API Error: {code} (Antigravity: {said})", "api_error_status": code}
    if DROPPED_TEXT.search(whole):
        return {"result": f"API Error: Connection dropped (Antigravity: {said})"}
    if CONNECT_TEXT.search(whole):
        return {"result": f"API Error: Connection error (Antigravity: {said})"}
    return {"result": ERROR_PREFIX + (words.strip() or "no message")}


def denied_failure(denied) -> str:
    """A run that agy ended at exit 0 having refused some of what it asked for: what was refused."""
    items = denied if isinstance(denied, list) else [denied]
    shown = [one_line(x if isinstance(x, str) else json.dumps(x, sort_keys=True), 300) for x in items[:20]]
    more = f" and {len(items) - 20} more" if len(items) > 20 else ""
    return f"{ERROR_PREFIX}agy refused {len(items)} action(s) the run asked for: " + "; ".join(shown) + more


# ---- the quota command and the model list: agy alone, in srt, no model call --------------------------------------

class Call:
    proc = None  # the agy call now running (its srt), which a stop signal kills
    stopped = 0  # the stop signal that came during one


def agy_call(srt: str, sfile: str, home: str, agy: str, args, env: dict, cwd: str, timeout: float = CALL_TIMEOUT):
    """(exit code or None when it did not end in `timeout` seconds or was stopped, stdout, stderr) of agy with
    `args`, in srt with the settings file `sfile`, nothing on its stdin. What it leaves in its group is stopped."""
    command = [srt, "--settings", sfile, "--", "/bin/sh", "-c", INNER, "hansa-agy", "", home, agy, *args]

    def on_stop(sig, _frame):
        Call.stopped = Call.stopped or sig
        if Call.proc is not None:
            signal_group(Call.proc.pid, start, signal.SIGKILL)
    old = {s: signal.signal(s, on_stop) for s in STOP_SIGNALS}
    code = None
    try:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=err, start_new_session=True)
            except OSError as e:
                return None, "", f"srt could not start: {e}"
            start = process_table(proc.pid).get(proc.pid, (0, ""))[1]
            Call.proc = proc
            try:
                if not Call.stopped:
                    code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
            finally:
                Call.proc = None
                signal_group(proc.pid, start, signal.SIGKILL)
                proc.wait()
            if Call.stopped:
                code = None
            out.seek(0)
            err.seek(0)
            return (code, out.read(1 << 20).decode("utf-8", "replace"),
                    err.read(1 << 20).decode("utf-8", "replace"))
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def json_answer(out: str):
    """The JSON object agy wrote on stdout (the whole, else its last line that is one); None when none."""
    for text in (out, *reversed(out.splitlines())):
        got = json_object(text)
        if got is not None:
            return got
    return None


def usage_group(model: str) -> str:
    return next((g for start, g in USAGE_GROUPS if (model or "").lower().startswith(start)), "")


def unix_time(text) -> int:
    """An RFC 3339 time as a Unix time; 0 for one in 1970 (agy's "none") or one that cannot be read or held (a
    year 1 or 9999 with an offset is out of the range of Python's dates): whatever is given, it never raises."""
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
        return int(t) if datetime.fromtimestamp(t, timezone.utc).year > 1970 else 0
    except (ValueError, OverflowError, OSError, TypeError):
        return 0


def usage_ok(code, usage) -> bool:
    """Whether the quota command answered: exit 0 and a JSON object whose status is SUCCESS."""
    return code == 0 and isinstance(usage, dict) and usage.get("status") == "SUCCESS"


def quota_left(usage: dict, model: str):
    """(whether the model's group has a bucket with nothing remaining, the latest reset of those that is not in
    1970 or None), from the quota command's answer. (False, None) when the group is not there."""
    group = usage_group(model)
    command = usage.get("command") if isinstance(usage, dict) else None
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    empty, resets = False, []
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict) or not group or g.get("name") != group:
            continue
        for b in g.get("buckets") if isinstance(g.get("buckets"), list) else []:
            left = b.get("remaining_fraction") if isinstance(b, dict) else None
            if isinstance(left, (int, float)) and not isinstance(left, bool) and left <= 0:
                empty = True
                resets.append(unix_time(b.get("reset_time")))
    resets = [t for t in resets if t]
    return empty, (max(resets) if resets else None)


def models_listed(out: str) -> list:
    """The ids `agy models` lists: the first word of each line (a display name follows it)."""
    ids = []
    for line in out.splitlines():
        first = line.split()[0] if line.split() else ""
        if re.fullmatch(r"[A-Za-z0-9][\w.:-]*", first) and not line.rstrip().endswith("..."):
            ids.append(first)
    return list(dict.fromkeys(ids))


def model_missing(model: str, effort: str, ids: list) -> str:
    """Why `agy models` (`ids`) does not have the model hansa gave, as a 404 sentence; '' when it does. An id that
    ends in its level must be listed itself; a name without one with the effort given, or with any level."""
    if not model or model in ids:
        return ""
    want, base = model, model
    if model_level(model):
        base = model[:len(model) - len(model_level(model)) - 1]
    elif effort:
        want = f"{model}-{effort}"
        if want in ids:
            return ""
    elif any(f"{model}-{x}" in ids for x in LEVELS):
        return ""
    like = [x for x in ids if base and x.lower().startswith(base.lower())][:MODELS_SHOWN]
    named = f"ids that begin like it: {', '.join(like)}" if like else "no id begins like it"
    return (f"API Error: 404 the model is not available (Antigravity: `agy models` does not list {want}; {named}; "
            "hansa's settings name a model by its id)")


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
        self.tools = {}  # step_index: one-line summary, in the order steps were first seen
        self.polls = set()  # step indices that only look at a running command
        self.texts = {}  # step_index: the text so far of an agent_response step
        self.note = ""
        self.model, self.conversation, self.result, self.init = "", "", None, False
        self.step_usage = []  # each DONE agent_response's usage, for a result without one
        self.other = []  # lines that were not JSON objects
        self.quiet = False  # stopping: no more progress

    def line(self, raw: bytes):
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            return
        ev = json_object(text)
        if ev is None:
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
                info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
                name = str(step.get("tool_name") or info.get("name") or "")
                command = params.get("CommandLine")
                if name in COMMAND_POLLS:
                    self.polls.add(index)
                label = name or "tool"
                detail = command or params.get("TargetFile")
                if detail or index not in self.tools or self.tools[index] == "- tool":
                    summary = f"- {label}: {detail}" if detail else f"- {label}"
                    self.tools[index] = one_line(summary, 120)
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
        if not self.quiet:
            self.progress.event(self.replies, self.note)

    @property
    def replies(self) -> int:
        return len(self.tools) - len(self.polls)

    def said(self) -> str:
        """What agy wrote so far: its responses' texts, in the order they began."""
        return "\n\n".join(t.strip() for t in self.texts.values() if t.strip())

    def last_said(self) -> str:
        """The text of the last agent_response step that has any (by step_index): agy's last message, "" if none.
        agy's result.response is every message joined."""
        def order(i):  # a step without a numeric step_index counts as the earliest
            return (1, i) if isinstance(i, (int, float)) and not isinstance(i, bool) else (0, 0)
        said = [i for i, t in self.texts.items() if t.strip()]
        return self.texts[max(said, key=order)] if said else ""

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

class Run:
    proc = None  # srt
    seen = None  # a Seen: what ran below it
    dog = None  # watchdog process, stopped once child tree is cleaned up


def killed_by(code: int):
    """The signal srt's exit code tells of: srt itself ended by one (a negative code), or 128 + its number, as a
    shell reports a killed child. None for any other code."""
    n = -code if code < 0 else code - 128 if code > 128 else 0
    try:
        return signal.Signals(n) if n > 0 else None
    except ValueError:
        return None


def run_agy(argv: list, env: dict) -> int:
    with ExitStack() as files:
        return _run_agy(argv, env, files)


def _run_agy(argv: list, env: dict, files: ExitStack) -> int:
    a = parse(argv)
    sid = a["--session-id"]
    model = a.get("--model") or ""
    effort = a.get("--effort") or ""
    try:
        max_turns = int(a.get("--max-turns") or DEFAULT_MAX_TURNS)
    except ValueError:
        max_turns = DEFAULT_MAX_TURNS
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
    why = home_link_problem(home) or home_scope_problem(home, account_home, wt) or sandbox_problem(box_srt["filesystem"], wt, tmp, home, agy)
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
    try:
        # outside the run's writes: the quota command after the run reads it again (settings_file)
        sfile = settings_file(box_srt, tmp)
        files.callback(shutil.rmtree, os.path.dirname(sfile), ignore_errors=True)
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
    # agy's stdout is a file the shim follows, as the Codex shim follows Codex's: complete lines as they arrive
    offset, partial, over = 0, b"", False

    def read_events(ended):
        nonlocal offset, partial, over
        if jsonl.closed:
            return False
        chunk = os.pread(jsonl.fileno(), max(os.fstat(jsonl.fileno()).st_size - offset, 0), offset)
        offset += len(chunk)
        lines = (partial + chunk).split(b"\n")
        partial = lines.pop()
        if ended and partial:
            lines.append(partial)
            partial = b""
        for line in lines:
            events.line(line)
            if events.replies > max_turns and not events.quiet:  # past hansa's ceiling: the run stops
                over = True
                break
        return bool(chunk)

    def finish_answer(ans):
        """Delete the stored conversation and add the recent steps to an unfinished run's answer."""
        why = forget_conversation(home, events.conversation)
        is_error = ans is not None and ans["is_error"]
        parts = [ans["result"]] if is_error else []
        if why:
            line = f"{SHIM}the run's conversation {events.conversation} could not be deleted from {HOME_SETTING}: {why}"
            if is_error:
                parts.append(line)
            else:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
        if is_error and events.tools and ans.get("stop_reason") != "content_filter":
            ans.setdefault("error_diagnostic", ans["result"])
            tail = ["Recent tool steps", *list(events.tools.values())[-9:]]
            ans["report_tail_lines"] = len(tail)
            parts.append("\n".join(tail))
        if is_error:
            ans["result"] = "\n\n".join(filter(None, parts))
        return ans

    def extra():
        return {"antigravity_conversation_id": events.conversation} if events.conversation else {}

    def on_signal(sig, _frame):  # hansa's ceiling, or a cancel: srt, agy and what they started go too
        for s in STOP_SIGNALS:
            signal.signal(s, signal.SIG_IGN)  # another stop must not restart the grace
        if Run.seen is not None:
            Run.seen.stop(Run.proc)
            Run.seen = None
            Run.proc = None
        if Run.dog is not None:
            try:
                Run.dog.kill()
            except OSError:
                pass
            Run.dog = None
        events.quiet = True
        read_events(ended=True)  # include events written just before or during the stop
        said, usage = events.said(), events.usage()
        ans = None
        if events.tools or said or usage:
            ans = answer("error_during_execution", said, sid, events.replies, events.model or model, usage,
                         error_diagnostic="", **extra())
        ans = finish_answer(ans)
        if ans is not None:
            emit(ans)
        files.close()
        os._exit(128 + sig)
    for s in STOP_SIGNALS:
        signal.signal(s, on_signal)

    # A signal held back until Run.seen is set and the watchdog runs, then handled once: srt is never left behind.
    # The children start with the mask as it was.
    was = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)

    def unmasked():
        signal.pthread_sigmask(signal.SIG_SETMASK, was)
    dog = None
    try:
        try:
            proc = subprocess.Popen(command, cwd=wt, env=run_srt_env(env, home, tmp, zsh_prefix), stdin=task,
                                    stdout=jsonl, stderr=err, start_new_session=True, preexec_fn=unmasked)
        except OSError as e:
            return failed(f"srt could not start: {e}")
        protect = protected()
        Run.proc, Run.seen = proc, Seen(proc.pid, protect)
        if not env.get(NO_WATCHDOG):
            try:  # in a session of its own, so that hansa's kill of this one's group leaves it to clean up
                dog = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), WATCHDOG, str(os.getpid()),
                                        str(proc.pid), json.dumps(protect), Run.seen.start], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                                       preexec_fn=unmasked)
            except OSError:
                pass
        Run.dog = dog
    finally:
        unmasked()
    looked, ended = 0.0, False
    while not (ended or over):
        # The handler stops with what was recorded and drains this same reader: both are changed with it held back.
        was_reading = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
        try:
            if time.time() - looked > LOOK:
                looked = time.time()
                Run.seen.look()
            ended = proc.poll() is not None  # before the read: what agy wrote is then all in the file
            changed = read_events(ended)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, was_reading)
        if over:
            Run.seen.stop(proc)
        elif not changed and not ended:
            time.sleep(POLL)
    code = proc.wait()
    Run.seen.stop()  # what agy left running, after any end
    if dog is not None:
        dog.kill()
        dog.wait()
    Run.proc = None
    Run.seen = None
    Run.dog = None
    for s in STOP_SIGNALS:  # the run is over: what is left is the answer
        signal.signal(s, signal.SIG_IGN)
    try:
        size = err.seek(0, os.SEEK_END)
        err.seek(max(0, size - 262144))
        stderr = err.read(262144).decode("utf-8", "replace")
    except OSError:
        stderr = ""
    model_name = events.model or model
    usage = events.usage()
    turns = events.replies
    if over:  # as the Codex shim answers a run past its ceiling
        return emit(finish_answer(answer("error_max_turns", events.said(), sid, turns, model_name, usage,
                                         error_diagnostic="", **extra())))
    # killed from outside (the system's out-of-memory killer, say): no answer, and the exit of a killed process,
    # as a killed claude or codex leaves, so that hansa runs it again
    if sig := killed_by(code):
        sys.stderr.write(f"{SHIM}the run was killed by {sig.name} (exit {code}); no answer\n")
        return 128 + sig
    res = events.result
    response = str((res or {}).get("response") or "")
    if code == 0 and res is not None and res.get("denied_actions"):  # agy refused part of the run: not done
        diagnostic = denied_failure(res["denied_actions"])
        said = diagnostic + (f"\n\n{response.strip()}" if response.strip() else "")
        return emit(finish_answer(answer("error_during_execution", said, sid, turns, model_name, usage,
                                         error_diagnostic=diagnostic, **extra())))
    if code == 0 and res is not None and res.get("status") == "SUCCESS" and response.strip():
        last = events.last_said() or response  # the last message, as Claude Code's result is
        return emit(finish_answer(answer("success", last, sid, turns, model_name, usage, **extra())))
    words = error_words(res, stderr, events.other)
    if not words:
        if res is None:
            words = f"agy ended (exit {code}) without a result"
        elif res.get("status") != "SUCCESS":
            words = f"agy's run ended with status {res.get('status')} (exit {code})"
        else:
            words = f"agy ended (exit {code}) with an empty response"

    def reset():  # the quota command, in the run's own sandbox: when the model's group has quota again
        got = agy_call(srt, sfile, home, agy, USAGE_ARGS, agy_env(env, home, tmp, zsh_prefix), wt)
        usage = json_answer(got[1])
        return quota_left(usage, model_name)[1] if usage_ok(got[0], usage) else None
    kind = classify(words, stderr, home, agy, reset, res)
    return emit(finish_answer(answer("error_during_execution", kind.pop("result"), sid, turns, model_name,
                                     usage, **kind, **extra())))


def settings_file(settings: dict, near: str) -> str:
    """srt's settings written to a new folder of their own (mode 700, the file 600), in the first of the folder
    above `near`, /tmp and this process's temporary folder that no allowWrite entry of `settings` covers, as given
    or with links resolved: what runs in srt cannot rewrite what a later call of srt reads. Raises OSError when
    there is no such folder."""
    grants = both(settings.get("filesystem", {}).get("allowWrite") or [])
    for d in dict.fromkeys([os.path.dirname(os.path.abspath(near).rstrip("/")), "/tmp", tempfile.gettempdir()]):
        if not d or not os.path.isdir(d) or any(under(x, g) for x in both([d]) for g in grants):
            continue
        try:
            folder = tempfile.mkdtemp(prefix="agy-srt-", dir=d)
        except OSError:
            continue
        path = os.path.join(folder, "srt.json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(settings, out, indent=1)
        return path
    raise OSError(f"no folder outside the sandbox's writes for srt's settings (tried the one above {near}, /tmp "
                  "and the temporary folder)")


# ---- the provider check ---------------------------------------------------------------------------------------

def check_deny_read(home: str, cwd: str, worker_denied=()) -> list:
    """The account's logins and credentials (CHECK_HOME_SECRETS), the check's launch folder, the desk's state when
    it is hansa's .hansa/check, and the read policy's check_denied (the Codex shim's)."""
    paths = [os.path.join(home, n) for n in CHECK_HOME_SECRETS] if home else []
    paths.append(cwd)
    if os.path.basename(cwd) == "check" and os.path.basename(os.path.dirname(cwd)) == ".hansa":
        paths.append(os.path.dirname(cwd))
    return both([*paths, *worker_denied])


def check_settings(folder: str, home: str, deny_read: list, platform: str = None) -> dict:
    """srt's settings for a provider check: writes in its own new folder and HOME_WRITE in the workers' home alone;
    no reads of deny_read but for the workers' home; the network AGY_HOSTS alone, and local binding on macOS (agy
    opens a local port at start). Only agy runs in it, never a model's command."""
    platform = sys.platform if platform is None else platform
    network = {"allowedDomains": list(AGY_HOSTS), "deniedDomains": []}
    if platform == "darwin":
        network["allowLocalBinding"] = True
    return {"network": network, "filesystem": {
        "allowWrite": list(dict.fromkeys(both([folder]) + home_writes(home))),
        "denyRead": home_read_open(deny_read, home)[0], "allowRead": [], "denyWrite": []}}


def paths_problem(deny_read, home: str, agy: str) -> str:
    """What a check shares of a run's sandbox_problem: the home a dedicated folder, it and agy readable."""
    if any(c in home for c in "*?[]"):
        return f"{HOME_SETTING} ({home}) holds a glob character"
    if "/" in both([home]):
        return f"{HOME_SETTING} ({home}) is the filesystem root; use a dedicated folder"
    for what, p in ((HOME_SETTING, home), (BIN_SETTING, agy)):
        for d in deny_read or []:
            if any(under(x, y) for x in both([p]) for y in both([d])):
                return f"{what} ({p}) is under {d}, which the sandbox may not read; put it elsewhere"
    return ""


def run_check(argv: list, env: dict) -> int:
    """hansa's provider check (a call without --session-id): no model call. In a sandbox of its own, in a new empty
    folder: the quota command (signed in, quota left for the model's group), then `agy models` (the model hansa
    gave is there). Answered as a check that passed or failed in the Codex shim."""
    a = parse(argv)
    sid = str(uuid.uuid4())
    model = a.get("--model") or ""
    effort = a.get("--effort") or ""
    agy = env.get(BIN_SETTING) or ""
    home = env.get(HOME_SETTING) or ""
    if home.startswith("/"):
        home = os.path.normpath(home)
    srt = env.get(SRT_SETTING) or shutil.which("srt", path=env.get("PATH")) or ""
    mine = ""

    def done(ans):
        if mine:
            shutil.rmtree(mine, ignore_errors=True)
        if Call.stopped:
            os._exit(128 + Call.stopped)
        return emit(ans)

    def failed(why):
        return done(answer("error_during_execution", SHIM + why, sid, model=model))
    try:
        policy = json.loads(env.get(READ_POLICY) or "{}")
        account_home = policy.get("home", env.get("HOME") or "")
        check_denied = policy.get("check_denied", [])
        if not isinstance(account_home, str) or not isinstance(check_denied, list) or not all(
                isinstance(p, str) and p.startswith("/") for p in check_denied):
            raise ValueError("invalid paths")
    except (ValueError, AttributeError, TypeError):
        return failed("invalid read policy from hansa")
    for what, v in ((BIN_SETTING, agy), (HOME_SETTING, home), (f"srt ({SRT_SETTING})", srt)):
        if not v:
            return failed(f"{what} is not set; set it in the provider's settings on the page")
    for what, v in ((BIN_SETTING, agy), (HOME_SETTING, home), (SRT_SETTING, srt)):
        if not v.startswith("/"):
            return failed(f"{what} ({v}) is not an absolute path")
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return failed(f"Antigravity runs require macOS or Linux ({sys.platform})")
    deny_read = check_deny_read(account_home, os.getcwd(), check_denied)
    why = (home_link_problem(home)
           or home_scope_problem(home, account_home)
           or paths_problem(home_read_open(deny_read, home)[0], home, agy))
    if why:
        return failed(why)
    tmp = env.get("TMPDIR") or tempfile.gettempdir()
    try:
        mine = os.path.realpath(tempfile.mkdtemp(prefix="agy-check-", dir=tmp))
        # the working folder, empty, and the check's only writable place in it; srt's settings beside it, where
        # the first agy call cannot rewrite what the second runs under
        folder = os.path.join(mine, "work")
        os.mkdir(folder)
        for n in HOME_WRITE:
            Path(home, n).mkdir(parents=True, exist_ok=True)
        sfile = settings_file(check_settings(folder, home, deny_read), folder)
    except OSError as e:
        return failed(str(e))
    opened = home_read_open(deny_read, home)[1]
    if opened:
        sys.stderr.write(f"{SHIM}left out of srt's denyRead for this check, as the workers' home or inside it: "
                         f"{', '.join(opened)}\n")
    cenv = agy_env(env, home, folder, os.path.join(folder, "zsh"))
    for k in (*HANSA_VARS, *GIT_ID_VARS):  # nothing of a task's: no task runs
        cenv.pop(k, None)

    def failure(code, out, err, what=""):
        said = json_answer(out)
        if what:  # exit 0, an answer of another status: its own error, else the status; not stray stderr lines
            words = error_words(said, "", []) or what
        else:
            words = error_words(said or {}, err, [] if said else out.splitlines()) or f"agy ended (exit {code})"
        if code is None and not Call.stopped:
            words = f"agy did not answer within {CALL_TIMEOUT} s: {words}"
        kind = classify(words, err, home, agy, result=said)
        return done(answer("error_during_execution", kind.pop("result"), sid, model=model, **kind))

    code, out, err = agy_call(srt, sfile, home, agy, USAGE_ARGS, cenv, folder)
    usage = json_answer(out)
    if isinstance(usage, dict):
        forget_conversation(home, str(usage.get("conversation_id") or ""))
    if not usage_ok(code, usage) or Call.stopped:  # exit 0 with another status, or no answer: it failed
        status = usage.get("status") if isinstance(usage, dict) else None
        return failure(code, out, err, f"agy's quota command answered with status {status} (exit {code})"
                       if code == 0 else "")
    empty, when = quota_left(usage, model)
    if empty:
        until = f", until {datetime.fromtimestamp(when, timezone.utc):%Y-%m-%dT%H:%M:%SZ}" if when else ""
        said = f"the quota of {usage_group(model)} is used up{until}"
        return done(answer("error_during_execution", f"API Error: 429 usage limit reached (Antigravity: {said})"
                           + (f" · resets_at: {when}" if when else ""), sid, model=model, api_error_status=429))
    if model:
        code, out, err = agy_call(srt, sfile, home, agy, ("models",), cenv, folder)
        if code != 0 or Call.stopped:
            return failure(code, out, err)
        missing = model_missing(model, effort, models_listed(out))
        if missing:
            return done(answer("error_during_execution", missing, sid, model=model, api_error_status=404))
    return done(answer("success", "OK", sid, 0, model, usage_of({})))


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
    if argv[:1] == [WATCHDOG]:
        watchdog(int(argv[1]), int(argv[2]), json.loads(argv[3]), argv[4])
        return 0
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
        return run_check(argv, env)
    if kind == "invalid":
        return emit(answer("error_during_execution", SHIM + "the adapter was started for a call that is neither a "
                           "run nor a provider check", a.get("--session-id") or "", model=a.get("--model") or ""))
    return run_agy(argv, env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
